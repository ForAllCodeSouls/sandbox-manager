#!/usr/bin/env python3
"""Tiny stdlib-only client for the sandbox manager.

Usage:
    export SANDBOX_MANAGER_URL=http://127.0.0.1:8000
    export SANDBOX_API_KEY=...

    python3 scripts/sandboxctl.py create --name demo --ttl 1800
    python3 scripts/sandboxctl.py list
    python3 scripts/sandboxctl.py exec <id> -- bash -lc "python3 -V"
    python3 scripts/sandboxctl.py put  <id> ./local.py main.py
    python3 scripts/sandboxctl.py get  <id> main.py ./out.py
    python3 scripts/sandboxctl.py ssh  <id>
    python3 scripts/sandboxctl.py rm   <id>
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = os.environ.get("SANDBOX_MANAGER_URL", "http://127.0.0.1:8000").rstrip("/")
KEY = os.environ.get("SANDBOX_API_KEY", "")


def _request(method: str, path: str, body=None, raw: bytes | None = None, headers=None):
    url = BASE + path
    data = raw
    hdrs = {"Authorization": f"Bearer {KEY}"} if KEY else {}
    if headers:
        hdrs.update(headers)
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(request, timeout=3600) as resp:
            payload = resp.read()
            if not payload:
                return None
            try:
                return json.loads(payload)
            except json.JSONDecodeError:
                return payload
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        print(f"HTTP {exc.code}: {detail}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(f"cannot reach manager at {BASE}: {exc.reason}", file=sys.stderr)
        sys.exit(1)


def _save_key(sandbox_id: str, private_key: str) -> Path:
    key_dir = Path.home() / ".ssh"
    key_dir.mkdir(mode=0o700, exist_ok=True)
    key_path = key_dir / f"sandbox-{sandbox_id}"
    key_path.write_text(private_key, encoding="utf-8")
    key_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return key_path


def cmd_create(args) -> None:
    body = {
        "name": args.name,
        "ttl_seconds": args.ttl,
        "cpus": args.cpus,
        "memory": args.memory,
        "ssh": not args.no_ssh,
        "network": "none" if args.no_network else "default",
        "requested_by": os.environ.get("USER"),
    }
    info = _request("POST", "/api/sandboxes", body=body)
    if args.json:
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return
    print(f"sandbox id : {info['id']}")
    print(f"name       : {info['name']}")
    print(f"expires    : {info['expires_at']}  ({info['ttl_remaining']}s)")
    print(f"workspace  : /workspace  (volume {info['workspace_volume']})")
    ssh = info.get("ssh") or {}
    if ssh.get("private_key"):
        key_path = _save_key(info["id"], ssh["private_key"])
        print(f"ssh        : ssh -i {key_path} -p {ssh['port']} sandbox@{ssh['host']}")
        print(f"key        : {key_path}")


def cmd_list(args) -> None:
    query = {}
    if getattr(args, "label", None):
        query["label"] = args.label
    if getattr(args, "q", None):
        query["q"] = args.q
    path = "/api/sandboxes"
    if query:
        path += "?" + urllib.parse.urlencode(query)
    items = _request("GET", path) or []
    if args.json:
        print(json.dumps(items, indent=2, ensure_ascii=False))
        return
    if not items:
        print("no live sandboxes")
        return
    print(f"{'id':14} {'name':26} {'status':10} {'ttl_left':>9} {'ssh_port':>9}  marks")
    for item in items:
        port = (item.get("ssh") or {}).get("port") or "-"
        marks = ", ".join(
            f"{k}={v}" if v else k for k, v in sorted((item.get("labels") or {}).items())
        )
        if item.get("note"):
            marks = (marks + " | " if marks else "") + item["note"]
        print(
            f"{item['id']:14} {item['name']:26} {item['status']:10} "
            f"{item['ttl_remaining']:>9} {str(port):>9}  {marks}"
        )


def cmd_label(args) -> None:
    """Merge --set into the existing labels so one flag cannot wipe the rest."""
    info = _request("GET", f"/api/sandboxes/{args.sid}")
    labels = dict(info.get("labels") or {})
    body: dict = {}
    if args.name is not None:
        body["name"] = args.name
    if args.note is not None:
        body["note"] = args.note
    if args.set or args.unset:
        for pair in args.set or []:
            key, _, value = pair.partition("=")
            labels[key.strip()] = value.strip()
        for key in args.unset or []:
            labels.pop(key.strip(), None)
        body["labels"] = labels
    if not body:
        print("nothing to change: pass --name / --note / --set k=v / --unset k", file=sys.stderr)
        sys.exit(2)
    row = _request("PATCH", f"/api/sandboxes/{args.sid}", body=body)
    marks = ", ".join(f"{k}={v}" if v else k for k, v in sorted((row.get("labels") or {}).items()))
    print(f"{row['name']}  labels=[{marks}]  note={row.get('note') or '-'}")


def cmd_info(args) -> None:
    info = _request("GET", f"/api/sandboxes/{args.sid}")
    print(json.dumps(info, indent=2, ensure_ascii=False))


def cmd_exec(args) -> None:
    command = " ".join(args.command) if args.command else "bash -lc 'ls -al /workspace'"
    result = _request(
        "POST",
        f"/api/sandboxes/{args.sid}/exec",
        body={"command": command, "timeout": args.timeout, "workdir": args.workdir},
    )
    if result.get("stdout"):
        print(result["stdout"], end="" if result["stdout"].endswith("\n") else "\n")
    if result.get("stderr"):
        print(result["stderr"], file=sys.stderr, end="" if result["stderr"].endswith("\n") else "\n")
    if result.get("timed_out"):
        print(f"[timed out after {args.timeout}s]", file=sys.stderr)
    if result.get("truncated"):
        print("[output truncated by the manager]", file=sys.stderr)
    sys.exit(0 if result.get("exit_code") == 0 else (result.get("exit_code") or 1))


def cmd_renew(args) -> None:
    info = _request("POST", f"/api/sandboxes/{args.sid}/renew", body={"ttl_seconds": args.ttl})
    print(f"new expiry: {info['expires_at']} ({info['ttl_remaining']}s left)")


def cmd_rm(args) -> None:
    _request("DELETE", f"/api/sandboxes/{args.sid}")
    print(f"destroyed {args.sid}; container, volumes and network are gone")


def cmd_put(args) -> None:
    src = Path(args.local)
    data = src.read_bytes()
    qs = urllib.parse.urlencode({"path": args.remote})
    result = _request(
        "PUT",
        f"/api/sandboxes/{args.sid}/files?{qs}",
        raw=data,
        headers={"Content-Type": "application/octet-stream"},
    )
    print(f"uploaded {result['bytes']} bytes -> {result['path']}")


def cmd_get(args) -> None:
    qs = urllib.parse.urlencode({"path": args.remote})
    req = urllib.request.Request(
        f"{BASE}/api/sandboxes/{args.sid}/files?{qs}",
        headers={"Authorization": f"Bearer {KEY}"},
    )
    with urllib.request.urlopen(req, timeout=600) as resp:
        data = resp.read()
    Path(args.local).write_bytes(data)
    print(f"downloaded {len(data)} bytes -> {args.local}")


def cmd_ssh(args) -> None:
    info = _request("GET", f"/api/sandboxes/{args.sid}")
    ssh = info.get("ssh")
    if not ssh:
        print("this sandbox has no ssh endpoint", file=sys.stderr)
        sys.exit(1)
    key_path = Path.home() / ".ssh" / f"sandbox-{args.sid}"
    if not key_path.exists():
        print(f"missing key {key_path}; use `sandboxctl.py ssh-key --rotate` to issue a new one")
        sys.exit(1)
    os.execvp(
        "ssh",
        [
            "ssh",
            "-i",
            str(key_path),
            "-p",
            str(ssh["port"]),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            f"sandbox@{ssh['host']}",
        ],
    )


def cmd_ssh_key(args) -> None:
    ssh = _request("POST", f"/api/sandboxes/{args.sid}/ssh")
    key_path = _save_key(args.sid, ssh["private_key"])
    print(f"new key written to {key_path}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandboxctl", description="client for sandbox-manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create", help="create a sandbox")
    p.add_argument("--name", default=None)
    p.add_argument("--ttl", type=int, default=None)
    p.add_argument("--cpus", type=float, default=1.0)
    p.add_argument("--memory", default="1g")
    p.add_argument("--no-ssh", action="store_true")
    p.add_argument("--no-network", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("list", help="list sandboxes")
    p.add_argument("--json", action="store_true")
    p.add_argument("--label", default=None, metavar="K=V", help="only sandboxes carrying this label")
    p.add_argument("--q", default=None, metavar="TEXT", help="substring of the name or the note")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("label", help="rename / annotate a sandbox")
    p.add_argument("sid")
    p.add_argument("--name", default=None)
    p.add_argument("--note", default=None)
    p.add_argument("--set", action="append", metavar="K=V", help="add or overwrite one label")
    p.add_argument("--unset", action="append", metavar="K", help="remove one label")
    p.set_defaults(func=cmd_label)

    p = sub.add_parser("info", help="inspect one sandbox")
    p.add_argument("sid")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("exec", help="run a command")
    p.add_argument("sid")
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--workdir", default=None)
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_exec)

    p = sub.add_parser("renew", help="extend lifetime")
    p.add_argument("sid")
    p.add_argument("--ttl", type=int, default=3600)
    p.set_defaults(func=cmd_renew)

    p = sub.add_parser("rm", help="destroy sandbox")
    p.add_argument("sid")
    p.set_defaults(func=cmd_rm)

    p = sub.add_parser("put", help="upload a local file")
    p.add_argument("sid")
    p.add_argument("local")
    p.add_argument("remote")
    p.set_defaults(func=cmd_put)

    p = sub.add_parser("get", help="download a remote file")
    p.add_argument("sid")
    p.add_argument("remote")
    p.add_argument("local")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("ssh", help="open an interactive shell")
    p.add_argument("sid")
    p.set_defaults(func=cmd_ssh)

    p = sub.add_parser("ssh-key", help="rotate ssh key for a sandbox")
    p.add_argument("sid")
    p.set_defaults(func=cmd_ssh_key)

    return parser


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
