#!/usr/bin/env python3
"""Paging the audit trail: disjoint pages, an honest total, one filter clause.

    python3 tests/test_audit_page.py

The console's audit panel used to stop at its newest page and call that the
trail, and its CSV export reused the same `limit` -- the page size had become
the size of the export. 1.9.35 added `offset` to `audit_tail` and a matching
`audit_count`, both built from one shared WHERE clause. This file drives
`app.store.Store` directly: no FastAPI, no docker.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.harness import PASSED, check  # noqa: E402

from app.store import Store  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="sandbox-audit-page-"))


def _row(n: int, actor: str = "alice", status: int = 200) -> dict:
    return {
        "ts": 1_800_000_000 + n,
        "actor": actor,
        "scope": "write",
        "ip": "127.0.0.1",
        "req": f"req-{n}",
        "method": "GET",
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


def _fill(store: Store, count: int, actor: str = "alice", status: int = 200,
          base: int = 0) -> None:
    for index in range(count):
        store.audit(_row(base + index, actor=actor, status=status))
    store.flush_audit()


def test_pages_are_disjoint_and_complete() -> None:
    store = _store("pages")
    _fill(store, 7)

    first = store.audit_tail(limit=3, offset=0)
    second = store.audit_tail(limit=3, offset=3)
    third = store.audit_tail(limit=3, offset=6)
    check("page one is the newest three, newest first",
          [r["req"] for r in first] == ["req-6", "req-5", "req-4"],
          str([r["req"] for r in first]))
    check("page two continues where page one stopped",
          [r["req"] for r in second] == ["req-3", "req-2", "req-1"],
          str([r["req"] for r in second]))
    check("the last page is short, not padded",
          [r["req"] for r in third] == ["req-0"], str([r["req"] for r in third]))
    check("no row appears on two pages",
          len({r["id"] for r in first} | {r["id"] for r in second}
              | {r["id"] for r in third}) == 7)
    check("walking every page covers the whole filter",
          sum(len(page) for page in (first, second, third)) == store.audit_count() == 7,
          f"{sum(len(p) for p in (first, second, third))} vs {store.audit_count()}")

    check("offset past the end is an empty page, not an error",
          store.audit_tail(limit=3, offset=99) == [])
    check("offset without a full page still honours the filter",
          [r["req"] for r in store.audit_tail(limit=2, offset=5)] == ["req-1", "req-0"])
    check("one page can hold the whole trail", len(store.audit_tail(limit=500)) == 7)

    try:
        store.audit_tail(limit=3, offset=-1)
        check("a negative offset is refused, not clamped", False, "no ValueError")
    except ValueError as exc:
        check("a negative offset is refused, not clamped", "offset" in str(exc), str(exc))


def test_total_uses_the_same_filter() -> None:
    store = _store("total")
    _fill(store, 7)

    check("the total counts everything the filter matches", store.audit_count() == 7)
    check("the total follows the actor filter",
          store.audit_count(actor="alice") == 7 and store.audit_count(actor="bob") == 0)
    check("the total follows the request-id filter", store.audit_count(req="req-3") == 1)
    check("the total follows a time window", store.audit_count(since=1_800_000_004) == 3,
          str(store.audit_count(since=1_800_000_004)))
    check("the total follows the status class",
          store.audit_count(status="4xx") == 0 and store.audit_count(status="2xx") == 7)


def test_a_page_of_a_filter_never_leaks() -> None:
    store = _store("filtered")
    _fill(store, 7, base=0)
    _fill(store, 4, actor="bob", status=404, base=100)
    _fill(store, 3, actor="alice", status=200, base=200)

    filtered = store.audit_tail(limit=2, offset=2, since=1_800_000_002, until=1_800_000_006)
    check("a page of a filtered walk only holds filtered rows",
          [r["req"] for r in filtered] == ["req-4", "req-3"],
          str([r["req"] for r in filtered]))
    check("the filtered total agrees with the filtered walk",
          store.audit_count(since=1_800_000_002, until=1_800_000_006) == 5,
          str(store.audit_count(since=1_800_000_002, until=1_800_000_006)))

    bob = store.audit_tail(limit=2, offset=2, actor="bob")
    check("the actor filter pages independently of the other actor",
          [r["actor"] for r in bob] == ["bob", "bob"], str([r["actor"] for r in bob]))
    check("...and its total is only its own rows", store.audit_count(actor="bob") == 4,
          str(store.audit_count(actor="bob")))
    check("a status class pages the same way",
          len(store.audit_tail(limit=3, offset=1, status="4xx")) == 3
          and len(store.audit_tail(limit=3, offset=3, status="4xx")) == 1
          and store.audit_count(status="4xx") == 4,
          f"{len(store.audit_tail(limit=3, offset=3, status='4xx'))} / {store.audit_count(status='4xx')}")


def main() -> None:
    test_pages_are_disjoint_and_complete()
    test_total_uses_the_same_filter()
    test_a_page_of_a_filter_never_leaks()
    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
