#!/usr/bin/env python3
"""1.9.70: 「这把 key 调了多少」 must be answerable by asking for that key.

The keys panel's 「用量」 door lands on the usage pane, and the usage pane could
only be narrowed by the time window: the numbers were always for *every* key, so
"how much has this one been calling" was a question you answered by reading one
row out of a table. `/api/audit` has taken `key` since 1.9.50; `/api/usage` had
not, so the two panes disagreed about what a filter means.

These checks pin the pair at every layer that has to agree: `usage_by_key`, the
HTTP endpoint, and the console's own wiring (which conditions it sends and which
ones it names out loud).
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-usage-filter-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402
from app import sandbox as sandbox_mod  # noqa: E402

OLD = "11111111-1111-1111-1111-111111111111"
NEW = "22222222-2222-2222-2222-222222222222"


def _row(n: int, actor: str, key_id, status: int = 200) -> dict:
    return {"ts": 1_800_000_000 + n, "actor": actor, "scope": "read", "ip": "127.0.0.1",
            "req": "req-%d" % n, "method": "GET", "path": "/api/sandboxes", "status": status,
            "ms": 2, "key_id": key_id}


def _by_key(payload: dict) -> dict:
    """The payload's rows as {key_id or actor: calls}."""
    out = {}
    for item in payload.get("items") or []:
        name = item.get("key_id") or ("actor:" + str(item.get("actor")))
        out[name] = out.get(name, 0) + (item.get("calls") or 0)
    return out


def main() -> None:
    build_engine()
    store = sandbox_mod.manager._store
    store.audit_enabled = True
    # Two keys sharing one label, a second label on its own key, and no key at all.
    store.audit(_row(1, "ci-bot", OLD))
    store.audit(_row(2, "ci-bot", OLD, status=404))
    store.audit(_row(3, "ci-bot", NEW))
    store.audit(_row(4, "deploy", NEW))
    store.audit(_row(5, "deploy", NEW))
    store.audit(_row(6, "anonymous", None))
    store.flush_audit()

    # --- the store floor ------------------------------------------------------
    everything = store.usage_by_key()
    check("without a filter every caller is counted", len(everything["items"]) == 4,
          _by_key(everything))
    old_only = _by_key(store.usage_by_key(key=OLD))
    check("a pinned key reports only that key", old_only == {OLD: 2}, old_only)
    new_only = _by_key(store.usage_by_key(key=NEW))
    check("...and the newer key is its own set", new_only == {NEW: 3}, new_only)
    labelled = _by_key(store.usage_by_key(actor="ci-bot"))
    check("a label answers for both keys that share it", labelled == {OLD: 2, NEW: 1}, labelled)
    check("the key wins when both are given (one key, not a label plus a key)",
          _by_key(store.usage_by_key(actor="deploy", key=OLD)) == {OLD: 2},
          _by_key(store.usage_by_key(actor="deploy", key=OLD)))
    check("a key that never called is an empty answer, not every caller",
          store.usage_by_key(key="does-not-exist")["items"] == [],
          store.usage_by_key(key="does-not-exist")["items"])
    check("the bars are narrowed with the table, never instead of it",
          sum(d["calls"] for d in store.usage_by_key(key=NEW)["days"]) == 3,
          store.usage_by_key(key=NEW)["days"])
    check("totals follow the filter too",
          store.usage_by_key(key=OLD)["totals"]["calls"] == 2,
          store.usage_by_key(key=OLD)["totals"])
    check("the window and the key narrow together",
          store.usage_by_key(since=1_800_000_004, key=NEW)["totals"]["calls"] == 2,
          store.usage_by_key(since=1_800_000_004, key=NEW)["totals"])

    # --- the endpoint ---------------------------------------------------------
    api = TestClient(app)
    page = api.get("/api/usage", headers=AUTH, params={"key": OLD}).json()
    check("/api/usage honours key=", _by_key(page) == {OLD: 2}, _by_key(page))
    check("...and says which conditions it applied",
          page.get("filters", {}).get("key") == OLD, page.get("filters"))
    # 1.9.71: the pane prints "from <when> to now", so the window it was handed
    # has to come back with the answer -- a total without its start time is a
    # number you cannot act on.
    windowed = api.get("/api/usage", headers=AUTH,
                       params={"key": NEW, "since": 1_800_000_004}).json()
    check("...and the window it was given",
          windowed.get("since") == 1_800_000_004 and windowed.get("until") is None,
          {"since": windowed.get("since"), "until": windowed.get("until")})
    check("...narrowing the numbers as well",
          windowed["totals"]["calls"] == 2, windowed["totals"])
    check("...an actor filter comes back as one", 
          _by_key(api.get("/api/usage", headers=AUTH, params={"actor": "ci-bot"}).json())
          == {OLD: 2, NEW: 1})
    # The endpoint calls above are themselves audited, so this is a floor, not an
    # equality: everyone means "at least the four callers the test wrote".
    check("no filter still means everyone",
          len(api.get("/api/usage", headers=AUTH).json()["items"]) >= 4)
    check("a nonsense window is still refused before any grouping",
          api.get("/api/usage", headers=AUTH,
                  params={"since": 10, "until": 5}).status_code == 400)

    # --- the console's wiring -------------------------------------------------
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    check("the usage request carries the key",
          'if (auditView.key) parts.push("key=" + encodeURIComponent(auditView.key));' in js)
    check("...and the label only when there is no key",
          'else if (auditView.actor) parts.push("actor=" + encodeURIComponent(auditView.actor));'
          in js.split("function usageWindow()")[1][:600])
    check("row-only conditions are never sent to the totals",
          "auditView.status" not in js.split("function usageWindow()")[1][:800])
    check("the panel names the key in both panes",
          js.split("function auditInForce()")[1][:600].count('names.push("密钥 "') == 1)
    check("...but keeps the row-only names out of the totals pane",
          'if (auditView.mode !== "usage") {' in js.split("function auditInForce()")[1][:600])
    check("switching panes re-reads the boxes",
          "readAuditFilters();\n    if (usage) loadUsage(); else loadAudit();" in js)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
