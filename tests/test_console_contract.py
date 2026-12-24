#!/usr/bin/env python3
"""Contract test: every `item.<field>` the console reads must exist in the API.

    python3 tests/test_console_contract.py

This exists because of a field that *didn't*: 1.9.2's "存活" delta row read
`item.ttl`, `GET /api/sandboxes` only ever sends `ttl_remaining`, `Number(undefined)`
became NaN, and the row cheerfully reported "持平" forever. The offline harness
never caught it because the mock invented a `ttl` key. A screenshot cannot prove
a field exists; this test reads the real payload from the real endpoint.

It runs against the in-process app with the fake engine, so no docker needed —
but creating a sandbox does need symlink privilege, which a plain Windows user
does not have. There it skips with an explicit message instead of failing; CI is
Linux, so the gate is real where it matters.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-contract-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402

JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")

# Fields the console reads that the sandbox record legitimately does not carry.
# Each one needs a reason, because this list is exactly where the next `item.ttl`
# would hide. It is empty today on purpose: the first draft held `note` "because
# it is only merged in client-side" — the payload does carry `note`, so the
# allow-list was itself the bug, and the hygiene check below caught it.
NOT_IN_RECORD: dict[str, str] = {}


def main() -> None:
    build_engine()
    api = TestClient(app)

    try:
        made = api.post("/api/sandboxes", headers=AUTH,
                        json={"name": "contract", "ttl_seconds": 900})
    except OSError as exc:  # [WinError 1314] on Windows without symlink privilege
        print(f"skipped: cannot build a sandbox here ({exc})")
        return
    check("contract: a sandbox can be created", made.status_code == 201, made.text[:300])

    listed = api.get("/api/sandboxes", headers=AUTH)
    check("contract: list answers 200", listed.status_code == 200, listed.text[:300])
    body = listed.json()
    items = body if isinstance(body, list) else (body.get("items") or [])
    check("contract: the list has the new sandbox", len(items) == 1, str(body)[:300])
    record = items[0]
    keys = set(record.keys())

    used = sorted(set(re.findall(r"\bitem\.([A-Za-z_][A-Za-z0-9_]*)", JS)))
    check("contract: the console reads some fields", len(used) >= 8, str(used))

    missing = [f for f in used if f not in keys and f not in NOT_IN_RECORD]
    check("contract: every item.<field> in app.js exists in the payload", not missing,
          "missing from /api/sandboxes: " + ", ".join(missing)
          + f" | payload keys: {sorted(keys)}")

    # The opposite direction is not an error — the console is allowed to ignore
    # fields — but it is worth printing so the next reader knows what is unused.
    unused = sorted(keys - set(used) - {"id"})
    print(f"  note: payload fields the console never reads: {unused or 'none'}")

    # Pin the specific pair that caused 1.9.2's silent "持平": the record carries
    # time left, never a TTL, and app.js must be reading the former.
    check("contract: the record carries ttl_remaining (time left)", "ttl_remaining" in keys,
          str(sorted(keys)))
    check("contract: the record does not pretend to carry ttl", "ttl" not in keys,
          str(sorted(keys)))
    check("contract: app.js compares against ttl_remaining, not ttl",
          "item.ttl_remaining" in JS and "Number(item.ttl)" not in JS)

    # 1.9.17: the busy chip needs a boolean on every row, and it must be *false*
    # here — this sandbox is not running anything. A field that only ever appears
    # when true would silently drop the chip for the twelve other cards.
    check("contract: every row carries a boolean `busy`",
          all(isinstance(item.get("busy"), bool) for item in items),
          str([item.get("busy") for item in items]))
    check("contract: an idle sandbox is not busy",
          record.get("busy") is False, str(record.get("busy")))
    # 1.9.19: the chip reads `busy_since` to print "执行中 3 分钟". Both extra
    # fields must be present-and-null on an idle row: `undefined` would make the
    # console print "执行中 NaN".
    check("contract: `busy_kind` and `busy_since` are null on an idle row",
          "busy_kind" in record and record.get("busy_kind") is None and
          "busy_since" in record and record.get("busy_since") is None,
          str({k: record.get(k, "<missing>") for k in ("busy", "busy_kind", "busy_since")}))
    check("contract: every row carries both keys",
          all("busy_kind" in item and "busy_since" in item for item in items))

    # 1.9.5: the same class of bug, second payload. The profile sheet reads
    # `data.<field>` from `/api/sandboxes/{id}/profile`; scan only that function's
    # body, because `data.` means something else in every other renderer.
    body = JS.split("function renderProfile(", 1)[1].split("\n  }", 1)[0]
    data_used = sorted(set(re.findall(r"\bdata\.([A-Za-z_][A-Za-z0-9_]*)", body)))
    prof = api.get(f"/api/sandboxes/{record['id']}/profile", headers=AUTH)
    check("contract: profile answers for the live sandbox", prof.status_code == 200, prof.text[:300])
    prof_keys = set(prof.json().keys())
    prof_missing = [f for f in data_used if f not in prof_keys]
    check("contract: every data.<field> in renderProfile exists in /profile",
          not prof_missing,
          "missing from /profile: " + ", ".join(prof_missing) + f" | payload keys: {sorted(prof_keys)}")

    # "rebuild it?" is only answerable with the current condition, and `status`
    # alone is not that: a dead sshd inside a running container still says running.
    check("contract: the profile payload says how the sandbox is doing now",
          {"status", "health", "ttl_remaining", "permanent"} <= prof_keys, str(sorted(prof_keys)))
    check("contract: app.js renders that health instead of assuming running means fine",
          'row("现在状态"' in body and "data.health" in body)

    # 1.9.14: the cheap anchor endpoint the audit panel reads on open. The
    # console renders `state`, `id` and `path`; a rename server-side would blank
    # all three without any error, so the keys are asserted here.
    anchor = api.get("/api/audit/anchor", headers=AUTH)
    check("contract: the anchor endpoint answers 200", anchor.status_code == 200, anchor.text[:200])
    anchor_body = anchor.json()
    check("contract: it carries a state the console knows how to label",
          anchor_body.get("state") in {"match", "mismatch", "behind", "trimmed",
                                       "missing", "disabled"}, str(anchor_body)[:200])
    check("contract: it carries the fields app.js renders",
          {"state", "enabled", "present"} <= set(anchor_body), str(sorted(anchor_body)))
    check("contract: the console reads the anchor from the cheap endpoint",
          'api("/api/audit/anchor")' in JS)

    # Allow-list hygiene: an entry for a field the record *does* carry, or for a
    # field nobody reads any more, is dead weight that hides future drift.
    for field, reason in NOT_IN_RECORD.items():
        check(f"contract: allow-list entry `{field}` is still needed",
              field in used and field not in keys, f"{field} reason={reason}")

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
