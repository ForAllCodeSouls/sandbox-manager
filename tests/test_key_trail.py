#!/usr/bin/env python3
"""1.9.47: a key's label is the same word in both panels.

The console now offers one jump -- from the key panel or the usage table to the
trail filtered by that key. It works only because of an invariant nobody had
written down: `/api/usage` shows a key under its label, and the trail stores
that same label as `actor`. If the two ever disagree the button opens an empty
panel, which reads as "this key has done nothing" instead of "you asked the
wrong question".

So this file seeds one key, calls, and asks both endpoints the same question.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-key-trail-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402
from app import sandbox as sandbox_mod  # noqa: E402


def _row(req: str, actor: str, key_id: str | None, status: int = 200) -> dict:
    return {"ts": 1_800_000_000, "actor": actor, "scope": "read", "ip": "127.0.0.1",
            "req": req, "method": "GET", "path": "/api/sandboxes", "status": status,
            "ms": 3, "key_id": key_id}


def main() -> None:
    build_engine()
    store = sandbox_mod.manager._store
    store.audit_enabled = True
    api = TestClient(app)

    minted = api.post("/api/keys", headers=AUTH, json={"label": "nb-trail", "scope": "read"})
    body = minted.json() if minted.status_code == 201 else {}
    check("a new key hands back the label the jump will filter by",
          minted.status_code == 201 and body.get("label") == "nb-trail", minted.text[:200])
    key_id = body.get("id", "")

    # Two calls by that key, one by a caller with no key at all. The no-key row is
    # the case the usage table reports as source="actor": it must still have a
    # label, because `anonymous` is a perfectly good audit filter.
    store.audit(_row("req-1", "nb-trail", key_id))
    store.audit(_row("req-2", "nb-trail", key_id, status=404))
    store.audit(_row("req-3", "anonymous", None))
    store.flush_audit()

    trail = api.get("/api/audit", headers=AUTH, params={"actor": "nb-trail", "limit": 200})
    check("the trail answers the label the panel would send", trail.status_code == 200,
          trail.text[:200])
    items = trail.json()["items"]
    check("...with exactly that key's calls", len(items) == 2, len(items))
    check("...and nobody else's", all(r["actor"] == "nb-trail" for r in items),
          [r["actor"] for r in items])
    check("...page and total agree", trail.json()["total"] == 2, trail.json()["total"])

    partial = api.get("/api/audit", headers=AUTH, params={"actor": "nb", "limit": 200}).json()
    check("a prefix is not a match -- the whole label has to be sent",
          partial["items"] == [] and partial["total"] == 0, partial["total"])

    usage = api.get("/api/usage", headers=AUTH).json()
    by_label = {row["label"]: row for row in usage.get("items", [])}
    check("the usage table names the same key by the same word", "nb-trail" in by_label,
          sorted(by_label))
    check("...and counts the calls the trail just showed", by_label["nb-trail"]["calls"] == 2,
          by_label.get("nb-trail", {}).get("calls"))
    check("a caller without a key is still listed, under its actor",
          by_label.get("anonymous", {}).get("source") == "actor",
          by_label.get("anonymous"))

    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    check("there is one jump and both panels call it",
          # 1.9.50: the jump now carries the key id as well as the label.
          "function auditForActor(label, keyId)" in js
          and "auditForActor(row.label, row.id)" in js
          and "auditForActor(row.label, row.key_id)" in js)
    check("the jump leaves the audit tab, not the key dialog, on screen",
          'close("ovKeys");' in js and "openAudit();" in js)
    check("the key panel offers it on every row, bootstrap included",
          js.index("auditForActor(row.label, row.id)") < js.index('if (!row.bootstrap) {')
          if "auditForActor(row.label, row.id)" in js else False)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
