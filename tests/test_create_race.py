#!/usr/bin/env python3
"""A sandbox that is still being created must survive autorepair.

    python3 tests/test_create_race.py

`create` does `volumes.create` → `containers.create` → `start` → `store.insert`,
and only the last step makes the sandbox visible. Between the first and the last
everything wears `sbx.managed=true` + `sbx.sandbox=<sid>` with an owner that no
row claims — which is exactly the definition both orphan sweeps use. Autorepair
runs on a timer (`DRIFT_CHECK`, or the GC loop when `DRIFT_AUTOREPAIR` is on), so
a create that takes two seconds could be deleted out from under the caller: the
row still lands afterwards, and the brand-new card answers 404 on the first exec
— or worse, `_teardown` collects its volumes.

This file parks a create inside that window (the store insert blocks on an
event), runs both sweeps, and checks the half-built sandbox is untouched.

Needs the fake engine's symlinks (Linux, or Windows with Developer Mode); on a
plain Windows box the file says so and exits 0.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, build_engine, check  # noqa: E402
from app import config, sandbox  # noqa: E402
from app.main import app  # noqa: E402

MANAGER = sandbox.manager
LABEL = f"{sandbox.MANAGED_LABEL}=true"


def labelled(engine, kind: str) -> int:
    if kind == "container":
        return len(engine.containers.list(all=True, filters={"label": LABEL}))
    return len(engine.volumes.list(filters={"label": LABEL}))


def can_symlink() -> bool:
    """The fake engine materialises volumes as symlinks; plain Windows cannot."""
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
    gate = threading.Event()
    parked = threading.Event()
    handle: dict[str, object] = {}
    real_insert = MANAGER.store.insert

    def blocking_insert(record: dict) -> None:
        # This is the exact window: container started, row not written.
        parked.set()
        gate.wait(30)
        real_insert(record)

    MANAGER.store.insert = blocking_insert  # type: ignore[method-assign]

    def run() -> None:
        try:
            handle["response"] = api.post("/api/sandboxes", headers=AUTH,
                                          json={"name": "racing", "ttl_seconds": 3600})
        except Exception as exc:  # noqa: BLE001 - surfaced below
            handle["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    try:
        thread.start()
        check("the create parks between start and insert", parked.wait(20))
        check("...and the sid is claimed while it is parked", bool(MANAGER._creating),
              str(MANAGER._creating))

        containers_before = labelled(engine, "container")
        volumes_before = labelled(engine, "volume")
        MANAGER._sweep_orphan_containers()
        MANAGER._sweep_orphan_volumes()
        check("the orphan sweeps leave the half-built container alone",
              labelled(engine, "container") == containers_before,
              f"{labelled(engine, 'container')} != {containers_before}")
        check("...and its two volumes",
              labelled(engine, "volume") == volumes_before,
              f"{labelled(engine, 'volume')} != {volumes_before}")
        check("...and the claim survives them too", bool(MANAGER._creating))
    finally:
        MANAGER.store.insert = real_insert  # type: ignore[method-assign]
        gate.set()
        thread.join(30)

    check("the create answers 201 after the sweeps", handle.get("response") is not None
          and handle["response"].status_code == 201, str(handle.get("response")))
    sid = handle["response"].json()["id"]
    check("the sandbox exists and is running", MANAGER.get(sid).status == "running")
    check("the claim is released once the row is in", MANAGER._creating == set(),
          str(MANAGER._creating))
    check("a sweep after the fact finds nothing to remove",
          (MANAGER._sweep_orphan_containers(), labelled(engine, "container"))[1]
          == containers_before)

    # The other half of the contract: a container that really is garbage (no row,
    # no create in flight) still gets swept. Otherwise the guard would have
    # turned the repair into a no-op.
    leftover = engine.containers.create(
        image=config.IMAGE, name="leftover-garbage", detach=True,
        labels={sandbox.MANAGED_LABEL: "true", sandbox.SANDBOX_LABEL: "nobody"},
    )
    leftover.start()
    MANAGER._sweep_orphan_containers()
    names = {c.name for c in engine.containers.list(all=True, filters={"label": LABEL})}
    check("a real orphan is still removed", "leftover-garbage" not in names, str(names))

    print(f"\n{len(__import__('tests.harness', fromlist=['PASSED']).PASSED)} checks passed")


if __name__ == "__main__":
    main()
