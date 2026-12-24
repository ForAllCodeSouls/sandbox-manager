#!/usr/bin/env python3
"""Every audit reader honours every filter, and they all share one WHERE clause.

    python3 tests/test_audit_filter.py

1.9.43 closed two things. First, `method=` had no filter at all. Second -- the
real bug -- `audit_range` and `audit_iter` hand-rolled their own WHERE clauses
instead of calling `_audit_filter`, and `audit_iter` never learned about `req`.
So "filter the panel to one request id, then 导出 CSV" produced a CSV of the
*whole* trail: the panel showed one row, the file had a thousand.

This file drives `app.store.Store` directly: no FastAPI, no docker.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.harness import PASSED, check  # noqa: E402

from app.store import Store  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="sandbox-audit-filter-"))


def _row(n: int, method: str = "GET", actor: str = "alice", status: int = 200) -> dict:
    return {
        "ts": 1_800_000_000 + n,
        "actor": actor,
        "scope": "write",
        "ip": "127.0.0.1",
        "req": f"req-{n}",
        "method": method,
        "path": f"/api/thing/{n}",
        "status": status,
        "ms": 5,
        "key_id": "k1",
    }


def _store(name: str) -> Store:
    directory = TMP / name
    directory.mkdir(parents=True, exist_ok=True)
    store = Store(str(directory / "sandbox.db"))
    store.audit_enabled = True
    return store


def _fill(store: Store) -> None:
    """Four rows: two verbs, two actors, one failure."""
    store.audit(_row(0, "GET", "alice", 200))
    store.audit(_row(1, "PUT", "alice", 200))
    store.audit(_row(2, "GET", "bob", 404))
    store.audit(_row(3, "POST", "bob", 200))
    store.flush_audit()


def test_method_filter() -> None:
    store = _store("method")
    _fill(store)
    rows = store.audit_tail(limit=50, method="GET")
    check("audit_tail keeps only the asked-for verb",
          [r["path"] for r in rows] == ["/api/thing/2", "/api/thing/0"], rows)
    check("...and says how many that is", store.audit_count(method="GET") == 2,
          store.audit_count(method="GET"))
    check("the verb may arrive in any case",
          store.audit_count(method="put") == 1, store.audit_count(method="put"))
    check("an unknown verb matches nothing, it does not fall back to all",
          store.audit_count(method="DELETE") == 0, store.audit_count(method="DELETE"))


def test_method_combines_with_the_others() -> None:
    store = _store("combo")
    _fill(store)
    check("method + actor",
          store.audit_count(actor="bob", method="GET") == 1,
          store.audit_count(actor="bob", method="GET"))
    check("method + status class",
          store.audit_count(method="GET", status="4xx") == 1,
          store.audit_count(method="GET", status="4xx"))
    check("method + a window that excludes everything",
          store.audit_count(method="GET", since=1_900_000_000) == 0,
          store.audit_count(method="GET", since=1_900_000_000))


def test_csv_export_honours_req() -> None:
    """The bug: the panel filtered by request id, the CSV did not."""
    store = _store("export")
    _fill(store)
    streamed = list(store.audit_iter(req="req-2"))
    check("the CSV path keeps only the filtered request",
          [r["path"] for r in streamed] == ["/api/thing/2"], streamed)
    check("...and every reader agrees on that count",
          len(streamed) == store.audit_count(req="req-2") == len(store.audit_range(req="req-2")),
          (len(streamed), store.audit_count(req="req-2"), len(store.audit_range(req="req-2"))))


def test_csv_export_honours_method() -> None:
    store = _store("export-method")
    _fill(store)
    streamed = [r["path"] for r in store.audit_iter(method="PUT")]
    check("the CSV path keeps only the filtered verb", streamed == ["/api/thing/1"], streamed)


def test_every_reader_returns_the_same_rows() -> None:
    """Three readers, one clause: same filter must mean same answer, always."""
    store = _store("agree")
    _fill(store)
    for kwargs in ({"actor": "bob"}, {"status": "4xx"}, {"method": "GET"},
                   {"actor": "alice", "method": "PUT"}, {"req": "req-3"}):
        tail = {r["id"] for r in store.audit_tail(limit=50, **kwargs)}
        ascending = {r["id"] for r in store.audit_range(**kwargs)}
        streamed = {r["id"] for r in store.audit_iter(**kwargs)}
        check(f"tail / range / iter agree on {kwargs}",
              tail == ascending == streamed,
              (kwargs, len(tail), len(ascending), len(streamed)))


def test_reader_order_is_untouched() -> None:
    store = _store("order")
    _fill(store)
    tail = [r["ts"] for r in store.audit_tail(limit=50)]
    check("the panel still reads newest first", tail == sorted(tail, reverse=True), tail)
    ascending = [r["ts"] for r in store.audit_range(method="GET")]
    check("the exports still read oldest first",
          ascending == sorted(ascending), ascending)


if __name__ == "__main__":
    test_method_filter()
    test_method_combines_with_the_others()
    test_csv_export_honours_req()
    test_csv_export_honours_method()
    test_every_reader_returns_the_same_rows()
    test_reader_order_is_untouched()
    print(f"{PASSED} checks passed")
