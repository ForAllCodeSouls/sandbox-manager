#!/usr/bin/env python3
"""A repair must be able to say what it actually removed.

    python3 tests/test_drift_detail.py

`drift(repair=True)` used to answer `repaired: true` and nothing else: three
destructive passes (drop rows, remove orphan containers, remove orphan volumes)
had run, but the report could not tell an operator which row vanished or which
volume was deleted. At 03:00 that is the first question, and the answer was only
in the log line.

This file builds one of each kind of mess and checks the report names them:

- a row whose container was removed behind the manager's back  → `repair_detail.rows`
- a container with our label and no row                        → `.containers`
- a volume with our label and no row                           → `.volumes`

The second half checks the quiet case: nothing drifted, so no repair detail is
invented, and a standalone sweep still returns the names it removed.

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
from app import config, sandbox  # noqa: E402
from app.main import app  # noqa: E402

MANAGER = sandbox.manager
LABEL = sandbox.MANAGED_LABEL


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

    keeper = api.post("/api/sandboxes", headers=AUTH,
                      json={"name": "keeper", "ttl_seconds": 3600})
    check("a sandbox is up to work with", keeper.status_code == 201, keeper.text[:200])
    keeper_row = keeper.json()
    victim = api.post("/api/sandboxes", headers=AUTH,
                      json={"name": "victim", "ttl_seconds": 3600}).json()

    # ---------------------------------------------------------------- the mess
    engine.containers.get(victim["container_id"]).remove(force=True)
    engine.volumes.create(name="leftover-vol", labels={
        LABEL: "true", sandbox.SANDBOX_LABEL: "nobody-owns-this"})
    engine.containers.create(
        image=config.IMAGE, name="leftover-box", detach=True,
        labels={LABEL: "true", sandbox.SANDBOX_LABEL: "nobody-owns-this"},
    )
    seen = MANAGER.drift()
    check("drift sees the missing container", [m["id"] for m in seen["missing"]] == [victim["id"]],
          str([m["id"] for m in seen["missing"]]))
    check("...the orphan container", seen["orphan_containers"] == ["leftover-box"],
          str(seen["orphan_containers"]))
    check("...and the orphan volume", seen["orphan_volumes"] == ["leftover-vol"],
          str(seen["orphan_volumes"]))
    check("a read-only pass repairs nothing", seen["repaired"] is False and
          "repair_detail" not in seen, str(seen)[:200])

    # ------------------------------------------------------------- the repair
    fixed = MANAGER.drift(repair=True)
    check("the repair says it repaired", fixed["repaired"] is True)
    detail = fixed.get("repair_detail") or {}
    check("...and names the row it dropped", detail.get("rows") == [victim["id"]],
          str(detail.get("rows")))
    check("...the container it removed", detail.get("containers") == ["leftover-box"],
          str(detail.get("containers")))
    check("...and the volume", detail.get("volumes") == ["leftover-vol"],
          str(detail.get("volumes")))
    check("...and only those: the healthy sandbox is untouched",
          MANAGER.store.get(keeper_row["id"]) is not None)
    check("...its container too",
          MANAGER.client.containers.get(keeper_row["container_id"]).status == "running")

    # The unattended repair is the one nobody watches, so its detail has to
    # survive into the summary the console and /api/maintenance read (1.9.23).
    last = MANAGER.last_drift() or {}
    check("...and the summary keeps the detail for the console",
          last.get("repaired") is True and
          (last.get("repair_detail") or {}).get("volumes") == ["leftover-vol"],
          str(last)[:200])

    again = MANAGER.drift()
    check("afterwards the host is clean", again["drifted"] is False, str(again)[:200])

    quiet = MANAGER.drift(repair=True)
    check("a repair with nothing to do stays quiet",
          quiet["repaired"] is False and "repair_detail" not in quiet, str(quiet)[:200])

    # ------------------------------------------------- what the pieces return
    engine.volumes.create(name="sweep-me", labels={
        LABEL: "true", sandbox.SANDBOX_LABEL: "still-nobody"})
    check("a standalone volume sweep returns the name it removed",
          MANAGER._sweep_orphan_volumes() == ["sweep-me"])
    check("...and a second sweep finds nothing", MANAGER._sweep_orphan_volumes() == [])

    engine.containers.create(
        image=config.IMAGE, name="sweep-box", detach=True,
        labels={LABEL: "true", sandbox.SANDBOX_LABEL: "still-nobody"},
    )
    check("a standalone container sweep returns the name it removed",
          MANAGER._sweep_orphan_containers() == ["sweep-box"])
    check("...and a second sweep finds nothing", MANAGER._sweep_orphan_containers() == [])
    check("a reconcile with nothing to drop returns nothing", MANAGER._reconcile() == [])

    print(f"\n{len(__import__('tests.harness', fromlist=['PASSED']).PASSED)} checks passed")


if __name__ == "__main__":
    main()
