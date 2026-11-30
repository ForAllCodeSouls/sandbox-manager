#!/usr/bin/env python3
"""End-to-end test of the manager against an in-process fake docker engine.

Runs anywhere — no docker daemon, no privileges:

    python3 tests/test_e2e.py

It exercises: create → exec → upload/download → renew → list → delete → GC,
plus the HTTP layer (auth, validation, raw body upload).
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

TMP = Path(tempfile.mkdtemp(prefix="sandbox-test-"))
os.environ.setdefault("SANDBOX_API_KEY", "test-key")
os.environ["SANDBOX_DB_PATH"] = str(TMP / "sandbox.db")
os.environ["SANDBOX_SSH_HOST"] = "127.0.0.1"

from fastapi.testclient import TestClient  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402

from app import config, harden, sandbox  # noqa: E402
from app.main import app  # noqa: E402
from app.store import Store  # noqa: E402
from tests.fake_docker import FakeDockerClient  # noqa: E402

AUTH = {"Authorization": f"Bearer {config.API_KEY}"}
PASSED: list[str] = []


def _public_from_private(pem: str) -> str:
    """Base64 body of the ssh public key derived from the given private key."""
    key = serialization.load_ssh_private_key(pem.encode(), password=None)
    blob = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode()
    return blob.split(" ")[1]


def check(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        print(f"FAIL  {name}  {detail}")
        raise SystemExit(1)
    PASSED.append(name)
    print(f"ok    {name}" + (f"  ({detail})" if detail else ""))


def main() -> None:
    client_engine = FakeDockerClient(TMP / "engine", image=config.IMAGE)
    sandbox.manager._client = client_engine
    sandbox.manager._store = Store(str(TMP / "sandbox.db"))
    sandbox.manager.startup()

    api = TestClient(app)

    # 1. auth -----------------------------------------------------------------
    check("no api key is rejected", api.get("/api/sandboxes").status_code == 401)
    check("healthz is public", api.get("/healthz").status_code == 200)

    # repeated wrong keys get throttled instead of answered forever
    import app.main as main_mod

    main_mod._AUTH_FAILS.clear()
    codes = [
        api.get("/api/sandboxes", headers={"X-API-Key": "nope-%d" % i}).status_code
        for i in range(main_mod._AUTH_MAX_FAILS + 2)
    ]
    check("auth failures are throttled with 429", 429 in codes, str(codes))
    check("the first failures are still 401", codes[0] == 401, str(codes))
    main_mod._AUTH_FAILS.clear()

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
    check("console declares the favicon", "/static/favicon.svg" in r.text)
    check("ssh helper keeps the multi-line form", "SBXEOF" in r.text and "是否替换" in r.text)
    check("ssh helper offers a one-line form", 'base64 -d > "$KEY"' in r.text)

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

    r = api.delete(f"/api/sandboxes/{sid}/share", headers=AUTH)
    check("share revoked", r.status_code == 204)
    check("old share link is dead", api.get(f"/api/share/{token}").status_code == 404)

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

    client_engine.close()
    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
