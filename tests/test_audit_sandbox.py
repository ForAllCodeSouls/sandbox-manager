#!/usr/bin/env python3
"""Which box an audit path names: the answer travels with the row.

    python3 tests/test_audit_sandbox.py

1.9.41 taught the console to turn `/api/sandboxes/<id>/...` into a door, but it
resolved that id against the list *the tab* had loaded. That list is a poll
behind: a box created from the CLI a minute ago was not in it yet (its own rows
looked like orphans), and a box deleted a minute ago still was (its rows offered
a door onto nothing). 1.9.44 puts the answer on the row, read from the database
at request time, so `sandbox: null` genuinely means "gone".

Runs against the in-process app with the fake engine; no docker, no browser.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-audit-box-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402
from app import sandbox as sandbox_mod  # noqa: E402


def _audit(api: TestClient, sid: str, **params) -> dict:
    query = {"limit": 200}
    query.update({k: v for k, v in params.items() if v is not None})
    res = api.get("/api/audit", headers=AUTH, params=query)
    check("audit answers 200", res.status_code == 200, res.text[:300])
    return res.json()


def _row_naming(payload: dict, path_prefix: str) -> dict:
    hits = [r for r in payload.get("items") or [] if str(r.get("path", "")).startswith(path_prefix)]
    check("the trail kept a row for " + path_prefix, bool(hits), str(payload)[:300])
    return hits[0]


def main() -> None:
    build_engine()
    sandbox_mod.manager._store.audit_enabled = True
    api = TestClient(app)

    try:
        made = api.post("/api/sandboxes", headers=AUTH,
                        json={"name": "named-box", "ttl_seconds": 900})
    except OSError as exc:  # [WinError 1314] on Windows without symlink privilege
        print(f"skipped: cannot build a sandbox here ({exc})")
        return
    check("a sandbox can be created", made.status_code == 201, made.text[:300])
    sid = made.json()["id"]
    sname = made.json()["name"]

    browsed = api.get(f"/api/sandboxes/{sid}/profile", headers=AUTH)
    check("its profile can be read", browsed.status_code == 200, browsed.text[:300])

    payload = _audit(api, sid, req=None)
    row = _row_naming(payload, f"/api/sandboxes/{sid}/profile")
    check("that row names the box it was about", isinstance(row.get("sandbox"), dict), str(row)[:300])
    check("...with its id", row["sandbox"].get("id") == sid, str(row.get("sandbox")))
    check("...and its name", row["sandbox"].get("name") == sname, str(row.get("sandbox")))

    plain = [r for r in payload["items"] if r.get("path") == "/api/sandboxes"]
    check("a path that names no box carries sandbox: null",
          bool(plain) and plain[0].get("sandbox") is None, str(plain[:1])[:300])
    check("every row carries the key, so the console never reads undefined",
          all("sandbox" in r for r in payload["items"]),
          str([r.get("path") for r in payload["items"] if "sandbox" not in r]))

    # Dashes are optional everywhere else in this app (`sidKey()` folds them), so
    # a row written by something that stripped them must still find its box.
    sandbox_mod.manager.store.audit({
        "ts": 1_800_000_000, "actor": "ci-bot", "scope": "read", "ip": "127.0.0.1",
        "req": "req-nodash", "method": "GET",
        "path": "/api/sandboxes/" + sid.replace("-", "") + "/files", "status": 200, "ms": 3,
        "key_id": "k1",
    })
    sandbox_mod.manager.store.flush_audit()
    nodash = _audit(api, sid, req="req-nodash")
    check("a dashless id in a path still finds the box",
          (nodash["items"][0].get("sandbox") or {}).get("id") == sid,
          str(nodash["items"][:1])[:300])

    # The exports answer the same question: JSON carries the field, CSV does not
    # grow a column (its header is a contract operators' scripts parse).
    exported = api.get("/api/audit/export", headers=AUTH,
                       params={"format": "json", "req": "req-nodash"})
    check("the JSON export is labelled too", exported.status_code == 200, exported.text[:300])
    check("...with the same box",
          (exported.json()["items"][0].get("sandbox") or {}).get("id") == sid,
          exported.text[:300])
    csv_body = api.get("/api/audit/export", headers=AUTH,
                       params={"format": "csv", "req": "req-nodash"}).text
    header = csv_body.splitlines()[0]
    check("the CSV export keeps its exact columns",
          header == "id,ts,actor,scope,ip,req,method,path,status,ms", header)

    # A box that is gone must say so. History outlives the box; the console needs
    # a way to tell "no longer here" from "not in my list yet".
    killed = api.delete(f"/api/sandboxes/{sid}", headers=AUTH)
    check("the sandbox can be deleted", killed.status_code in (200, 202, 204), killed.text[:300])
    after = _audit(api, sid, req="req-nodash")
    check("after the delete the same row says sandbox: null",
          after["items"][0].get("sandbox") is None, str(after["items"][:1])[:300])

    # And the console has to prefer the row's answer over its own stale list.
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    check("the console falls back to the row when its list has no entry",
          "function auditBox(row)" in js and "const named = row && row.sandbox;" in js)
    check("...and the row renderer uses it", "const box = auditBox(row);" in js)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
