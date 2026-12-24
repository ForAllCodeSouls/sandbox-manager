#!/usr/bin/env python3
"""1.9.46: an exact status code is a filter, not just a class.

`status_bounds()` has always turned "404" into 404..404 and the panel's routes
have always taken `status=`, but the console only ever offered 2xx/4xx/5xx, so
"which 404s" could not be asked. This pins the behaviour down before the chip
starts sending it -- including the export, which shares the same filter.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-audit-code-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402
from app import sandbox as sandbox_mod  # noqa: E402
from app.store import status_bounds  # noqa: E402


def _row(n: int, status: int, method: str = "GET", path: str = "/api/x") -> dict:
    return {"ts": 1_800_000_000 + n, "actor": "ci-bot", "scope": "read", "ip": "127.0.0.1",
            "req": "%032d" % n, "method": method, "path": path, "status": status, "ms": 2,
            "key_id": "k1"}


def main() -> None:
    check("an exact code is a one-code range", status_bounds("404") == (404, 404))
    check("...and a class still spans its hundred", status_bounds(" 4XX ") == (400, 499))
    try:
        status_bounds("abc")
    except ValueError as exc:
        check("anything else is refused, with words a human can read", "status must be" in str(exc),
              str(exc))
    else:
        check("anything else is refused, with words a human can read", False, "no ValueError")

    build_engine()
    store = sandbox_mod.manager._store
    store.audit_enabled = True
    # 403 has to be *excluded* by `status=404`: a "contains 4" match would keep it,
    # so the seed has one of those, two of the target and one of a neighbour.
    seed = [("req-ok", 200), ("req-403", 403), ("req-404a", 404),
            ("req-404b", 404), ("req-boom", 500)]
    for index, (req, code) in enumerate(seed):
        row = _row(index, code, method="POST" if index % 2 else "GET")
        row["req"] = req
        store.audit(row)
    store.flush_audit()

    check("the store counts only the exact code", store.audit_count(status="404") == 2,
          store.audit_count(status="404"))
    check("...and the class still counts the whole hundred",
          store.audit_count(status="4xx") == 3, store.audit_count(status="4xx"))

    api = TestClient(app)
    listed = api.get("/api/audit", headers=AUTH, params={"status": "404", "limit": 200})
    check("the panel route answers 200 for an exact code", listed.status_code == 200,
          listed.text[:300])
    items = listed.json()["items"]
    check("every row it returns is that code", items and all(r["status"] == 404 for r in items),
          [r["status"] for r in items])
    check("...and nothing else is", len(items) == 2, len(items))
    check("the total agrees with the page", listed.json()["total"] == 2, listed.json()["total"])

    combined = api.get("/api/audit", headers=AUTH,
                       params={"status": "404", "method": "POST", "limit": 200}).json()
    check("an exact code stacks with the verb", [r["status"] for r in combined["items"]] == [404]
          and combined["items"][0]["method"] == "POST", combined["items"][:2])

    refused = api.get("/api/audit", headers=AUTH, params={"status": "abc"})
    check("a nonsense code is a 400, not a stack trace", refused.status_code == 400,
          refused.text[:300])
    check("...that says what was expected", "status must be" in refused.text, refused.text[:300])

    exported = api.get("/api/audit/export", headers=AUTH,
                       params={"format": "json", "status": "404"})
    check("the JSON export honours the exact code",
          [r["status"] for r in exported.json()["items"]] == [404, 404],
          [r["status"] for r in exported.json()["items"]])
    csv_body = api.get("/api/audit/export", headers=AUTH,
                       params={"format": "csv", "status": "404"}).text
    lines = [ln for ln in csv_body.splitlines() if ln.strip()]
    check("...and so does the CSV (header + two rows)", len(lines) == 3, len(lines))
    check("...with the header left alone",
          lines[0] == "id,ts,actor,scope,ip,req,method,path,status,ms", lines[0])

    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    check("the console's chip sends the exact code",
          'el("button", "state-tag audit-status " + auditTone(row.status), code)' in js)
    check("...through the one status control", "function pinAuditCode(code)" in js)
    check("...and a picked class lets the code go", 'pinAuditCode("");' in js)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
