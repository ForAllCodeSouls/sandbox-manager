#!/usr/bin/env python3
"""A create in flight is not drift.

    python3 tests/test_drift_creating.py

`create` writes in this order: volume → container → start() → row. For that
second or two the container and both volumes carry `sbx.managed=true` +
`sbx.sandbox=<new id>` labels while the database has no row for that id -- which
is exactly the shape both orphan sweeps used to delete (1.9.21 fixed that with
the `_creating` claim set).

The *read* pass never learned it. `drift()` built `live` from rows only and
asked "is this owner live?", so a sandbox that was being created at that moment
came back as one orphan container plus two orphan volumes: the console printed
"漂移：1 个容器没人认领（sbx-…）" and -- if drift alerts are on -- the webhook
fired. Nothing was wrong, nobody could have acted on it, and it happens most on
a busy host, which is when people are least willing to chase phantom alerts.

This file fakes the window without racing: create a sandbox, then put its id in
`_creating` and delete its row. Container and volumes stay, exactly like mid-
create. `drift()` must stay quiet; drop the claim and the same state must be
reported (otherwise the fix would have made real orphans invisible).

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
    build_engine()
    MANAGER._creating.clear()
    api = TestClient(app)

    made = api.post("/api/sandboxes", headers=AUTH,
                    json={"name": "being-born", "ttl_seconds": 3600})
    check("a sandbox is up to work with", made.status_code == 201, made.text[:200])
    sid = made.json()["id"]

    # Fake the window: claim set says "being built", the row is not written yet.
    with MANAGER._term_lock:
        MANAGER._creating.add(sid)
    MANAGER.store.delete(sid)

    quiet = api.get("/api/maintenance/drift?fresh=true", headers=AUTH)
    check("the read pass still answers", quiet.status_code == 200, quiet.text[:200])
    report = quiet.json()
    check("a container mid-create is not called an orphan",
          report["orphan_containers"] == [], str(report["orphan_containers"]))
    check("...nor are its two volumes",
          report["orphan_volumes"] == [], str(report["orphan_volumes"]))
    check("...so the reading is not 'drifted'", report["drifted"] is False, str(report)[:200])
    check("...and it counts as zero sandboxes, because no row exists yet",
          report["sandboxes"] == 0, str(report["sandboxes"]))

    summary = MANAGER.last_drift() or {}
    check("the summary stays clean too",
          summary.get("orphan_containers") == 0 and summary.get("drifted") is False,
          str(summary)[:200])

    # The repair path already knew; make sure it still leaves the thing alone.
    MANAGER.drift(repair=True)
    kept = MANAGER.client.containers.list(all=True, filters={"label": f"{sandbox.MANAGED_LABEL}=true"})
    check("a repair also leaves a half-born sandbox alone", len(kept) == 1, str(len(kept)))

    # Drop the claim: the very same host state is now genuine garbage.
    with MANAGER._term_lock:
        MANAGER._creating.discard(sid)
    orphan = api.get("/api/maintenance/drift?fresh=true", headers=AUTH).json()
    check("without the claim the same container is reported, not hidden",
          len(orphan["orphan_containers"]) == 1, str(orphan["orphan_containers"]))
    check("...with both volumes", len(orphan["orphan_volumes"]) == 2,
          str(orphan["orphan_volumes"]))
    check("...and the reading says drifted", orphan["drifted"] is True)

    print(f"\n{len(__import__('tests.harness', fromlist=['PASSED']).PASSED)} checks passed")


if __name__ == "__main__":
    main()
