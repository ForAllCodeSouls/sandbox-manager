#!/usr/bin/env python3
"""The audit anchor: the one copy of the chain head an edit cannot take with it.

    python3 tests/test_audit_anchor.py

The sqlite chain proves nothing against someone who can also edit the chain:
`prev` and `hash` are just columns, so a clever edit recomputes the whole thing
and `/api/audit/verify` still says ok. The anchor is the newest (id, hash)
written to a separate one-line file, so a rebuild leaves that file pointing at a
hash that no longer exists in the table.

Everything here drives `app.store.Store` directly: no FastAPI, no docker.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.harness import PASSED, check  # noqa: E402

from app import config  # noqa: E402
from app.store import Store  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="sandbox-anchor-"))


def _row(n: int) -> dict:
    return {
        "ts": 1_800_000_000 + n,
        "actor": f"actor-{n}",
        "scope": "write",
        "ip": "127.0.0.1",
        "req": f"req-{n}",
        "method": "GET",
        "path": f"/api/thing/{n}",
        "status": 200,
        "ms": 5,
        "key_id": "k1",
    }


def _fresh(name: str, anchor: str = "") -> tuple[Store, Path]:
    """A store with its own database, so the anchor lands in its own directory."""
    directory = TMP / name
    directory.mkdir(parents=True, exist_ok=True)
    config.AUDIT_ANCHOR = anchor
    config.AUDIT_ANCHOR_SECONDS = 30
    store = Store(str(directory / "sandbox.db"))
    store.audit_enabled = True
    return store, directory / "audit.anchor"


def _write(store: Store, count: int, offset: int = 0) -> None:
    for index in range(count):
        store.audit(_row(offset + index))
    store.flush_audit()


def _anchor_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8").strip().splitlines()[0])


def _rows(store: Store) -> list[dict]:
    cur = store._conn.execute("SELECT * FROM audit ORDER BY id ASC")
    return [dict(row) for row in cur.fetchall()]


def test_anchor_written() -> None:
    store, anchor = _fresh("basic")
    _write(store, 5)
    check("anchor file exists after the first flush", anchor.exists())
    data = _anchor_file(anchor)
    check("anchor is version 1 with id + hash",
          data.get("v") == 1 and isinstance(data.get("id"), int) and len(data["hash"]) == 64,
          json.dumps(data))
    newest = _rows(store)[-1]
    check("anchor points at the newest row", data["id"] == newest["id"] and data["hash"] == newest["hash"])
    if os.name == "posix":
        check("anchor file is owner-only",
              (anchor.stat().st_mode & 0o077) == 0, oct(anchor.stat().st_mode))
    else:
        check("owner-only mode is a POSIX promise (skipped on Windows)", True)
    check("no .tmp left behind", not anchor.with_name(anchor.name + ".tmp").exists())
    verdict = store.audit_verify()["anchor"]
    check("verify reports a matching anchor", verdict["state"] == "match", str(verdict))
    result = store.audit_verify()
    check("verify still answers the old keys",
          {"ok", "checked", "rows", "head"} <= set(result.keys()), str(sorted(result)))
    check("chain is ok on an untouched database", result["ok"] is True)
    store._conn.close()


def test_rate_limited() -> None:
    store, anchor = _fresh("ratelimit")
    _write(store, 5)
    first = _anchor_file(anchor)
    _write(store, 40, offset=5)
    second = _anchor_file(anchor)
    check("a second flush inside the window does not rewrite the anchor",
          first == second, f"{first['id']} -> {second['id']}")
    # The anchor now lags the table, and that is exactly what `trimmed` is not:
    # the row it names is still there, so it must still verify.
    check("a lagging anchor still matches", store.audit_verify()["anchor"]["state"] == "match")
    store._anchor_written_at = 0.0  # pretend the window elapsed
    store.flush_audit()
    store._maybe_anchor_locked()
    third = _anchor_file(anchor)
    check("after the window it moves to the newest row",
          third["id"] == _rows(store)[-1]["id"], f"{third['id']}")
    store._conn.close()


def test_head_tamper() -> None:
    store, anchor = _fresh("headtamper")
    _write(store, 5)
    newest = _rows(store)[-1]
    store._conn.execute("UPDATE audit SET path = '/api/evil' WHERE id = ?", (newest["id"],))
    store._conn.commit()
    result = store.audit_verify()
    check("editing a row breaks the chain", result["ok"] is False and "row hash" in result["reason"],
          str(result.get("reason")))
    # The anchor compares the stored hash, so a row edited *without* touching
    # `hash` is the chain's job, not the anchor's. Saying so keeps the two
    # verdicts honest instead of pretending either one sees everything.
    check("the anchor is not the tool for a field edit (chain is)",
          result["anchor"]["state"] == "match", str(result["anchor"]))
    store._conn.execute("UPDATE audit SET hash = ? WHERE id = ?", ("f" * 64, newest["id"]))
    store._conn.commit()
    check("editing the hash column is what the anchor catches",
          store.audit_verify()["anchor"]["state"] == "mismatch",
          str(store.audit_verify()["anchor"]))
    store._conn.close()


def test_full_rebuild() -> None:
    """The real case: the attacker fixes `prev` and `hash` too, so the chain is ok."""
    store, anchor = _fresh("rebuild")
    _write(store, 5)
    rows = _rows(store)
    prev = rows[0]["prev"] or "genesis"
    for row in rows:
        values = (
            int(row["ts"]), row["actor"], row["scope"], row["ip"], row["req"],
            row["method"], "/api/rewritten", int(row["status"]), int(row["ms"]),
        )
        digest = store._audit_hash(prev, values)
        store._conn.execute(
            "UPDATE audit SET path = ?, prev = ?, hash = ? WHERE id = ?",
            ("/api/rewritten", prev, digest, row["id"]),
        )
        prev = digest
    store._conn.commit()
    result = store.audit_verify()
    check("a rebuilt chain verifies as a chain", result["ok"] is True, str(result.get("reason")))
    check("but the anchor refuses to agree", result["anchor"]["state"] == "mismatch",
          str(result["anchor"]))
    # And a rebuilt chain that leaves the *old* head in place is not enough: the
    # anchored hash is gone, which is the whole point of the file.
    store._conn.close()


def test_missing_and_disabled() -> None:
    store, anchor = _fresh("missing")
    check("no anchor before the first flush", store.audit_verify()["anchor"]["state"] == "missing")
    _write(store, 2)
    anchor.unlink()
    check("a deleted anchor reads as missing, not as a crash",
          store.audit_verify()["anchor"]["state"] == "missing")
    store._conn.close()

    store, anchor = _fresh("disabled", anchor="off")
    _write(store, 3)
    check("SANDBOX_AUDIT_ANCHOR=off writes no file", not anchor.exists())
    check("and verify says it is off", store.audit_verify()["anchor"]["state"] == "disabled")
    store._conn.close()

    literal = TMP / "custom" / "where.json"
    store, _ = _fresh("custom", anchor=str(literal))
    _write(store, 2)
    check("a literal path is honoured", literal.exists())
    store._conn.close()


def test_trimmed_and_behind() -> None:
    store, anchor = _fresh("trimmed")
    config.AUDIT_LIMIT = 3
    _write(store, 200)
    ids = [row["id"] for row in _rows(store)]
    verdict = store.audit_verify()["anchor"]
    check("retention trimmed the table", len(ids) == 3, str(ids))
    check("an anchored row dropped by retention reads as trimmed",
          verdict["state"] == "trimmed", str(verdict))
    store._conn.close()

    store, anchor = _fresh("behind")
    _write(store, 3)
    anchor.write_text(json.dumps({"v": 1, "ts": 1, "id": 999, "hash": "0" * 64}) + "\n",
                      encoding="utf-8")
    verdict = store.audit_verify()["anchor"]
    check("an anchor newer than the table reads as behind",
          verdict["state"] == "behind", str(verdict))
    store._conn.close()


def test_restart_and_broken_disk() -> None:
    store, anchor = _fresh("restart")
    _write(store, 4)
    _anchor_file(anchor)  # exists and parses before the restart
    store._conn.close()
    again = Store(str(TMP / "restart" / "sandbox.db"))
    check("a restart keeps verifying against the same anchor",
          again.audit_verify()["anchor"]["state"] == "match", str(again.audit_verify()["anchor"]))
    again._conn.close()

    broken, _ = _fresh("brokendisk")
    broken._anchor_path = str(TMP / "brokendisk")  # a directory: open() must fail
    _write(broken, 2)
    check("a broken anchor path is counted, never raised",
          broken._anchor_errors >= 1 and broken.audit_verify()["anchor"]["state"] == "missing",
          str(broken.audit_verify()["anchor"]))
    broken._conn.close()


def test_unreadable_anchor() -> None:
    store, anchor = _fresh("garbage")
    _write(store, 2)
    anchor.write_text("not json at all\n", encoding="utf-8")
    verdict = store.audit_verify()["anchor"]
    check("a corrupted anchor reads as missing with a reason",
          verdict["state"] == "missing" and verdict.get("error") == "unreadable", str(verdict))
    store._conn.close()


def test_state_for_console() -> None:
    """1.9.14: `audit_anchor_state()` is what the console reads.

    The audit panel opens often, a 20k-row chain walk does not. So the endpoint
    behind the panel reads the file and compares two indexed rows — and it still
    has to reach the same conclusion as the expensive verify.
    """
    store, _anchor = _fresh("console")
    _write(store, 3)
    state = store.audit_anchor_state()
    check("the console state carries the file fields and the verdict",
          {"enabled", "path", "interval", "errors", "present", "state", "id", "hash"} <= set(state),
          str(sorted(state)))
    check("... and it agrees with the verify payload",
          state["state"] == store.audit_verify()["anchor"]["state"] == "match", state["state"])

    # Rewriting the newest hash is the case the chain cannot see (the rebuild
    # recomputes everything) and the anchor must: that is the whole point.
    with store._lock:
        newest = store._conn.execute("SELECT MAX(id) AS m FROM audit").fetchone()["m"]
        store._conn.execute("UPDATE audit SET hash = ? WHERE id = ?", ("0" * 64, newest))
        store._conn.commit()
    state = store.audit_anchor_state()
    check("a rewritten head reads as mismatch without a chain walk",
          state["state"] == "mismatch", str(state.get("state")))
    check("... and the verify payload agrees",
          store.audit_verify()["anchor"]["state"] == "mismatch", "verify disagreed")
    store._conn.close()

    fresh, fresh_anchor = _fresh("consolestale")
    _write(fresh, 2)
    state = fresh.audit_anchor_state()
    check("a just-written anchor is not stale",
          state.get("stale") is False and state.get("age", 999) < 60, str(state.get("age")))
    data = json.loads(fresh_anchor.read_text(encoding="utf-8"))
    data["ts"] = int(time.time()) - 3600
    fresh_anchor.write_text(json.dumps(data) + "\n", encoding="utf-8")
    state = fresh.audit_anchor_state()
    check("an hour-old anchor still matches, but reads as stale",
          state["state"] == "match" and state.get("stale") is True, str(state)[:220])
    check("... and it reports the age it measured",
          state.get("age", 0) >= 3600, str(state.get("age")))
    fresh._conn.close()

    off, _ = _fresh("consoleoff", anchor="off")
    _write(off, 2)
    check("a disabled anchor still answers, with state=disabled",
          off.audit_anchor_state()["state"] == "disabled", str(off.audit_anchor_state()))
    off._conn.close()


def main() -> None:
    config.AUDIT_LIMIT = 20000
    test_anchor_written()
    test_rate_limited()
    test_head_tamper()
    test_full_rebuild()
    test_missing_and_disabled()
    test_trimmed_and_behind()
    test_restart_and_broken_disk()
    test_unreadable_anchor()
    test_state_for_console()
    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
