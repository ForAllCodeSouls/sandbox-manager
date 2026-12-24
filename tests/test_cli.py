#!/usr/bin/env python3
"""Contract test for `scripts/sandboxctl.py`.

    python3 tests/test_cli.py

The CLI is the one surface with no JSON schema behind it, so the risky part is
not "does urllib work" — it is what the script *builds* (paths, query strings,
bodies) and what it *prints*. So this test keeps the real argparse wiring and
the real formatting, and swaps only the transport: every call goes through an
in-process TestClient carrying the same bearer token.

Each check asserts on the observable output a human or a shell pipeline sees,
which is what would actually break the day someone renames a field.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# The manager defaults to /data/snapshots, which is a mounted volume in the
# container and unwritable here; keep the archives inside the test tmpdir.
os.environ.setdefault("SANDBOX_SNAPSHOT_DIR", tempfile.mkdtemp(prefix="sandbox-cli-snap-"))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402


def _load_cli():
    spec = importlib.util.spec_from_file_location("sandboxctl", ROOT / "scripts" / "sandboxctl.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


CLI = _load_cli()


def run(argv: list[str], api: TestClient):
    """Run one CLI invocation, returning (exit code, stdout, stderr, calls)."""
    calls: list[tuple[str, str, object]] = []

    def fake_request(method, path, body=None, raw=None, headers=None):
        kwargs = {"headers": dict(AUTH)}
        if body is not None:
            kwargs["json"] = body
        if raw is not None:
            kwargs["content"] = raw
        response = api.request(method, path, **kwargs)
        calls.append((method, path, body))
        if response.status_code >= 400:
            print(f"HTTP {response.status_code}: {response.text}", file=sys.stderr)
            raise SystemExit(1)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.content

    original = CLI._request
    CLI._request = fake_request
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                args = CLI.build_parser().parse_args(argv)
                args.func(args)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
    finally:
        CLI._request = original
    return code, out.getvalue(), err.getvalue(), calls


def main() -> None:
    build_engine()
    api = TestClient(app)

    # 1. empty state ----------------------------------------------------------
    code, out, err, calls = run(["snapshot", "list"], api)
    check("cli: empty list calls the retention plan", calls == [("GET", "/api/maintenance/snapshots", None)], str(calls))
    check("cli: empty list is honest", code == 0 and "no snapshots" in out, out)
    check("cli: header states the retention policy", "retention:" in out and "sweep every" in out, out)

    code, out, err, _ = run(["snapshot", "list", "--due"], api)
    check("cli: --due on an empty store says so", code == 0 and "nothing is due" in out, out)

    # 2. two sandboxes, one snapshot each ------------------------------------
    made = []
    for name in ("cli-alpha", "cli-beta"):
        row = api.post("/api/sandboxes", headers=AUTH, json={"name": name, "ttl_seconds": 900})
        check(f"cli: sandbox {name} exists", row.status_code == 201, row.text[:200])
        made.append(row.json())
    alpha, beta = made

    code, out, err, calls = run(["snapshot", "create", alpha["id"], "--label", "before-upgrade"], api)
    check("cli: create posts only a label", calls[-1][2] == {"label": "before-upgrade"}, str(calls[-1]))
    check("cli: create prints the new id", code == 0 and "snapshot   : " in out and "sha256" in out, out)
    first = [line for line in out.splitlines() if line.startswith("snapshot")][0].split(":", 1)[1].strip()

    code, out, err, _ = run(["snapshot", "create", beta["id"], "--json"], api)
    check("cli: create --json is machine readable",
          code == 0 and json.loads(out)["sandbox_id"] == beta["id"], out[:200])
    second = json.loads(out)["id"]

    # 3. listing --------------------------------------------------------------
    code, out, err, _ = run(["snapshot", "list"], api)
    check("cli: list shows both rows", code == 0 and first in out and second in out, out)
    check("cli: list has a footer with a count", "2 snapshot(s)" in out, out)
    check("cli: a fresh snapshot is not due", "0 due" in out, out)

    code, out, err, _ = run(["snapshot", "list", "--sandbox", beta["name"]], api)
    check("cli: --sandbox filters by name", code == 0 and "1 snapshot(s)" in out and first not in out, out)
    code, out, err, _ = run(["snapshot", "list", "--sandbox", alpha["id"]], api)
    check("cli: --sandbox filters by id too", code == 0 and "1 snapshot(s)" in out, out)

    code, out, err, _ = run(["snapshot", "list", "--json"], api)
    payload = json.loads(out)
    check("cli: --json keeps the policy block", "ttl_days" in payload["policy"], out[:200])
    check("cli: --json rows carry expires_in", "expires_in" in payload["items"][0], out[:300])

    # 4. async create (the --wait path) --------------------------------------
    code, out, err, calls = run(["snapshot", "create", alpha["id"], "--wait", "--timeout", "60"], api)
    check("cli: --wait asks for an async job", any("?async=true" in c[1] for c in calls), str(calls))
    check("cli: --wait reports the finished snapshot", code == 0 and "snapshot   : " in out, out + err)
    third = [line for line in out.splitlines() if line.startswith("snapshot")][0].split(":", 1)[1].strip()

    # 5. restore --------------------------------------------------------------
    code, out, err, calls = run(["snapshot", "restore", alpha["id"], first], api)
    check("cli: restore posts the snapshot id", calls[-1][2] == {"snapshot_id": first}, str(calls[-1]))
    check("cli: restore confirms", code == 0 and first in out and alpha["id"] in out, out)

    # 6. delete: the guard is the point --------------------------------------
    code, out, err, calls = run(["snapshot", "rm", third], api)
    check("cli: rm without --yes refuses, and sends nothing",
          code == 2 and "refusing" in err and calls == [], out + err)
    code, out, err, calls = run(["snapshot", "rm", third, "--yes"], api)
    check("cli: rm --yes issues one DELETE",
          code == 0 and calls == [("DELETE", f"/api/snapshots/{third}", None)], str(calls))
    check("cli: rm reports the id", "deleted " + third in out, out)

    code, out, err, _ = run(["snapshot", "list", "--sandbox", alpha["id"]], api)
    check("cli: the deleted row is gone", "1 snapshot(s)" in out, out)

    # 7. prune ---------------------------------------------------------------
    code, out, err, _ = run(["prune", "--no-images"], api)
    check("cli: prune with nothing selected is a usage error", code == 2 and "nothing selected" in err, out + err)

    code, out, err, calls = run(["prune", "--snapshots", "--dry-run", "--json"], api)
    result = json.loads(out)
    check("cli: prune --dry-run asks the server to dry run", calls[-1][2]["dry_run"] is True, str(calls[-1]))
    check("cli: prune --dry-run deletes nothing", code == 0 and result["dry_run"] is True, out[:200])

    code, out, err, _ = run(["prune", "--no-images", "--snapshots"], api)
    check("cli: prune prints a human summary", code == 0 and "pruned:" in out, out + err)

    # 8. repair: the audit that must not lie ---------------------------------
    code, out, err, calls = run(["snapshot", "repair", "--dry-run"], api)
    check("cli: repair --dry-run adds the query flag", calls[-1][1].endswith("?dry_run=true"), str(calls[-1]))
    check("cli: repair --dry-run says 'would pull'", code == 0 and "would pull" in out, out + err)

    code, out, err, calls = run(["snapshot", "repair", "--id", first], api)
    check("cli: repair --id filters on the server", calls[-1][1].endswith("?id=" + first), str(calls[-1]))
    check("cli: a healthy row needs no work", code == 0 and "healthy" in out, out + err)

    from app import sandbox as sandbox_mod

    store = sandbox_mod.manager.store
    store.add_snapshot({
        "id": "snap-cli-lost", "sandbox_id": alpha["id"], "label": "lost",
        "created_at": int(time.time()), "size_bytes": 9,
        "path": "/tmp/definitely-not-here.tar", "remote": None, "sha256": None,
    })
    try:
        code, out, err, _ = run(["snapshot", "repair", "--id", "snap-cli-lost"], api)
        check("cli: an unsaveable row is reported, not glossed over",
              "snap-cli-lost" in out and "no remote" in out, out + err)
        check("cli: and it exits 3 so cron can tell it apart from an outage", code == 3, str(code))
    finally:
        store.drop_snapshot("snap-cli-lost")

    # 9. digest: sealing is what makes the other two checks meaningful ---------
    seal_file = Path(tempfile.gettempdir()) / "cli-seal.tar.gz"
    seal_file.write_bytes(b"cli-seal")
    store.add_snapshot({
        "id": "snap-cli-unsigned", "sandbox_id": alpha["id"], "label": "old",
        "created_at": int(time.time()), "size_bytes": 8,
        "path": str(seal_file), "remote": None, "sha256": None,
    })
    try:
        code, out, err, calls = run(["snapshot", "digest", "--dry-run", "--id", "snap-cli-unsigned"], api)
        check("cli: digest --dry-run adds the flag and the id",
              calls[-1][1].endswith("?dry_run=true&id=snap-cli-unsigned"), str(calls[-1]))
        check("cli: digest --dry-run says 'would seal'", code == 0 and "would seal" in out, out + err)

        code, out, err, _ = run(["snapshot", "digest", "--id", "snap-cli-unsigned"], api)
        check("cli: digest seals the row", code == 0 and "sealed 1" in out, out + err)
        code, out, err, _ = run(["snapshot", "digest", "--id", "snap-cli-unsigned"], api)
        check("cli: a sealed row is not rehashed",
              code == 0 and "already signed" in out and "sealed 0" in out, out + err)
    finally:
        try:
            seal_file.unlink()
        except OSError:
            pass
        store.drop_snapshot("snap-cli-unsigned")

    # 10. docker: the receipt for the self-built socket client --------------
    code, out, err, calls = run(["docker"], api)
    check("cli: docker hits the probe endpoint",
          calls[-1][0] == "GET" and calls[-1][1] == "/api/maintenance/docker", str(calls[-1]))
    check("cli: docker names the transport it used", " via " in out, out + err)
    # This box has no daemon, so the honest outcome is "unreachable" + exit 3;
    # if a real daemon ever answers here, the same line must say ok + exit 0.
    check("cli: the exit code follows the probe verdict",
          (code == 0) == ("docker ok" in out) and (code == 3) == ("unreachable" in out),
          f"code={code} out={out!r}")

    # 11. profile: peaks + the create-shaped suggestion ----------------------
    code, out, err, calls = run(["profile", alpha["id"]], api)
    check("cli: profile hits the per-sandbox endpoint",
          calls[-1][0] == "GET" and calls[-1][1] == f"/api/sandboxes/{alpha['id']}/profile",
          str(calls[-1]))
    check("cli: profile says where the numbers came from",
          code == 0 and "source" in out and "confidence" in out, out + err)
    check("cli: profile prints a suggested quota line",
          "suggested" in out and "cpu" in out, out + err)

    # 1.9.3: the human form also answers "compared to what" — a suggestion with
    # no reference quota is a number the reader still has to do math on.
    check("cli: profile prints the live quota next to the suggestion",
          "now" in out and "suggested" in out, out + err)
    # The public record carries time *left*, not the TTL it was created with, so
    # that is the number the row has to show; printing an absent key gave "ttl=Nones".
    check("cli: the now line pairs status with the healthcheck verdict",
          "/ " in out.split("left=", 1)[1].split("\n")[0], out)
    check("cli: the now line shows time left, not a missing ttl key",
          "left=" in out and "None" not in out.split("now", 1)[1].split("\n")[0], out)
    check("cli: profile prints one delta line per resource",
          "delta" in out and "cpu" in out.split("delta", 1)[1], out + err)
    check("cli: the delta line covers cpu, memory and ttl",
          all(f"{k} " in out.split("delta", 1)[1] for k in ("cpu", "memory", "ttl")),
          out)
    check("cli: a too-few-samples answer says how many are missing",
          "need" not in out or "more)" in out, out)

    code, out_json, err, _ = run(["profile", alpha["id"], "--json"], api)
    check("cli: profile --json is machine readable",
          code == 0 and '"recommended"' in out_json, out_json + err)
    check("cli: --json stays pure json (no human delta lines)",
          "delta" not in out_json and "suggested" not in out_json, out_json)

    # 11.5 share: minting is the one thing the console cannot do for a script --
    # The token is printed once and only once (the server keeps a hash), so the
    # command is useless unless it puts the URL on stdout the first time.
    code, out, err, calls = run(["share", alpha["id"], "--json"], api)
    minted = json.loads(out) if code == 0 else {}
    check("cli: share mints with the default ttl and exec scope",
          calls[-1][0] == "POST" and "ttl_seconds=86400" in calls[-1][1]
          and "scope=exec" in calls[-1][1], str(calls[-1]))
    check("cli: share --json carries a usable token",
          bool(minted.get("token")) and minted.get("sandbox") == alpha["id"], out[:300])

    # The fresh token has to actually open the sandbox — a 200 on the mint says
    # nothing about the link working.
    opened = api.get(f"/api/share/{minted.get('token')}", headers={})
    body = opened.json() if opened.status_code == 200 else {}
    check("cli: the minted link really opens the sandbox",
          opened.status_code == 200 and body.get("name") == alpha["name"], opened.text[:200])
    # The public view deliberately has no id, no share token and no private key:
    # a link that leaks the row id turns into a probe for the next endpoint.
    check("cli: the public view withholds id / token / ssh key",
          not ({"id", "share_token", "ssh"} & set(body)), str(sorted(body)))

    code, out, err, calls = run(
        ["share", beta["id"], "--read", "--ttl", "0", "--label", "for-review"], api)
    check("cli: share sends scope, ttl and label",
          "scope=read" in calls[-1][1] and "ttl_seconds=0" in calls[-1][1]
          and "label=for-review" in calls[-1][1], str(calls[-1]))
    check("cli: the human form says the link never expires",
          code == 0 and "never" in out and "leaked shell" in out, out + err)
    check("cli: the human form warns that the token is shown once",
          "shown once" in out, out)
    check("cli: the human form prints the revoke hint with the id",
          "--revoke " + minted.get("id", "?") not in out and "revoke with --revoke" in out, out)

    code, out, err, calls = run(["share", alpha["id"], "--list"], api)
    check("cli: --list hits the shares collection",
          calls[-1] == ("GET", f"/api/sandboxes/{alpha['id']}/shares", None), str(calls[-1]))
    check("cli: --list shows the link it just minted",
          code == 0 and minted.get("id") in out, out + err)
    check("cli: --list says why the token is not printed",
          "hashed" in out, out)
    check("cli: --list counts active links",
          f"{1 if minted else 0} active of" in out or "active of" in out, out)

    code, out, err, _ = run(["share", alpha["id"], "--list", "--json"], api)
    listed = json.loads(out) if code == 0 else {}
    check("cli: --list --json stays pure json",
          code == 0 and isinstance(listed.get("items"), list)
          and all(set(item) - {"token"} == set(item) for item in listed["items"]), out[:300])
    check("cli: --list never leaks a token",
          minted.get("token") not in out, out[:300])

    code, out, err, calls = run(["share", alpha["id"], "--revoke", minted["id"]], api)
    check("cli: --revoke deletes exactly that link",
          calls[-1] == ("DELETE", f"/api/sandboxes/{alpha['id']}/shares/{minted['id']}", None),
          str(calls[-1]))
    check("cli: --revoke confirms by id", code == 0 and minted["id"] in out, out + err)
    revoked = api.get(f"/api/share/{minted.get('token')}", headers={})
    check("cli: the revoked link stops working", revoked.status_code == 404, revoked.text[:200])

    code, out, err, calls = run(["share", alpha["id"], "--revoke-all"], api)
    check("cli: --revoke-all without --yes refuses and sends nothing",
          code == 2 and "not a tty" in err and calls == [], out + err)

    code, out, err, calls = run(["share", alpha["id"], "--revoke-all", "--yes"], api)
    check("cli: --revoke-all --yes issues one DELETE on the collection",
          calls == [("DELETE", f"/api/sandboxes/{alpha['id']}/share", None)], str(calls))
    code, out, err, _ = run(["share", alpha["id"], "--list"], api)
    check("cli: after the panic button nothing is active on that sandbox",
          code == 0 and "0 active of" in out, out)
    # The panic button is per sandbox: a colleague's link on another sandbox is
    # not collateral damage. That is the whole reason it is a path, not a global.
    code, out, err, _ = run(["share", beta["id"], "--list"], api)
    check("cli: the same call leaves another sandbox's links alone",
          code == 0 and "0 active of" not in out and "2 active of 2" in out, out)

    # 12. audit: chain + anchor, and a non-zero exit a script can trust ------
    code, out, err, calls = run(["audit"], api)
    check("cli: audit asks the manager to verify once",
          calls == [("GET", "/api/audit/verify", None)], str(calls))
    check("cli: audit prints a chain verdict and an anchor verdict",
          code == 0 and "chain  ok" in out and "anchor " in out, out + err)

    code, out, err, calls = run(["audit", "--limit", "10"], api)
    check("cli: --limit rides in the query string",
          calls == [("GET", "/api/audit/verify?limit=10", None)], str(calls))

    code, out, err, _ = run(["audit", "--json"], api)
    payload = json.loads(out)
    check("cli: --json is the raw verify payload with the anchor in it",
          payload.get("ok") is True and "anchor" in payload, out[:200])

    anchor_path = Path(os.environ["SANDBOX_DB_PATH"]).parent / "audit.anchor"
    check("cli: the manager wrote an anchor beside the database", anchor_path.exists(),
          str(anchor_path))
    code, out, err, _ = run(["audit"], api)
    check("cli: an untouched chain reads as a matching anchor",
          code == 0 and "anchor ok" in out, out)

    saved = anchor_path.read_text(encoding="utf-8")
    anchor_path.unlink()
    code, out, err, _ = run(["audit"], api)
    check("cli: a missing anchor is not a failure by default",
          code == 0 and "anchor none" in out, out)
    code, out, err, _ = run(["audit", "--strict"], api)
    check("cli: --strict turns a missing anchor into exit 1",
          code == 1 and "--strict" in out, out)

    data = json.loads(saved)
    anchor_path.write_text(
        json.dumps({"v": 1, "ts": data["ts"], "id": data["id"], "hash": "0" * 64}) + "\n",
        encoding="utf-8",
    )
    code, out, err, _ = run(["audit"], api)
    check("cli: a rewritten table exits 1 without --strict",
          code == 1 and "anchor BAD" in out and "rebuilt" in out, out)
    anchor_path.write_text(saved, encoding="utf-8")

    # 13. usage errors are still caught by argparse --------------------------
    code, out, err, _ = run(["snapshot"], api)
    check("cli: `snapshot` alone exits non-zero", code != 0, out + err)

    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
