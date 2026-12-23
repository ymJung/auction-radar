"""Tests verifying the separated `shared` + `collector` + `app` architecture and DB trigger queue."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import List

from fastapi.testclient import TestClient

from app.main import app
from app.telegram_notifier import TelegramBotPoller
from shared.db import get_connection, init_db
from shared.jobs_store import (
    build_sync_state_from_db,
    claim_next_pending_job,
    complete_collector_job,
    enqueue_collector_job,
    fail_collector_job,
    finish_collector_run,
    get_collector_health,
    get_collector_job,
    record_collector_run_start,
    update_job_progress,
    upsert_worker_heartbeat,
)
from shared.models import (
    JOB_STATUS_DONE,
    JOB_STATUS_FAILED,
    JOB_STATUS_PENDING,
    JOB_STATUS_RUNNING,
    JOB_TYPE_RESIDENTIAL_SYNC,
    JOB_TYPE_STATUS_SYNC,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _cleanup_test_rows(job_ids: List[int], run_ids: List[int], worker_ids: List[str]) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            for jid in job_ids:
                cur.execute("DELETE FROM collector_jobs WHERE id = %s", (jid,))
            for rid in run_ids:
                cur.execute("DELETE FROM collector_runs WHERE id = %s", (rid,))
            for wid in worker_ids:
                cur.execute("DELETE FROM collector_heartbeat WHERE worker_id = %s", (wid,))
        conn.commit()


def test_app_modules_do_not_import_scrapers_at_top_level() -> None:
    """`app/` core service modules must not directly import `app.scrapers` or `collector` at module import time."""
    checked_files = [
        PROJECT_ROOT / "app" / "main.py",
        PROJECT_ROOT / "app" / "analyzer.py",
        PROJECT_ROOT / "app" / "screener.py",
        PROJECT_ROOT / "app" / "telegram_notifier.py",
        PROJECT_ROOT / "app" / "weekly_job.py",
        PROJECT_ROOT / "app" / "database.py",
        PROJECT_ROOT / "app" / "services" / "collector_trigger.py",
    ]
    for path in checked_files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("app.scrapers"), f"{path.name} imports {alias.name}"
                    assert not alias.name.startswith("collector"), f"{path.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("app.scrapers"), f"{path.name} imports from {node.module}"
                assert not node.module.startswith("collector"), f"{path.name} imports from {node.module}"


def test_collector_job_queue_lifecycle_and_deduplication() -> None:
    """DB 트리거 큐 등록 -> 중복 방지 -> 워커 선점(claim) -> 진행률 -> 완료/실패 전체 라이프사이클 검증"""
    init_db()
    created_jobs: List[int] = []
    created_runs: List[int] = []
    test_worker = "test-worker-lifecycle"

    try:
        # 1) Enqueue + deduplication
        job1, created1 = enqueue_collector_job(
            job_type="test_unit_sync",
            payload={"sample": 1},
            dedupe_key="test_unit_dedupe_1",
            requested_by="pytest",
        )
        created_jobs.append(job1.id)
        assert created1 is True
        assert job1.status == JOB_STATUS_PENDING

        job_dup, created_dup = enqueue_collector_job(
            job_type="test_unit_sync",
            payload={"sample": 2},
            dedupe_key="test_unit_dedupe_1",
            requested_by="pytest",
        )
        assert created_dup is False
        assert job_dup.id == job1.id

        # 2) Heartbeat + Run history
        upsert_worker_heartbeat(
            worker_id=test_worker,
            status="RUNNING",
            current_job_id=job1.id,
            current_job_type="test_unit_sync",
        )
        health = get_collector_health(stale_seconds=120)
        assert health["worker_alive"] is True
        assert any(w["worker_id"] == test_worker and w["alive"] for w in health["workers"])

        run_id = record_collector_run_start(
            job_type="test_unit_sync",
            trigger_source="trigger",
            message="테스트 시작",
        )
        created_runs.append(run_id)

        # 3) Claim -> Progress -> Complete
        # Mark job1 claimed directly if other pending jobs precede it, or claim via FIFO
        claimed = claim_next_pending_job(test_worker)
        assert claimed is not None
        assert claimed.status == JOB_STATUS_RUNNING
        if claimed.id != job1.id:
            # Restore unrelated pre-existing pending job back to PENDING so we don't disturb it
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE collector_jobs SET status = %s, worker_id = '', started_at = NULL WHERE id = %s",
                        (JOB_STATUS_PENDING, claimed.id),
                    )
                conn.commit()
            target_id = job1.id
        else:
            target_id = claimed.id

        update_job_progress(target_id, "진행률 50%")
        mid = get_collector_job(target_id)
        assert mid is not None
        assert mid.progress_message == "진행률 50%"

        complete_collector_job(target_id, result={"ok": True, "count": 7}, message="테스트 수집 완료")
        done = get_collector_job(target_id)
        assert done is not None
        assert done.status == JOB_STATUS_DONE
        assert done.result.get("count") == 7

        finish_collector_run(
            run_id,
            status="DONE",
            scanned_count=10,
            inserted_count=3,
            updated_count=4,
            message="테스트 수집 완료",
        )

        # 4) Failed job path
        job2, created2 = enqueue_collector_job(
            job_type="test_unit_sync",
            payload={"will_fail": True},
            dedupe_key="test_unit_dedupe_2",
            requested_by="pytest",
        )
        created_jobs.append(job2.id)
        assert created2 is True
        fail_collector_job(job2.id, "simulated upstream 503")
        failed = get_collector_job(job2.id)
        assert failed is not None
        assert failed.status == JOB_STATUS_FAILED
        assert "503" in failed.error_message

        sync_state = build_sync_state_from_db("test_unit_sync")
        assert sync_state["running"] is False
        assert sync_state["job_id"] == job2.id
    finally:
        _cleanup_test_rows(created_jobs, created_runs, [test_worker])


def test_app_trigger_and_status_api_endpoints() -> None:
    """FastAPI 앱이 직접 크롤링하지 않고 DB 트리거 큐를 통해 수집기를 호출·조회하는지 검증"""
    client = TestClient(app)
    created_jobs: List[int] = []

    try:
        res_status = client.get("/api/collector/status")
        assert res_status.status_code == 200
        st = res_status.json()
        assert st["ok"] is True
        assert "worker_alive" in st
        assert "latest_runs" in st
        assert "recent_jobs" in st

        # Trigger live residential sync -> returns queued job immediately
        res_trig = client.post("/api/auctions/sync-live", json={"min_failed_count": 1})
        assert res_trig.status_code == 200
        d_trig = res_trig.json()
        assert d_trig["ok"] is True
        assert isinstance(d_trig["job_id"], int)
        created_jobs.append(d_trig["job_id"])
        assert d_trig["sync_state"]["running"] is True

        # Fetch job by ID
        res_job = client.get(f"/api/jobs/{d_trig['job_id']}")
        assert res_job.status_code == 200
        assert res_job.json()["job"]["job_type"] == JOB_TYPE_RESIDENTIAL_SYNC

        # Trigger status sync via /api/map/sync-status
        res_map_sync = client.post("/api/map/sync-status")
        assert res_map_sync.status_code == 200
        d_map = res_map_sync.json()
        assert d_map["ok"] is True
        assert d_map["queued"] is True
        created_jobs.append(d_map["job_id"])

        res_job2 = client.get(f"/api/jobs/{d_map['job_id']}")
        assert res_job2.status_code == 200
        assert res_job2.json()["job"]["job_type"] == JOB_TYPE_STATUS_SYNC

        # Telegram bot `/scrape` enqueues trigger instead of running inline scraper
        poller = TelegramBotPoller()
        msg, _kb = poller.route_message_text("/scrape")
        assert "수집기 워커" in msg
        assert "Job ID:" in msg
        import re
        m = re.search(r"#(\d+)", msg)
        assert m is not None
        created_jobs.append(int(m.group(1)))
    finally:
        _cleanup_test_rows(created_jobs, [], [])
