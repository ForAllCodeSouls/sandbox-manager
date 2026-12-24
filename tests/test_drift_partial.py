#!/usr/bin/env python3
"""One container docker will not describe must not blind the whole self-check.

    python3 tests/test_drift_partial.py

`drift()` asked the engine about every record inside a `try` whose
`except ENGINE_ERRORS` wrapped the whole loop. So a single container the daemon
refused to answer for -- a half-dead daemon, a container in a weird state --
aborted the entire read: `GET /api/maintenance/drift` returned 500 and the
console's "自检漂移" button produced nothing at all. The sweeps learned to
degrade gracefully in 1.9.24; the read pass had not.

1.9.28 counts those records instead of dying on them, and the count travels:

- `report["unread"]` / `summary["unread"]` -- how many rows nobody could look at
- `sandbox_manager_drift_unread` in `/metrics` (absent when there is no reading)
- the console line says "N 条记录没查成（docker 报错），按现状算" and goes amber

They are *kept*, not deleted: deleting on a guess is how a live sandbox loses
its volumes. A daemon that is really down still fails the list calls, so that
case continues to be a 500 -- pinned here too.

Needs the fake engine's symlinks (Linux, or Windows with Developer Mode).
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, build_engine, check  # noqa: E402
from app import sandbox  # noqa: E402
from app.main import app  # noqa: E402

MANAGER = sandbox.manager
ENGINE_ERROR = sandbox.ENGINE_ERRORS[0]


def can_symlink() -> bool:
    probe = Path(tempfile.mkdtemp())
    try:
        (probe / "link").symlink_to(probe, target_is_directory=True)
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(probe, ignore_errors=True)


def main() -> None:
    if not can_symlink():
        print("skipped: this host cannot create symlinks (WinError 1314)")
        return
    engine = build_engine()
    MANAGER._creating.clear()
    api = TestClient(app)

    made = api.post("/api/sandboxes", headers=AUTH,
                    json={"name": "stubborn", "ttl_seconds": 3600})
    check("a sandbox is up to work with", made.status_code == 201, made.text[:200])
    sid = made.json()["id"]
    container_id = MANAGER.store.get(sid)["container_id"]

    # ------------------------------------------------- one unreadable container
    real_get = engine.containers.get

    def picky_get(ref, **kwargs):
        if ref == container_id:
            raise ENGINE_ERROR("daemon refused to describe this container")
        return real_get(ref, **kwargs)

    engine.containers.get = picky_get
    live = api.get("/api/maintenance/drift?fresh=true", headers=AUTH)
    check("one unreadable container no longer 500s the self-check",
          live.status_code == 200, live.text[:200])
    report = live.json()
    check("...it is counted instead", report.get("unread") == 1, str(report.get("unread")))
    check("...and not reported as a missing container",
          report.get("missing") == [], str(report.get("missing"))[:200])
    check("...the row is kept, not deleted on a guess", MANAGER.store.get(sid) is not None)

    summary = MANAGER.last_drift() or {}
    check("the summary carries the count for the console", summary.get("unread") == 1, str(summary)[:200])
    check("...and does not read as a clean host", summary.get("drifted") is True)
    metrics = api.get("/metrics", headers=AUTH).text
    check("...and /metrics exports it", "sandbox_manager_drift_unread 1" in metrics,
          str([ln for ln in metrics.splitlines() if "drift_unread" in ln]))

    # ------------------------------------------------- and the repair says so
    repaired = MANAGER.drift(repair=True)
    check("a repair with an unreadable record still runs", repaired["repaired"] is True)
    check("...keeps the record", MANAGER.store.get(sid) is not None)
    check("...reports nothing removed", (repaired.get("repair_detail") or {}).get("rows") == [],
          str(repaired.get("repair_detail"))[:200])
    check("...and the summary keeps the count",
          (MANAGER.last_drift() or {}).get("unread") == 1,
          str(MANAGER.last_drift())[:200])

    # ------------------------------------------------- the daemon really down
    engine.containers.get = real_get
    real_list = engine.containers.list
    engine.containers.list = lambda **kw: (_ for _ in ()).throw(ENGINE_ERROR("down"))
    try:
        down = api.get("/api/maintenance/drift?fresh=true", headers=AUTH)
    finally:
        engine.containers.list = real_list
    # A dead daemon is a 500, not a reading. The count is for *partial* blindness
    # only -- turning "cannot see anything" into "unread: 0" would be the 1.9.24
    # mistake in a new coat.
    check("a daemon that is really down is still a failure, not a fake reading",
          down.status_code == 500, str(down.status_code))

    # ------------------------------------------------- recovery
    again = api.get("/api/maintenance/drift?fresh=true", headers=AUTH).json()
    check("once the daemon answers again the count returns to zero",
          again.get("unread") == 0, str(again.get("unread")))
    check("...and the row never left", MANAGER.store.get(sid) is not None)
    check("...with the host genuinely clean", again["drifted"] is False, str(again)[:200])

    print(f"\n{len(__import__('tests.harness', fromlist=['PASSED']).PASSED)} checks passed")


if __name__ == "__main__":
    main()
