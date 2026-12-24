#!/usr/bin/env python3
"""Per-sandbox in-memory tables must die with the sandbox.

    python3 tests/test_forget.py

Nothing here is visible from the API: a manager that has served a thousand
sandboxes keeps a `cwd` string (up to 4 KB), a snapshot lock, a peak row and a
health verdict for every one of them, because those tables are keyed by sandbox
id and no other code path removes a key. That is a slow leak with a shape: it
only shows up on a box that creates and deletes sandboxes for months.

So this file creates real sandboxes on the fake engine, makes each table hold an
entry, deletes them, and asserts the tables are empty again.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app import health, profile, sandbox  # noqa: E402
from app.main import app  # noqa: E402

MANAGER = sandbox.manager


def _create(api: TestClient, name: str) -> str:
    response = api.post("/api/sandboxes", headers=AUTH, json={"name": name, "ttl_seconds": 600})
    assert response.status_code in (200, 201), response.text
    return response.json()["id"]


def main() -> None:
    build_engine()
    api = TestClient(app)

    check("a fresh manager keeps no per-sandbox tables", MANAGER._cwd == {})

    sids = [_create(api, f"forget-{index}") for index in range(3)]
    check("creating sandboxes alone fills no table", MANAGER._cwd == {}, str(MANAGER._cwd))

    for sid in sids:
        response = api.post(
            f"/api/sandboxes/{sid}/exec",
            headers=AUTH,
            json={"command": "cd /tmp && pwd", "timeout": 30},
        )
        check(f"cd works in {sid[-4:]}", response.status_code == 200, response.text[:120])
    check("three sandboxes left three cwd rows", len(MANAGER._cwd) == 3, str(MANAGER._cwd))
    check("the cwd row is the shell's own answer",
          set(MANAGER._cwd.values()) == {"/tmp"}, str(MANAGER._cwd))

    for sid in sids:
        MANAGER._snapshot_guard(sid)
        health.note(sid, "running", "unhealthy")
        profile.observe(sid, {"cpu_percent": 12.0, "memory_bytes": 128 * 1024 * 1024,
                              "time": time.time()})
    check("the lock table holds the sandboxes", len(MANAGER._snap_locks) == 3,
          str(len(MANAGER._snap_locks)))
    check("health and profile hold them too",
          health.size() == 3 and len(profile.snapshot()["items"]) == 3,
          f"{health.size()} / {len(profile.snapshot()['items'])}")

    for sid in sids:
        check(f"delete {sid[-4:]}",
              api.delete(f"/api/sandboxes/{sid}", headers=AUTH).status_code == 204)

    check("deleting a sandbox drops its cwd row", MANAGER._cwd == {}, str(MANAGER._cwd))
    check("deleting a sandbox drops its snapshot lock", not MANAGER._snap_locks,
          str(MANAGER._snap_locks))
    check("deleting a sandbox drops its health verdict", health.size() == 0, str(health.size()))
    check("deleting a sandbox drops its peak row", not profile.snapshot()["items"],
          str(profile.snapshot()["items"]))

    # A 404 delete must not touch anything either (it never had an entry).
    check("deleting a sandbox that never existed is still a 404",
          api.delete("/api/sandboxes/deadbeef", headers=AUTH).status_code == 404)

    # -- the per-image pull tables -----------------------------------------
    now = time.time()
    MANAGER._pull_at.clear()
    MANAGER._pull_locks.clear()
    for index in range(100):
        ref = f"ghcr.io/example/runtime:build-{index}"
        MANAGER._pull_at[ref] = now - 1000 + index
        MANAGER._pull_locks[ref] = threading.Lock()
    MANAGER._trim_pull_tables()
    check("the pull freshness table is capped", len(MANAGER._pull_at) == MANAGER._PULL_TABLES_MAX,
          str(len(MANAGER._pull_at)))
    check("it keeps the newest tags, not the oldest",
          min(MANAGER._pull_at.values()) == now - 1000 + 36, f"{min(MANAGER._pull_at.values()):.0f}")
    check("unheld locks go with their entries",
          len(MANAGER._pull_locks) == MANAGER._PULL_TABLES_MAX, str(len(MANAGER._pull_locks)))

    held_ref = "ghcr.io/example/runtime:build-0"
    MANAGER._pull_at[held_ref] = now - 5000
    held = threading.Lock()
    held.acquire()
    MANAGER._pull_locks[held_ref] = held
    MANAGER._trim_pull_tables()
    check("a held lock survives being trimmed", held_ref not in MANAGER._pull_at
          and MANAGER._pull_locks.get(held_ref) is held)
    held.release()

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
