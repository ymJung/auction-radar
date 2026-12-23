"""Unified collector job runner that records `collector_runs` and updates `collector_jobs` progress."""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Optional

from app.database import (
    get_country_house,
    screen_and_sync_watchlist_pool,
    upsert_country_houses_bulk,
)
from collector.jobs.country_house import (
    enrich_country_house_detail,
    run_country_house_sync_pipeline,
)
from collector.jobs.residential import collect_live_residential_auctions
from collector.jobs.status_sync import (
    collect_and_save_single_case,
    run_full_refresh,
    sync_searched_cases_auction_status,
)
from shared.jobs_store import (
    finish_collector_run,
    record_collector_run_start,
    update_job_progress,
)
from shared.models import (
    JOB_TYPE_CASE_ENRICH,
    JOB_TYPE_COUNTRY_HOUSE_ENRICH,
    JOB_TYPE_COUNTRY_HOUSE_SYNC,
    JOB_TYPE_FULL_REFRESH,
    JOB_TYPE_RESIDENTIAL_SYNC,
    JOB_TYPE_STATUS_SYNC,
)

logger = logging.getLogger(__name__)


def execute_collector_job(
    job_type: str,
    payload: Optional[Dict[str, Any]] = None,
    trigger_source: str = "trigger",
    job_id: Optional[int] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    단일 수집 작업을 실행하고 `collector_runs` 이력 및(필요시) `collector_jobs` 진행률을 갱신합니다.
    """
    params = payload or {}
    run_id = record_collector_run_start(
        job_type=job_type,
        trigger_source=trigger_source,
        message=f"[{job_type}] 수집 시작",
    )

    def _emit_progress(msg: str) -> None:
        if job_id is not None:
            try:
                update_job_progress(job_id, msg)
            except Exception:
                pass
        if progress_cb is not None:
            try:
                progress_cb(msg)
            except Exception:
                pass

    try:
        if job_type == JOB_TYPE_RESIDENTIAL_SYNC:
            min_failed = max(0, int(params.get("min_failed_count", 1)))
            _emit_progress("대법원 서울·경기 주거용 경매 목록 수집 시작...")
            res = collect_live_residential_auctions(
                min_failed_count=min_failed,
                progress_cb=_emit_progress,
            )
            msg = (
                f"수집 완료: 신규 {res.get('inserted_new', 0)}건 · "
                f"갱신 {res.get('updated_existing', 0)}건 · "
                f"지분매각 원천제외 {res.get('excluded_share_sale', 0)}건"
            )
            finish_collector_run(
                run_id,
                status="DONE" if res.get("ok", True) else "FAILED",
                scanned_count=int(res.get("scanned_rows", 0)),
                inserted_count=int(res.get("inserted_new", 0)),
                updated_count=int(res.get("updated_existing", 0)),
                excluded_count=int(res.get("excluded_share_sale", 0)),
                message=msg,
                details=res,
            )
            res["_summary_message"] = msg
            return res

        if job_type == JOB_TYPE_COUNTRY_HOUSE_SYNC:
            _emit_progress("서울·경기 전원주택/단독주택 경매 수집 시작...")
            res = run_country_house_sync_pipeline(
                sido_filter=params.get("sido"),
                max_pages_per_sido=int(params.get("max_pages_per_sido", 25)),
                enrich_limit=int(params.get("enrich_limit", 20)),
                skip_list_fetch=bool(params.get("skip_list_fetch", False)),
                progress_cb=_emit_progress,
            )
            upsert = res.get("upsert_stats") or {}
            msg = (
                f"전원주택 수집 완료: 총 {res.get('total_in_db', 0)}건 "
                f"(신규 {upsert.get('inserted', 0)} · 갱신 {upsert.get('updated', 0)} · "
                f"상세보강 {res.get('enriched_count', 0)})"
            )
            finish_collector_run(
                run_id,
                status="DONE" if res.get("ok", True) else "FAILED",
                scanned_count=int(upsert.get("total", 0)),
                inserted_count=int(upsert.get("inserted", 0)),
                updated_count=int(upsert.get("updated", 0)) + int(res.get("enriched_count", 0)),
                message=msg,
                details=res,
            )
            res["_summary_message"] = msg
            return res

        if job_type == JOB_TYPE_COUNTRY_HOUSE_ENRICH:
            court_code = str(params.get("court_code") or "")
            case_no = str(params.get("case_no") or "")
            item_no = int(params.get("item_no", 1))
            existing = get_country_house(court_code, case_no, item_no)
            if not existing:
                raise ValueError(f"전원주택 물건을 찾을 수 없습니다: {court_code}/{case_no}#{item_no}")
            _emit_progress(f"[{case_no}] 법원경매 상세정보·썸네일 조회 중...")
            updated, ok = enrich_country_house_detail(existing, client=None, save_thumbnail=True)
            if not ok:
                raise RuntimeError("법원경매 상세정보 조회 실패")
            upsert_country_houses_bulk([updated])
            msg = f"[{case_no}] 전원주택 상세보강 완료 ({updated.house_category} / {updated.built_year or '연식미확인'})"
            res = {
                "ok": True,
                "court_code": updated.court_code,
                "case_no": updated.case_no,
                "item_no": updated.item_no,
                "detail_fetched": updated.detail_fetched,
                "_summary_message": msg,
            }
            finish_collector_run(
                run_id,
                status="DONE",
                scanned_count=1,
                updated_count=1,
                message=msg,
                details=res,
            )
            return res

        if job_type == JOB_TYPE_STATUS_SYNC:
            case_no = params.get("case_no")
            item_no = params.get("item_no")
            enable_network = bool(params.get("enable_network", True))
            _emit_progress("대법원 공식 경매 상태(낙찰·유찰·종료) 동기화 시작...")
            records = sync_searched_cases_auction_status(
                case_no=case_no,
                item_no=int(item_no) if item_no is not None else None,
                enable_network=enable_network,
                progress_cb=_emit_progress,
            )
            wl_sync = screen_and_sync_watchlist_pool()
            msg = f"상태 동기화 완료: 검색이력 {len(records)}건 · 안전관심풀 {wl_sync.get('safe_count', 0)}건"
            res = {
                "ok": True,
                "synced_count": len(records),
                "watchlist_safe_count": wl_sync.get("safe_count", 0),
                "watchlist_new_count": wl_sync.get("new_count", 0),
                "watchlist_closed_count": wl_sync.get("closed_count", 0),
                "_summary_message": msg,
            }
            finish_collector_run(
                run_id,
                status="DONE",
                scanned_count=len(records),
                updated_count=int(wl_sync.get("updated_count", 0)) + int(wl_sync.get("closed_count", 0)),
                message=msg,
                details=res,
            )
            return res

        if job_type == JOB_TYPE_CASE_ENRICH:
            case_no = str(params.get("case_no") or "").strip()
            if not case_no:
                raise ValueError("case_no 파라미터가 필요합니다.")
            overrides = params.get("overrides") or {}
            force_reanalyze = bool(params.get("force_reanalyze", True))
            search_source = str(params.get("search_source") or "trigger")
            _emit_progress(f"[{case_no}] 6대 사이트 정밀 수집 및 분석 중...")
            prop = collect_and_save_single_case(
                raw_case_input=case_no,
                overrides=overrides,
                force_reanalyze=force_reanalyze,
                search_source=search_source,
            )
            msg = f"[{prop.case_no} (물건번호 {prop.item_no})] 정밀 수집 완료"
            res = {
                "ok": True,
                "court_code": prop.court_code,
                "case_no": prop.case_no,
                "item_no": prop.item_no,
                "property_type": prop.property_type,
                "is_attractive": prop.is_attractive,
                "_summary_message": msg,
            }
            finish_collector_run(
                run_id,
                status="DONE",
                scanned_count=1,
                updated_count=1,
                message=msg,
                details=res,
            )
            return res

        if job_type == JOB_TYPE_FULL_REFRESH:
            enable_network = bool(params.get("enable_network", True))
            min_failed = max(0, int(params.get("min_failed_count", 1)))
            res = run_full_refresh(
                enable_network=enable_network,
                min_failed_count=min_failed,
                progress_cb=_emit_progress,
            )
            msg = (
                f"전체 갱신 완료: 총 {res.get('scraped_count', 0)}건 · "
                f"안전풀 {res.get('safe_count', 0)}건 (신규 {res.get('new_count', 0)}건)"
            )
            live = res.get("live_collect") or {}
            finish_collector_run(
                run_id,
                status="DONE",
                scanned_count=int(res.get("scraped_count", 0)),
                inserted_count=int(live.get("inserted_new", 0)),
                updated_count=int(live.get("updated_existing", 0)),
                excluded_count=int(live.get("excluded_share_sale", 0)),
                message=msg,
                details=res,
            )
            res["_summary_message"] = msg
            return res

        raise ValueError(f"지원하지 않는 수집 작업 유형입니다: {job_type}")
    except Exception as exc:
        logger.exception("Collector job failed: type=%s job_id=%s", job_type, job_id)
        finish_collector_run(
            run_id,
            status="FAILED",
            message=f"실패: {exc}",
            details={"ok": False, "error": str(exc)},
        )
        raise
