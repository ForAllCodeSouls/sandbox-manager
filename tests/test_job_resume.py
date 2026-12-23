#!/usr/bin/env python3
"""Restart-resume test for the background job queue.

The end-to-end test covers the HTTP surface; this one covers the part that only
shows up when a process dies mid-job: a queued payload must come back, a job
that already survived one restart must not loop, and a job without a payload has
to be buried honestly.

    python3 tests/test_job_resume.py

It imports ``app.jobs``/``app.store`` only, never ``app.main``, so it needs no
docker engine and cannot disturb a running manager.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("SANDBOX_API_KEY", "test-key")
os.environ.setdefault("SANDBOX_DATA_DIR", tempfile.mkdtemp(prefix="sbx-resume-"))

from app import jobs  # noqa: E402
from app.store import Store  # noqa: E402

PASSED: list[str] = []
FAILED: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    if ok:
        PASSED.append(label)
        print(f"ok    {label}")
    else:
        FAILED.append(label)
        print(f"FAIL  {label}   {detail}")


def wait(job_id: str, states: tuple[str, ...], timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    job = {}
    while time.time() < deadline:
        job = jobs.get(job_id) or {}
        if job.get("state") in states:
            return job
        time.sleep(0.02)
    return job


def seed(store: Store, job_id: str, *, kind: str = "resume", payload=None,
         state: str = "queued", attempts: int = 0) -> None:
    now = time.time()
    store.upsert_job(
        {
            "id": job_id,
            "kind": kind,
            "state": state,
            "created_at": now,
            "started_at": now if state == "running" else None,
            "finished_at": None,
            "result_json": None,
            "error": None,
            "payload_json": json.dumps(payload) if payload is not None else None,
            "attempts": attempts,
        }
    )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="sbx-jobs-"))
    store = Store(str(tmp / "state.sqlite3"))
    seen: list[dict] = []

    def _handler(**kwargs):
        seen.append(kwargs)
        return {"echo": kwargs}

    jobs.register("resume", _handler)

    # 1. A queued job cut off by a restart comes back with its payload intact.
    seed(store, "jobresume001", payload={"n": 1, "label": "nightly"})
    jobs.init(store)
    job = wait("jobresume001", ("done", "failed"))
    check("a queued job resumes after a restart", job.get("state") == "done", str(job))
    check("the handler saw the original payload",
          seen and seen[0] == {"n": 1, "label": "nightly"}, str(seen))
    check("the resumed job counts its attempt", job.get("attempts") == 1, str(job))
    check("the resumed job is flagged as resumed", job.get("resumed") is True, str(job))
    check("a resumed job keeps its original id and kind",
          job.get("id") == "jobresume001" and job.get("kind") == "resume", str(job))

    # 2. A job that already survived one restart is poisoned, not re-run forever.
    jobs._JOBS.clear()
    seen.clear()
    seed(store, "jobresume002", payload={"n": 2}, attempts=1)
    jobs.init(store)
    job = jobs.get("jobresume002") or {}
    check("a twice-interrupted job is not resumed again", job.get("state") == "failed", str(job))
    check("and it says why", "restart" in (job.get("error") or ""), str(job))
    check("the poisoned job never reached the handler", not seen, str(seen))

    # 3. Without a payload there is nothing to rebuild: bury it, do not guess.
    jobs._JOBS.clear()
    seed(store, "jobresume003", payload=None)
    jobs.init(store)
    job = jobs.get("jobresume003") or {}
    check("a payload-less job is buried as interrupted", job.get("state") == "failed", str(job))
    check("a payload-less job cannot be retried",
          _raises(lambda: jobs.retry("jobresume003"), jobs.NotRetryable))

    # 4. A kind nobody registered cannot be rebuilt: bury it in sqlite instead of
    #    pretending, even though the payload parses. Also covers the row that is
    #    older than the in-memory window.
    jobs._JOBS.clear()
    seed(store, "jobresume004", kind="nosuchkind", payload={"n": 4})
    jobs.init(store)
    row = {r["id"]: r for r in store.jobs(50)}.get("jobresume004", {})
    check("an unknown job kind is buried in the database",
          row.get("state") == "failed" and "restart" in (row.get("error") or ""), str(row))

    # 4b. A row beyond MAX_JOBS is still resumable: resuming must not depend on
    #     the in-memory window, otherwise the oldest queued job dies on upgrade.
    jobs._JOBS.clear()
    keep = jobs.MAX_JOBS
    jobs.MAX_JOBS = 0
    seed(store, "jobresume006", payload={"n": 6})
    jobs.init(store)
    jobs.MAX_JOBS = keep
    job = wait("jobresume006", ("done", "failed"))
    check("a row outside the memory window still resumes", job.get("state") == "done", str(job))

    # 5. Retry copies the payload into a fresh job and leaves the old one alone.
    jobs._JOBS.clear()
    seen.clear()
    seed(store, "jobresume005", payload={"n": 5}, state="done", attempts=0)
    jobs.init(store)
    fresh = jobs.retry("jobresume005")
    check("retry creates a different job id", fresh["id"] != "jobresume005", str(fresh))
    done = wait(fresh["id"], ("done", "failed"))
    check("the retried job ran", done.get("state") == "done", str(done))
    check("the retried job reused the payload", seen == [{"n": 5}], str(seen))
    check("the source job is untouched", (jobs.get("jobresume005") or {}).get("state") == "done")

    total = len(PASSED) + len(FAILED)
    print(f"\n{len(PASSED)}/{total} checks passed")
    return 1 if FAILED else 0


def _raises(fn, kind) -> bool:
    try:
        fn()
    except kind:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


if __name__ == "__main__":
    sys.exit(main())
