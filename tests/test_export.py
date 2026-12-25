#!/usr/bin/env python3
"""Snapshot notes and the one-table export, straight against the database.

    python3 tests/test_export.py

Two things that are easy to ship broken and hard to see from the console:

  * a snapshot note is a third column on an existing table. An install that
    upgrades in place has to gain it, not crash on it;
  * the export route takes a table name out of the URL, so the whitelist and
    the secret-column filter are the whole safety story. Both are proved here
    without starting the API.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.store import EXPORT_TABLES, Store  # noqa: E402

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


def snapshot(sid: str, label: str = "before-upgrade") -> dict:
    return {
        "id": sid,
        "sandbox_id": "sbx0001",
        "label": label,
        "created_at": 1000,
        "size_bytes": 2048,
        "path": "/data/snapshots/%s.tar.gz" % sid,
        "remote": None,
        "sha256": "0" * 64,
    }


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = os.path.join(tmp, "export.db")
        store = Store(path)
        store.add_snapshot(snapshot("snap-a"))

        # -- snapshot notes -------------------------------------------------
        row = store.get_snapshot("snap-a")
        check("a new snapshot carries an empty note", row["note"] is None, row)

        saved = store.set_snapshot_note("snap-a", "上周那版能跑", "good-build")
        check("a note can be written", saved is True)
        row = store.get_snapshot("snap-a")
        check("...and is read back with its label",
              row["note"] == "上周那版能跑" and row["label"] == "good-build", row)

        store.set_snapshot_note("snap-a", None)
        check("a note can be cleared without touching the label",
              store.get_snapshot("snap-a")["note"] is None
              and store.get_snapshot("snap-a")["label"] == "good-build",
              store.get_snapshot("snap-a"))

        check("writing to a snapshot that is gone answers False",
              store.set_snapshot_note("snap-missing", "x") is False)

        # The columns a label box must never be able to rewrite.
        row = store.get_snapshot("snap-a")
        check("size, digest and path are not editable through a note",
              row["size_bytes"] == 2048 and row["sha256"] == "0" * 64
              and row["path"].endswith("snap-a.tar.gz"), row)

        # -- one table at a time -------------------------------------------
        check("the whitelist is a tuple of names", isinstance(EXPORT_TABLES, tuple)
              and "audit" in EXPORT_TABLES and "sqlite_master" not in EXPORT_TABLES,
              EXPORT_TABLES)

        columns, rows = store.export_table("snapshots")
        check("an export has a header and the rows", "id" in columns and len(rows) == 1,
              (columns, rows))
        check("the export carries the note column", "note" in columns, columns)

        store.insert_key({
            "id": "key-1", "label": "deploy", "hash": "hash-of-a-key",
            "prefix": "sk_abcd", "scope": "write", "created_at": 1000,
        })
        columns, rows = store.export_table("api_keys")
        lowered = [c.lower() for c in columns]
        check("an exported key row keeps the label",
              any("label" in c for c in lowered) and len(rows) == 1, (columns, rows))
        check("...and drops anything that looks like a secret",
              not any(bad in c for c in lowered for bad in ("hash", "secret", "token")),
              columns)

        # -- cheap structural guard ---------------------------------------
        # sandbox.py 是唯一调用 store 的地方；任何一个 self.store.x() 在 store.py
        # 里找不到，就是上面那类“少了一段”的错，这里能当场拦住。
        sandbox_py = (ROOT / "app" / "sandbox.py").read_text(encoding="utf-8")
        store_py = (ROOT / "app" / "store.py").read_text(encoding="utf-8")
        called = set(re.findall(r"self\.store\.(\w+)\(", sandbox_py))
        defined = set(re.findall(r"^    def (\w+)\(", store_py, re.M))
        check("every store method sandbox.py calls still exists",
              not (called - defined), sorted(called - defined))

        bad = ""
        try:
            store.export_table("sqlite_master")
        except KeyError as exc:
            bad = str(exc)
        check("a table outside the whitelist is refused", "sqlite_master" in bad, bad)

        # -- the archive row can still be dropped --------------------------
        # 1.12.0 把 drop_snapshot 整段吞掉过一次：插新方法时替换范围错了，
        # snapshot_delete 变成 AttributeError -> 500，本地没人发现，CI 的 e2e 抓到。
        store.add_snapshot(snapshot("snap-gone"))
        store.drop_snapshot("snap-gone")
        check("deleting an archive really deletes it",
              store.get_snapshot("snap-gone") is None, store.get_snapshot("snap-gone"))

        verdict = store.quick_check()
        check("the database is still sound after all that", verdict["ok"] is True, verdict)

    print(f"\n{PASSED} checks passed" if not FAILED else f"\n{FAILED} of {PASSED + FAILED} failed")
    if FAILED:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
