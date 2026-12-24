#!/usr/bin/env python3
"""An expiry must not tear a sandbox out from under a running call.

    python3 tests/test_gc_busy.py

`collect_garbage` deletes every row whose `expires_at` has passed. Nothing in
that loop knew that this process might be copying a snapshot off the box right
then: `volume rm` answers 409 while a helper has the volume mounted, the volume
is left behind (by design — `_teardown` never abandons the row over it), the row
is still deleted, and `drift` reports that orphan on every scan from then on.

So the fix is one GC interval of grace, not extra life: the expiry still happens,
just after the call that is holding the box finishes.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app import sandbox  # noqa: E402
from app.main import app  # noqa: E402

MANAGER = sandbox.manager


def _create(api: TestClient, name: str, ttl: int = 600) -> str:
    response = api.post("/api/sandboxes", headers=AUTH,
                        json={"name": name, "ttl_seconds": ttl})
    assert response.status_code in (200, 201), response.text
    return response.json()["id"]


def _expire(sid: str) -> None:
    """Backdate expires_at so the next sweep sees it as due."""
    MANAGER.store.update_expires(sid, int(time.time()) - 5)


def _exists(sid: str) -> bool:
    return MANAGER.store.get(sid) is not None


def _container_alive(sid: str) -> bool:
    try:
        MANAGER.client.containers.get(MANAGER.store.get(sid)["container_id"])
        return True
    except Exception:  # noqa: BLE001 - "gone" is the answer, not an error
        return False


def _orphans() -> list[str]:
    report = MANAGER.drift()
    return list(report.get("orphans", [])) + list(report.get("orphan_volumes", []))


def main() -> None:
    build_engine()
    api = TestClient(app)
    try:
        scenarios(api)
    except OSError as exc:
        if "1314" not in str(exc):
            raise
        print("skipped: this host cannot create symlinks (WinError 1314)")
    print(f"\n{len(PASSED)} checks passed")


def scenarios(api: TestClient) -> None:
    # ------------------------------------------------------------------ baseline
    gone = _create(api, "gc-baseline")
    _expire(gone)
    check("an expired sandbox is reaped", MANAGER.collect_garbage() == 1)
    check("...its row is gone", not _exists(gone))

    # ------------------------------------------------------------ busy is deferred
    held = _create(api, "gc-busy")
    _expire(held)
    MANAGER._busy_mark(held, 900)
    check("a busy sandbox is not reaped", MANAGER.collect_garbage() == 0)
    check("...its row survives the sweep", _exists(held))
    check("...and so does its container", _container_alive(held))
    check("...nothing was left behind as an orphan", _orphans() == [], str(_orphans()))

    MANAGER._busy_release(held)
    check("once the call is done, the next sweep takes it",
          MANAGER.collect_garbage() == 1)
    check("...row gone", not _exists(held))
    check("...and no orphan either", _orphans() == [], str(_orphans()))

    # ------------------------------------------------- mixed: one busy, one not
    busy = _create(api, "gc-mixed-busy")
    free = _create(api, "gc-mixed-free")
    for sid in (busy, free):
        _expire(sid)
    MANAGER._busy_mark(busy, 900)
    check("the sweep reaps the free one and defers the busy one",
          MANAGER.collect_garbage() == 1)
    check("...the free one is gone", not _exists(free))
    check("...the busy one is still here", _exists(busy))
    MANAGER._busy_release(busy)
    check("...and it goes on the sweep right after", MANAGER.collect_garbage() == 1)

    # -------------------------------------------------- a spent mark does not pin
    stale = _create(api, "gc-stale-mark")
    _expire(stale)
    MANAGER._busy_mark(stale, 600)
    MANAGER._busy_until[stale] = time.time() - 1  # the deadline already passed
    check("a mark whose deadline passed does not protect anything",
          MANAGER.collect_garbage() == 1)
    check("...it is gone", not _exists(stale))

    # ------------------------------------------------ permanent boxes are untouched
    forever = _create(api, "gc-permanent", ttl=0)
    MANAGER._busy_mark(forever, 600)
    check("a permanent sandbox is never collected, busy or not",
          MANAGER.collect_garbage() == 0)
    check("...it is still there", _exists(forever))
    MANAGER._busy_release(forever)
    check("...and after release too", MANAGER.collect_garbage() == 0 and _exists(forever))
    check("deleting it explicitly still works",
          api.delete(f"/api/sandboxes/{forever}", headers=AUTH).status_code == 204)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
