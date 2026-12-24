#!/usr/bin/env python3
"""Health patrol: the list says `running` while the inside may be dead.

    python3 tests/test_health.py

`/api/sandboxes` never inspects a container (it is polled every 15s), so the card
can only say what the database says. 1.9.6 remembers a HEALTHCHECK verdict from a
background patrol instead: one inspect per interval, always the sandbox whose
verdict is oldest. This test pins both halves of that deal — the policy in
`app/health.py` and the free attach in `GET /api/sandboxes`.

No docker: a fake manager records how many inspects it was asked for, which is
exactly the cost this feature is allowed to spend.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-health-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app import health  # noqa: E402
from app.main import app  # noqa: E402


class Card:
    """The two attributes `patrol` is allowed to touch on a list entry."""

    def __init__(self, sid: str, status: str = "running") -> None:
        self.id = sid
        self.status = status


class SlowManager:
    """A manager that counts inspects, so 'one per patrol' is measurable."""

    def __init__(self, items: list[Card], verdicts: dict[str, str] | None = None) -> None:
        self.items = items
        self.verdicts = verdicts or {}
        self.list_calls = 0
        self.get_calls: list[str] = []
        self.boom = False

    def list(self):
        self.list_calls += 1
        if self.boom:
            raise RuntimeError("engine down")
        return list(self.items)

    def get(self, sid: str):
        self.get_calls.append(sid)
        if sid not in self.verdicts and self.boom:
            raise RuntimeError("gone")
        got = Card(sid)
        got.health = self.verdicts.get(sid, "healthy")
        return got


def main() -> None:
    health.reset()

    # --- the policy -----------------------------------------------------------
    m = SlowManager([Card("a"), Card("b"), Card("c"), Card("stopped", "exited")])
    m.verdicts = {"a": "healthy", "b": "unhealthy", "c": "starting"}

    first = health.patrol(m)
    check("health: patrol picks a running sandbox", first in {"a", "b", "c"}, str(first))
    check("health: exactly one inspect per patrol", len(m.get_calls) == 1, str(m.get_calls))
    check("health: a stopped sandbox is never inspected", "stopped" not in m.get_calls)
    check("health: verdict is remembered", health.lookup(first) == m.verdicts[first])
    check("health: nobody checked yet reads as None", health.lookup(
        ({"a", "b", "c"} - {first}).pop()) is None)

    # Round robin: the never-checked ones go before a re-check of the first.
    order = [first, health.patrol(m), health.patrol(m)]
    check("health: covers every running sandbox before repeating",
          sorted(order) == ["a", "b", "c"], str(order))
    check("health: three patrols, three inspects", len(m.get_calls) == 3, str(m.get_calls))
    check("health: cache holds one entry per sandbox", health.size() == 3, str(health.size()))

    # After a full sweep the oldest one is re-checked, not the newest.
    again = health.patrol(m)
    check("health: then re-checks the stalest, not the newest", again == first, f"{again} vs {first}")

    # A stale verdict is still better than nothing: the console shows the chip
    # that was true a minute ago rather than blanking the card.
    check("health: an unhealthy verdict survives until overwritten",
          health.lookup("b") == "unhealthy")

    # Failure paths must not raise — the caller is the history thread.
    boom = SlowManager([Card("x")])
    boom.boom = True
    check("health: a dead engine returns None instead of raising", health.patrol(boom) is None)
    check("health: an empty fleet returns None", health.patrol(SlowManager([])) is None)

    # forget(): a deleted id must not keep its verdict
    health.forget("b")
    check("health: forget drops the entry", health.lookup("b") is None)

    # 1.9.7: a verdict describes a *running* container and nothing else. Freeze a
    # box that failed its healthcheck and the stale `unhealthy` used to keep
    # painting a chip on a card that plainly says paused.
    health.reset()
    health.note("frozen", "running", "unhealthy")
    check("health: a running verdict is readable", health.lookup("frozen") == "unhealthy")
    check("health: the same verdict is hidden once the sandbox is not running",
          health.lookup("frozen", "paused") is None)
    check("health: the verdict is still there, only filtered",
          health.note and health.size() == 1)
    health.note("never-ran", "paused", "unhealthy")
    check("health: a verdict taken while not running is never served",
          health.lookup("never-ran") is None and health.lookup("never-ran", "paused") is None)
    health.reset()

    # Cap: the cache cannot grow without bound.
    health.reset()
    for i in range(health.CAP + 40):
        health.note(f"sbx-{i:04d}", "running", "healthy")
    check(f"health: cache is capped at {health.CAP}", health.size() == health.CAP, str(health.size()))
    check("health: the cap evicted the oldest", health.lookup("sbx-0000") is None)
    check("health: the cap kept the newest",
          health.lookup(f"sbx-{health.CAP + 39:04d}") == "healthy")

    # --- the wiring: the list carries the verdict, for free --------------------
    health.reset()
    engine = build_engine()
    api = TestClient(app)
    try:
        made = api.post("/api/sandboxes", headers=AUTH,
                        json={"name": "healthfeed", "ttl_seconds": 900})
    except OSError as exc:  # [WinError 1314] on Windows without symlink privilege
        print(f"skipped: cannot build a sandbox here ({exc})")
        report()
        return
    check("health: a sandbox can be created", made.status_code == 201, made.text[:300])
    sid = made.json()["id"]

    listed = api.get("/api/sandboxes", headers=AUTH).json()
    row = next(i for i in listed if i["id"] == sid)
    check("health: an unpatrolled sandbox carries health=None", row["health"] is None,
          str(row.get("health")))

    # The container the fake engine made is the one `patrol` will inspect.
    container = engine.containers.get(made.json()["container_id"])
    container.attrs["State"]["Health"] = {"Status": "unhealthy"}
    from app import sandbox
    patrolled = health.patrol(sandbox.manager)
    check("health: patrol found the live sandbox", patrolled == sid, str(patrolled))

    listed = api.get("/api/sandboxes", headers=AUTH).json()
    row = next(i for i in listed if i["id"] == sid)
    check("health: the list now reports unhealthy", row["health"] == "unhealthy",
          str(row.get("health")))
    check("health: the list still says running", row["status"] == "running", row["status"])

    # get() freshens the cache: a single read must not wait for the patrol.
    container.attrs["State"]["Health"] = {"Status": "healthy"}
    one = api.get(f"/api/sandboxes/{sid}", headers=AUTH)
    check("health: single read answers 200", one.status_code == 200, one.text[:200])
    listed = api.get("/api/sandboxes", headers=AUTH).json()
    row = next(i for i in listed if i["id"] == sid)
    check("health: opening a sandbox refreshes the cached verdict",
          row["health"] == "healthy", str(row.get("health")))

    # Freeze: the card is `paused`, so the older `unhealthy` must not surface.
    # Record an unhealthy verdict again first (the single read above cached
    # `healthy`), so what leaks — or fails to leak — is alarming, not benign.
    container.attrs["State"]["Health"] = {"Status": "unhealthy"}
    check("health: the patrol re-records a fresh verdict", health.patrol(sandbox.manager) == sid)
    listed = api.get("/api/sandboxes", headers=AUTH).json()
    row = next(i for i in listed if i["id"] == sid)
    check("health: the fresh verdict is what the list serves", row["health"] == "unhealthy",
          row["health"])
    frozen = api.post(f"/api/sandboxes/{sid}/freeze", headers=AUTH)
    check("health: freeze answers 200", frozen.status_code == 200, frozen.text[:200])
    listed = api.get("/api/sandboxes", headers=AUTH).json()
    row = next(i for i in listed if i["id"] == sid)
    check("health: a paused sandbox carries no health verdict", row["health"] is None,
          f"status={row['status']} health={row['health']}")
    check("health: a frozen sandbox is not patrolled",
          health.patrol(sandbox.manager) is None)

    # Thaw: running again, and the cached verdict describes a running container.
    thawed = api.post(f"/api/sandboxes/{sid}/thaw", headers=AUTH)
    check("health: thaw answers 200", thawed.status_code == 200, thawed.text[:200])
    listed = api.get("/api/sandboxes", headers=AUTH).json()
    row = next(i for i in listed if i["id"] == sid)
    check("health: a thawed sandbox reports its running verdict again",
          row["health"] == "unhealthy", row["health"])

    # The list path costs nothing: polling it must not touch the cache at all.
    before = health.size()
    for _ in range(3):
        api.get("/api/sandboxes", headers=AUTH)
    check("health: polling the list is cache-neutral", health.size() == before,
          f"{before} -> {health.size()}")

    # Delete must not leave a verdict behind for a recycled id.
    gone = api.delete(f"/api/sandboxes/{sid}", headers=AUTH)
    check("health: delete answers 204", gone.status_code == 204, gone.text[:200])
    check("health: delete forgets the verdict", health.lookup(sid) is None)

    report()


def report() -> None:
    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
