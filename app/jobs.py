"""Background jobs for the slow operations (snapshot, restore, bundles).

Snapshotting or restoring a large workspace takes minutes; doing it inside the
HTTP request holds a thread and dies at the client timeout. A tiny in-process
executor is enough: one manager, a handful of jobs, results polled by the UI.
"""

from __future__ import annotations

import logging
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

log = logging.getLogger("sandbox.jobs")

MAX_JOBS = 200
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="job")
_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()


def _trim() -> None:
    finished = [j for j in _JOBS.values() if j["state"] in ("done", "failed")]
    if len(finished) <= MAX_JOBS:
        return
    finished.sort(key=lambda j: j["finished_at"] or 0)
    for job in finished[: len(finished) - MAX_JOBS]:
        _JOBS.pop(job["id"], None)


def submit(kind: str, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> str:
    job_id = uuid.uuid4().hex[:12]
    record = {
        "id": job_id,
        "kind": kind,
        "state": "queued",
        "created_at": time.time(),
        "started_at": None,
        "finished_at": None,
        "result": None,
        "error": None,
    }
    with _LOCK:
        _JOBS[job_id] = record
        _trim()

    def _run() -> None:
        with _LOCK:
            record["state"] = "running"
            record["started_at"] = time.time()
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - the job owns its failure
            with _LOCK:
                record["state"] = "failed"
                record["error"] = f"{type(exc).__name__}: {exc}"
                record["finished_at"] = time.time()
            log.warning("job %s (%s) failed: %s", job_id, kind, exc)
            log.debug("job traceback: %s", traceback.format_exc())
            return
        with _LOCK:
            record["state"] = "done"
            record["result"] = result
            record["finished_at"] = time.time()

    _POOL.submit(_run)
    return job_id


def get(job_id: str) -> Optional[dict]:
    with _LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job else None


def listing(kind: Optional[str] = None) -> list[dict]:
    with _LOCK:
        rows = [dict(j) for j in _JOBS.values()]
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows


def shutdown() -> None:
    _POOL.shutdown(wait=False, cancel_futures=False)
