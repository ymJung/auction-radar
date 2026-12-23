"""
Independent AuctionRadar Collector Worker Daemon.

Responsibilities:
1. Scheduled periodic collection (APScheduler -> enqueues into `collector_jobs` so scheduled & triggered jobs share one serialized lane).
2. Trigger-driven worker loop (polls `collector_jobs` for PENDING jobs and executes them sequentially to protect against external IP blocking).
3. Live heartbeat reporting to `collector_heartbeat` so `app` can display real-time worker health and data freshness.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import os
import signal
import socket
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from collector.jobs.runner import execute_collector_job
from shared.config import settings
from shared.db import init_db
from shared.jobs_store import (
    claim_next_pending_job,
    complete_collector_job,
    enqueue_collector_job,
    fail_collector_job,
    recover_stale_running_jobs,
    upsert_worker_heartbeat,
)
from shared.models import (
    JOB_TYPE_COUNTRY_HOUSE_SYNC,
    JOB_TYPE_FULL_REFRESH,
    JOB_TYPE_RESIDENTIAL_SYNC,
    JOB_TYPE_STATUS_SYNC,
)

logger = logging.getLogger("auction_radar.collector.worker")


class CollectorWorker:
    def __init__(self, worker_id: Optional[str] = None) -> None:
        host = socket.gethostname()[:24]
        self.worker_id = worker_id or f"collector-{host}-{os.getpid()}"
        self.started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.scheduler = AsyncIOScheduler()
        self._stop_event = asyncio.Event()
        self._current_job_id: Optional[int] = None
        self._current_job_type: Optional[str] = None
        self._status: str = "IDLE"

    def _schedule_jobs(self) -> None:
        # 1. 매일 09:00 서울·경기 주거용 경매 실시간 수집
        self.scheduler.add_job(
            self._enqueue_scheduled,
            CronTrigger(hour=9, minute=0),
            id="sched_daily_residential_sync",
            replace_existing=True,
            kwargs={
                "job_type": JOB_TYPE_RESIDENTIAL_SYNC,
                "payload": {"min_failed_count": 1},
            },
        )
        # 2. 매일 17:30 대법원 당일 개찰 낙찰·유찰·종료 상태 동기화
        self.scheduler.add_job(
            self._enqueue_scheduled,
            CronTrigger(hour=17, minute=30),
            id="sched_daily_status_sync",
            replace_existing=True,
            kwargs={
                "job_type": JOB_TYPE_STATUS_SYNC,
                "payload": {"enable_network": True},
            },
        )
        # 3. 매주 일요일 04:00 서울·경기 전원주택/단독주택 무음 수집
        self.scheduler.add_job(
            self._enqueue_scheduled,
            CronTrigger(day_of_week="sun", hour=4, minute=0),
            id="sched_weekly_country_house_sync",
            replace_existing=True,
            kwargs={
                "job_type": JOB_TYPE_COUNTRY_HOUSE_SYNC,
                "payload": {"max_pages_per_sido": 25, "enrich_limit": 20},
            },
        )
        # 4. 매주 월요일 08:45 주간 전체 갱신 (앱 09:00 주간 텔레그램 리포트 직전 완료 목표)
        self.scheduler.add_job(
            self._enqueue_scheduled,
            CronTrigger(day_of_week="mon", hour=8, minute=45),
            id="sched_weekly_full_refresh",
            replace_existing=True,
            kwargs={
                "job_type": JOB_TYPE_FULL_REFRESH,
                "payload": {"enable_network": True, "min_failed_count": 1},
            },
        )

    async def _enqueue_scheduled(self, job_type: str, payload: dict) -> None:
        job, created = await asyncio.to_thread(
            enqueue_collector_job,
            job_type=job_type,
            payload=payload,
            dedupe_key=job_type,
            requested_by="scheduler",
        )
        logger.info(
            "Scheduled trigger enqueued: job_type=%s job_id=%s created=%s",
            job_type,
            job.id,
            created,
        )

    def _schedule_meta(self) -> dict:
        schedules = {}
        for job in self.scheduler.get_jobs():
            schedules[job.id] = str(job.next_run_time) if job.next_run_time else None
        return {"pid": os.getpid(), "schedules": schedules}

    async def _heartbeat_loop(self) -> None:
        interval = max(5.0, float(settings.COLLECTOR_HEARTBEAT_INTERVAL_SEC))
        while not self._stop_event.is_set():
            try:
                await asyncio.to_thread(
                    upsert_worker_heartbeat,
                    worker_id=self.worker_id,
                    status=self._status,
                    current_job_id=self._current_job_id,
                    current_job_type=self._current_job_type,
                    started_at=self.started_at,
                    meta=self._schedule_meta(),
                )
            except Exception as exc:
                logger.warning("Heartbeat update failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _poll_loop(self) -> None:
        poll_interval = max(0.5, float(settings.COLLECTOR_POLL_INTERVAL_SEC))
        while not self._stop_event.is_set():
            job = None
            try:
                job = await asyncio.to_thread(claim_next_pending_job, self.worker_id)
            except Exception as exc:
                logger.warning("Failed to poll collector_jobs: %s", exc)

            if job is None:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=poll_interval)
                except asyncio.TimeoutError:
                    pass
                continue

            self._status = "RUNNING"
            self._current_job_id = job.id
            self._current_job_type = job.job_type
            logger.info(
                "Claimed job id=%s type=%s requested_by=%s payload=%s",
                job.id,
                job.job_type,
                job.requested_by,
                job.payload,
            )
            try:
                await asyncio.to_thread(
                    upsert_worker_heartbeat,
                    worker_id=self.worker_id,
                    status="RUNNING",
                    current_job_id=job.id,
                    current_job_type=job.job_type,
                    started_at=self.started_at,
                    meta=self._schedule_meta(),
                )
                trigger_src = "schedule" if job.requested_by == "scheduler" else "trigger"
                res = await asyncio.to_thread(
                    execute_collector_job,
                    job_type=job.job_type,
                    payload=job.payload,
                    trigger_source=trigger_src,
                    job_id=job.id,
                )
                summary_msg = str(res.get("_summary_message") or "수집 완료")
                await asyncio.to_thread(
                    complete_collector_job,
                    job_id=job.id,
                    result=res,
                    message=summary_msg,
                )
                logger.info("Completed job id=%s type=%s: %s", job.id, job.job_type, summary_msg)
            except Exception as exc:
                await asyncio.to_thread(fail_collector_job, job.id, str(exc))
                logger.error("Job failed id=%s type=%s: %s", job.id, job.job_type, exc)
            finally:
                self._status = "IDLE"
                self._current_job_id = None
                self._current_job_type = None
                try:
                    await asyncio.to_thread(
                        upsert_worker_heartbeat,
                        worker_id=self.worker_id,
                        status="IDLE",
                        current_job_id=None,
                        current_job_type=None,
                        started_at=self.started_at,
                        meta=self._schedule_meta(),
                    )
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop_event.set()

    async def run_forever(self) -> None:
        init_db()
        recovered = recover_stale_running_jobs()
        if recovered:
            logger.warning("Recovered %d stale RUNNING collector job(s) on startup", recovered)

        self._schedule_jobs()
        self.scheduler.start()
        logger.info(
            "CollectorWorker started: worker_id=%s poll=%.1fs",
            self.worker_id,
            settings.COLLECTOR_POLL_INTERVAL_SEC,
        )

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop)
            except NotImplementedError:
                pass

        hb_task = asyncio.create_task(self._heartbeat_loop())
        try:
            await self._poll_loop()
        finally:
            self._stop_event.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
            if self.scheduler.running:
                self.scheduler.shutdown(wait=False)
            try:
                upsert_worker_heartbeat(
                    worker_id=self.worker_id,
                    status="STOPPED",
                    current_job_id=None,
                    current_job_type=None,
                    started_at=self.started_at,
                    meta={"pid": os.getpid()},
                )
            except Exception:
                pass
            logger.info("CollectorWorker stopped cleanly: worker_id=%s", self.worker_id)


def run_worker_forever(worker_id: Optional[str] = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    worker = CollectorWorker(worker_id=worker_id)
    asyncio.run(worker.run_forever())
