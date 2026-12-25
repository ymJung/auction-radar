"""DB-backed trigger queue (`collector_jobs`), run history (`collector_runs`), and worker heartbeat store."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import time
from typing import Any, Dict, List, Optional, Tuple

from shared.config import settings
from shared.db import get_connection, init_db
from shared.models import (
    CollectorHeartbeat,
    CollectorJob,
    CollectorRun,
    JOB_STATUS_DONE,
    JOB_STATUS_FAILED,
    JOB_STATUS_PENDING,
    JOB_STATUS_RUNNING,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            return None


def _row_to_job(row: Dict[str, Any]) -> CollectorJob:
    payload: Dict[str, Any] = {}
    if row.get("payload_json"):
        try:
            payload = json.loads(row["payload_json"])
        except Exception:
            payload = {}
    result: Dict[str, Any] = {}
    if row.get("result_json"):
        try:
            result = json.loads(row["result_json"])
        except Exception:
            result = {}
    return CollectorJob(
        id=int(row["id"]),
        job_type=str(row["job_type"]),
        dedupe_key=str(row.get("dedupe_key") or ""),
        payload=payload,
        status=str(row["status"]),
        progress_message=str(row.get("progress_message") or ""),
        result=result,
        error_message=str(row.get("error_message") or ""),
        requested_by=str(row.get("requested_by") or "web"),
        worker_id=str(row.get("worker_id") or ""),
        created_at=str(row.get("created_at") or ""),
        started_at=row.get("started_at"),
        finished_at=row.get("finished_at"),
        updated_at=str(row.get("updated_at") or ""),
    )


def _row_to_run(row: Dict[str, Any]) -> CollectorRun:
    details: Dict[str, Any] = {}
    if row.get("details_json"):
        try:
            details = json.loads(row["details_json"])
        except Exception:
            details = {}
    return CollectorRun(
        id=int(row["id"]),
        job_type=str(row["job_type"]),
        trigger_source=str(row.get("trigger_source") or "schedule"),
        status=str(row.get("status") or "RUNNING"),
        scanned_count=int(row.get("scanned_count") or 0),
        inserted_count=int(row.get("inserted_count") or 0),
        updated_count=int(row.get("updated_count") or 0),
        excluded_count=int(row.get("excluded_count") or 0),
        message=str(row.get("message") or ""),
        details=details,
        started_at=str(row.get("started_at") or ""),
        finished_at=row.get("finished_at"),
    )


# ---------------------------------------------------------------------------
# Producer API (used by `app` / Telegram bot / CLI to trigger collector jobs)
# ---------------------------------------------------------------------------


def enqueue_collector_job(
    job_type: str,
    payload: Optional[Dict[str, Any]] = None,
    dedupe_key: Optional[str] = None,
    requested_by: str = "web",
) -> Tuple[CollectorJob, bool]:
    """
    수집기 트리거 잡을 DB 큐(`collector_jobs`)에 등록합니다.
    동일 `job_type` + `dedupe_key`의 PENDING/RUNNING 잡이 이미 존재하면 중복 생성하지 않고 기존 잡을 반환합니다.
    Returns: (CollectorJob, created: bool)
    """
    init_db()
    norm_payload = payload or {}
    resolved_dedupe = (dedupe_key if dedupe_key is not None else job_type).strip()[:128]
    now = _now_iso()

    with get_connection() as conn:
        with conn.cursor() as cur:
            if resolved_dedupe:
                cur.execute(
                    """
                    SELECT * FROM collector_jobs
                    WHERE job_type = %s AND dedupe_key = %s AND status IN (%s, %s)
                    ORDER BY id DESC LIMIT 1
                    """,
                    (job_type, resolved_dedupe, JOB_STATUS_PENDING, JOB_STATUS_RUNNING),
                )
                existing = cur.fetchone()
                if existing:
                    return _row_to_job(existing), False

            cur.execute(
                """
                INSERT INTO collector_jobs (
                    job_type, dedupe_key, payload_json, status, progress_message,
                    requested_by, worker_id, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    job_type,
                    resolved_dedupe,
                    json.dumps(norm_payload, ensure_ascii=False),
                    JOB_STATUS_PENDING,
                    "수집기 워커 대기 중...",
                    requested_by,
                    "",
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
            cur.execute("SELECT * FROM collector_jobs WHERE id = %s", (new_id,))
            row = cur.fetchone()
        conn.commit()
    return _row_to_job(row), True


def get_collector_job(job_id: int) -> Optional[CollectorJob]:
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM collector_jobs WHERE id = %s", (int(job_id),))
            row = cur.fetchone()
    return _row_to_job(row) if row else None


def get_latest_job_by_type(job_type: str) -> Optional[CollectorJob]:
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM collector_jobs WHERE job_type = %s ORDER BY id DESC LIMIT 1",
                (job_type,),
            )
            row = cur.fetchone()
    return _row_to_job(row) if row else None


def list_collector_jobs(
    limit: int = 30,
    job_type: Optional[str] = None,
    status: Optional[str] = None,
) -> List[CollectorJob]:
    init_db()
    clauses: List[str] = []
    params: List[Any] = []
    if job_type:
        clauses.append("job_type = %s")
        params.append(job_type)
    if status:
        clauses.append("status = %s")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM collector_jobs {where} ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit), 200)))
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
    return [_row_to_job(r) for r in rows]


def wait_for_collector_job(
    job_id: int,
    timeout_sec: Optional[float] = None,
    poll_interval_sec: float = 0.35,
) -> Optional[CollectorJob]:
    """단건 조회 등 짧은 동기 대기가 필요할 때 워커가 완료할 때까지 최대 timeout_sec 동안 폴링합니다."""
    max_wait = timeout_sec if timeout_sec is not None else settings.COLLECTOR_TRIGGER_WAIT_TIMEOUT_SEC
    deadline = time.monotonic() + max(0.0, float(max_wait))
    job = get_collector_job(job_id)
    while job and job.status in (JOB_STATUS_PENDING, JOB_STATUS_RUNNING):
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_interval_sec)
        job = get_collector_job(job_id)
    return job


def list_collector_runs(
    limit: int = 20,
    job_type: Optional[str] = None,
) -> List[CollectorRun]:
    init_db()
    if job_type:
        sql = "SELECT * FROM collector_runs WHERE job_type = %s ORDER BY id DESC LIMIT %s"
        params: Tuple[Any, ...] = (job_type, max(1, min(int(limit), 200)))
    else:
        sql = "SELECT * FROM collector_runs ORDER BY id DESC LIMIT %s"
        params = (max(1, min(int(limit), 200)),)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    return [_row_to_run(r) for r in rows]


def get_collector_health(stale_seconds: Optional[int] = None) -> Dict[str, Any]:
    """앱 UI/API가 수집기 워커 생존 여부, 진행 중 잡, 작업별 마지막 수집 시각을 조회합니다."""
    init_db()
    threshold = stale_seconds if stale_seconds is not None else settings.COLLECTOR_WORKER_STALE_SEC
    now_dt = datetime.now(timezone.utc)

    workers: List[Dict[str, Any]] = []
    any_alive = False
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM collector_heartbeat ORDER BY last_heartbeat_at DESC")
            hb_rows = cur.fetchall()
            for r in hb_rows:
                hb_dt = _parse_iso(r.get("last_heartbeat_at"))
                age_sec = (now_dt - hb_dt).total_seconds() if hb_dt else 999999.0
                alive = r.get("status") != "STOPPED" and age_sec <= threshold
                if alive:
                    any_alive = True
                meta: Dict[str, Any] = {}
                if r.get("meta_json"):
                    try:
                        meta = json.loads(r["meta_json"])
                    except Exception:
                        meta = {}
                workers.append(
                    {
                        "worker_id": r["worker_id"],
                        "status": r["status"],
                        "alive": alive,
                        "age_seconds": round(age_sec, 1),
                        "current_job_id": r.get("current_job_id"),
                        "current_job_type": r.get("current_job_type"),
                        "last_heartbeat_at": r.get("last_heartbeat_at"),
                        "started_at": r.get("started_at"),
                        "meta": meta,
                    }
                )

            cur.execute(
                "SELECT * FROM collector_jobs WHERE status IN (%s, %s) ORDER BY id ASC LIMIT 20",
                (JOB_STATUS_PENDING, JOB_STATUS_RUNNING),
            )
            active_jobs = [_row_to_job(r).model_dump() for r in cur.fetchall()]

            cur.execute(
                """
                SELECT r.* FROM collector_runs r
                INNER JOIN (
                    SELECT job_type, MAX(id) AS max_id
                    FROM collector_runs
                    GROUP BY job_type
                ) latest ON r.id = latest.max_id
                ORDER BY r.started_at DESC
                """
            )
            latest_runs = {r["job_type"]: _row_to_run(r).model_dump() for r in cur.fetchall()}

    return {
        "worker_alive": any_alive,
        "workers": workers,
        "active_jobs": active_jobs,
        "active_job_count": len(active_jobs),
        "latest_runs": latest_runs,
    }


def build_sync_state_from_db(job_type: str) -> Dict[str, Any]:
    """기존 UI(`/api/auctions/sync-live/status`, `/api/country-houses/sync-status`)와 완벽 호환되는 상태 dict를 DB에서 조립합니다."""
    latest_job = get_latest_job_by_type(job_type)
    runs = list_collector_runs(limit=1, job_type=job_type)
    latest_run = runs[0] if runs else None

    if latest_job and latest_job.status in (JOB_STATUS_PENDING, JOB_STATUS_RUNNING):
        return {
            "running": True,
            "job_id": latest_job.id,
            "job_status": latest_job.status,
            "started_at": latest_job.started_at or latest_job.created_at,
            "finished_at": None,
            "last_message": latest_job.progress_message or "수집기 워커 실행 중...",
            "last_result": latest_job.result or None,
        }

    # 완료/실패한 최근 잡 또는 최근 스케줄 실행 중 더 최신 것을 표시
    job_ts = (latest_job.finished_at or latest_job.created_at) if latest_job else ""
    run_ts = (latest_run.finished_at or latest_run.started_at) if latest_run else ""

    if latest_job and job_ts >= run_ts:
        return {
            "running": False,
            "job_id": latest_job.id,
            "job_status": latest_job.status,
            "started_at": latest_job.started_at or latest_job.created_at,
            "finished_at": latest_job.finished_at,
            "last_message": latest_job.error_message if latest_job.status == JOB_STATUS_FAILED else (latest_job.progress_message or "대기 중"),
            "last_result": latest_job.result or ({"ok": False, "error": latest_job.error_message} if latest_job.status == JOB_STATUS_FAILED else None),
        }

    if latest_run:
        return {
            "running": latest_run.status == "RUNNING",
            "job_id": None,
            "job_status": latest_run.status,
            "started_at": latest_run.started_at,
            "finished_at": latest_run.finished_at,
            "last_message": latest_run.message or "대기 중",
            "last_result": latest_run.details or None,
        }

    return {
        "running": False,
        "job_id": None,
        "job_status": "IDLE",
        "started_at": None,
        "finished_at": None,
        "last_message": "대기 중",
        "last_result": None,
    }


# ---------------------------------------------------------------------------
# Consumer API (used exclusively by `collector` worker / CLI)
# ---------------------------------------------------------------------------


def claim_next_pending_job(worker_id: str) -> Optional[CollectorJob]:
    """가장 오래된 PENDING 잡 1건을 원자적으로 RUNNING 상태로 선점합니다."""
    init_db()
    now = _now_iso()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id FROM collector_jobs
                WHERE status = %s
                ORDER BY CASE
                    WHEN job_type IN ('case_enrich', 'country_house_enrich') THEN 0
                    ELSE 1
                END ASC, id ASC
                LIMIT 1
                FOR UPDATE
                """,
                (JOB_STATUS_PENDING,),
            )
            row = cur.fetchone()
            if not row:
                conn.commit()
                return None
            job_id = int(row["id"])
            cur.execute(
                """
                UPDATE collector_jobs
                SET status = %s,
                    worker_id = %s,
                    started_at = %s,
                    updated_at = %s,
                    progress_message = %s
                WHERE id = %s AND status = %s
                """,
                (
                    JOB_STATUS_RUNNING,
                    worker_id,
                    now,
                    now,
                    "수집기 워커가 작업을 시작했습니다...",
                    job_id,
                    JOB_STATUS_PENDING,
                ),
            )
            if cur.rowcount == 0:
                conn.commit()
                return None
            cur.execute("SELECT * FROM collector_jobs WHERE id = %s", (job_id,))
            claimed = cur.fetchone()
        conn.commit()
    return _row_to_job(claimed) if claimed else None


def update_job_progress(job_id: int, message: str) -> None:
    init_db()
    now = _now_iso()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE collector_jobs SET progress_message = %s, updated_at = %s WHERE id = %s",
                ((message or "")[:500], now, int(job_id)),
            )
        conn.commit()


def complete_collector_job(
    job_id: int,
    result: Optional[Dict[str, Any]] = None,
    message: str = "",
) -> None:
    init_db()
    now = _now_iso()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE collector_jobs
                SET status = %s,
                    progress_message = %s,
                    result_json = %s,
                    error_message = '',
                    finished_at = %s,
                    updated_at = %s
                WHERE id = %s
                """,
                (
                    JOB_STATUS_DONE,
                    (message or "수집 완료")[:500],
                    json.dumps(result or {}, ensure_ascii=False, default=str),
                    now,
                    now,
                    int(job_id),
                ),
            )
        conn.commit()


def fail_collector_job(job_id: int, error_message: str) -> None:
    init_db()
    now = _now_iso()
    err = (error_message or "Unknown collector error")[:2000]
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE collector_jobs
                SET status = %s,
                    progress_message = %s,
                    error_message = %s,
                    finished_at = %s,
                    updated_at = %s
                WHERE id = %s
                """,
                (
                    JOB_STATUS_FAILED,
                    f"수집 오류: {err[:450]}",
                    err,
                    now,
                    now,
                    int(job_id),
                ),
            )
        conn.commit()


def recover_stale_running_jobs(stale_minutes: Optional[int] = None) -> int:
    """워커 비정상 종료로 RUNNING 상태에 멈춘 오래된 잡들을 FAILED로 정리합니다."""
    init_db()
    mins = stale_minutes if stale_minutes is not None else settings.COLLECTOR_STALE_JOB_MINUTES
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max(1, mins))).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = _now_iso()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE collector_jobs
                SET status = %s,
                    error_message = %s,
                    progress_message = %s,
                    finished_at = %s,
                    updated_at = %s
                WHERE status = %s AND updated_at < %s
                """,
                (
                    JOB_STATUS_FAILED,
                    f"Stale RUNNING job recovered after {mins}m inactivity",
                    "이전 워커 비정상 종료로 자동 정리됨",
                    now,
                    now,
                    JOB_STATUS_RUNNING,
                    cutoff,
                ),
            )
            count = cur.rowcount
        conn.commit()
    return int(count)


def record_collector_run_start(
    job_type: str,
    trigger_source: str = "schedule",
    message: str = "",
) -> int:
    init_db()
    now = _now_iso()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO collector_runs (
                    job_type, trigger_source, status, message, started_at
                ) VALUES (%s, %s, 'RUNNING', %s, %s)
                """,
                (job_type, trigger_source, (message or "")[:500], now),
            )
            run_id = int(cur.lastrowid)
        conn.commit()
    return run_id


def finish_collector_run(
    run_id: int,
    status: str = "DONE",
    scanned_count: int = 0,
    inserted_count: int = 0,
    updated_count: int = 0,
    excluded_count: int = 0,
    message: str = "",
    details: Optional[Dict[str, Any]] = None,
) -> None:
    init_db()
    now = _now_iso()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE collector_runs
                SET status = %s,
                    scanned_count = %s,
                    inserted_count = %s,
                    updated_count = %s,
                    excluded_count = %s,
                    message = %s,
                    details_json = %s,
                    finished_at = %s
                WHERE id = %s
                """,
                (
                    status,
                    int(scanned_count),
                    int(inserted_count),
                    int(updated_count),
                    int(excluded_count),
                    (message or "")[:500],
                    json.dumps(details or {}, ensure_ascii=False, default=str),
                    now,
                    int(run_id),
                ),
            )
        conn.commit()


def upsert_worker_heartbeat(
    worker_id: str,
    status: str = "IDLE",
    current_job_id: Optional[int] = None,
    current_job_type: Optional[str] = None,
    started_at: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> None:
    init_db()
    now = _now_iso()
    start_ts = started_at or now
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO collector_heartbeat (
                    worker_id, status, current_job_id, current_job_type,
                    last_heartbeat_at, started_at, meta_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    status = VALUES(status),
                    current_job_id = VALUES(current_job_id),
                    current_job_type = VALUES(current_job_type),
                    last_heartbeat_at = VALUES(last_heartbeat_at),
                    meta_json = VALUES(meta_json)
                """,
                (
                    worker_id,
                    status,
                    current_job_id,
                    current_job_type,
                    now,
                    start_ts,
                    json.dumps(meta or {}, ensure_ascii=False, default=str),
                ),
            )
        conn.commit()
