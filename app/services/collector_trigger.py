"""
App -> Collector DB Trigger Bridge.

`app` never runs batch scraping inside the FastAPI web process. Instead, it writes
trigger jobs into MySQL (`collector_jobs`) which the independent `collector` worker
process claims and executes, and reads progress / health / run history back from MySQL.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from shared.auction_utils import parse_case_no_and_item_no
from shared.config import settings
from shared.jobs_store import (
    build_sync_state_from_db,
    complete_collector_job,
    enqueue_collector_job,
    fail_collector_job,
    get_collector_health,
    get_collector_job,
    list_collector_jobs,
    list_collector_runs,
    wait_for_collector_job,
)
from shared.models import (
    CollectorJob,
    JOB_STATUS_DONE,
    JOB_STATUS_FAILED,
    JOB_TYPE_CASE_ENRICH,
    JOB_TYPE_COUNTRY_HOUSE_ENRICH,
    JOB_TYPE_COUNTRY_HOUSE_SYNC,
    JOB_TYPE_FULL_REFRESH,
    JOB_TYPE_RESIDENTIAL_SYNC,
    JOB_TYPE_STATUS_SYNC,
)


def trigger_residential_sync(
    min_failed_count: int = 1,
    requested_by: str = "web",
) -> Tuple[CollectorJob, bool]:
    return enqueue_collector_job(
        job_type=JOB_TYPE_RESIDENTIAL_SYNC,
        payload={"min_failed_count": max(0, int(min_failed_count))},
        dedupe_key=JOB_TYPE_RESIDENTIAL_SYNC,
        requested_by=requested_by,
    )


def trigger_country_house_sync(
    sido: Optional[str] = None,
    max_pages_per_sido: int = 25,
    enrich_limit: int = 20,
    skip_list_fetch: bool = False,
    requested_by: str = "web",
) -> Tuple[CollectorJob, bool]:
    return enqueue_collector_job(
        job_type=JOB_TYPE_COUNTRY_HOUSE_SYNC,
        payload={
            "sido": sido,
            "max_pages_per_sido": int(max_pages_per_sido),
            "enrich_limit": int(enrich_limit),
            "skip_list_fetch": bool(skip_list_fetch),
        },
        dedupe_key=JOB_TYPE_COUNTRY_HOUSE_SYNC,
        requested_by=requested_by,
    )


def trigger_country_house_enrich(
    court_code: str,
    case_no: str,
    item_no: int = 1,
    requested_by: str = "web",
    wait_for_completion: bool = True,
    wait_timeout_sec: Optional[float] = None,
) -> Tuple[CollectorJob, bool]:
    dedupe = f"{JOB_TYPE_COUNTRY_HOUSE_ENRICH}:{court_code}:{case_no}:{item_no}"
    job, created = enqueue_collector_job(
        job_type=JOB_TYPE_COUNTRY_HOUSE_ENRICH,
        payload={
            "court_code": court_code,
            "case_no": case_no,
            "item_no": int(item_no),
        },
        dedupe_key=dedupe,
        requested_by=requested_by,
    )
    if wait_for_completion:
        health = get_collector_health()
        if health["worker_alive"]:
            waited = wait_for_collector_job(job.id, timeout_sec=wait_timeout_sec)
            if waited:
                return waited, created
    return job, created


def trigger_status_sync(
    case_no: Optional[str] = None,
    item_no: Optional[int] = None,
    enable_network: bool = True,
    requested_by: str = "web",
) -> Tuple[CollectorJob, bool]:
    dedupe = (
        f"{JOB_TYPE_STATUS_SYNC}:{case_no}:{item_no or 1}"
        if case_no
        else JOB_TYPE_STATUS_SYNC
    )
    return enqueue_collector_job(
        job_type=JOB_TYPE_STATUS_SYNC,
        payload={
            "case_no": case_no,
            "item_no": item_no,
            "enable_network": bool(enable_network),
        },
        dedupe_key=dedupe,
        requested_by=requested_by,
    )


def trigger_full_refresh(
    enable_network: bool = True,
    min_failed_count: int = 1,
    requested_by: str = "web",
) -> Tuple[CollectorJob, bool]:
    return enqueue_collector_job(
        job_type=JOB_TYPE_FULL_REFRESH,
        payload={
            "enable_network": bool(enable_network),
            "min_failed_count": max(0, int(min_failed_count)),
        },
        dedupe_key=JOB_TYPE_FULL_REFRESH,
        requested_by=requested_by,
    )


def trigger_case_enrich(
    raw_case_input: str,
    overrides: Optional[Dict[str, Any]] = None,
    force_reanalyze: bool = True,
    search_source: str = "web",
    wait_timeout_sec: Optional[float] = None,
) -> Tuple[CollectorJob, bool]:
    norm_case, explicit_item = parse_case_no_and_item_no(raw_case_input)
    ov = overrides or {}
    resolved_item = int(ov["item_no"]) if ov.get("item_no") is not None else (explicit_item or 1)
    dedupe = f"{JOB_TYPE_CASE_ENRICH}:{norm_case}:{resolved_item}"
    job, created = enqueue_collector_job(
        job_type=JOB_TYPE_CASE_ENRICH,
        payload={
            "case_no": raw_case_input,
            "overrides": ov,
            "force_reanalyze": bool(force_reanalyze),
            "search_source": search_source,
        },
        dedupe_key=dedupe,
        requested_by=search_source,
    )

    health = get_collector_health()
    if health["worker_alive"]:
        waited = wait_for_collector_job(
            job.id,
            timeout_sec=wait_timeout_sec if wait_timeout_sec is not None else settings.COLLECTOR_TRIGGER_WAIT_TIMEOUT_SEC,
        )
        if waited:
            return waited, created
    return job, created


def execute_job_inline_if_worker_offline(job: CollectorJob) -> CollectorJob:
    """
    테스트 환경이나 단독 로컬 개발 등 `collector` 워커 데몬이 아직 떠 있지 않을 때,
    단건 사건 분석/상세보강 등 동기 응답이 필요한 호출에 한해 인라인 폴백 실행 후 DB 잡 상태를 갱신합니다.
    """
    from collector.jobs.runner import execute_collector_job

    try:
        res = execute_collector_job(
            job_type=job.job_type,
            payload=job.payload,
            trigger_source="inline_fallback",
            job_id=job.id,
        )
        complete_collector_job(
            job_id=job.id,
            result=res,
            message=str(res.get("_summary_message") or "수집 완료"),
        )
    except Exception as exc:
        fail_collector_job(job.id, str(exc))
        raise
    refreshed = get_collector_job(job.id)
    return refreshed or job


def get_residential_sync_state() -> Dict[str, Any]:
    return build_sync_state_from_db(JOB_TYPE_RESIDENTIAL_SYNC)


def get_country_house_sync_state() -> Dict[str, Any]:
    return build_sync_state_from_db(JOB_TYPE_COUNTRY_HOUSE_SYNC)


def get_collector_status_summary(recent_limit: int = 15) -> Dict[str, Any]:
    health = get_collector_health()
    return {
        "ok": True,
        "worker_alive": health["worker_alive"],
        "workers": health["workers"],
        "active_job_count": health["active_job_count"],
        "active_jobs": health["active_jobs"],
        "latest_runs": health["latest_runs"],
        "recent_jobs": [j.model_dump() for j in list_collector_jobs(limit=recent_limit)],
        "recent_runs": [r.model_dump() for r in list_collector_runs(limit=recent_limit)],
    }
