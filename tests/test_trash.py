#!/usr/bin/env python3
"""Recycle-bin bookkeeping, straight against the database.

    python3 tests/test_trash.py

No docker and no symlink privilege, so this runs everywhere -- the interesting
half of the bin (does the tar actually come back) can only be proved against a
real engine, and that is `test_e2e.py`'s job. What is proved here is the part
that is easy to get wrong and invisible from outside:

  * the parked row keeps the *whole* record, not a pointer to a row that is
    about to be deleted;
  * a restored line disappears from the list instead of being offered twice;
  * the cap keeps the newest N and drops the rest;
  * the row survives a reopen of the database (so a restart does not lose it).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.store import Store  # noqa: E402

PASSED = 0
FAILED = 0


def check(name: str, ok: bool, extra: object = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"ok    {name}")
    else:
        FAILED += 1
        print(f"FAIL  {name}  {extra}")


def record(sid: str, name: str) -> dict:
    return {
        "id": sid,
        "name": name,
        "template": "base",
        "cpus": 1.0,
        "memory": "512m",
        "pids_limit": 512,
        "created_at": "2026-01-01T00:00:00+00:00",
        "expires_at": "2026-01-01T01:00:00+00:00",
        "labels": {"team": "a"},
        "note": "keep me",
    }


def main() -> None:
    # A live sqlite handle keeps the file locked on Windows, so the temp dir is
    # cleaned up on a best-effort basis instead of failing the test.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = os.path.join(tmp, "trash.db")
        store = Store(path)

        made = store.add_trash("sbx0001", record("sbx0001", "box-01"), "snap-1", deleted_at=1000)
        check("a parked row comes back with an id", bool(made.get("id")), made)

        rows = store.trashes()
        check("the list shows exactly what was parked", len(rows) == 1, rows)
        check("the list carries the name and when it went", rows[0]["name"] == "box-01"
              and rows[0]["deleted_at"] == 1000, rows[0])

        full = store.get_trash(made["id"])
        check("the whole record is kept, not a pointer",
              full["record"]["template"] == "base"
              and full["record"]["labels"] == {"team": "a"}
              and full["record"]["note"] == "keep me", full["record"])

        store.mark_trash_restored(made["id"], "sbx0009")
        check("a restored line leaves the list", store.trashes() == [], store.trashes())
        check("...but stays as a receipt", store.get_trash(made["id"])["restored_as"] == "sbx0009")

        a = store.add_trash("sbxA", record("sbxA", "a"), deleted_at=10)
        b = store.add_trash("sbxB", record("sbxB", "b"), deleted_at=30)
        c = store.add_trash("sbxC", record("sbxC", "c"), deleted_at=20)
        gone = store.prune_trash(2)
        left = {row["name"] for row in store.trashes()}
        check("the cap keeps the newest N", left == {"b", "c"}, left)
        check("...and reports how many it dropped", gone == 1, gone)
        check("...the oldest is the one that went", store.get_trash(a["id"]) is None)
        check("...the middle one survived", store.get_trash(c["id"]) is not None)
        check("...and so did the newest", store.get_trash(b["id"]) is not None)

        store.drop_trash(b["id"])
        check("dropping a line removes it for good", store.get_trash(b["id"]) is None)

        # A restart must not lose the bin: it is the one place a mistake is fixed.
        again = Store(path)
        check("the bin survives a reopen", [r["name"] for r in again.trashes()] == ["c"],
              again.trashes())

        verdict = again.quick_check()
        check("a bin full of rows is not a corrupt database", verdict["ok"] is True, verdict)

    print(f"\n{PASSED} checks passed" if not FAILED else f"\n{FAILED} of {PASSED + FAILED} failed")
    if FAILED:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
