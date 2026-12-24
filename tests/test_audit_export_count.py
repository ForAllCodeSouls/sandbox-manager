#!/usr/bin/env python3
"""1.9.49: an export says how much of the trail it actually wrote.

`/api/audit/export` streams, so the row count cannot be appended when the body
ends -- and until now nothing said the file had been cut at `limit`. A CSV of
50,000 rows out of 84,120 looked exactly like a complete one: the file simply
stopped. The count is now worked out before the stream starts (same WHERE clause,
`audit_count`) and sent as `x-audit-total` / `x-audit-limit`, with the same two
numbers in the JSON shape.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-export-count-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402
from app import sandbox as sandbox_mod  # noqa: E402


def _row(n: int, actor: str, status: int = 200) -> dict:
    return {"ts": 1_800_000_000 + n, "actor": actor, "scope": "read", "ip": "127.0.0.1",
            "req": "req-%d" % n, "method": "GET", "path": "/api/sandboxes", "status": status,
            "ms": 2, "key_id": None}


def main() -> None:
    build_engine()
    store = sandbox_mod.manager._store
    store.audit_enabled = True
    # Every export call is itself audited, so a count over the whole trail moves
    # under the test's feet. Everything below is filtered to "ci-bot", which the
    # export requests (bootstrap) never match.
    for i in range(4):
        store.audit(_row(i, "ci-bot", status=404 if i == 3 else 200))
    store.audit(_row(9, "ops"))
    store.flush_audit()

    api = TestClient(app)

    capped = api.get("/api/audit/export", headers=AUTH,
                     params={"format": "csv", "limit": 2, "actor": "ci-bot"})
    body = [ln for ln in capped.text.splitlines() if ln.strip()]
    check("a capped export still answers 200", capped.status_code == 200, capped.text[:200])
    check("...and holds the header plus exactly the cap", len(body) == 3, len(body))
    check("...and admits the cap it applied",
          capped.headers.get("x-audit-limit") == "2", dict(capped.headers))
    check("...and how many rows matched",
          capped.headers.get("x-audit-total") == "4", dict(capped.headers))

    full = api.get("/api/audit/export", headers=AUTH,
                   params={"format": "csv", "actor": "ci-bot"})
    rows = [ln for ln in full.text.splitlines() if ln.strip()]
    check("an uncapped export says 4 as well", full.headers.get("x-audit-total") == "4",
          dict(full.headers))
    check("...and the file really has 4 data rows", len(rows) == 5, len(rows))
    check("...with the header untouched",
          rows[0] == "id,ts,actor,scope,ip,req,method,path,status,ms", rows[0])

    one = api.get("/api/audit/export", headers=AUTH,
                  params={"format": "csv", "actor": "ops"})
    check("a filtered export counts only the filtered rows",
          one.headers.get("x-audit-total") == "1", dict(one.headers))

    nf = api.get("/api/audit/export", headers=AUTH,
                 params={"format": "csv", "status": "404", "actor": "ci-bot"})
    check("...and so does a status filter", nf.headers.get("x-audit-total") == "1",
          dict(nf.headers))

    as_json = api.get("/api/audit/export", headers=AUTH,
                      params={"format": "json", "limit": 2, "actor": "ci-bot"}).json()
    check("the JSON shape carries the same two numbers",
          as_json.get("total") == 4 and as_json.get("limit") == 2, as_json.get("total"))
    check("...next to the count it actually returned",
          as_json.get("count") == 2 == len(as_json.get("items") or []), as_json.get("count"))

    bad = api.get("/api/audit/export", headers=AUTH, params={"format": "csv", "status": "abc"})
    check("a bad filter is still a 400 before anything streams", bad.status_code == 400,
          bad.status_code)

    zero = api.get("/api/audit/export", headers=AUTH, params={"format": "csv", "limit": 0})
    check("limit 0 is refused by the schema, not silently ignored", zero.status_code == 422,
          zero.status_code)

    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    check("the console reads both headers",
          'res.headers.get("x-audit-total")' in js and 'res.headers.get("x-audit-limit")' in js)
    check("...warns in amber when the cap cut the tail off",
          '" 条；缩小时间范围可以导全"' in js and ', "warn")' in js)
    check("...and says the count when it did not", '"已导出 " + fmtCount(total)' in js)
    check("...holding the button while it downloads",
          'await withBusy(btn, "导出中…"' in js)
    check("...and passing the button, not the click event",
          '$("btnAuditCsv").onclick = () => exportAuditCsv($("btnAuditCsv"));' in js)
    check("counts are grouped for reading", "function fmtCount(n)" in js)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
