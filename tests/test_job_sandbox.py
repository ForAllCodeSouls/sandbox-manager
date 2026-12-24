#!/usr/bin/env python3
"""1.9.45: a job row says which sandbox it was about, straight from the database.

The console used to resolve `payload.sid` against the list *it* had polled. That
list is one poll behind, so a box created from the CLI a minute ago wore
"（已删）" on its own snapshot job, and a box deleted a minute ago still offered
a door onto nothing. `/api/jobs` and `/api/jobs/{id}` now carry
`sandbox: {id, name}`, or `null` when the box is genuinely gone.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-job-box-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402
from app import jobs  # noqa: E402


def _wait(job_id: str, seconds: float = 10.0) -> dict:
    """Jobs run in a thread pool; poll until this one is terminal."""
    deadline = time.time() + seconds
    job = jobs.get(job_id) or {}
    while time.time() < deadline and job.get("state") not in ("done", "failed", "cancelled"):
        time.sleep(0.02)
        job = jobs.get(job_id) or {}
    return job


def _row(payload: dict, job_id: str) -> dict:
    hits = [r for r in payload.get("items") or [] if r.get("id") == job_id]
    check("the listing kept a row for " + job_id, bool(hits), str(payload)[:300])
    return hits[0]


def _listing(api: TestClient) -> dict:
    res = api.get("/api/jobs", headers=AUTH)
    check("the job list answers 200", res.status_code == 200, res.text[:300])
    return res.json()


def main() -> None:
    build_engine()
    api = TestClient(app)

    try:
        made = api.post("/api/sandboxes", headers=AUTH,
                        json={"name": "job-box", "ttl_seconds": 900})
    except OSError as exc:  # [WinError 1314] on Windows without symlink privilege
        print(f"skipped: cannot build a sandbox here ({exc})")
        return
    check("a sandbox can be created", made.status_code == 201, made.text[:300])
    sid = made.json()["id"]
    sname = made.json()["name"]

    # A real record with a real payload, but a body that does nothing: this file
    # is about the labelling, not about tarring volumes.
    jid = jobs.submit("snapshot", lambda **kw: None, payload={"sid": sid})
    check("a job can be queued for it", bool(jid))
    check("the job finishes", _wait(jid).get("state") == "done")

    payload = _listing(api)
    row = _row(payload, jid)
    check("that row names the box it was about", isinstance(row.get("sandbox"), dict), str(row)[:300])
    check("...with its id", row["sandbox"].get("id") == sid, str(row.get("sandbox")))
    check("...and its name", row["sandbox"].get("name") == sname, str(row.get("sandbox")))
    check("every row carries the key, so the console never reads undefined",
          all("sandbox" in r for r in payload["items"]),
          str([r.get("kind") for r in payload["items"] if "sandbox" not in r]))

    one = api.get(f"/api/jobs/{jid}", headers=AUTH)
    check("the single-job read is labelled too",
          (one.json().get("sandbox") or {}).get("id") == sid, one.text[:300])

    ghost = jobs.submit("snapshot", lambda **kw: None, payload={"sid": "not-a-real-box-0001"})
    _wait(ghost)
    check("a job about a box that never existed says null",
          _row(_listing(api), ghost).get("sandbox") is None)

    blank = jobs.submit("snapshot", lambda **kw: None)
    _wait(blank)
    check("a job with no sid says null instead of crashing the read",
          _row(_listing(api), blank).get("sandbox") is None)

    # Dashes are optional everywhere else in this app (`sidKey()` folds them), so
    # a payload written with one extra dash must still find its box.
    dotted = sid[:8] + "-" + sid[8:] if len(sid) > 8 else sid
    nodash = jobs.submit("snapshot", lambda **kw: None, payload={"sid": dotted})
    _wait(nodash)
    check("a payload id with a stray dash still finds the box",
          (_row(_listing(api), nodash).get("sandbox") or {}).get("id") == sid,
          str(_row(_listing(api), nodash).get("sandbox")))

    renamed = api.patch(f"/api/sandboxes/{sid}", headers=AUTH, json={"name": "renamed-job-box"})
    check("the box can be renamed", renamed.status_code == 200, renamed.text[:300])
    check("the row follows the database, not a stale copy of the name",
          (_row(_listing(api), jid).get("sandbox") or {}).get("name") == renamed.json()["name"],
          str(_row(_listing(api), jid).get("sandbox")))

    killed = api.delete(f"/api/sandboxes/{sid}", headers=AUTH)
    check("the sandbox can be deleted", killed.status_code in (200, 202, 204), killed.text[:300])
    check("after the delete the same row says null",
          _row(_listing(api), jid).get("sandbox") is None)

    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    check("the console prefers the row's verdict over its own list",
          "const named = (job && job.sandbox) || null;" in js)
    check("...and falls back to the list only for a fresher name",
          "const box = item || named;" in js)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
