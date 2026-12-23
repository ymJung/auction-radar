"""CLI entrypoint for the standalone AuctionRadar collector (`python -m collector ...`)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict

from collector.jobs.runner import execute_collector_job
from collector.worker import run_worker_forever
from shared.db import init_db
from shared.jobs_store import enqueue_collector_job, get_collector_health
from shared.models import (
    JOB_TYPE_CASE_ENRICH,
    JOB_TYPE_COUNTRY_HOUSE_ENRICH,
    JOB_TYPE_COUNTRY_HOUSE_SYNC,
    JOB_TYPE_FULL_REFRESH,
    JOB_TYPE_RESIDENTIAL_SYNC,
    JOB_TYPE_STATUS_SYNC,
)

JOB_ALIASES: Dict[str, str] = {
    "residential": JOB_TYPE_RESIDENTIAL_SYNC,
    "residential_sync": JOB_TYPE_RESIDENTIAL_SYNC,
    "country-house": JOB_TYPE_COUNTRY_HOUSE_SYNC,
    "country_house_sync": JOB_TYPE_COUNTRY_HOUSE_SYNC,
    "country-house-enrich": JOB_TYPE_COUNTRY_HOUSE_ENRICH,
    "country_house_enrich": JOB_TYPE_COUNTRY_HOUSE_ENRICH,
    "status": JOB_TYPE_STATUS_SYNC,
    "status-sync": JOB_TYPE_STATUS_SYNC,
    "status_sync": JOB_TYPE_STATUS_SYNC,
    "case": JOB_TYPE_CASE_ENRICH,
    "case-enrich": JOB_TYPE_CASE_ENRICH,
    "case_enrich": JOB_TYPE_CASE_ENRICH,
    "full": JOB_TYPE_FULL_REFRESH,
    "full-refresh": JOB_TYPE_FULL_REFRESH,
    "full_refresh": JOB_TYPE_FULL_REFRESH,
}


def _build_payload(args: argparse.Namespace, job_type: str) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    if job_type == JOB_TYPE_RESIDENTIAL_SYNC:
        payload["min_failed_count"] = args.min_failed
    elif job_type == JOB_TYPE_COUNTRY_HOUSE_SYNC:
        if args.sido:
            payload["sido"] = args.sido
        payload["max_pages_per_sido"] = args.max_pages
        payload["enrich_limit"] = args.enrich_limit
        payload["skip_list_fetch"] = args.skip_list
    elif job_type == JOB_TYPE_COUNTRY_HOUSE_ENRICH:
        payload["court_code"] = args.court_code or ""
        payload["case_no"] = args.case_no or ""
        payload["item_no"] = args.item_no
    elif job_type == JOB_TYPE_STATUS_SYNC:
        if args.case_no:
            payload["case_no"] = args.case_no
        if args.item_no is not None:
            payload["item_no"] = args.item_no
        payload["enable_network"] = not args.offline
    elif job_type == JOB_TYPE_CASE_ENRICH:
        payload["case_no"] = args.case_no or ""
        payload["force_reanalyze"] = True
        payload["search_source"] = "cli"
        if args.item_no is not None:
            payload["overrides"] = {"item_no": args.item_no}
    elif job_type == JOB_TYPE_FULL_REFRESH:
        payload["enable_network"] = not args.offline
        payload["min_failed_count"] = args.min_failed
    return payload


def _add_job_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("job", choices=sorted(JOB_ALIASES.keys()), help="실행할 수집 작업 종류")
    p.add_argument("--case-no", default=None, help="사건번호 (예: 2025타경2577)")
    p.add_argument("--court-code", default=None, help="법원코드 (예: B000214)")
    p.add_argument("--item-no", type=int, default=None, help="물건번호")
    p.add_argument("--min-failed", type=int, default=1, help="주거용 수집 최소 유찰횟수")
    p.add_argument("--sido", choices=["서울", "경기"], default=None, help="전원주택 수집 시도 필터")
    p.add_argument("--max-pages", type=int, default=25, help="전원주택 최대 페이지")
    p.add_argument("--enrich-limit", type=int, default=20, help="전원주택 상세보강 건수")
    p.add_argument("--skip-list", action="store_true", help="전원주택 목록 생략 후 상세보강만 실행")
    p.add_argument("--offline", action="store_true", help="네트워크 호출 비활성화")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m collector",
        description="AuctionRadar 독립 데이터 수집기 (스케줄러 + DB 트리거 워커 + CLI)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_worker = sub.add_parser("worker", help="상시 실행 스케줄러 + DB 트리거 워커 데몬 기동")
    p_worker.add_argument("--worker-id", default=None, help="커스텀 워커 ID")

    p_run = sub.add_parser("run", help="지정 수집 작업을 즉시 1회 실행")
    _add_job_flags(p_run)

    p_enq = sub.add_parser("enqueue", help="DB 트리거 큐(collector_jobs)에 작업 등록")
    _add_job_flags(p_enq)

    sub.add_parser("status", help="워커 생존 여부, 대기 큐 및 최근 수집 실행 이력 조회")

    args = parser.parse_args(argv)
    init_db()

    if args.command == "worker":
        run_worker_forever(worker_id=args.worker_id)
        return 0

    if args.command == "status":
        print(json.dumps(get_collector_health(), ensure_ascii=False, indent=2))
        return 0

    job_type = JOB_ALIASES[args.job]
    payload = _build_payload(args, job_type)

    if args.command == "enqueue":
        dedupe = f"{job_type}:{payload.get('case_no')}" if payload.get("case_no") else job_type
        job, created = enqueue_collector_job(
            job_type=job_type,
            payload=payload,
            dedupe_key=dedupe,
            requested_by="cli",
        )
        print(
            json.dumps(
                {"ok": True, "created": created, "job": job.model_dump()},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "run":
        res = execute_collector_job(
            job_type=job_type,
            payload=payload,
            trigger_source="cli",
            progress_cb=lambda msg: print(f"[collector] {msg}", flush=True),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
