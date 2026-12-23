"""Background jobs for the slow operations (snapshot, restore, bundles).

The executor is in-process, but the state is written through to sqlite so a
restart does not leave the console showing a job that no longer exists.

Two things make a restart survivable:

* every job carries a ``payload`` - a plain JSON dict of keyword arguments - and
  its kind maps to a registered handler, so a queued job can be rebuilt without
  the caller resubmitting it;
* a job that was queued or running when the process died is re-queued once
  (``attempts``) instead of being buried as "interrupted". A job that dies twice
  is poisoned and stays failed, otherwise a payload that always crashes becomes
  a restart loop.

``retry()`` uses the same path for a job the caller gave up on: a failed or
cancelled job with a payload can be re-run as a brand new job.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor

from . import config
from typing import Any, Callable, Optional

log = logging.getLogger("sandbox.jobs")

MAX_JOBS = 200
# How often a single payload may be re-queued after a crash. One retry rides out
# a manager upgrade; two in a row means the work itself is broken.
MAX_RESUME = 1

_TERMINAL = ("done", "failed", "cancelled")

_POOL = ThreadPoolExecutor(
    max_workers=max(1, int(config.JOB_WORKERS)), thread_name_prefix="job"
)
_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
_STORE = None
_HANDLERS: dict[str, Callable[..., Any]] = {}


class QueueFull(Exception):
    """Raised when too many jobs are already waiting for a worker."""


class NotCancellable(Exception):
    """Only a job that has not started yet can be withdrawn."""


class NotRetryable(Exception):
    """Only a job that already ended, and remembers what it was doing, can re-run."""


def register(kind: str, fn: Callable[..., Any]) -> None:
    """Teach the queue how to rebuild ``kind`` from its payload after a restart."""
    _HANDLERS[kind] = fn


def _persist(job: dict) -> None:
    if _STORE is None:
        return
    payload = dict(job)
    result = payload.pop("result", None)
    arguments = payload.pop("payload", None)
    payload["result_json"] = json.dumps(result, default=str) if result is not None else None
    payload["payload_json"] = json.dumps(arguments, default=str) if arguments is not None else None
    try:
        _STORE.upsert_job(payload)
    except Exception:  # noqa: BLE001 - persistence must not kill the job
        log.debug("job persist failed", exc_info=True)


def _read_payload(row: dict) -> Optional[dict]:
    raw = row.get("payload_json")
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _launch(record: dict, fn: Callable[..., Any], args: tuple, kwargs: dict,
            payload: Optional[dict]) -> None:
    """Hand a record to the pool; the worker owns the state transitions."""

    def _run() -> None:
        with _LOCK:
            # A cancel between submit() and this line must win: the work never
            # touches a volume that the caller has already written off.
            if record["state"] != "queued":
                return
            record["state"] = "running"
            record["started_at"] = time.time()
        _persist(record)
        try:
            if payload is not None and not args and not kwargs:
                result = fn(**payload)
            else:
                result = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - the job owns its failure
            with _LOCK:
                record["state"] = "failed"
                record["error"] = f"{type(exc).__name__}: {exc}"
                record["finished_at"] = time.time()
            _persist(record)
            log.warning("job %s (%s) failed: %s", record["id"], record["kind"], exc)
            log.debug("job traceback: %s", traceback.format_exc())
            return
        with _LOCK:
            record["state"] = "done"
            record["result"] = result
            record["finished_at"] = time.time()
        _persist(record)

    _POOL.submit(_run)


def _record(kind: str, payload: Optional[dict], attempts: int = 0,
            resumed: bool = False) -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "state": "queued",
        "created_at": time.time(),
        "started_at": None,
        "finished_at": None,
        "result": None,
        "error": None,
        "payload": payload,
        "attempts": attempts,
        "resumed": resumed,
    }


def _queue(record: dict) -> None:
    """Insert under the pending cap, then persist. Raises ``QueueFull``."""
    with _LOCK:
        queued = sum(1 for j in _JOBS.values() if j["state"] == "queued")
        if queued >= config.JOB_MAX_PENDING:
            raise QueueFull(
                f"too many background jobs queued ({config.JOB_MAX_PENDING}); retry later"
            )
        _JOBS[record["id"]] = record
        _trim()
    _persist(record)


def init(store) -> None:
    """Load past jobs and revive the ones a restart cut in half."""
    global _STORE
    _STORE = store
    try:
        for row in store.jobs(MAX_JOBS):
            _JOBS[row["id"]] = {
                "id": row["id"],
                "kind": row["kind"],
                "state": row["state"],
                "created_at": row["created_at"],
                "started_at": row.get("started_at"),
                "finished_at": row.get("finished_at"),
                "result": json.loads(row["result_json"]) if row.get("result_json") else None,
                "error": row.get("error"),
                "payload": _read_payload(row),
                "attempts": int(row.get("attempts") or 0),
                "resumed": False,
            }
        for row in store.jobs_unfinished():
            payload = _read_payload(row)
            handler = _HANDLERS.get(row["kind"]) if payload is not None else None
            job = _JOBS.get(row["id"])
            attempts = int(row.get("attempts") or 0)
            if handler is not None and attempts < MAX_RESUME:
                record = {
                    "id": row["id"],
                    "kind": row["kind"],
                    "state": "queued",
                    "created_at": row["created_at"],
                    "started_at": row.get("started_at"),
                    "finished_at": None,
                    "result": None,
                    "error": "resumed after manager restart",
                    "payload": payload,
                    "attempts": attempts + 1,
                    "resumed": True,
                }
                with _LOCK:
                    _JOBS[row["id"]] = record
                _persist(record)
                log.info("job %s (%s) resumed after restart", row["id"], row["kind"])
                _launch(record, handler, (), {}, payload)
                continue
            if job is None:
                # Older than MAX_JOBS, so it was never loaded. Bury it straight
                # in the database: a row stuck at "running" forever makes the
                # console and the API disagree about what the box is doing.
                store.upsert_job(
                    {
                        "id": row["id"],
                        "kind": row["kind"],
                        "state": "failed",
                        "created_at": row["created_at"],
                        "started_at": row.get("started_at"),
                        "finished_at": time.time(),
                        "result_json": None,
                        "payload_json": row.get("payload_json"),
                        "attempts": attempts,
                        "error": "interrupted by manager restart",
                    }
                )
                continue
            job["state"] = "failed"
            job["error"] = "interrupted by manager restart"
            job["finished_at"] = time.time()
            _persist(job)
    except Exception:  # noqa: BLE001
        log.debug("job load failed", exc_info=True)


def _trim() -> None:
    finished = [j for j in _JOBS.values() if j["state"] in _TERMINAL]
    if len(finished) <= MAX_JOBS:
        return
    finished.sort(key=lambda j: j["finished_at"] or 0)
    for job in finished[: len(finished) - MAX_JOBS]:
        _JOBS.pop(job["id"], None)


def pending() -> int:
    with _LOCK:
        return sum(1 for j in _JOBS.values() if j["state"] == "queued")


def submit(kind: str, fn: Optional[Callable[..., Any]] = None, /, *args: Any,
           payload: Optional[dict] = None, **kwargs: Any) -> str:
    """Run ``fn`` in the pool.

    Pass either a callable plus its arguments, or just ``payload`` (a JSON dict of
    keyword arguments) with a handler registered for ``kind`` - the payload form
    is what lets a queued job survive a restart.
    """
    if fn is None:
        fn = _HANDLERS.get(kind)
        if fn is None:
            raise KeyError(f"no handler registered for job kind {kind!r}")
    # Unbounded submission is how a queue of 2 GB tars eats the box: refuse
    # early with a backpressure signal instead of growing forever. The count and
    # the insert share one lock, so two callers arriving at the limit together
    # cannot both slip past it.
    record = _record(kind, payload)
    _queue(record)
    _launch(record, fn, args, kwargs, payload if not args and not kwargs else None)
    return record["id"]


def get(job_id: str) -> Optional[dict]:
    with _LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job else None


def listing(kind: Optional[str] = None, state: Optional[str] = None) -> list[dict]:
    with _LOCK:
        rows = [dict(j) for j in _JOBS.values()]
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    if state:
        # Comma separated so `?state=queued,running` is one round trip.
        wanted = {part.strip() for part in state.split(",") if part.strip()}
        rows = [r for r in rows if r["state"] in wanted]
    rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
    return rows


def inflight() -> int:
    """Queued plus running, i.e. everything still owed to a caller."""
    with _LOCK:
        return sum(1 for j in _JOBS.values() if j["state"] in ("queued", "running"))


def summary() -> dict:
    """Counts per state plus how long the finished ones took.

    The console header wants "3 个任务 · 1 排队 · 1 运行" without walking 200
    records in JavaScript, and an average duration is the only honest way to
    answer "is this snapshot slower than usual?".
    """
    with _LOCK:
        rows = list(_JOBS.values())
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "cancelled": 0}
    durations: list[float] = []
    resumed = 0
    for job in rows:
        state = job["state"]
        counts[state] = counts.get(state, 0) + 1
        if job.get("resumed"):
            resumed += 1
        if state in _TERMINAL:
            began = job.get("started_at") or job.get("created_at")
            ended = job.get("finished_at")
            if began and ended and ended >= began and state != "cancelled":
                durations.append(ended - began)
    durations.sort()
    average = round(sum(durations) / len(durations), 2) if durations else None
    if not durations:
        median = None
    else:
        middle = len(durations) // 2
        if len(durations) % 2:
            median = round(durations[middle], 2)
        else:
            median = round((durations[middle - 1] + durations[middle]) / 2, 2)
    return {
        "total": len(rows),
        "counts": counts,
        "inflight": counts["queued"] + counts["running"],
        "finished_avg_seconds": average,
        "finished_median_seconds": median,
        "resumed": resumed,
    }


def cancel(job_id: str) -> dict:
    """Withdraw a job that has not started yet.

    Running work is never interrupted: a half-written tar or a half-restored
    volume is worse than the few seconds the caller would have saved. Returns the
    updated record; raises ``KeyError`` for an unknown id and ``NotCancellable``
    when the job already started or already ended.
    """
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job["state"] != "queued":
            raise NotCancellable(f"job {job_id} is {job['state']}, not queued")
        job["state"] = "cancelled"
        job["finished_at"] = time.time()
        job["error"] = "cancelled by caller before it started"
        snapshot = dict(job)
    _persist(snapshot)
    log.info("job %s (%s) cancelled before it started", job_id, snapshot["kind"])
    return snapshot


def retry(job_id: str) -> dict:
    """Re-run a finished job from its payload, as a new job.

    Only a job that already ended can be retried, and only when it remembers its
    payload - otherwise there is nothing to rebuild. The old record stays in the
    listing so the console can show both attempts.
    """
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job["state"] not in _TERMINAL:
            raise NotCancellable(f"job {job_id} is {job['state']}, not finished")
        payload = job.get("payload")
        if payload is None:
            raise NotRetryable(f"job {job_id} has no payload to retry")
        kind = job["kind"]
    fn = _HANDLERS.get(kind)
    if fn is None:
        raise NotRetryable(f"no handler registered for job kind {kind!r}")
    record = _record(kind, payload)
    _queue(record)
    _launch(record, fn, (), {}, payload)
    log.info("job %s (%s) retried as %s", job_id, kind, record["id"])
    return dict(record)


def failed() -> int:
    with _LOCK:
        return sum(1 for j in _JOBS.values() if j["state"] == "failed")


def shutdown() -> None:
    _POOL.shutdown(wait=False, cancel_futures=False)
