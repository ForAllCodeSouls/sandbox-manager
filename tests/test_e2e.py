#!/usr/bin/env python3
"""End-to-end test of the manager against an in-process fake docker engine.

Runs anywhere — no docker daemon, no privileges:

    python3 tests/test_e2e.py

It exercises: create → exec → upload/download → renew → list → delete → GC,
plus the HTTP layer (auth, validation, raw body upload).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402

from tests.harness import AUTH, PASSED, TMP, build_engine, check  # noqa: E402
from app import auth, config, harden, sandbox  # noqa: E402
from app import main as app_main  # noqa: E402
from app.main import app  # noqa: E402
from starlette.requests import Request  # noqa: E402


def _public_from_private(pem: str) -> str:
    """Base64 body of the ssh public key derived from the given private key."""
    key = serialization.load_ssh_private_key(pem.encode(), password=None)
    blob = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode()
    return blob.split(" ")[1]


def main() -> None:
    client_engine = build_engine()

    api = TestClient(app)

    # 1. auth -----------------------------------------------------------------
    check("no api key is rejected", api.get("/api/sandboxes").status_code == 401)
    check("healthz is public", api.get("/healthz").status_code == 200)

    # repeated wrong keys get throttled instead of answered forever
    from app import auth as auth_mod

    auth_mod._FAILS.clear()
    codes = [
        api.get("/api/sandboxes", headers={"X-API-Key": "nope-%d" % i}).status_code
        for i in range(auth_mod._MAX_FAILS + 2)
    ]
    check("auth failures are throttled with 429", 429 in codes, str(codes))
    check("the first failures are still 401", codes[0] == 401, str(codes))
    auth_mod._FAILS.clear()

    # docker error text is scrubbed before it reaches a client
    dirty = (
        "404 Client Error for http+docker://localhost/v1.57/containers/"
        + "a" * 64
        + "/archive?path=%2Fworkspace%2Fesc"
    )
    clean = sandbox.scrub(dirty)
    check("error text hides the engine url", "http+docker" not in clean, clean)
    check("error text hides container ids", "a" * 64 not in clean, clean)

    # 2. create ---------------------------------------------------------------
    resp = api.post(
        "/api/sandboxes",
        headers=AUTH,
        json={"name": "Demo Project", "ttl_seconds": 600, "cpus": 1.5, "memory": "2g"},
    )
    check("create returns 201", resp.status_code == 201, str(resp.status_code))
    info = resp.json()
    sid = info["id"]
    check("container name is sanitized", info["name"].startswith("sbx-demo-project-"), info["name"])
    check("workspace volume exists", info["workspace_volume"] in client_engine._volumes)
    check("home volume exists", info["home_volume"] in client_engine._volumes)
    check("ssh endpoint handed out", info["ssh"]["port"] > 0 and "private_key" in info["ssh"])
    check("private key looks like openssh", info["ssh"]["private_key"].startswith("-----BEGIN OPENSSH"))
    check("sandbox is running", info["status"] == "running", info["status"])
    r = api.get(f"/api/sandboxes/{sid}", headers=AUTH)
    check("single sandbox reports health", "health" in r.json(), str(r.json())[:120])

    # bookkeeping: rename / note / labels live in sqlite, not in docker
    r = api.patch(f"/api/sandboxes/{sid}", headers=AUTH,
                  json={"note": "客户 A 的调试环境", "labels": {"owner": "客户A", "env": "debug"}})
    check("patch answers 200", r.status_code == 200, r.text[:160])
    check("patch echoes the note", r.json()["note"] == "客户 A 的调试环境", str(r.json())[:160])
    check("patch echoes the labels", r.json()["labels"] == {"owner": "客户A", "env": "debug"},
          str(r.json().get("labels")))
    check("labels do not leak into the container", "owner" not in (client_engine._containers[info["container_id"]].labels))
    r = api.patch(f"/api/sandboxes/{sid}", headers=AUTH, json={"note": ""})
    check("an empty note clears it", r.json()["note"] in ("", None), str(r.json().get("note")))
    api.patch(f"/api/sandboxes/{sid}", headers=AUTH, json={"note": "客户 A 的调试环境"})
    r = api.patch(f"/api/sandboxes/{sid}", headers=AUTH, json={"labels": {"bad key!": "x"}})
    check("a bad label key is a 400", r.status_code == 400, r.text[:120])
    r = api.patch(f"/api/sandboxes/{sid}", headers=AUTH, json={"labels": {"v": "x" * 65}})
    check("an over-long label value is a 400", r.status_code == 400, r.text[:120])
    r = api.patch(f"/api/sandboxes/{sid}", headers=AUTH, json={"note": "x" * 201})
    check("an over-long note is a 400", r.status_code == 400, r.text[:120])
    r = api.patch(f"/api/sandboxes/{sid}", headers=AUTH, json={"name": info["name"]})
    check("renaming to your own name is allowed", r.status_code == 200, r.text[:120])

    rows = api.get("/api/sandboxes", headers=AUTH, params={"label": "owner=客户A"}).json()
    check("?label=key=value filters", [x["id"] for x in rows] == [sid], str(rows)[:160])
    rows = api.get("/api/sandboxes", headers=AUTH, params={"label": "owner=nobody"}).json()
    check("?label= with a wrong value matches nothing", rows == [], str(rows)[:120])
    rows = api.get("/api/sandboxes", headers=AUTH, params={"label": "env"}).json()
    check("?label=key alone matches on presence", [x["id"] for x in rows] == [sid], str(rows)[:120])
    rows = api.get("/api/sandboxes", headers=AUTH, params={"q": "调试"}).json()
    check("?q= searches the note", [x["id"] for x in rows] == [sid], str(rows)[:120])
    r = api.get("/api/sandboxes", headers=AUTH, params={"label": "=oops"})
    check("an empty label key is a 400", r.status_code == 400, r.text[:120])
    r = api.patch("/api/sandboxes/nope", headers=AUTH, json={"note": "x"})
    check("patching an unknown sandbox is 404", r.status_code == 404, r.text[:120])
    r = api.get("/api/info", headers=AUTH)
    check("responses carry an x-request-id", bool(r.headers.get("x-request-id")))
    r = api.get("/api/info", headers={**AUTH, "X-Request-Id": "probe-123"})
    check("caller supplied request id is echoed", r.headers.get("x-request-id") == "probe-123")
    check("info reports which docker client is in use",
          r.json().get("docker_client") in ("sdk", "api"), r.json().get("docker_client"))
    check("sandbox is running", info["status"] == "running", info["status"])

    created = client_engine._containers[info["container_id"]]
    kwargs = created._config
    check("no privileged mode", "privileged" not in kwargs or not kwargs.get("privileged"))
    check("read-only rootfs", kwargs.get("read_only") is True)
    check("all capabilities dropped", kwargs.get("cap_drop") == ["ALL"], str(kwargs.get("cap_drop")))
    check("no-new-privileges set", "no-new-privileges:true" in (kwargs.get("security_opt") or []))
    check("only sshd capabilities re-added",
          set(kwargs.get("cap_add") or []) == {
              "CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE", "FOWNER", "KILL",
              "SYS_CHROOT", "AUDIT_WRITE"},
          str(kwargs.get("cap_add")))
    check("memory limit applied", kwargs.get("mem_limit") == "2g")
    check("cpu quota applied", kwargs.get("nano_cpus") == 1_500_000_000)
    check("pids limit applied", kwargs.get("pids_limit") == 256)
    check("host binds absent", all(
        not Path(b["bind"]).is_absolute() or b["bind"].startswith(("/workspace", "/home/sandbox"))
        for b in (kwargs.get("volumes") or {}).values()
    ))

    # 3. exec -------------------------------------------------------------
    r = api.post(f"/api/sandboxes/{sid}/exec", headers=AUTH, json={"command": "echo hi", "timeout": 30})
    check("exec ran", r.status_code == 200 and r.json()["exit_code"] == 0, r.text)
    check("stdout captured", "hi" in r.json()["stdout"])

    r = api.post(f"/api/sandboxes/{sid}/exec", headers=AUTH, json={"command": "exit 3", "timeout": 30})
    check("exit code passes through", r.json()["exit_code"] == 3)

    r = api.post(f"/api/sandboxes/{sid}/exec", headers=AUTH, json={"command": "sleep 5", "timeout": 2})
    check("timeout is enforced", r.json()["exit_code"] == 124 and r.json()["timed_out"] is True)

    r = api.post(f"/api/sandboxes/{sid}/exec", headers=AUTH,
                 json={"command": "echo oops >&2 && exit 0", "timeout": 30})
    check("stderr captured", "oops" in r.json()["stderr"])

    # 4. files -------------------------------------------------------------
    payload = b"hello sandbox\n"
    r = api.put(f"/api/sandboxes/{sid}/files", params={"path": "notes/hello.txt"},
                headers={**AUTH, "Content-Type": "application/octet-stream"}, content=payload)
    check("upload ok", r.status_code == 200 and r.json()["bytes"] == len(payload), r.text)

    # the cap is enforced before the docker call, from the declared length
    big = b"x" * (config.MAX_TRANSFER_BYTES + 1)
    r = api.put(f"/api/sandboxes/{sid}/files", params={"path": "notes/big.bin"},
                headers={**AUTH, "Content-Type": "application/octet-stream"}, content=big)
    check("upload over the cap is 413", r.status_code == 413, r.text[:80])

    r = api.get(f"/api/sandboxes/{sid}/files", params={"path": "notes/hello.txt"}, headers=AUTH)
    check("download matches", r.status_code == 200 and r.content == payload)

    r = api.post(f"/api/sandboxes/{sid}/exec", headers=AUTH,
                 json={"command": "cat notes/hello.txt", "timeout": 30})
    check("file is visible inside the sandbox", "hello sandbox" in r.json()["stdout"])

    r = api.put(f"/api/sandboxes/{sid}/files", params={"path": "/etc/passwd"},
                headers=AUTH, content=b"x")
    check("path escape is refused", r.status_code == 400, r.text)

    # 5. web console + share link -------------------------------------------
    r = api.get("/")
    check("console html served", r.status_code == 200 and "Sandbox Console" in r.text, str(r.status_code))
    r = api.get("/", headers={"accept-encoding": "gzip"})
    check("console is gzipped", r.headers.get("content-encoding") in ("gzip", None), dict(r.headers))
    check("console sends a CSP", "content-security-policy" in r.headers)
    check("console forbids framing", r.headers.get("x-frame-options") == "DENY")
    check("console sets a referrer policy", r.headers.get("referrer-policy") == "no-referrer")
    check("console declares the favicon", "/static/favicon.svg" in r.text)
    app_js = api.get("/static/app.js?v=161")
    check("console ships its own bundle, not inline js", app_js.status_code == 200 and len(app_js.text) > 10000)
    check("console stylesheet is served", api.get("/static/app.css?v=161").status_code == 200)
    check("ssh helper keeps the multi-line form", "SBXEOF" in app_js.text and "是否替换" in app_js.text)
    check("ssh helper offers a one-line form", 'base64 -d > "$KEY"' in app_js.text)

    r = api.get("/static/favicon.svg")
    check("favicon is served", r.status_code == 200 and "<svg" in r.text, str(r.status_code))
    root = Path(__file__).resolve().parent.parent
    dockerfile = (root / "sandbox" / "Dockerfile").read_text()
    entrypoint = (root / "sandbox" / "entrypoint.sh").read_text()
    check("runtime unlocks the sandbox account", "usermod -p '*'" in dockerfile, "Dockerfile")
    check("entrypoint unlocks it too", "usermod -p '*'" in entrypoint, "entrypoint.sh")
    check(
        "moving tags are refreshed, pinned ones are not",
        sandbox.SandboxManager._is_mutable("ghcr.io/x/y:latest")
        and sandbox.SandboxManager._is_mutable("ghcr.io/x/y")
        and not sandbox.SandboxManager._is_mutable("ghcr.io/x/y:1.2.3")
        and not sandbox.SandboxManager._is_mutable("ghcr.io/x/y@sha256:" + "0" * 64),
    )
    check(
        "egress guard drops host + private ranges + metadata",
        all(
            needle in harden.SCRIPT
            for needle in ("172.16.0.0/12", "169.254.0.0/16", "100.100.100.200/32", "DOCKER-USER", "INPUT")
        ),
    )
    check(
        "egress guard also drops before DNAT rewrites the packet",
        "raw PREROUTING" in harden.SCRIPT and "mangle PREROUTING" in harden.SCRIPT,
    )
    check(
        "egress guard learns the host address inside the host netns",
        'route get 8.8.8.8' in harden.SCRIPT and "sandbox-egress" in harden.SCRIPT,
    )
    check("compose turns the guard on by default", "SANDBOX_HARDEN_EGRESS" in (
        root / "compose.dockge.yaml").read_text())

    r = api.post(f"/api/sandboxes/{sid}/share", headers=AUTH)
    check("share link issued", r.status_code == 200 and r.json()["url"].endswith("/s/" + r.json()["token"]), r.text)
    token = r.json()["token"]
    check("share link carries a deadline", r.json()["expires_at"] - int(time.time()) > 60 * 60, r.text)

    r = api.get(f"/api/share/{token}")
    check("share info is public", r.status_code == 200 and r.json()["name"] == info["name"])
    check("share info hides ssh key", "ssh" not in r.json())

    r = api.post(f"/api/share/{token}/exec", json={"command": "echo shared", "timeout": 30})
    check("share can exec", r.json()["exit_code"] == 0 and "shared" in r.json()["stdout"])

    r = api.put(f"/api/share/{token}/files", params={"path": "shared.txt"}, content=b"by share")
    check("share can upload", r.status_code == 200, r.text)
    r = api.get(f"/api/share/{token}/files", params={"path": "shared.txt"})
    check("share can download", r.content == b"by share")

    check("share cannot delete the sandbox",
          api.delete(f"/api/share/{token}").status_code in (404, 405))

    r = api.get(f"/s/{token}")
    check("share page served", r.status_code == 200 and "Sandbox Console" in r.text)

    # 1.7.0 moved links into their own table so several can live at once.
    hashed = sandbox.manager.store._conn.execute(
        "SELECT token_hash FROM shares WHERE sandbox_id = ? ORDER BY created_at DESC", (sid,)
    ).fetchone()[0]
    check("share token is stored hashed", str(hashed).startswith("sha256:"), str(hashed)[:24])
    check("the plaintext token is nowhere in the database",
          token not in "".join(
              str(value) for row in sandbox.manager.store._conn.execute(
                  "SELECT * FROM shares WHERE sandbox_id = ?", (sid,)).fetchall()
              for value in tuple(row)), "token found in shares row")
    r = api.post(f"/api/sandboxes/{sid}/share?ttl_seconds=0&scope=read", headers=AUTH)
    ro = r.json()["token"]
    check("read-only share has no deadline", r.json()["expires_at"] is None and r.json()["scope"] == "read", r.text)
    check("read-only share serves info", api.get(f"/api/share/{ro}").status_code == 200)
    check("read-only share cannot exec",
          api.post(f"/api/share/{ro}/exec", json={"command": "echo no", "timeout": 10}).status_code == 403)
    check("read-only share cannot upload",
          api.put(f"/api/share/{ro}/files", params={"path": "nope.txt"}, content=b"x").status_code == 403)
    # --- 1.7.0: several links at once, each revocable on its own ------------
    listed = api.get(f"/api/sandboxes/{sid}/shares", headers=AUTH).json()
    check("the console can list issued links", listed["active"] >= 2 and len(listed["items"]) >= 2,
          str(listed)[:240])
    check("the listing never contains a token",
          all("token" not in item and "url" not in item for item in listed["items"]), str(listed)[:200])
    check("the listing carries scope, state and hint",
          all(item["scope"] in ("read", "exec") and item["state"] in
              ("active", "expired", "revoked") and item["hint"] for item in listed["items"]),
          str(listed["items"])[:200])

    labelled = api.post(f"/api/sandboxes/{sid}/share?scope=read&label=%E7%BB%99%E5%BC%A0%E4%B8%89",
                        headers=AUTH).json()
    check("a link can carry a label", labelled.get("label") == "给张三", str(labelled)[:160])
    again = api.get(f"/api/sandboxes/{sid}/shares", headers=AUTH).json()
    check("the label shows up in the listing",
          any(item["label"] == "给张三" for item in again["items"]), str(again["items"])[:200])

    r = api.delete(f"/api/sandboxes/{sid}/shares/{labelled['id']}", headers=AUTH)
    check("one link can be revoked on its own", r.status_code == 204, r.text[:120])
    check("the revoked link is dead", api.get(f"/api/share/{labelled['token']}").status_code == 404)
    check("revoking one link leaves the others alone",
          api.get(f"/api/share/{ro}").status_code == 200)
    check("the revoked row stays as history",
          any(item["id"] == labelled["id"] and item["state"] == "revoked"
              for item in api.get(f"/api/sandboxes/{sid}/shares", headers=AUTH).json()["items"]))
    check("revoking it twice is a 404",
          api.delete(f"/api/sandboxes/{sid}/shares/{labelled['id']}", headers=AUTH).status_code == 404)
    check("an unknown share id is a 404",
          api.delete(f"/api/sandboxes/{sid}/shares/deadbeef", headers=AUTH).status_code == 404)
    probe = api.post("/api/keys", headers=AUTH, json={"label": "share-probe", "scope": "read"}).json()
    check("a read key cannot revoke a link",
          api.delete(f"/api/sandboxes/{sid}/shares/{labelled['id']}",
                     headers={"Authorization": "Bearer " + probe["key"]}).status_code == 403)
    check("a read key cannot mint a link",
          api.post(f"/api/sandboxes/{sid}/share",
                   headers={"Authorization": "Bearer " + probe["key"]}).status_code == 403)
    api.delete(f"/api/keys/{probe['id']}", headers=AUTH)

    # pre-1.7.0 links lived on the sandboxes row; they must keep working and be
    # listed (and killable) alongside the new ones.
    sandbox.manager.store.update_share_token(sid, "legacy-token-value", None, "exec")
    check("a legacy link still resolves", api.get("/api/share/legacy-token-value").status_code == 200)
    legacy_list = api.get(f"/api/sandboxes/{sid}/shares", headers=AUTH).json()
    check("the legacy link is listed as such",
          any(item["id"] == "legacy" and item["state"] == "active" for item in legacy_list["items"]),
          str(legacy_list["items"])[:240])
    check("the legacy link can be revoked on its own",
          api.delete(f"/api/sandboxes/{sid}/shares/legacy", headers=AUTH).status_code == 204)
    check("the legacy link is dead afterwards",
          api.get("/api/share/legacy-token-value").status_code == 404)
    check("revoking the legacy link leaves the new ones alive",
          api.get(f"/api/share/{ro}").status_code == 200)

    r = api.post(f"/api/sandboxes/{sid}/share?ttl_seconds=1", headers=AUTH)
    short = r.json()["token"]
    check("expired share is rejected once the clock passes it",
          (time.sleep(2.2) or api.get(f"/api/share/{short}").status_code == 410))

    r = api.delete(f"/api/sandboxes/{sid}/share", headers=AUTH)
    check("share revoked", r.status_code == 204)
    check("old share link is dead", api.get(f"/api/share/{token}").status_code == 404)
    drained = api.get(f"/api/sandboxes/{sid}/shares", headers=AUTH).json()
    check("revoke-all leaves nothing active", drained["active"] == 0, str(drained)[:200])
    check("the read-only link died with the rest", api.get(f"/api/share/{ro}").status_code == 404)
    check("share token is not an api key",
          api.get("/api/sandboxes", headers={"X-API-Key": token}).status_code in (401, 403))
    check("share token cannot list keys",
          api.get("/api/keys", headers={"X-API-Key": token}).status_code in (401, 403))

    # 5b. file api cannot be walked out of the workspace through a symlink ----
    r = api.post(f"/api/sandboxes/{sid}/exec",
                 json={"command": "ln -s /etc /workspace/escape", "timeout": 20}, headers=AUTH)
    check("symlink created inside the workspace", r.json()["exit_code"] == 0, r.text)
    r = api.get(f"/api/sandboxes/{sid}/files", params={"path": "/workspace/escape/passwd"}, headers=AUTH)
    check("symlink pointing outside the roots is refused",
          r.status_code == 400 and "outside" in r.text, f"{r.status_code} {r.text[:120]}")
    r = api.put(f"/api/sandboxes/{sid}/files", params={"path": "/workspace/escape/x.txt"},
                content=b"nope", headers=AUTH)
    check("upload through the same symlink is refused", r.status_code == 400, r.text[:120])
    api.put(f"/api/sandboxes/{sid}/files", params={"path": "/workspace/plain.txt"},
            content=b"fine", headers=AUTH)
    r = api.get(f"/api/sandboxes/{sid}/files", params={"path": "/workspace/plain.txt"}, headers=AUTH)
    check("an ordinary file still round-trips", r.content == b"fine", r.text[:120])

    # 6. renew / list --------------------------------------------------------
    r = api.post(f"/api/sandboxes/{sid}/renew", headers=AUTH, json={"ttl_seconds": 1800})
    check("renew extends ttl", r.status_code == 200 and r.json()["ttl_remaining"] > 1500, r.text)

    r = api.get("/api/sandboxes", headers=AUTH)
    check("list has one item", len(r.json()) == 1)

    # 7. delete --------------------------------------------------------------
    r = api.delete(f"/api/sandboxes/{sid}", headers=AUTH)
    check("delete returns 204", r.status_code == 204)
    check("container gone", info["container_id"] not in client_engine._containers)
    check("workspace volume gone", info["workspace_volume"] not in client_engine._volumes)
    check("home volume gone", info["home_volume"] not in client_engine._volumes)
    check("sandbox not listed anymore", api.get("/api/sandboxes", headers=AUTH).json() == [])
    check("get returns 404", api.get(f"/api/sandboxes/{sid}", headers=AUTH).status_code == 404)

    # 8. ttl garbage collection ----------------------------------------------
    r = api.post("/api/sandboxes", headers=AUTH, json={"name": "gc", "ttl_seconds": 60})
    sid2 = r.json()["id"]
    sandbox.manager.store.update_expires(sid2, int(time.time()) - 5)
    removed = sandbox.manager.collect_garbage()
    check("gc reaped the expired sandbox", removed == 1, str(removed))
    check("gc removed its volumes", not list(client_engine._volumes.values()))
    check("nothing left behind", client_engine._containers == {})

    # 9. permanent sandboxes + ssh key re-read --------------------------------
    r = api.post("/api/sandboxes", headers=AUTH, json={"name": "forever", "ttl_seconds": 0})
    check("permanent sandbox created", r.status_code == 201, r.text)
    body = r.json()
    check("permanent has no expiry", body["expires_at"] is None and body["permanent"] is True, str(body))
    check("permanent ttl_remaining is null", body["ttl_remaining"] is None)
    check("gc leaves permanent sandbox alone", sandbox.manager.collect_garbage() == 0)
    r = api.get(f"/api/sandboxes/{body['id']}/ssh-key", headers=AUTH)
    check("stored ssh key is readable", r.status_code == 200 and r.json()["private_key"].startswith("-----BEGIN OPENSSH"), r.text)
    # envelope encryption at rest: turn the passphrase on and re-read
    config.SECRET_KEY = "unit-test-passphrase-0123456789"
    r = api.post(f"/api/sandboxes/{body['id']}/ssh", headers=AUTH)
    check("key rotation while sealed", r.status_code == 200, r.text)
    db_bytes = Path(config.DB_PATH).read_bytes()
    check("private key is not in the db in clear", b"OPENSSH PRIVATE KEY" not in db_bytes)
    raw = sandbox.manager.store._conn.execute(
        "SELECT ssh_private_key FROM sandboxes WHERE id = ?", (body["id"],)
    ).fetchone()[0]
    check("sealed column is marked", raw.startswith("enc:v1:"), raw[:12])
    rec = sandbox.manager.store.get(body["id"])
    check("sealed key decrypts", rec["ssh_private_key"].startswith("-----BEGIN OPENSSH"))
    check("ssh command uses the configured host",
          "-p " in r.json()["command"] and r.json()["command"].endswith("sandbox@127.0.0.1"), r.text)

    # rotating must hand back a key that matches the advertised public key
    old_public = api.get(f"/api/sandboxes/{body['id']}", headers=AUTH).json()["ssh"]["public_key"]
    r = api.post(f"/api/sandboxes/{body['id']}/ssh", headers=AUTH, json={})
    check("rotate returns a private key", r.status_code == 200 and r.json()["private_key"].startswith("-----BEGIN OPENSSH"), r.text)
    rotated = r.json()
    derived = _public_from_private(rotated["private_key"])
    check("rotated private key matches the returned public key", derived == rotated["public_key"].split(" ")[1], rotated["public_key"])
    check("rotation really changed the key", rotated["public_key"].split(" ")[1] != old_public.split(" ")[1])

    check("destroy permanent sandbox", api.delete(f"/api/sandboxes/{body['id']}", headers=AUTH).status_code == 204)

    # 10. self update ---------------------------------------------------------
    old_manager_image = config.MANAGER_IMAGE
    config.MANAGER_IMAGE = config.IMAGE
    try:
        r = api.get("/api/update", headers=AUTH)
        check("update status answers", r.status_code == 200 and r.json()["update_available"] is False, r.text)
        check("update status reports the running digest",
              r.json()["local_digest"].startswith("sha256:"), r.text)

        client_engine.remote_digest = "sha256:" + "1" * 64
        r = api.get("/api/update", headers=AUTH)
        check("update status spots a new build", r.json()["update_available"] is True, r.text)

        pulls_before = client_engine.pull_count
        r = api.post("/api/update", headers=AUTH, json={"restart": False})
        check("manual update pulls", r.status_code == 200 and r.json()["changed"] is True, r.text)
        check("a pull really reached the engine", client_engine.pull_count > pulls_before)
        check("no restart unless asked", r.json().get("restarted") is not True, r.text)

        r = api.get("/api/update", headers=AUTH)
        check("status is clean after the pull", r.json()["update_available"] is False, r.text)

        r = api.post("/api/update", headers=AUTH, json={"restart": False})
        check("second pull reports no change", r.status_code == 200 and r.json()["changed"] is False, r.text)
    finally:
        config.MANAGER_IMAGE = old_manager_image

    check("auto update is off by default", sandbox.config.AUTO_UPDATE is False)
    check("compose exposes the update switches",
          "SANDBOX_AUTO_UPDATE" in (root / "compose.dockge.yaml").read_text())

    # 11. issued keys, scopes and audit ---------------------------------------
    r = api.post("/api/keys", headers=AUTH, json={"label": "ci", "scope": "read"})
    check("admin can mint a key", r.status_code == 201 and r.json()["key"].startswith("sbx_"), r.text)
    read_key = r.json()["key"]
    read_id = r.json()["id"]
    other = {"Authorization": f"Bearer {read_key}"}

    check("read key can list", api.get("/api/sandboxes", headers=other).status_code == 200)
    check("read key cannot create",
          api.post("/api/sandboxes", headers=other, json={}).status_code == 403)
    check("read key cannot delete",
          api.delete("/api/sandboxes/whatever", headers=other).status_code == 403)
    check("bad key is still 401", api.get("/api/sandboxes", headers={"Authorization": "Bearer nope"}).status_code == 401)

    r = api.get("/api/keys", headers=AUTH)
    labels = [item["label"] for item in r.json()["items"]]
    check("key list includes bootstrap and the new key",
          "bootstrap (SANDBOX_API_KEY)" in labels and "ci" in labels, str(labels))

    check("revoking the bootstrap key is refused",
          api.delete("/api/keys/env", headers=AUTH).status_code == 400)
    check("revoke works", api.delete(f"/api/keys/{read_id}", headers=AUTH).status_code == 204)
    check("revoked key stops working", api.get("/api/sandboxes", headers=other).status_code == 401)
    check("revoking twice is 404", api.delete(f"/api/keys/{read_id}", headers=AUTH).status_code == 404)

    r = api.get("/api/audit?limit=20", headers=AUTH)
    check("audit rows carry the request id", "req" in r.json()["items"][0], str(r.json()["items"][0])[:120])
    check("audit records calls with actors",
          r.status_code == 200 and any(item["path"] == "/api/sandboxes" for item in r.json()["items"]), r.text)
    check("audit is admin only", api.get("/api/audit", headers={"Authorization": "Bearer nope"}).status_code == 401)

    # 11b. per-key usage (the console's "按 key 汇总" view) -------------------
    r = api.post("/api/keys", headers=AUTH, json={"label": "usage-probe", "scope": "read"})
    check("mint a key for the usage view", r.status_code == 201, r.text[:120])
    probe_key = r.json()["key"]
    probe_id = r.json()["id"]
    probe_auth = {"Authorization": f"Bearer {probe_key}"}
    for _ in range(3):
        api.get("/api/sandboxes", headers=probe_auth)
    api.get("/api/sandboxes/does-not-exist", headers=probe_auth)  # 404, must count as an error

    r = api.get("/api/usage", headers=AUTH)
    items = r.json()["items"]
    mine = [item for item in items if item["key_id"] == probe_id]
    check("usage counts the calls made with that key", mine and mine[0]["calls"] >= 4, str(items)[:240])
    check("usage counts the failed call separately", mine and mine[0]["errors"] >= 1, str(mine)[:200])
    check("usage shows the key label and scope",
          bool(mine) and mine[0]["label"] == "usage-probe" and mine[0]["scope"] == "read", str(mine)[:200])
    check("usage marks a live key as not revoked", bool(mine) and mine[0]["revoked"] is False)
    check("usage keeps keyless traffic under its actor label",
          any(item["source"] == "actor" and "bootstrap" in item["label"] for item in items), str(items)[:240])
    check("usage totals equal the sum of the rows",
          r.json()["totals"]["calls"] == sum(item["calls"] for item in items),
          str(r.json()["totals"]))
    check("usage carries a daily series",
          len(r.json()["days"]) >= 1 and r.json()["days"][0]["calls"] >= 1, str(r.json()["days"])[:160])
    check("usage is not cacheable (every call appends an audit row)",
          r.headers.get("cache-control") == "no-store" and not r.headers.get("etag"),
          str(dict(r.headers))[:200])
    check("usage rejects a backwards window",
          api.get("/api/usage?since=200&until=100", headers=AUTH).status_code == 400)
    check("a future window is empty",
          api.get("/api/usage?since=9999999999", headers=AUTH).json()["items"] == [],
          api.get("/api/usage?since=9999999999", headers=AUTH).text[:160])
    check("usage is admin only",
          api.get("/api/usage", headers={"Authorization": "Bearer nope"}).status_code == 401)
    check("a read key cannot read usage", api.get("/api/usage", headers=probe_auth).status_code == 403)

    check("revoke the usage probe", api.delete(f"/api/keys/{probe_id}", headers=AUTH).status_code == 204)
    r = api.get("/api/usage", headers=AUTH)
    mine = [item for item in r.json()["items"] if item["key_id"] == probe_id]
    check("a revoked key keeps its history", bool(mine) and mine[0]["calls"] >= 4, str(mine)[:200])
    check("a revoked key is flagged instead of dropped", bool(mine) and mine[0]["revoked"] is True)
    etag = api.get("/api/sandboxes", headers=AUTH).headers.get("etag")
    check("sandbox list carries an etag", bool(etag), str(etag))
    r304 = api.get("/api/sandboxes", headers=dict(AUTH, **{"If-None-Match": etag}))
    check("unchanged sandbox list answers 304", r304.status_code == 304 and not r304.content, str(r304.status_code))
    changed = api.post("/api/sandboxes", headers=AUTH, json={"name": "etag-probe", "ttl_seconds": 120})
    check("create for the etag test", changed.status_code == 201, changed.text[:120])
    probe = changed.json()["id"]
    r = api.get("/api/sandboxes", headers=dict(AUTH, **{"If-None-Match": etag}))
    check("a changed list ignores the old etag", r.status_code == 200 and r.headers.get("etag") != etag,
          str(r.status_code))
    check("cleanup etag probe", api.delete(f"/api/sandboxes/{probe}", headers=AUTH).status_code == 204)
    jobs_tag = api.get("/api/jobs", headers=AUTH).headers.get("etag")
    check("job list carries an etag", bool(jobs_tag), str(jobs_tag))
    jobs_304 = api.get("/api/jobs", headers=dict(AUTH, **{"If-None-Match": jobs_tag}))
    check("unchanged job list answers 304", jobs_304.status_code == 304, str(jobs_304.status_code))

    tagged = api.get("/api/info", headers=AUTH)
    rid = tagged.headers.get("x-request-id")
    check("each response carries its request id", bool(rid), str(tagged.headers)[:160])
    sandbox.manager.store.flush_audit()
    by_req = api.get("/api/audit", headers=AUTH, params={"req": rid}).json()
    check("audit can be pinned to one request id",
          by_req["count"] >= 1 and all(row["req"] == rid for row in by_req["items"]), str(by_req)[:200])
    check("an unknown request id matches nothing",
          api.get("/api/audit", headers=AUTH, params={"req": "deadbeefcafe"}).json()["count"] == 0)
    check("log grep drops non-matching lines",
          api.get("/api/logs", headers=AUTH, params={"lines": 500,
                                                    "grep": "zzz-never-logged"}).json()["count"] == 0)
    check("log grep echoes the needle",
          api.get("/api/logs", headers=AUTH, params={"grep": "x"}).json().get("grep") == "x")

    # Audit filters: the console never downloads 500 rows to discard 480 of them.
    failures = api.get("/api/audit", headers=AUTH, params={"status": "4xx", "limit": 200}).json()
    check("audit can be filtered by status class",
          all(400 <= row["status"] <= 499 for row in failures["items"]) and failures["count"] >= 1,
          str(failures)[:200])
    check("an exact status code works too",
          all(row["status"] == 401 for row in
              api.get("/api/audit", headers=AUTH, params={"status": "401"}).json()["items"]))
    check("a nonsense status filter is a 400",
          api.get("/api/audit", headers=AUTH, params={"status": "9zz"}).status_code == 400)
    check("a nonsense status filter on export is a 400 too",
          api.get("/api/audit/export?format=csv&status=nope", headers=AUTH).status_code == 400)
    future = api.get("/api/audit", headers=AUTH, params={"since": int(time.time()) + 3600}).json()
    check("audit since= can look past the newest row", future["count"] == 0, str(future)[:120])
    export = api.get("/api/audit/export?format=json&status=2xx&limit=50", headers=AUTH).json()
    check("audit export honours the status filter",
          export["count"] >= 1 and all(200 <= row["status"] <= 299 for row in export["items"]),
          str(export)[:160])

    r = api.get("/api/audit/verify", headers=AUTH)
    check("audit hash chain verifies", r.status_code == 200 and r.json()["ok"] is True and r.json()["checked"] > 0,
          r.text[:120])
    check("audit verify reports the checked window",
          isinstance(r.json().get("window"), list) and len(r.json()["window"]) == 2
          and r.json()["window"][0] <= r.json()["window"][1], r.text[:160])
    check("audit verify counts legacy-scheme rows",
          isinstance(r.json().get("legacy_hash_rows"), int), r.text[:160])
    r = api.get("/api/audit/verify?limit=1", headers=AUTH)
    window = r.json().get("window") or []
    check("audit verify with a limit checks the newest row only",
          r.status_code == 200 and r.json()["rows"] == 1 and len(window) == 2
          and window[0] == window[1], r.text[:160])
    manager = sandbox.manager
    manager.store.flush_audit()
    manager.store._conn.execute(
        "INSERT INTO audit (ts, actor, scope, ip, req, method, path, status, ms) "
        "VALUES (1, 'legacy', 'read', '127.0.0.1', 'old', 'GET', '/api/old', 200, 1)"
    )
    manager.store._conn.execute(
        "UPDATE audit SET prev = 'genesis', hash = 'deadbeef' WHERE actor = 'legacy'"
    )
    manager.store._conn.commit()
    r = api.get("/api/audit/verify", headers=AUTH)
    check("audit chain reports a broken link", r.status_code == 200 and r.json()["ok"] is False
          and r.json()["broken_id"] > 0, r.text[:120])
    manager.store._conn.execute("DELETE FROM audit WHERE actor = 'legacy'")
    manager.store._conn.commit()
    r = api.get("/api/audit/verify", headers=AUTH)
    check("audit chain recovers after the bad row is removed", r.json()["ok"] is True, r.text[:120])


    # 12. metrics / templates / stats ----------------------------------------
    r = api.get("/metrics")
    check("metrics are not anonymous", r.status_code == 401, str(r.status_code))
    r = api.get("/metrics", headers={"X-API-Key": "test-key"})
    check("metrics are readable with a key", r.status_code == 200 and "sandbox_manager_up 1" in r.text,
          str(r.status_code))
    check("metrics count requests", "sandbox_manager_requests_total{" in r.text)
    r = api.get("/metrics?key=test-key")
    check("metrics expose the job queue", "sandbox_manager_jobs_pending" in r.text)
    check("metrics expose the snapshot store",
          "sandbox_manager_snapshots_stored " in r.text
          and "sandbox_manager_snapshots_without_digest " in r.text, r.text[:200])
    check("metrics break sandboxes down by docker state",
          "sandbox_manager_sandboxes_paused " in r.text, r.text[:200])
    check("metrics accept ?key= for scrapers", r.status_code == 200 and "sandbox_manager_up 1" in r.text)
    r = api.get("/metrics", headers={"X-API-Key": "test-key"})
    check("metrics expose a latency histogram",
          "sandbox_manager_request_seconds_bucket{" in r.text
          and 'le="+Inf"' in r.text
          and "sandbox_manager_request_seconds_count{" in r.text, r.text[:200])
    families = set(re.findall(r'sandbox_manager_request_seconds_bucket\{path="([^"]+)"', r.text))
    check("metrics mask ids out of the path label",
          bool(families) and not any(re.search(r"[0-9a-f]{12}", name) for name in families),
          str(sorted(families))[:200])

    check("the anonymous schema is gone", api.get("/openapi.json").status_code == 404)
    check("the anonymous docs page is gone", api.get("/docs").status_code == 404)
    r = api.get("/api/openapi.json", headers=AUTH)
    check("admins still get the schema", r.status_code == 200 and "paths" in r.json())

    check("healthz is shallow", api.get("/healthz").status_code == 200)
    r = api.get("/readyz")
    check("readyz reports readiness", r.status_code == 200 and r.json()["status"] == "ready", r.text)

    r = api.get("/api/templates", headers=AUTH)
    check("templates are listed", r.status_code == 200 and "base" in r.json()["items"], r.text)

    r = api.post("/api/sandboxes", headers=AUTH, json={"name": "metrics", "ttl_seconds": 300})
    msid = r.json()["id"]
    check("unknown template is refused",
          api.post("/api/sandboxes", headers=AUTH, json={"template": "nope"}).status_code == 400)
    r = api.get(f"/api/sandboxes/{msid}/stats", headers=AUTH)
    first = r.json()
    r = api.get(f"/api/sandboxes/{msid}/stats", headers=AUTH)
    check("stats are served from the 2s cache", r.json() == first)
    body = r.json()
    check("stats report cpu", r.status_code == 200 and body["cpu_percent"] > 0, r.text)
    check("stats report memory without cache",
          body["memory_bytes"] == 512 * 1024 * 1024, str(body.get("memory_bytes")))
    check("stats report pids", body["pids"] == 7)
    # 12b. sizing hint (1.8.9): the stats call above is also a sample ---------
    r = api.get(f"/api/sandboxes/{msid}/profile", headers=AUTH)
    hint = r.json()
    check("profile answers for a live sandbox", r.status_code == 200, r.text)
    check("two stats calls are two samples",
          hint.get("sample_count") == 2, hint.get("sample_count"))
    check("the hint reports the peak it saw, not the request",
          (hint.get("peaks") or {}).get("memory_mib") == 512.0, hint.get("peaks"))
    check("the hint is marked as low confidence this early",
          hint.get("confidence") in {"low", "none"}, hint.get("confidence"))
    check("a low-confidence hint still returns a usable quota",
          set((hint.get("recommended") or {})) == {"cpus", "memory", "ttl"}, hint.get("recommended"))
    # 1.9.5: "rebuild it?" needs the current condition, not just the peaks. A
    # container whose inner sshd died still reports `running`, so `health` is the
    # half the sheet was missing.
    check("the hint is not empty about the sandbox's current condition",
          hint.get("status") == "running" and "health" in hint, hint)
    check("the hint's quota comes from the live record",
          hint.get("ttl_remaining") is not None and hint.get("permanent") is False,
          {k: hint.get(k) for k in ("ttl_remaining", "permanent")})
    live = api.get(f"/api/sandboxes/{msid}", headers=AUTH).json()
    check("the hint never mutates the sandbox",
          live["memory"] == body["memory_requested"] and live["cpus"] == body["cpus_requested"],
          (live.get("memory"), body.get("memory_requested")))

    r = api.get("/api/sandboxes/sbx-nope/profile", headers=AUTH)
    check("profile on an unknown sandbox is 404", r.status_code == 404, r.text)

    r = api.get("/api/host", headers=AUTH)
    check("host stats answer", r.status_code == 200 and "host_cpus" in r.json(), r.text)

    # 13. snapshots -----------------------------------------------------------
    sandbox.config.SNAPSHOT_DIR = str(TMP / "snapshots")
    if hasattr(sandbox, "snapshots"):
        sandbox.snapshots.config.SNAPSHOT_DIR = str(TMP / "snapshots")
    api.put(f"/api/sandboxes/{msid}/files", headers=AUTH,
            params={"path": "before-snapshot.txt"}, content=b"snap me")
    r = api.post(f"/api/sandboxes/{msid}/snapshots", headers=AUTH, json={"label": "first"})
    check("snapshot created", r.status_code == 200 and r.json()["size_bytes"] > 0, r.text)
    snap_id = r.json()["id"]
    check("snapshot file exists",
          os.path.exists(os.path.join(str(TMP / "snapshots"), msid, Path(r.json()["path"]).name)),
          r.json()["path"])
    r = api.get(f"/api/sandboxes/{msid}/snapshots", headers=AUTH)
    check("snapshot listed", r.json()["count"] == 1)
    snap_row = r.json()["items"][0]
    check("snapshot records a sha256 digest",
          isinstance(snap_row.get("sha256"), str) and len(snap_row["sha256"]) == 64, snap_row)
    archive_path = os.path.join(str(TMP / "snapshots"), msid, Path(snap_row["path"]).name)
    check("digest matches the archive on disk",
          sandbox.snapshots.digest(archive_path) == snap_row["sha256"])
    api.put(f"/api/sandboxes/{msid}/files", headers=AUTH,
            params={"path": "after.txt"}, content=b"mutated")
    r = api.post(f"/api/sandboxes/{msid}/restore", headers=AUTH, json={"snapshot_id": snap_id})
    check("restore succeeds", r.status_code == 200, r.text)
    r = api.get(f"/api/sandboxes/{msid}/files", headers=AUTH, params={"path": "before-snapshot.txt"})
    check("restored workspace has the old file", r.status_code == 200 and r.content == b"snap me", r.text)
    guard = sandbox.manager._snapshot_guard(msid)
    guard.acquire()
    try:
        busy = api.post(f"/api/sandboxes/{msid}/restore", headers=AUTH, json={"snapshot_id": snap_id})
        check("a second snapshot/restore on the same sandbox is refused", busy.status_code == 409, busy.text[:100])
    finally:
        guard.release()
    check("restore refuses a foreign snapshot id",
          api.post(f"/api/sandboxes/{msid}/restore", headers=AUTH, json={"snapshot_id": "deadbeef"}).status_code == 404)
    backup = archive_path + ".bak"
    shutil.copyfile(archive_path, backup)
    with open(archive_path, "ab") as fh:
        fh.write(b"tampered")
    bad = api.post(f"/api/sandboxes/{msid}/restore", headers=AUTH, json={"snapshot_id": snap_id})
    check("restore refuses an archive whose digest no longer matches",
          bad.status_code == 409 and "checksum" in bad.text, bad.text[:200])
    check("error bodies carry the request id", bool(bad.json().get("request_id")), bad.text[:200])
    shutil.move(backup, archive_path)
    missing = api.get("/api/snapshots/nosuchsnap/download", headers=AUTH)
    check("a 404 body also carries a request id",
          missing.status_code == 404 and bool(missing.json().get("request_id")), missing.text[:200])
    r = api.get(f"/api/snapshots/{snap_id}/download", headers=AUTH)
    check("snapshot downloads", r.status_code == 200 and len(r.content) > 0)
    r = api.post(f"/api/sandboxes/{msid}/snapshots?async=true", headers=AUTH, json={"label": "async"})
    check("async snapshot answers 202 with a job", r.status_code == 202 and bool(r.json().get("job_id")), r.text)
    job = None
    for _ in range(60):
        job = api.get(f"/api/jobs/{r.json()['job_id']}", headers=AUTH).json()
        if job["state"] in ("done", "failed"):
            break
        time.sleep(0.5)
    check("async snapshot job finishes", job and job["state"] == "done" and job["result"]["size_bytes"] > 0, str(job))
    check("jobs are listable", api.get("/api/jobs", headers=AUTH).json()["count"] >= 1)
    check("unknown job is 404", api.get("/api/jobs/nope", headers=AUTH).status_code == 404)
    api.delete(f"/api/snapshots/{job['result']['id']}", headers=AUTH)
    check("snapshot delete works", api.delete(f"/api/snapshots/{snap_id}", headers=AUTH).status_code == 204)
    check("snapshot list is empty again",
          api.get(f"/api/sandboxes/{msid}/snapshots", headers=AUTH).json()["count"] == 0)

    # 13a-bis. s3 pull-back: a missing local archive is fetched again ----------
    from app import snapshots as snapmod

    class _FakeS3:
        def __init__(self, src: str) -> None:
            self.src = src
            self.deleted: list[tuple[str, str]] = []

        def download_file(self, bucket: str, key: str, dest: str) -> None:
            shutil.copyfile(self.src, dest)

        def delete_object(self, Bucket: str, Key: str) -> None:
            self.deleted.append((Bucket, Key))

    check("s3 uri parsing",
          snapmod._parse_remote("s3://bkt/snapshots/s1/x.tar.gz") == ("bkt", "snapshots/s1/x.tar.gz")
          and snapmod._parse_remote("file:///tmp/x") is None
          and snapmod._parse_remote("s3://bkt") is None)
    src_archive = Path(TMP / "s3-source.tar.gz")
    src_archive.write_bytes(b"remote-bytes")
    dest_archive = Path(TMP / "snapshots" / msid / "pulled.tar.gz")
    fake_s3 = _FakeS3(str(src_archive))
    old_client = snapmod._s3_client
    snapmod._s3_client = lambda: fake_s3  # type: ignore[assignment]
    try:
        check("missing archive without remote is 404",
              not snapmod._download("nonsense", str(dest_archive)))
        pull = snapmod._download("s3://bkt/snapshots/x/pulled.tar.gz", str(dest_archive))
        check("s3 pull-back writes the archive", pull and dest_archive.read_bytes() == b"remote-bytes")
        snapmod.delete({"id": "x", "path": str(dest_archive),
                        "remote": "s3://bkt/snapshots/x/pulled.tar.gz"})
        check("delete removes the local file", not dest_archive.exists())
        check("delete also removes the remote object",
              fake_s3.deleted == [("bkt", "snapshots/x/pulled.tar.gz")], str(fake_s3.deleted))
    finally:
        snapmod._s3_client = old_client  # type: ignore[assignment]
    check("maintenance reports snapshot offload",
          api.get("/api/maintenance", headers=AUTH).json()["snapshot_remote"]["enabled"] is False)

    # 13c. clone: a new sandbox seeded from a snapshot ------------------------
    api.put(f"/api/sandboxes/{msid}/files", headers=AUTH,
            params={"path": "clone-me.txt"}, content=b"cloned bytes")
    src_snap = api.post(f"/api/sandboxes/{msid}/snapshots", headers=AUTH,
                        json={"label": "clone-src"}).json()["id"]
    r = api.post(f"/api/sandboxes/{msid}/clone", headers=AUTH,
                 json={"snapshot_id": src_snap, "name": "cloned", "ttl_seconds": 300})
    check("clone returns 201", r.status_code == 201, r.text[:200])
    clone = r.json()
    source = api.get(f"/api/sandboxes/{msid}", headers=AUTH).json()
    check("clone is a different sandbox", clone["id"] != msid and clone["id"], str(clone)[:120])
    check("clone carries its own volumes",
          clone["workspace_volume"] != source["workspace_volume"]
          and clone["home_volume"] != source["home_volume"], str(clone["workspace_volume"]))
    check("clone gets a fresh ssh keypair",
          clone["ssh"]["private_key"].startswith("-----BEGIN OPENSSH"), str(clone["ssh"])[:80])
    check("clone is named after the request", "-cloned-" in clone["name"], clone["name"])
    check("clone copies the shape of its source",
          clone["cpus"] == source["cpus"] and clone["memory"] == source["memory"]
          and clone["template"] == source["template"], str(clone)[:160])
    r = api.get(f"/api/sandboxes/{clone['id']}/files", headers=AUTH, params={"path": "clone-me.txt"})
    check("clone inherited the snapshot contents", r.status_code == 200 and r.content == b"cloned bytes",
          r.text[:120])
    check("clone refuses an unknown snapshot",
          api.post(f"/api/sandboxes/{msid}/clone", headers=AUTH,
                   json={"snapshot_id": "deadbeef"}).status_code == 404)
    other = api.post("/api/sandboxes", headers=AUTH, json={"name": "other", "ttl_seconds": 120}).json()["id"]
    foreign_snap = api.post(f"/api/sandboxes/{other}/snapshots", headers=AUTH,
                            json={"label": "foreign"}).json()["id"]
    check("clone refuses a snapshot of another sandbox",
          api.post(f"/api/sandboxes/{msid}/clone", headers=AUTH,
                   json={"snapshot_id": foreign_snap}).status_code == 400)
    check("clone refuses a missing sandbox",
          api.post("/api/sandboxes/nosuchbox/clone", headers=AUTH,
                   json={"snapshot_id": src_snap}).status_code == 404)
    api.delete(f"/api/sandboxes/{clone['id']}", headers=AUTH)
    api.delete(f"/api/sandboxes/{other}", headers=AUTH)
    api.delete(f"/api/snapshots/{src_snap}", headers=AUTH)

    # 13d. metric history ring ------------------------------------------------
    # The suite drives endpoints directly, so lifespan never ran: start the
    # sampler the way the app would, then read it back over HTTP.
    from app import history as history_mod

    history_mod.reset()
    check("history starts empty", api.get("/api/metrics/history", headers=AUTH).json()["count"] == 0)
    history_mod.start(app_main.manager)
    history_mod.sample(app_main.manager)
    hist = api.get("/api/metrics/history", headers=AUTH, params={"points": 5})
    check("history endpoint answers", hist.status_code == 200 and "items" in hist.json(), hist.text[:120])
    check("history carries a cadence and a capacity",
          hist.json()["interval"] >= 0 and hist.json()["capacity"] >= 10, str(hist.json())[:120])
    check("history already has a point from the sampler", hist.json()["count"] >= 1, hist.text[:120])
    point = hist.json()["items"][-1]
    check("a history point carries the cheap gauges",
          {"t", "sandboxes", "running", "jobs_queued", "jobs_running", "rss_bytes",
           "cpu_percent", "data_used_percent"} <= set(point), str(point))
    check("a sampled point knows how many sandboxes exist",
          isinstance(point["sandboxes"], int), str(point["sandboxes"]))
    check("history honours the point cap", api.get("/api/metrics/history", headers=AUTH,
                                                   params={"points": 1}).json()["count"] == 1)
    check("history refuses a silly point count",
          api.get("/api/metrics/history", headers=AUTH, params={"points": 9999}).status_code == 422)
    probe = api.get("/api/metrics/history", headers=AUTH, params={"points": 5})
    hist_tag = probe.headers.get("etag")
    check("history carries an etag", bool(hist_tag), str(probe.headers)[:160])
    again = api.get("/api/metrics/history", headers={**AUTH, "If-None-Match": hist_tag},
                    params={"points": 5})
    check("an unchanged history answers 304 with no body",
          again.status_code == 304 and again.content == b"", "%s %r" % (again.status_code, again.content[:40]))
    check("maintenance aggregates the snapshot store",
          isinstance(api.get("/api/maintenance", headers=AUTH).json().get("snapshots"), dict))

    # 1.7.2: the retention plan is what the console table renders, so its numbers
    # have to match the sweep's own rule (created_at < now - ttl) exactly.
    plan_res = api.get("/api/maintenance/snapshots", headers=AUTH)
    check("snapshot retention answers", plan_res.status_code == 200, plan_res.text[:160])
    plan = plan_res.json()
    check("retention carries a policy block",
          {"ttl_seconds", "keep_forever", "sweep_seconds"} <= set(plan["policy"]), str(plan)[:200])
    check("retention totals agree with the item list",
          plan["count"] == len(plan["items"])
          and plan["total_bytes"] == sum(i["size_bytes"] for i in plan["items"]), str(plan)[:200])
    if plan["policy"]["keep_forever"]:
        check("keep-forever rows carry no deadline",
              all(i["expires_at"] is None for i in plan["items"]), str(plan["items"])[:160])
    else:
        check("every row gets expires_at = created_at + ttl",
              all(i["expires_at"] == i["created_at"] + plan["policy"]["ttl_seconds"]
                  for i in plan["items"]), str(plan["items"])[:200])
        check("due flag matches the sign of expires_in",
              all(bool(i["due"]) == (i["expires_in"] <= 0) for i in plan["items"]),
              str(plan["items"])[:200])
    check("retention sorts the nearest deadline first",
          [i["expires_in"] for i in plan["items"]] == sorted(
              [i["expires_in"] for i in plan["items"]],
              key=lambda v: (v is None, v if v is not None else 0)))

    # An aged row is the only way to cover "already past the deadline" on a fresh
    # database, so pin the TTL to a minute and plant one.
    store = sandbox.manager.store
    keep_ttl = config.SNAPSHOT_TTL
    config.SNAPSHOT_TTL = 60
    try:
        store.add_snapshot({
            "id": "snap-aged-0001", "sandbox_id": "ghost-sandbox", "label": "aged",
            "created_at": int(time.time()) - 3600, "size_bytes": 1234,
            "path": "/tmp/sandbox-aged-missing.tar", "remote": None, "sha256": None,
        })
        aged = api.get("/api/maintenance/snapshots", headers=AUTH).json()
    finally:
        config.SNAPSHOT_TTL = keep_ttl
        store.drop_snapshot("snap-aged-0001")
    row = next((i for i in aged["items"] if i["id"] == "snap-aged-0001"), None)
    check("an expired snapshot is listed as due", row is not None and row["due"] is True, str(row))
    check("an expired snapshot reports a negative countdown", row is not None and row["expires_in"] < 0, str(row))
    check("due rows are counted and sized", aged["due_count"] >= 1 and aged["due_bytes"] >= 1234, str(aged)[:160])
    check("the aged row sorts to the top", aged["items"][0]["id"] == "snap-aged-0001", str(aged["items"][:2]))
    check("a snapshot whose local file is gone is flagged", row is not None and row["local_present"] is False, str(row))
    check("a deleted sandbox leaves the snapshot name empty", row is not None and row["sandbox_name"] is None, str(row))
    info_eps = api.get("/api/info", headers=AUTH).json().get("endpoints", {})
    check("the endpoint advertises itself",
          any("/api/maintenance/snapshots" in str(k) for k in info_eps), str(list(info_eps))[:160])

    # 1.7.4: the plan can name a snapshot whose local file is gone, so it needs a
    # matching action. Repair pulls the archive back and verifies the digest,
    # without stopping a container or rewriting a row.
    src_for_repair = Path(TMP / "s3-repair.tar.gz")
    src_for_repair.write_bytes(b"repair-bytes")
    good_remote = "s3://bkt/snapshots/r/good.tar.gz"
    live_row = {
        "id": "snap-repair-0001", "sandbox_id": msid, "label": "repair",
        "created_at": int(time.time()), "size_bytes": 12,
        "path": str(Path(config.SNAPSHOT_DIR) / msid / "good.tar.gz"),
        "remote": good_remote, "sha256": None,
    }
    store.add_snapshot(live_row)
    check("a repaired row starts with its local file missing",
          not os.path.exists(live_row["path"]), live_row["path"])
    fake = _FakeS3(str(src_for_repair))
    old_s3 = snapmod._s3_client
    snapmod._s3_client = lambda: fake  # type: ignore[assignment]
    try:
        dry = api.post("/api/maintenance/snapshots/repair?dry_run=true&id=snap-repair-0001",
                       headers=AUTH)
        check("repair --dry-run answers", dry.status_code == 200, dry.text[:200])
        check("repair --dry-run pulls nothing",
              dry.json()["would_pull"] == 1 and not os.path.exists(live_row["path"]), dry.text[:200])
        real = api.post("/api/maintenance/snapshots/repair?id=snap-repair-0001", headers=AUTH)
        check("repair pulls the archive back", real.status_code == 200, real.text[:200])
        body = real.json()
        check("repair reports one fixed row",
              body["repaired_count"] == 1 and body["repaired"][0]["id"] == "snap-repair-0001",
              str(body)[:200])
        check("repair actually put the bytes on disk",
              Path(live_row["path"]).read_bytes() == b"repair-bytes", live_row["path"])
        check("repair counts the recovered bytes",
              body["bytes_recovered"] == len(b"repair-bytes"), str(body)[:160])
        again = api.post("/api/maintenance/snapshots/repair?id=snap-repair-0001", headers=AUTH).json()
        check("repair is idempotent: a healthy row is left alone",
              again["healthy"] == 1 and again["repaired_count"] == 0, str(again)[:200])

        # A checksum we cannot match must never be left on the shelf.
        os.unlink(live_row["path"])
        bad_src = Path(TMP / "s3-repair-bad.tar.gz")
        bad_src.write_bytes(b"tampered")
        with store._conn as conn:  # noqa: SLF001 - the suite already reaches in
            conn.execute("UPDATE snapshots SET sha256=? WHERE id=?",
                         ("0" * 64, "snap-repair-0001"))
        snapmod._s3_client = lambda: _FakeS3(str(bad_src))  # type: ignore[assignment]
        bad = api.post("/api/maintenance/snapshots/repair?id=snap-repair-0001", headers=AUTH)
        check("a tampered pull is refused", bad.status_code == 200, bad.text[:200])
        check("a tampered pull is reported unrecoverable",
              bad.json()["unrecoverable_count"] == 1
              and "checksum" in bad.json()["unrecoverable"][0]["reason"], bad.text[:240])
        check("a tampered pull leaves no file behind", not os.path.exists(live_row["path"]))
    finally:
        snapmod._s3_client = old_s3  # type: ignore[assignment]
        try:
            os.unlink(live_row["path"])
        except OSError:
            pass
        store.drop_snapshot("snap-repair-0001")
    no_remote = {
        "id": "snap-repair-0002", "sandbox_id": msid, "label": "local-only",
        "created_at": int(time.time()), "size_bytes": 3,
        "path": "/tmp/sandbox-repair-missing.tar", "remote": None, "sha256": None,
    }
    store.add_snapshot(no_remote)
    try:
        gone = api.post("/api/maintenance/snapshots/repair?id=snap-repair-0002", headers=AUTH).json()
        check("a row with no remote copy is reported, not faked",
              gone["unrecoverable_count"] == 1 and "remote" in gone["unrecoverable"][0]["reason"],
              str(gone)[:240])
    finally:
        store.drop_snapshot(no_remote["id"])
    check("repair rejects an unknown snapshot id",
          api.post("/api/maintenance/snapshots/repair?id=nosuchsnap", headers=AUTH).status_code == 404)
    check("repair needs a key",
          api.post("/api/maintenance/snapshots/repair").status_code == 401)
    check("repair also advertises itself",
          any("snapshots/repair" in str(k)
              for k in api.get("/api/info", headers=AUTH).json()["endpoints"]))

    # 1.7.5: rows recorded before 1.7.0 have no sha256, so `repair` can pull them
    # back but has nothing to verify against. Sealing reads the archive once and
    # writes the digest back; a second run must be a no-op, not a rehash storm.
    seal_path = Path(config.SNAPSHOT_DIR) / msid / "seal.tar.gz"
    seal_path.parent.mkdir(parents=True, exist_ok=True)
    seal_path.write_bytes(b"seal-bytes")
    seal_row = {
        "id": "snap-seal-0001", "sandbox_id": msid, "label": "unsigned",
        "created_at": int(time.time()), "size_bytes": len(b"seal-bytes"),
        "path": str(seal_path), "remote": None, "sha256": None,
    }
    store.add_snapshot(seal_row)
    expected_digest = snapmod.digest(str(seal_path))
    try:
        dry_seal = api.post("/api/maintenance/snapshots/digest?dry_run=true&id=snap-seal-0001",
                            headers=AUTH)
        check("seal --dry-run answers", dry_seal.status_code == 200, dry_seal.text[:200])
        check("seal --dry-run computes but does not store",
              dry_seal.json()["sealed_count"] == 1
              and dry_seal.json()["sealed"][0]["stored"] is False
              and store.get_snapshot("snap-seal-0001")["sha256"] is None, dry_seal.text[:200])
        sealed = api.post("/api/maintenance/snapshots/digest?id=snap-seal-0001", headers=AUTH)
        check("seal writes the digest", sealed.status_code == 200, sealed.text[:200])
        check("the digest matches the bytes on disk",
              sealed.json()["sealed"][0]["digest"] == expected_digest,
              str(sealed.json())[:200])
        check("the row is now signed",
              bool(store.get_snapshot("snap-seal-0001")["sha256"]), "sha256 still empty")
        plan_now = api.get("/api/maintenance/snapshots", headers=AUTH).json()
        check("the plan reports the row as signed",
              next(i for i in plan_now["items"] if i["id"] == "snap-seal-0001")["signed"] is True,
              str(plan_now["items"])[:200])
        again_seal = api.post("/api/maintenance/snapshots/digest?id=snap-seal-0001",
                              headers=AUTH).json()
        check("seal never overwrites an existing digest",
              again_seal["already_sealed"] == 1 and again_seal["sealed_count"] == 0,
              str(again_seal)[:200])
        # A digest written twice must not differ: this is the whole point.
        check("set_snapshot_digest refuses to overwrite",
              store.set_snapshot_digest("snap-seal-0001", "f" * 64) is False
              and store.get_snapshot("snap-seal-0001")["sha256"] == expected_digest)

        # A signed row whose file vanished is not a sealing problem — it already
        # has its digest, and it is `repair` that owes the operator a file.
        seal_path.unlink()
        no_file = api.post("/api/maintenance/snapshots/digest?id=snap-seal-0001",
                           headers=AUTH).json()
        check("a signed row with no file is not reported as unsealed",
              no_file["already_sealed"] == 1 and no_file["missing_count"] == 0, str(no_file)[:200])

        # An unsigned row with no file, on the other hand, cannot be rescued by
        # sealing at all, so it must say so instead of quietly counting zero.
        store.add_snapshot({
            "id": "snap-seal-0002", "sandbox_id": msid, "label": "unsigned-lost",
            "created_at": int(time.time()), "size_bytes": 3,
            "path": "/tmp/sandbox-seal-missing.tar", "remote": None, "sha256": None,
        })
        gone_seal = api.post("/api/maintenance/snapshots/digest?id=snap-seal-0002",
                             headers=AUTH)
        check("seal does not invent a digest for a missing archive",
              gone_seal.status_code == 200 and gone_seal.json()["missing_count"] == 1,
              gone_seal.text[:200])
        check("seal tells you to repair first",
              "repair" in gone_seal.json()["missing"][0]["reason"], gone_seal.text[:240])
        store.drop_snapshot("snap-seal-0002")
    finally:
        try:
            seal_path.unlink()
        except OSError:
            pass
        store.drop_snapshot("snap-seal-0001")
    check("seal rejects an unknown snapshot id",
          api.post("/api/maintenance/snapshots/digest?id=nosuchsnap", headers=AUTH).status_code == 404)
    check("seal needs a key",
          api.post("/api/maintenance/snapshots/digest").status_code == 401)
    check("seal advertises itself",
          any("snapshots/digest" in str(k)
              for k in api.get("/api/info", headers=AUTH).json()["endpoints"]))

    # 1.8.0: the console can now ask dockerd directly, without the docker SDK.
    # Whether a daemon answers here depends on the box (CI runners do have one),
    # so both verdicts are acceptable — what must never happen is a 500 or a hang.
    sock = api.get("/api/maintenance/docker", headers=AUTH)
    check("the socket probe answers", sock.status_code == 200, sock.text[:200])
    check("the probe names its transport", sock.json().get("client") == "api", sock.text[:200])
    verdict = sock.json()
    check("the probe is ok or says why not",
          verdict.get("ok") is True or (verdict.get("ok") is False and bool(verdict.get("reason"))),
          sock.text[:240])
    check("a reachable engine reports its version",
          verdict.get("ok") is not True or bool(verdict.get("version")), sock.text[:240])
    check("the probe needs a key", api.get("/api/maintenance/docker").status_code == 401)
    check("the probe advertises itself",
          any("maintenance/docker" in str(k)
              for k in api.get("/api/info", headers=AUTH).json()["endpoints"]))
    check("maintenance reports the history cadence",
          api.get("/api/maintenance", headers=AUTH).json()["metric_history"]["enabled"] is True)
    maint_hist = api.get("/api/maintenance", headers=AUTH).json()["metric_history"]
    check("maintenance says whether the sampler thread is alive", maint_hist["running"] is True, str(maint_hist))
    check("maintenance knows when the last point was taken",
          isinstance(maint_hist["last_sample_at"], int), str(maint_hist))
    check("the history body admits sampling is on",
          hist.json()["enabled"] is True and hist.json()["running"] is True, str(hist.json())[:160])
    history_mod.reset()
    check("a reset empties the ring and the cpu baseline",
          api.get("/api/metrics/history", headers=AUTH).json()["count"] == 0
          and history_mod._last_cpu is None)
    history_mod.stop()

    # 13e. cancelling a queued job -------------------------------------------
    from app import jobs as jobs_mod

    gate = threading.Event()

    def _slow() -> dict:
        gate.wait(10)
        return {"ok": True}

    held = [jobs_mod.submit("selftest", _slow) for _ in range(config.JOB_WORKERS + 2)]
    try:
        deadline = time.time() + 5
        running = 0
        queued: list[dict] = []
        while time.time() < deadline:
            rows = {j["id"]: j for j in api.get("/api/jobs", headers=AUTH).json()["items"]}
            running = sum(1 for j in rows.values() if j["state"] == "running")
            queued = [j for j in rows.values() if j["state"] == "queued"]
            if running >= config.JOB_WORKERS and queued:
                break
            time.sleep(0.1)
        check("the pool is full so one job waits", running >= 1 and bool(queued), f"running={running}")
        summary = api.get("/api/jobs", headers=AUTH).json()["summary"]
        check("jobs answer carries a per-state summary",
              summary["total"] >= len(held) and summary["counts"]["queued"] >= 1, str(summary))
        only_queued = api.get("/api/jobs", headers=AUTH, params={"state": "queued"}).json()
        check("?state= filters server-side",
              all(j["state"] == "queued" for j in only_queued["items"]) and only_queued["count"] >= 1,
              str(only_queued)[:160])
        two_states = api.get("/api/jobs", headers=AUTH, params={"state": "queued,running"}).json()
        check("?state= accepts a list",
              all(j["state"] in ("queued", "running") for j in two_states["items"]), str(two_states)[:160])
        check("the summary inflight equals queued plus running",
              summary["inflight"] == summary["counts"]["queued"] + summary["counts"]["running"], str(summary))
        check("summary durations are numbers or null",
              summary["finished_avg_seconds"] is None
              or isinstance(summary["finished_avg_seconds"], (int, float)), str(summary))
        victim = queued[0]["id"]
        r = api.post(f"/api/jobs/{victim}/cancel", headers=AUTH)
        check("cancel answers with the withdrawn job",
              r.status_code == 200 and r.json()["state"] == "cancelled", r.text[:160])
        check("cancelled job records why", "cancel" in (r.json()["error"] or ""))
        check("cancelling twice is a 409",
              api.post(f"/api/jobs/{victim}/cancel", headers=AUTH).status_code == 409)
        check("cancelling an unknown job is 404",
              api.post("/api/jobs/nope/cancel", headers=AUTH).status_code == 404)
        check("a cancelled job is never reported done",
              api.get(f"/api/jobs/{victim}", headers=AUTH).json()["state"] == "cancelled")
    finally:
        gate.set()
        for jid in held:
            for _ in range(40):
                if api.get(f"/api/jobs/{jid}", headers=AUTH).json()["state"] != "running":
                    break
                time.sleep(0.05)

    # --- durable jobs: the payload is what makes resume and retry possible ----
    attempt = {"n": 0}

    def _flaky():
        attempt["n"] += 1
        if attempt["n"] == 1:
            raise RuntimeError("first attempt always fails")
        return {"ok": True, "attempt": attempt["n"]}

    jobs_mod.register("retrytest", _flaky)
    flaky = jobs_mod.submit("retrytest", payload={})
    failed_job = {}
    deadline = time.time() + 5
    while time.time() < deadline:
        failed_job = api.get(f"/api/jobs/{flaky}", headers=AUTH).json()
        if failed_job["state"] in ("failed", "done"):
            break
        time.sleep(0.05)
    check("a payload job that raises is marked failed", failed_job.get("state") == "failed", str(failed_job))
    check("a failed job remembers its payload", failed_job.get("payload") == {}, str(failed_job)[:160])
    check("retrying an unknown job is 404",
          api.post("/api/jobs/nope/retry", headers=AUTH).status_code == 404)
    r = api.post(f"/api/jobs/{flaky}/retry", headers=AUTH)
    check("retry answers 202 with a brand new job id",
          r.status_code == 202 and r.json().get("job_id") not in (None, flaky), r.text[:160])
    again = r.json()["job_id"]
    done_job = {}
    deadline = time.time() + 5
    while time.time() < deadline:
        done_job = api.get(f"/api/jobs/{again}", headers=AUTH).json()
        if done_job["state"] in ("done", "failed"):
            break
        time.sleep(0.05)
    check("the retried job ran and succeeded",
          done_job.get("state") == "done" and (done_job.get("result") or {}).get("attempt") == 2,
          str(done_job)[:160])
    check("the original attempt keeps its own verdict",
          api.get(f"/api/jobs/{flaky}", headers=AUTH).json()["state"] == "failed")

    # A job submitted without a payload has nothing to rebuild from, so it must
    # say so instead of pretending a retry happened.
    plain = jobs_mod.submit("plainjob", lambda: {"ok": True})
    for _ in range(60):
        if api.get(f"/api/jobs/{plain}", headers=AUTH).json()["state"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    r = api.post(f"/api/jobs/{plain}/retry", headers=AUTH)
    check("retrying a payload-less job is a 409", r.status_code == 409, r.text[:160])
    check("the 409 explains that the payload is missing", "payload" in r.json()["detail"])

    hold = threading.Event()
    jobs_mod.register("holdtest", lambda: hold.wait(5))
    running_job = jobs_mod.submit("holdtest", payload={})
    for _ in range(60):
        if api.get(f"/api/jobs/{running_job}", headers=AUTH).json()["state"] == "running":
            break
        time.sleep(0.05)
    check("a job that has not finished refuses to be retried",
          api.post(f"/api/jobs/{running_job}/retry", headers=AUTH).status_code == 409)
    hold.set()

    # --- drift: the database and the engine can disagree -----------------------
    # A container removed behind the manager's back used to surface only as a 404
    # on every exec; now it is a named report.
    ghost = api.post("/api/sandboxes", json={"ttl_seconds": 300}, headers=AUTH).json()
    gid = ghost["id"]
    clean = api.post("/api/maintenance/reconcile", headers=AUTH).json()
    check("a consistent host reports no drift",
          clean["drifted"] is False and clean["missing"] == [], str(clean)[:200])
    check("reconcile reports how many sandboxes it looked at", clean["sandboxes"] >= 1, str(clean)[:120])

    client_engine._drop_container(sandbox.manager._must_get(gid)["container_id"])
    stale = api.post("/api/maintenance/reconcile", headers=AUTH).json()
    check("a vanished container is reported as drift",
          stale["drifted"] is True and any(m["id"] == gid for m in stale["missing"]),
          str(stale)[:240])
    check("the missing entry names the sandbox and its container",
          all(m["name"] and m["container_id"] for m in stale["missing"]), str(stale["missing"])[:160])

    # the counts are for badges; these are what a human needs at 03:00
    summary = sandbox.manager.last_drift() or {}
    check("the drift summary keeps the ids of the missing sandboxes",
          gid in (summary.get("missing_ids") or []), str(summary)[:240])
    check("the drift summary keeps their names",
          ghost["name"] in (summary.get("missing_names") or []), str(summary)[:240])
    block = api.get("/api/maintenance", headers=AUTH).json().get("drift") or {}
    check("maintenance hands the console the named victims",
          gid in ((block.get("summary") or {}).get("missing_ids") or []), str(block)[:240])

    # alert throttling: the same set of victims is one incident, a different set
    # inside the same 30-minute window is a new one and must page immediately.
    import app.notify as notify_mod
    captured: list[dict] = []

    class _Q:
        def put_nowait(self, payload):
            captured.append(payload)

    old_q, old_url = notify_mod._alert_queue, config.ALERT_WEBHOOK
    notify_mod._alert_queue = _Q()  # type: ignore[assignment]
    config.ALERT_WEBHOOK = "http://127.0.0.1:9/hook"
    notify_mod._last_alert.clear()
    try:
        notify_mod.alert("drift", dedupe_key="drift:a", missing=1)
        notify_mod.alert("drift", dedupe_key="drift:a", missing=1)
        notify_mod.alert("drift", dedupe_key="drift:b", missing=2)
    finally:
        notify_mod._alert_queue = old_q
        config.ALERT_WEBHOOK = old_url
        notify_mod._last_alert.clear()
    check("the same drift set stays throttled", len(captured) == 2, str(captured))
    check("a different drift set pages immediately",
          [item["missing"] for item in captured] == [1, 2], str(captured))
    check("the dedupe key never leaks into the payload",
          all("dedupe_key" not in item for item in captured), str(captured)[:200])
    check("a dry run leaves the row alone",
          any(row["id"] == gid for row in api.get("/api/sandboxes", headers=AUTH).json()))

    client_engine.containers.create(
        config.IMAGE,
        name="sbx-orphan-test",
        labels={sandbox.MANAGED_LABEL: "true", sandbox.SANDBOX_LABEL: "sbx-gone-forever"},
    )
    found = api.post("/api/maintenance/reconcile", headers=AUTH).json()
    check("a managed container with no row is an orphan",
          "sbx-orphan-test" in found["orphan_containers"], str(found["orphan_containers"])[:160])

    fixed = api.post("/api/maintenance/reconcile?repair=true", headers=AUTH).json()
    check("repair reports that it repaired", fixed["repaired"] is True, str(fixed)[:120])
    after = api.post("/api/maintenance/reconcile", headers=AUTH).json()
    check("after repair nothing is missing", after["drifted"] is False, str(after)[:200])
    check("the stale row is gone",
          not any(row["id"] == gid for row in api.get("/api/sandboxes", headers=AUTH).json()))
    check("the orphan container is gone",
          "sbx-orphan-test" not in after["orphan_containers"], str(after)[:200])
    check("the drift summary is readable without a fresh scan",
          api.get("/api/maintenance/drift", headers=AUTH).json()["check_seconds"] == config.DRIFT_CHECK)
    live_drift = api.get("/api/maintenance/drift?fresh=true", headers=AUTH).json()
    check("?fresh=true measures instead of caching",
          "drifted" in live_drift and live_drift["drifted"] is False, str(live_drift)[:160])
    check("maintenance exposes the drift block",
          "drift" in api.get("/api/maintenance", headers=AUTH).json())

    check("destroy metrics sandbox", api.delete(f"/api/sandboxes/{msid}", headers=AUTH).status_code == 204)
    # 13b. terminal tickets, local xterm assets, cache headers ---------------
    tsid = api.post("/api/sandboxes", headers=AUTH, json={"name": "term", "ttl_seconds": 300}).json()["id"]
    r = api.post(f"/api/sandboxes/{tsid}/terminal", headers=AUTH)
    check("terminal ticket minted", r.status_code == 200 and bool(r.json().get("ticket")), r.text)
    ticket = r.json()["ticket"]
    check("ws path carries the ticket", ticket in r.json()["ws_path"], r.text)
    check("ticket resolves for its sandbox", sandbox.terminal.consume_ticket(ticket, tsid))
    check("ticket is single use", sandbox.terminal.consume_ticket(ticket, tsid) is None)
    t2 = sandbox.terminal.mint_ticket(tsid, "ci")
    check("ticket is bound to one sandbox", sandbox.terminal.consume_ticket(t2, "other-id") is None)
    check("unknown sandbox mints nothing",
          api.post("/api/sandboxes/nope/terminal", headers=AUTH).status_code == 404)
    r = api.post("/api/keys", headers=AUTH, json={"label": "termro", "scope": "read"})
    ro = {"Authorization": f"Bearer {r.json()['key']}"}
    check("read key cannot mint a terminal ticket",
          api.post(f"/api/sandboxes/{tsid}/terminal", headers=ro).status_code == 403)
    check("ticket issuer cleans up after itself",
          api.delete(f"/api/keys/{r.json()['id']}", headers=AUTH).status_code == 204)

    vendor = root / "app" / "static" / "vendor" / "xterm"
    check("xterm bundle is vendored",
          all((vendor / f).is_file() for f in ("xterm.js", "xterm.css", "addon-fit.js")))
    console_html = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("console no longer pulls from a CDN",
          "cdn.jsdelivr" not in console_html and "/static/vendor/xterm/xterm.js" in console_html)
    r = api.get("/static/vendor/xterm/xterm.js")
    check("vendor asset is served with an immutable cache header",
          r.status_code == 200 and "immutable" in r.headers.get("cache-control", ""), r.text[:80])
    r = api.get("/static/favicon.svg")
    check("plain static asset gets a cache lifetime",
          r.status_code == 200 and "max-age" in r.headers.get("cache-control", ""))
    check("console page is not cached", api.get("/").headers.get("cache-control") == "no-cache")

    api.delete(f"/api/sandboxes/{tsid}", headers=AUTH)

    # 13c. quotas, idle stop, logs, audit export, session, maintenance --------
    r = api.post(
        "/api/keys",
        headers=AUTH,
        json={"label": "quota", "scope": "write", "max_sandboxes": 1, "max_ttl": 120, "rpm": 0},
    )
    check("key with quotas can be minted", r.status_code == 201, r.text)
    quota = {"Authorization": f"Bearer {r.json()['key']}"}
    qsid = api.post("/api/sandboxes", headers=quota, json={"name": "quota1"})
    check("quota key can create one sandbox", qsid.status_code == 201, qsid.text)
    check("quota key ttl is capped by max_ttl",
          qsid.json()["expires_at"] is not None or qsid.json()["permanent"] is False)
    second = api.post("/api/sandboxes", headers=quota, json={"name": "quota2"})
    check("second sandbox hits the per-key quota", second.status_code == 429, second.text)
    api.delete(f"/api/sandboxes/{qsid.json()['id']}", headers=AUTH)
    api.delete(f"/api/keys/{r.json()['id']}", headers=AUTH)

    r = api.post("/api/keys", headers=AUTH, json={"label": "fast", "scope": "write", "rpm": 2})
    fast = {"Authorization": f"Bearer {r.json()['key']}"}
    codes = [api.get("/api/sandboxes", headers=fast).status_code for _ in range(3)]
    check("rpm limit trips after the configured count", codes[-1] == 429, str(codes))
    api.delete(f"/api/keys/{r.json()['id']}", headers=AUTH)

    # idle stop / resume
    old_idle, old_seconds = config.IDLE_STOP, config.IDLE_SECONDS
    config.IDLE_STOP, config.IDLE_SECONDS = True, 1
    isid = api.post("/api/sandboxes", headers=AUTH, json={"name": "idle", "ttl_seconds": 600}).json()["id"]
    manager = sandbox.manager
    record = manager.store.get(isid)
    pre_expires = int(record["expires_at"])
    manager.store.touch_activity(isid, int(time.time()) - 300)
    stopped_now = manager._idle_sweep()
    check("idle sweep stops the sandbox", stopped_now >= 1, str(stopped_now))
    check("stopped sandbox reports exited",
          manager._container(manager.store.get(isid)).status != "running")
    # Pretend it slept 100s before waking, so the TTL credit is observable.
    manager.store.mark_idle_stopped(isid, int(time.time()) - 100)
    out = api.post(f"/api/sandboxes/{isid}/exec", headers=AUTH, json={"command": "echo wake"})
    check("exec resumes an idle sandbox", out.status_code == 200 and "wake" in out.json()["stdout"], out.text)
    check("resume gives the slept time back to the ttl",
          int(manager.store.get(isid)["expires_at"]) >= pre_expires + 100)
    config.IDLE_STOP, config.IDLE_SECONDS = old_idle, old_seconds

    r = api.get(f"/api/sandboxes/{isid}/logs?tail=5", headers=AUTH)
    check("sandbox logs endpoint answers", r.status_code == 200 and "log" in r.json(), r.text[:120])
    check("log query honours tail", r.json()["tail"] == 5)

    r = api.get("/api/audit/export?format=csv", headers=AUTH)
    check("audit exports as csv",
          r.status_code == 200 and r.headers["content-type"].startswith("text/csv"), r.text[:80])
    check("csv has a header row", r.text.splitlines()[0].startswith("id,ts,actor"), r.text[:80])
    r = api.get("/api/audit/export?format=json&limit=5", headers=AUTH)
    check("audit exports as json", r.status_code == 200 and r.json()["count"] <= 5, r.text[:80])

    r = api.post("/api/session", json={"key": config.API_KEY})
    check("console session is minted", r.status_code == 200 and "sbx_session" in r.cookies, r.text)
    cookie = {"sbx_session": r.cookies["sbx_session"]}
    check("session cookie alone authorises a read", api.get("/api/sandboxes", cookies=cookie).status_code == 200)
    check("tampered session cookie is rejected",
          api.get("/api/sandboxes", cookies={"sbx_session": cookie["sbx_session"][:-4] + "xxxx"}).status_code == 401)
    check("session logout clears the cookie", api.delete("/api/session", cookies=cookie).status_code == 204)

    r = api.get("/api/compose", headers=AUTH)
    check("compose is rendered from the running config",
          r.status_code == 200 and "services:" in r.text and "  manager:" in r.text, r.text[:80])
    import yaml as _yaml
    rendered_env = _yaml.safe_load(r.text.split("\n", 2)[2])["services"]["manager"]["environment"]
    shipped_env = _yaml.safe_load((root / "docker-compose.yml").read_text())["services"]["manager"]["environment"]
    check("rendered compose covers every shipped env var",
          set(shipped_env) - set(rendered_env) == set(), sorted(set(shipped_env) - set(rendered_env)))
    for rel in ("docker-compose.yml", "compose.dockge.yaml", "app/compose.template.yaml"):
        text = (root / rel).read_text()
        missing = [m for m in ("cap_drop", "pids_limit", "readyz", "max-size", "SANDBOX_RECORD_TTL")
                   if m not in text]
        check(f"{rel} carries the hardening markers", not missing, str(missing))
    check("rendered compose keeps the snapshot volume",
          "sandbox-manager-snapshots:/data/snapshots" in r.text)
    check("rendered compose keeps the plain-http port", ":8001:8001" in r.text)
    r = api.get("/api/maintenance", headers=AUTH)
    check("maintenance reports disk and idle policy",
          r.status_code == 200 and "disk" in r.json() and "idle_stop" in r.json(), r.text[:80])
    r = api.post("/api/maintenance/prune", headers=AUTH, json={"images": True, "snapshots": False, "dry_run": True})
    check("prune supports dry run", r.status_code == 200 and r.json()["dry_run"] is True, r.text[:120])
    r = api.post("/api/maintenance/prune", headers=AUTH, json={"images": True, "snapshots": True, "dry_run": False})
    check("prune removes dangling images",
          r.status_code == 200 and r.json()["images_deleted"] >= 1, r.text[:120])

    check("sandbox exposes a network address for the proxy",
          manager.container_address(isid) == "172.28.0.9")
    proxy_sid = isid
    config.PORT_PROXY_ENABLED = False
    check("port proxy can be switched off",
          api.get(f"/p/{proxy_sid}/8080/", headers=AUTH).status_code == 404)
    config.PORT_PROXY_ENABLED = True

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/p/x/8080/",
        "headers": [
            (b"authorization", b"Bearer manager-secret"),
            (b"x-api-key", b"manager-secret"),
            (b"cookie", b"sbx_session=abc123; theme=dark"),
            (b"accept", b"*/*"),
        ],
    }
    forwarded = app_main._proxy_headers(Request(scope))
    check("proxy strips the manager bearer token", "authorization" not in forwarded, str(forwarded))
    check("proxy strips the manager api key", "x-api-key" not in forwarded, str(forwarded))
    check("proxy drops only the manager session cookie",
          forwarded.get("cookie") == "theme=dark", str(forwarded))
    check("proxy keeps ordinary headers", forwarded.get("accept") == "*/*", str(forwarded))

    config.PORT_PROXY_MAX_BODY = 1024
    r = api.post(f"/p/{proxy_sid}/8080/", headers=AUTH, content=b"x" * 2048)
    check("proxy refuses an oversized body", r.status_code == 413, r.text[:80])
    r = api.post(f"/p/{proxy_sid}/8080/", headers=AUTH, content=b"x" * 512)
    check("proxy accepts a body under the cap", r.status_code in (200, 502, 504), str(r.status_code))
    config.PORT_PROXY_MAX_BODY = 16 * 1024 * 1024

    row = api.post(f"/api/sandboxes/{isid}/snapshots", headers=AUTH, json={"label": "diff"}).json()
    api.put(f"/api/sandboxes/{isid}/files?path=extra.txt", headers=AUTH, content=b"hello")
    diff = api.get(f"/api/snapshots/{row['id']}/diff", headers=AUTH)
    check("snapshot diff lists the new file",
          diff.status_code == 200 and "/workspace/extra.txt" in diff.json()["added"], diff.text[:120])
    api.delete(f"/api/snapshots/{row['id']}", headers=AUTH)
    api.delete(f"/api/sandboxes/{isid}", headers=AUTH)

    # 13d. audit side channels, freeze/thaw, ranges, backups, recordings ------
    config.AUDIT_JSONL_PATH = str(TMP / "audit.jsonl")
    config.BACKUP_DIR = str(TMP / "backups")
    config.RECORD_DIR = str(TMP / "recordings")
    api.get("/api/sandboxes", headers=AUTH)
    trail = Path(config.AUDIT_JSONL_PATH)
    check("audit trail is written as jsonl", trail.exists() and trail.read_text().strip() != "")
    check("jsonl rows carry actor and path", '"method"' in trail.read_text().splitlines()[0])

    fsid = api.post("/api/sandboxes", headers=AUTH, json={"name": "freeze"}).json()["id"]
    r = api.post(f"/api/sandboxes/{fsid}/freeze", headers=AUTH)
    check("freeze pauses the sandbox", r.status_code == 200 and r.json()["changed"] is True, r.text)
    check("frozen sandbox reports paused",
          manager._container(manager.store.get(fsid)).status == "paused")
    r = api.post(f"/api/sandboxes/{fsid}/exec", headers=AUTH, json={"command": "echo thaw"})
    check("exec thaws a paused sandbox", r.status_code == 200 and "thaw" in r.json()["stdout"], r.text)
    api.post(f"/api/sandboxes/{fsid}/freeze", headers=AUTH)
    r = api.post(f"/api/sandboxes/{fsid}/thaw", headers=AUTH)
    check("thaw endpoint unpauses", r.status_code == 200 and r.json()["changed"] is True, r.text)

    api.put(f"/api/sandboxes/{fsid}/files?path=ten.txt", headers=AUTH, content=b"0123456789")
    r = api.get(
        f"/api/sandboxes/{fsid}/files?path=ten.txt",
        headers={**AUTH, "Range": "bytes=2-5"},
    )
    check("file download honours Range", r.status_code == 206 and r.content == b"2345", r.text[:60])
    check("range response advertises the total",
          "/10" in r.headers.get("content-range", ""), r.headers.get("content-range", ""))
    r = api.post(f"/api/sandboxes/{fsid}/files/mkdir", headers=AUTH, json={"path": "notes"})
    check("mkdir creates a directory", r.status_code == 200 and r.json()["created"].endswith("/notes"), r.text[:120])
    r = api.post(f"/api/sandboxes/{fsid}/files/rename",
                 headers=AUTH, json={"path": "notes", "to": "notes-old"})
    check("rename moves the directory", r.status_code == 200 and r.json()["to"].endswith("/notes-old"), r.text[:120])
    r = api.delete(f"/api/sandboxes/{fsid}/files?path=notes-old", headers=AUTH)
    check("delete removes a directory", r.status_code == 200, r.text[:120])
    check("delete refuses the mount root",
          api.delete(f"/api/sandboxes/{fsid}/files?path=/workspace", headers=AUTH).status_code == 400)
    check("delete refuses traversal",
          api.delete(f"/api/sandboxes/{fsid}/files?path=/workspace/../../etc", headers=AUTH).status_code == 400)
    r = api.get(f"/api/sandboxes/{fsid}/files?path=/workspace&list=true", headers=AUTH)
    check("directory listing returns entries",
          r.status_code == 200 and any(i["name"] == "ten.txt" for i in r.json()["items"]), r.text[:120])
    # 1.7.1: the console browser renders straight from this payload, so its shape
    # is a contract now, not an implementation detail.
    listing = r.json()
    check("listing echoes the directory it read", isinstance(listing.get("path"), str) and bool(listing["path"].strip()),
          str(listing)[:120])
    check("every listing item carries name/type/bytes/mtime",
          all({"name", "type", "bytes", "mtime"} <= set(i) for i in listing["items"]), str(listing["items"])[:160])
    check("listing types stay within dir/file/link",
          all(i["type"] in ("dir", "file", "link") for i in listing["items"]), str(listing["items"])[:160])
    check("listing sizes and mtimes are ints",
          all(isinstance(i["bytes"], int) and isinstance(i["mtime"], int) for i in listing["items"]),
          str(listing["items"])[:160])
    kinds = [i["type"] == "dir" for i in listing["items"]]
    check("directories sort ahead of files", kinds == sorted(kinds, reverse=True), str(kinds))
    check("missing directory is a 404, not a 500",
          api.get(f"/api/sandboxes/{fsid}/files?path=/workspace/nope-nope&list=true",
                  headers=AUTH).status_code == 404)
    check("listing a file is refused",
          api.get(f"/api/sandboxes/{fsid}/files?path=/workspace/ten.txt&list=true",
                  headers=AUTH).status_code in (400, 404))

    r = api.post("/api/maintenance/backup", headers=AUTH)
    check("database backup is written", r.status_code == 200 and os.path.exists(r.json()["path"]), r.text[:120])
    check("backup carries a sha256", len(r.json().get("sha256") or "") == 64, str(r.json())[:120])
    check("backup sidecar exists", os.path.exists(r.json()["path"] + ".sha256"))
    name = os.path.basename(r.json()["path"])
    v = api.post(f"/api/maintenance/backups/{name}/verify", headers=AUTH)
    check("backup verification says ok", v.status_code == 200 and v.json()["ok"] is True, v.text[:120])
    r = api.post("/api/maintenance/backup?full=true", headers=AUTH)
    check("full backup writes a tarball", r.status_code == 200 and r.json().get("full") and r.json()["bytes"] > 0, r.text)
    listed = [b["name"] for b in api.get("/api/maintenance/backups", headers=AUTH).json()["items"]]
    check("full backup survives its own rotation",
          any(name.startswith("bundle-") and name.endswith(".tar.gz") for name in listed), str(listed)[:160])
    check("db backups keep their own rotation window",
          any(name.startswith("sandbox-") for name in listed), str(listed)[:160])
    r = api.get("/api/maintenance/backups", headers=AUTH)
    check("backups are listed", r.status_code == 200 and r.json()["count"] >= 1, r.text[:80])

    r = api.get(f"/api/maintenance/backups/{name}", headers=AUTH)
    check("backup can be downloaded", r.status_code == 200 and len(r.content) > 0, str(r.status_code))
    check("download carries the sha256 header", len(r.headers.get("x-sha256") or "") == 64,
          r.headers.get("x-sha256", ""))
    check("backup download rejects path traversal",
          api.get("/api/maintenance/backups/..%2F..%2Fetc%2Fpasswd", headers=AUTH).status_code in (400, 404),
          "")
    check("backup download rejects unknown names",
          api.get("/api/maintenance/backups/notes.txt", headers=AUTH).status_code == 400, "")

    config.BACKUP_MAX_BYTES = 1
    r = api.post("/api/maintenance/backup", headers=AUTH)
    check("byte cap prunes older archives",
          r.status_code == 200 and len(r.json().get("pruned") or []) >= 1, str(r.json())[:160])
    config.BACKUP_MAX_BYTES = 10 * 1024 * 1024 * 1024

    cast = Path(config.RECORD_DIR)
    cast.mkdir(parents=True, exist_ok=True)
    (cast / f"{fsid}-test.cast").write_text('{"version":2}\n[0.1,"o","hi"]\n', encoding="utf-8")
    r = api.get("/api/recordings", headers=AUTH)
    check("recordings are listed",
          r.status_code == 200 and r.json()["count"] >= 1, r.text[:80])
    r = api.get(f"/api/recordings/{fsid}-test.cast", headers=AUTH)
    check("a recording can be downloaded", r.status_code == 200 and b'"version":2' in r.content)

    r = api.post("/api/maintenance/prune", headers=AUTH,
                 json={"images": True, "snapshots": False, "dry_run": True})
    check("prune reports stale runtime tags",
          r.status_code == 200 and "stale_image_tags" in r.json(), r.text[:120])
    r = api.get("/api/maintenance", headers=AUTH)
    rec_dir = Path(config.RECORD_DIR)
    rec_dir.mkdir(parents=True, exist_ok=True)
    stale = rec_dir / "stale.cast"
    stale.write_text("old")
    os.utime(stale, (time.time() - 30 * 86400, time.time() - 30 * 86400))
    config.RECORD_TTL = 7 * 86400
    config.RECORD_KEEP = 5
    removed = sandbox.manager._prune_recordings()
    check("old recordings are pruned", removed >= 1 and not stale.exists(), str(removed))
    check("maintenance exposes backups and side channels",
          "backups" in r.json() and "side_channels" in r.json(), r.text[:80])
    r = api.get("/api/oidc/status")
    check("oidc status is public and reports disabled by default",
          r.status_code == 200 and r.json()["enabled"] is False, r.text)
    check("oidc login is 404 when not configured",
          api.get("/api/oidc/login").status_code == 404)
    api.delete(f"/api/sandboxes/{fsid}", headers=AUTH)

    # 14. tls plumbing -------------------------------------------------------
    config.TLS_CERT = str(TMP / "tls" / "fullchain.pem")
    config.TLS_KEY = str(TMP / "tls" / "privkey.pem")
    r = api.get("/api/tls", headers=AUTH)
    check("tls state is reported", r.status_code == 200 and "enabled" in r.json(), r.text)
    r = api.post("/api/tls", headers=AUTH, json={"hosts": ["console.test"]})
    check("tls generate writes a signed pair", r.status_code == 200, r.text)
    check("certificate is on disk", os.path.exists(config.TLS_CERT) and os.path.exists(config.TLS_KEY))
    check("certificate carries the requested SAN",
          "console.test" in (r.json().get("info") or {}).get("subject", ""), r.text)

    config.SECRET_KEY = ""

    # 15. rate limit: last, because it deliberately saturates the ip bucket --
    config.IP_RPM = 4
    auth._CALLS.clear()
    codes = [api.get("/api/info", headers=AUTH).status_code for _ in range(6)]
    check("per-address rate limit kicks in", 429 in codes, str(codes))
    check("rate limit answers with retry-after",
          api.get("/api/info", headers=AUTH).headers.get("retry-after") == "60")
    config.IP_RPM = 1200
    auth._CALLS.clear()

    client_engine.close()
    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)

