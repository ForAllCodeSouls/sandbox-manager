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

Then the case that used to lie (1.9.24): docker answers the read pass and dies
before the sweeps. Every sweep catches the error and returns an empty list, so
the report said `repaired: true` with nothing under it -- identical to "host was
clean". The repair now reports the work it skipped, and stops claiming success.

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

    # ------------------------------------------- the repair that could not look
    # A sweep that never ran is not a sweep that found nothing. Make the listing
    # work for the read pass and fail for the sweep, which is what a daemon going
    # away mid-repair looks like from here.
    engine.containers.create(
        image=config.IMAGE, name="half-box", detach=True,
        labels={LABEL: "true", sandbox.SANDBOX_LABEL: "still-nobody"},
    )
    real_list = engine.containers.list
    calls = {"n": 0}

    def flaky_list(**kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise sandbox.ENGINE_ERRORS[0]("daemon not responding")
        return real_list(**kwargs)

    engine.containers.list = flaky_list
    half = MANAGER.drift(repair=True)
    detail = half.get("repair_detail") or {}
    check("a repair whose sweep failed still reports what it did",
          half["repaired"] is True and detail.get("rows") == [], str(detail))
    check("...and names the pass it had to skip",
          any("容器列表读不到" in s for s in detail.get("skipped") or []), str(detail.get("skipped")))
    check("...so it does not claim to be complete", half.get("repair_incomplete") is True, str(half)[:200])
    check("...the summary keeps that too, for the console",
          (MANAGER.last_drift() or {}).get("repair_incomplete") is True)
    check("...and the container it could not see is still on the host",
          engine.containers.get("half-box").status in ("created", "running"))

    engine.containers.list = real_list
    retried = MANAGER.drift(repair=True)
    retried_detail = retried.get("repair_detail") or {}
    check("the next repair picks up the work that was skipped",
          retried_detail.get("containers") == ["half-box"], str(retried_detail))
    check("...and reports no skips this time",
          retried.get("repair_incomplete") is False and
          retried_detail.get("skipped") == [], str(retried_detail))
    check("...leaving the host clean", MANAGER.drift()["drifted"] is False)

    # A direct caller gets the same diagnosis without going through drift().
    engine.volumes.create(name="blind-vol", labels={
        LABEL: "true", sandbox.SANDBOX_LABEL: "still-nobody"})
    real_volumes = engine.volumes.list
    engine.volumes.list = lambda **_: (_ for _ in ()).throw(
        sandbox.ENGINE_ERRORS[0]("daemon not responding"))
    skips: list[str] = []
    check("a sweep that cannot list returns nothing",
          MANAGER._sweep_orphan_volumes(skips=skips) == [])
    check("...but says why", len(skips) == 1 and "卷列表读不到" in skips[0], str(skips))
    engine.volumes.list = real_volumes
    check("...and leaves the volume for the next pass",
          MANAGER._sweep_orphan_volumes() == ["blind-vol"])
    quiet_skips: list[str] = []
    check("a sweep with nothing to do reports no skips",
          MANAGER._sweep_orphan_volumes(skips=quiet_skips) == [] and quiet_skips == [])

    # ---------------------------------------------- startup is a scan too (1.9.25)
    # The first full look at the host happens in startup(), and its result used
    # to be dropped: the console showed "还没扫过" for up to a whole check period
    # after every restart, denying a check that had already finished.
    boot_victim = api.post("/api/sandboxes", headers=AUTH,
                           json={"name": "boot-victim", "ttl_seconds": 3600}).json()
    engine.containers.get(boot_victim["container_id"]).remove(force=True)
    MANAGER.startup()
    seed = MANAGER.last_drift() or {}
    check("startup seeds the summary instead of leaving it blank",
          seed.get("origin") == "startup", str(seed)[:200])
    check("...and says what it dropped at boot",
          (seed.get("repair_detail") or {}).get("rows") == [boot_victim["id"]],
          str(seed.get("repair_detail")))
    check("...with the name, not just the count",
          seed.get("missing_names") == [boot_victim["name"]], str(seed.get("missing_names")))
    check("...counting it as drift it already handled",
          seed.get("drifted") is True and seed.get("repaired") is True)
    check("...and admitting no skipped passes", seed.get("repair_incomplete") is False)

    MANAGER.startup()
    clean_seed = MANAGER.last_drift() or {}
    check("a clean startup says the host is consistent",
          clean_seed.get("drifted") is False and clean_seed.get("repaired") is False and
          clean_seed.get("repair_detail") is None, str(clean_seed)[:200])
    check("...and is still labelled as a startup reading",
          clean_seed.get("origin") == "startup")

    engine.containers.create(
        image=config.IMAGE, name="boot-blind-box", detach=True,
        labels={LABEL: "true", sandbox.SANDBOX_LABEL: "still-nobody"},
    )
    # startup makes exactly one listing call per sweep, so make the very first
    # one fail (flaky_list raises from its second call on).
    calls["n"] = 1
    engine.containers.list = flaky_list
    MANAGER.startup()
    blind = MANAGER.last_drift() or {}
    check("a startup that could not sweep says so",
          blind.get("repair_incomplete") is True and
          any("容器列表读不到" in s for s in (blind.get("repair_detail") or {}).get("skipped") or []),
          str(blind)[:200])
    engine.containers.list = real_list
    check("...and the orphan it could not see is still there",
          engine.containers.get("boot-blind-box").status in ("created", "running"))
    MANAGER.drift(repair=True)
    check("the next pass cleans what startup had to skip",
          MANAGER.drift()["drifted"] is False)

    print(f"\n{len(__import__('tests.harness', fromlist=['PASSED']).PASSED)} checks passed")


if __name__ == "__main__":
    main()
