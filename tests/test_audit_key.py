#!/usr/bin/env python3
"""1.9.50: a label is not an identity -- filter the trail by `key_id`.

Two keys may both be called `ci-bot`: one revoked last week, one issued yesterday.
`/api/audit?actor=ci-bot` answers for both at once, and 1.9.47's "记录" door sent
exactly that label -- so clicking one key's history showed another key's calls,
with nothing on screen saying so. `/api/usage` was already grouped by `key_id`;
the trail was the last reader that could only be asked by name.

These checks pin the difference at every layer that has to agree: the shared
`_audit_filter`, the three readers built on it (`audit_tail`, `audit_count`,
`audit_range`, `audit_iter`), both HTTP endpoints, and the console's own wiring.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-audit-key-"))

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


def main() -> None:
    build_engine()
    store = sandbox_mod.manager._store
    store.audit_enabled = True
    # Two different keys, one label. Then a third caller with no key at all.
    store.audit(_row(1, "ci-bot", OLD))
    store.audit(_row(2, "ci-bot", OLD, status=404))
    store.audit(_row(3, "ci-bot", NEW))
    store.audit(_row(4, "ci-bot", NEW))
    store.audit(_row(5, "ci-bot", NEW))
    store.audit(_row(6, "anonymous", None))
    store.flush_audit()

    # --- the store floor: four readers, one WHERE clause --------------------
    def rows(**kw):
        return [r["id"] for r in store.audit_tail(100, **kw)]

    check("by label, both keys answer together", len(rows(actor="ci-bot")) == 5,
          rows(actor="ci-bot"))
    check("by key, only that key's rows", len(rows(actor="ci-bot", key=OLD)) == 2,
          rows(actor="ci-bot", key=OLD))
    check("...and the newer key is its own set",
          len(rows(key=NEW)) == 3, rows(key=NEW))
    check("...with no key at all the two are distinguishable",
          len(rows(key=OLD)) + len(rows(key=NEW)) == 5, (len(rows(key=OLD)), len(rows(key=NEW))))
    check("a key that never called is an empty set, not an error",
          rows(key="does-not-exist") == [], rows(key="does-not-exist"))
    check("count agrees with tail", store.audit_count(actor="ci-bot", key=OLD) == 2,
          store.audit_count(actor="ci-bot", key=OLD))
    check("...and a key plus a status narrows twice",
          store.audit_count(actor="ci-bot", key=OLD, status="404") == 1,
          store.audit_count(actor="ci-bot", key=OLD, status="404"))
    check("the JSON export reader agrees",
          len(store.audit_range(actor="ci-bot", key=NEW, limit=100)) == 3,
          len(store.audit_range(actor="ci-bot", key=NEW, limit=100)))
    check("the CSV streamer agrees",
          len(list(store.audit_iter(actor="ci-bot", key=OLD))) == 2,
          len(list(store.audit_iter(actor="ci-bot", key=OLD))))

    # --- the two endpoints ---------------------------------------------------
    api = TestClient(app)

    page = api.get("/api/audit", headers=AUTH,
                   params={"actor": "ci-bot", "key": OLD}).json()
    check("/api/audit honours key=", page["total"] == 2 and len(page["items"]) == 2,
          (page.get("total"), len(page.get("items") or [])))
    check("...and every row it returned really is that key",
          {r["key_id"] for r in page["items"]} == {OLD}, [r["key_id"] for r in page["items"]])
    check("...while the label alone still shows both keys",
          api.get("/api/audit", headers=AUTH, params={"actor": "ci-bot"}).json()["total"] == 5)

    exported = api.get("/api/audit/export", headers=AUTH,
                       params={"format": "csv", "actor": "ci-bot", "key": NEW})
    body = [ln for ln in exported.text.splitlines() if ln.strip()]
    check("the export counts by key too", exported.headers.get("x-audit-total") == "3",
          dict(exported.headers))
    check("...and writes only that key's rows", len(body) == 4, len(body))

    as_json = api.get("/api/audit/export", headers=AUTH,
                      params={"format": "json", "actor": "ci-bot", "key": OLD}).json()
    check("the JSON export carries the same set",
          as_json["total"] == 2 and {r["key_id"] for r in as_json["items"]} == {OLD},
          as_json.get("total"))

    long_key = api.get("/api/audit", headers=AUTH, params={"key": "k" * 200})
    check("an over-long key id is refused, not silently truncated", long_key.status_code == 422,
          long_key.status_code)

    usage = api.get("/api/usage", headers=AUTH).json()
    ids = {item["key_id"] for item in usage["items"] if item["key_id"]}
    check("usage still reports the two keys apart", {OLD, NEW} <= ids, ids)

    # --- the console's wiring ------------------------------------------------
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("the console sends key= with the other filters",
          'parts.push("key=" + encodeURIComponent(auditView.key))' in js)
    check("the keyed filter never doubles as a label filter",
          "auditView.actor = auditView.key ? \"\" : typed;" in js)
    check("typing over the box drops the invisible key",
          'if (auditView.key && typed !== auditView.keyLabel) setAuditKey("", "");' in js)
    check("a key row's 记录 opens that key, not that label",
          "auditForActor(row.label, row.id)" in js)
    check("the usage row opens the key it was grouped by",
          "auditForActor(row.label, row.key_id)" in js)
    check("an audit row narrows by its own key_id", "auditNarrow(row.actor, row.key_id)" in js)
    check("the panel names the keyed filter in its own words",
          'names.push("密钥 " + auditView.keyLabel)' in js)
    check("clearing filters drops the key too",
          'setAuditKey("", "");' in js.split("function clearAuditFilters")[1][:400])
    check("there is a chip for it, with a way out",
          'id="auditKeyPin"' in html and 'id="btnAuditKeyClear"' in html)
    check("...and the chip starts hidden", 'id="auditKeyPin" hidden' in html)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
