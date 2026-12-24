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
    python3 scripts/sandboxctl.py profile <id>   # what it used, what we suggest
    python3 scripts/sandboxctl.py ssh  <id>
    python3 scripts/sandboxctl.py rm   <id>

    python3 scripts/sandboxctl.py share  <id> --ttl 3600 --read --label "给同事看日志"
    python3 scripts/sandboxctl.py share  <id> --list
    python3 scripts/sandboxctl.py share  <id> --revoke <share_id>
    python3 scripts/sandboxctl.py share  <id> --revoke-all --yes

    python3 scripts/sandboxctl.py snapshot list [--sandbox <id>] [--due]
    python3 scripts/sandboxctl.py snapshot create <id> --label before-upgrade --wait
    python3 scripts/sandboxctl.py snapshot restore <id> <snap_id>
    python3 scripts/sandboxctl.py snapshot rm <snap_id> --yes
    python3 scripts/sandboxctl.py snapshot repair [--id <snap_id>] [--dry-run]
    python3 scripts/sandboxctl.py prune --snapshots --dry-run
    python3 scripts/sandboxctl.py audit          # chain + anchor, exit 1 on a break
    python3 scripts/sandboxctl.py audit --limit 500 --strict
"""

from __future__ import annotations

import argparse
import json
import re
import os
import stat
import sys
import time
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
        # `running` cannot say whether the inside still answers. The list carries
        # the patrol's verdict, and only a failing one is worth a word here.
        if item.get("health") == "unhealthy":
            marks = ("health=unhealthy, " + marks) if marks else "health=unhealthy"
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


def cmd_share(args) -> None:
    """Mint, list or revoke share links.

    Minting prints the token once and only once: the server keeps a hash, so a
    link nobody copied has to be minted again rather than looked up. That is the
    whole reason this command exists — the console can do the same thing, but a
    link handed to a colleague usually comes from a script or a terminal.
    """
    base = f"/api/sandboxes/{args.sid}"

    if args.list:
        data = _request("GET", base + "/shares") or {}
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return
        items = data.get("items") or []
        if not items:
            print("no share links")
            return
        print(f"{'id':10} {'scope':6} {'state':9} {'expires':17} {'by':12} label")
        for item in items:
            exp = _fmt_ts(item.get("expires_at")) if item.get("expires_at") else "never"
            print(
                f"{item['id']:10} {item.get('scope') or '-':6} {item.get('state') or '-':9} "
                f"{exp:17} {(item.get('created_by') or '-'):12} {item.get('label') or '-'}"
            )
        print(
            f"\n{data.get('active', 0)} active of {len(items)}; "
            "tokens are stored hashed, so a live link cannot be printed again"
        )
        return

    if args.revoke:
        _request("DELETE", base + "/shares/" + urllib.parse.quote(args.revoke, safe=""))
        print(f"revoked {args.revoke}")
        return

    if args.revoke_all:
        if not args.yes and not _confirm(f"revoke every link for {args.sid}?"):
            sys.exit(2)
        _request("DELETE", base + "/share")
        print(f"revoked every link for {args.sid}")
        return

    query = {"ttl_seconds": args.ttl, "scope": "read" if args.read else "exec"}
    if args.label:
        query["label"] = args.label
    share = _request("POST", base + "/share?" + urllib.parse.urlencode(query)) or {}
    if args.json:
        print(json.dumps(share, indent=2, ensure_ascii=False))
        return
    if not share.get("token"):
        print("the manager did not return a token", file=sys.stderr)
        sys.exit(1)
    print(f"url        : {share.get('url') or '/s/' + share['token']}")
    print(f"share_id   : {share.get('id')}   (revoke with --revoke {share.get('id')})")
    print(f"scope      : {share.get('scope')}  {share.get('scope_note') or ''}".rstrip())
    if share.get("expires_at"):
        print(f"expires    : {_fmt_ts(share['expires_at'])}  ({_human_left(share['expires_at'] - time.time())})")
    else:
        print("expires    : never  (a link without a deadline is a leaked shell)")
    if share.get("label"):
        print(f"label      : {share['label']}")
    print("shown once : the manager stores only a hash, so copy it now")


MEM_UNITS = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}


def _mem_bytes(text) -> int | None:
    """`768m` / `1g` / `512M` -> bytes; unknown shapes return None (row skipped)."""
    m = re.match(r"^\s*([0-9.]+)\s*([kmg])?b?\s*$", str(text or ""), re.IGNORECASE)
    if not m:
        return None
    return round(float(m.group(1)) * MEM_UNITS.get((m.group(2) or "").lower(), 1))


def _delta(next_v, now_v, unit: str = "") -> str:
    """`0` / `+256 MiB` / `-30m` — the sign is the point, not the formatting."""
    if next_v is None or now_v is None:
        return "?"
    diff = next_v - now_v
    if not diff:
        return "0"
    if unit == "MiB":
        size = f"{round(abs(diff) / (1024 ** 2))}MiB"
    elif unit == "m":
        size = f"{round(abs(diff))}m"
    else:
        size = f"{round(abs(diff), 2):g}{unit}"
    return ("+" if diff > 0 else "-") + size


def cmd_profile(args) -> None:
    """Show peaks, the create-shaped suggestion, and how it compares to now."""
    if args.json:
        print(json.dumps(_request("GET", f"/api/sandboxes/{args.sid}/profile"),
                         indent=2, ensure_ascii=False))
        return
    # The live quota lives on the sandbox record, not on the profile answer, so
    # this reads it first: a suggestion without "compared to what" is a number
    # the reader still has to do arithmetic on.
    info = _request("GET", f"/api/sandboxes/{args.sid}")
    data = _request("GET", f"/api/sandboxes/{args.sid}/profile")
    rec = data.get("recommended") or {}
    peaks = data.get("peaks") or {}
    print(f"{args.sid}  ({data.get('name') or 'unnamed'})")
    need = max(0, (data.get("min_samples") or 0) - (data.get("sample_count") or 0))
    print(f"  source     : {data.get('source')}  confidence={data.get('confidence')}"
          f"  samples={data.get('sample_count')}"
          + (f" (need {need} more)" if need else "")
          + f"  window={data.get('span_seconds')}s")
    if peaks:
        print(f"  peak       : {peaks.get('cpu_percent')}% cpu  "
              f"{peaks.get('memory_mib')} MiB  {peaks.get('pids')} pids")
    # `ttl_remaining`, not an original TTL: the public record only carries what is
    # left, so that is what the suggestion gets compared against (a permanent
    # sandbox reports None and the row degrades to `n/a`).
    left = info.get("ttl_remaining")
    # `status` says running long after the service inside stopped answering, so
    # the healthcheck verdict rides along on the same line.
    health = info.get("health") or "-"
    print(f"  now        : {info.get('cpus')} cpu  {info.get('memory')}  "
          f"left={'permanent' if left is None else str(int(left)) + 's'}  "
          f"{info.get('status') or '?'} / {health}")
    print(f"  suggested  : {rec.get('cpus')} cpu  {rec.get('memory')}  ttl={rec.get('ttl')}s")
    cpu_d = _delta(rec.get("cpus"), info.get("cpus"), "")
    mem_d = _delta(_mem_bytes(rec.get("memory")), _mem_bytes(info.get("memory")), "MiB")
    ttl_d = "n/a" if left is None else _delta(
        round((rec.get("ttl") or 0) / 60), round(float(left) / 60), "m")
    print(f"  delta      : cpu {cpu_d}  memory {mem_d}  ttl {ttl_d}")
    for note in data.get("notes") or []:
        print(f"  note       : {note}")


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


def _fmt_bytes(n: float) -> str:
    value = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _fmt_ts(ts) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))


def _human_left(seconds) -> str:
    """Signed countdown: a negative value is already past its deadline."""
    if seconds is None:
        return "kept forever"
    if seconds <= 0:
        return "due now"
    if seconds < 3600:
        return f"in {int(seconds // 60) or 1} min"
    if seconds < 86400:
        return f"in {int(seconds // 3600)} h"
    return f"in {int(seconds // 86400)} d"


def _confirm(question: str) -> bool:
    """Ask only when a human is there; scripts must pass --yes explicitly."""
    if not sys.stdin.isatty():
        print(f"{question} [refusing: not a tty, pass --yes]", file=sys.stderr)
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def _await_job(job_id: str, timeout: float) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = _request("GET", f"/api/jobs/{job_id}") or {}
        state = job.get("state")
        if state == "done":
            return job
        if state in ("failed", "cancelled"):
            print(f"job {job_id} {state}: {job.get('error') or 'no detail'}", file=sys.stderr)
            sys.exit(1)
        time.sleep(0.5)
    print(f"job {job_id} still running after {int(timeout)}s; check `sandboxctl.py job`", file=sys.stderr)
    sys.exit(2)


def cmd_snapshot_list(args) -> None:
    """One table over every stored snapshot, with the TTL verdict per row.

    Reads the retention plan rather than the per-sandbox list, because the plan
    already carries `expires_in`/`due` — the same rule the GC sweep applies, so
    "due now" here means "the next sweep takes it".
    """
    plan = _request("GET", "/api/maintenance/snapshots") or {}
    items = list(plan.get("items") or [])
    if args.sandbox:
        items = [
            i for i in items
            if args.sandbox in (i.get("sandbox_id"), i.get("sandbox_name"))
        ]
    if args.due:
        items = [i for i in items if i.get("due")]
    if args.json:
        print(json.dumps({"policy": plan.get("policy"), "count": len(items), "items": items},
                         indent=2, ensure_ascii=False))
        return
    policy = plan.get("policy") or {}
    if policy.get("keep_forever"):
        head = "retention: kept forever (SANDBOX_SNAPSHOT_TTL=0)"
    else:
        head = (
            f"retention: {policy.get('ttl_days')} d · sweep every "
            f"{policy.get('sweep_seconds')}s · {plan.get('due_count', 0)} due"
        )
    print(head)
    if not items:
        print("no snapshots" if not args.due else "nothing is due; the next sweep is a no-op")
        return
    print(f"{'id':18} {'sandbox':16} {'size':>9} {'created':16} {'expires':>12}  marks")
    for item in items:
        marks = []
        if item.get("due"):
            marks.append("DUE")
        if not item.get("signed"):
            marks.append("unsigned")
        if not item.get("local_present"):
            marks.append("remote-only" if item.get("remote") else "LOST")
        print(
            f"{item['id']:18} {(item.get('sandbox_name') or (item.get('sandbox_id') or '')[:8]):16} "
            f"{_fmt_bytes(item.get('size_bytes')):>9} {_fmt_ts(item.get('created_at')):16} "
            f"{_human_left(item.get('expires_in')):>12}  {', '.join(marks)}"
        )
    shown = sum(int(i.get("size_bytes") or 0) for i in items)
    print(f"{len(items)} snapshot(s) · {_fmt_bytes(shown)} · "
          f"{sum(1 for i in items if i.get('due'))} due")


def cmd_snapshot_create(args) -> None:
    body = {"label": args.label}
    path = f"/api/sandboxes/{args.sid}/snapshots"
    if args.wait:
        queued = _request("POST", path + "?async=true", body=body) or {}
        job_id = queued.get("job_id")
        print(f"queued {job_id}; tarring the volumes…", file=sys.stderr)
        row = _await_job(job_id, args.timeout).get("result") or {}
    else:
        row = _request("POST", path, body=body) or {}
    if args.json:
        print(json.dumps(row, indent=2, ensure_ascii=False))
        return
    print(f"snapshot   : {row.get('id')}")
    print(f"sandbox    : {row.get('sandbox_id')}")
    print(f"label      : {row.get('label') or '-'}")
    print(f"size       : {_fmt_bytes(row.get('size_bytes'))}")
    print(f"created    : {_fmt_ts(row.get('created_at'))}")
    if row.get("sha256"):
        print(f"sha256     : {row['sha256']}")


def cmd_snapshot_restore(args) -> None:
    row = _request("POST", f"/api/sandboxes/{args.sid}/restore",
                   body={"snapshot_id": args.snap}) or {}
    print(f"restored {row.get('restored')} into {row.get('sandbox')}; the container was restarted")


def cmd_snapshot_rm(args) -> None:
    if not args.yes and not _confirm(f"delete snapshot {args.snap}?"):
        print("aborted", file=sys.stderr)
        sys.exit(2)
    _request("DELETE", f"/api/snapshots/{args.snap}")
    print(f"deleted {args.snap}")


def cmd_snapshot_repair(args) -> None:
    """Pull missing local archives back from S3 — no restore, no container."""
    query = {}
    if args.dry_run:
        query["dry_run"] = "true"
    if args.id:
        query["id"] = args.id
    path = "/api/maintenance/snapshots/repair"
    if query:
        path += "?" + urllib.parse.urlencode(query)
    result = _request("POST", path) or {}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    verb = "would pull" if args.dry_run else "pulled"
    print(f"checked {result.get('checked', 0)} snapshot(s): {result.get('healthy', 0)} healthy, "
          f"{result.get('would_pull', 0) if args.dry_run else result.get('repaired_count', 0)} {verb}")
    if result.get("bytes_recovered"):
        print(f"recovered  : {_fmt_bytes(result['bytes_recovered'])}")
    for row in result.get("repaired") or []:
        print(f"  + {row['id']}  {_fmt_bytes(row['bytes'])}"
              f"{'' if row.get('verified') else '  (no digest on record)'}")
    for row in result.get("unrecoverable") or []:
        print(f"  ! {row['id']}  {row['reason']}")
    # Exit code 3 is "did the work, but some rows cannot be saved" — distinct from
    # a transport/HTTP failure (1) so a cron job can page on the difference.
    if result.get("unrecoverable_count"):
        sys.exit(3)


def cmd_snapshot_digest(args) -> None:
    """Backfill sha256 for rows that have none, so restore/repair can verify them."""
    query = {}
    if args.dry_run:
        query["dry_run"] = "true"
    if args.id:
        query["id"] = args.id
    path = "/api/maintenance/snapshots/digest"
    if query:
        path += "?" + urllib.parse.urlencode(query)
    result = _request("POST", path) or {}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    done = result.get("sealed_count", 0)
    print(f"checked {result.get('checked', 0)} snapshot(s): {result.get('already_sealed', 0)} already "
          f"signed, {'would seal' if args.dry_run else 'sealed'} {done}")
    for row in result.get("sealed") or []:
        print(f"  = {row['id']}  {row['digest'][:16]}…")
    for row in result.get("missing") or []:
        print(f"  ! {row['id']}  {row['reason']}")
    if result.get("missing_count"):
        sys.exit(3)


def cmd_docker(args) -> None:
    """Ask the manager whether its self-built socket client can reach dockerd."""
    result = _request("GET", "/api/maintenance/docker") or {}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        state = "ok" if result.get("ok") else "unreachable"
        print(f"docker {state} via {result.get('socket', '?')}")
        if result.get("version"):
            print(f"  engine {result['version']}  api {result.get('api_version')}")
            print(f"  {result.get('containers', 0)} containers · {result.get('images', 0)} images"
                  f" · {result.get('volumes', 0)} volumes")
        if not result.get("ok"):
            print(f"  ! {result.get('reason', 'no reason given')}")
    if not result.get("ok"):
        sys.exit(3)


def cmd_prune(args) -> None:
    images = not args.no_images
    if not images and not args.snapshots:
        print("nothing selected: pass --snapshots and/or drop --no-images", file=sys.stderr)
        sys.exit(2)
    result = _request(
        "POST",
        "/api/maintenance/prune",
        body={"images": images, "snapshots": args.snapshots, "dry_run": args.dry_run},
    ) or {}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    prefix = "would prune" if args.dry_run else "pruned"
    print(
        f"{prefix}: {result.get('images_deleted', 0)} image layer(s), "
        f"{_fmt_bytes(result.get('space_reclaimed_bytes') or 0)} reclaimed"
    )
    for tag in result.get("stale_image_tags") or []:
        print(f"  stale tag: {tag}")
    for note in result.get("snapshots_removed") or []:
        print(f"  {note}")


def cmd_audit(args) -> None:
    """Recompute the chain, then check the newest link against the anchor file."""
    path = "/api/audit/verify"
    if args.limit:
        path += f"?limit={int(args.limit)}"
    result = _request("GET", path) or {}
    anchor = result.get("anchor") or {}
    state = str(anchor.get("state") or "missing")
    chain_ok = bool(result.get("ok"))
    # `trimmed` is normal on a long-lived box and `missing` just means the first
    # batch has not been flushed yet; only a rewritten head is an accusation.
    bad = (not chain_ok) or state in ("mismatch", "behind")
    if args.strict and state != "match":
        bad = True
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        window = result.get("window") or []
        head = str(result.get("head") or "")
        if chain_ok:
            span = f"{window[0]}..{window[-1]}" if len(window) == 2 else "empty"
            print(
                f"chain  ok   {result.get('checked', 0)} row(s) checked"
                f" · window {span} · head {head[:12] or '-'}"
            )
        else:
            print(
                f"chain  BROKEN at row {result.get('broken_id')}"
                f" · {result.get('reason', 'no reason given')}"
                f" · {result.get('checked', 0)} row(s) verified before it"
            )
        label = {
            "match": "ok  ",
            "mismatch": "BAD ",
            "behind": "OLD ",
            "trimmed": "gone",
            "missing": "none",
            "disabled": "off ",
        }.get(state, state)
        if state == "match":
            print(f"anchor {label} row {anchor.get('id')} stamped {_fmt_ts(anchor.get('ts'))}")
            print(f"       {anchor.get('path', '')}")
        elif state == "disabled":
            print("anchor off    no file is being written (SANDBOX_AUDIT_ANCHOR=off)")
        elif state == "missing":
            print(f"anchor none   {anchor.get('path', '')} has not been written yet")
        else:
            print(f"anchor {label} {state} · newest row in the table is {anchor.get('newest')}")
            print(f"       {anchor.get('path', '')}")
        if state == "match":
            pass
        elif state == "mismatch":
            print("  ! the table was rebuilt: the anchored hash is not the row's hash")
        elif state == "behind":
            print("  ! the database is older than the anchor: an old copy was restored")
        elif state == "trimmed":
            print("  · the anchored row was dropped by retention, nothing to compare")
        elif state == "missing" and args.strict:
            print("  ! --strict asked for an anchor and there is none")
    if bad:
        sys.exit(1)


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

    p = sub.add_parser("profile", help="what this sandbox used, and what we would ask for next time")
    p.add_argument("sid")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_profile)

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

    p = sub.add_parser("share", help="mint / list / revoke share links")
    p.add_argument("sid")
    p.add_argument("--ttl", type=int, default=86400, metavar="SECONDS",
                   help="how long the link works (default 86400; 0 = never expires)")
    p.add_argument("--read", action="store_true",
                   help="read-only link: info + download, no exec, no upload")
    p.add_argument("--label", default=None, help="why this link exists")
    p.add_argument("--list", action="store_true", help="show the links this sandbox has issued")
    p.add_argument("--revoke", default=None, metavar="SHARE_ID", help="revoke one link by id")
    p.add_argument("--revoke-all", action="store_true", help="revoke every link at once")
    p.add_argument("--yes", action="store_true", help="skip the prompt for --revoke-all")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_share)

    snap = sub.add_parser("snapshot", help="list / create / restore / delete snapshots")
    snap_sub = snap.add_subparsers(dest="action", required=True)

    p = snap_sub.add_parser("list", help="every snapshot, with its TTL verdict")
    p.add_argument("--sandbox", default=None, metavar="ID|NAME",
                   help="only this sandbox (id or name)")
    p.add_argument("--due", action="store_true", help="only rows the next sweep will delete")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_snapshot_list)

    p = snap_sub.add_parser("create", help="tar both volumes now")
    p.add_argument("sid")
    p.add_argument("--label", default=None)
    p.add_argument("--wait", action="store_true",
                   help="queue it as a job and block until the tar is done")
    p.add_argument("--timeout", type=float, default=900.0, metavar="SECONDS")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_snapshot_create)

    p = snap_sub.add_parser("restore", help="roll a sandbox back to a snapshot")
    p.add_argument("sid")
    p.add_argument("snap")
    p.set_defaults(func=cmd_snapshot_restore)

    p = snap_sub.add_parser("rm", help="delete one snapshot (admin key)")
    p.add_argument("snap")
    p.add_argument("--yes", action="store_true", help="skip the prompt (required when piped)")
    p.set_defaults(func=cmd_snapshot_rm)

    p = snap_sub.add_parser("repair", help="pull missing local archives back from S3 (admin key)")
    p.add_argument("--id", default=None, metavar="SNAP", help="only this snapshot")
    p.add_argument("--dry-run", action="store_true", help="report what would be pulled")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_snapshot_repair)

    p = snap_sub.add_parser("digest", help="backfill sha256 for snapshots that have none (admin key)")
    p.add_argument("--id", default=None, metavar="SNAP", help="only this snapshot")
    p.add_argument("--dry-run", action="store_true", help="compute and report, write nothing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_snapshot_digest)

    p = sub.add_parser("docker", help="probe the engine through the built-in socket client")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_docker)

    p = sub.add_parser("prune", help="dangling images and expired snapshots (admin key)")
    p.add_argument("--no-images", action="store_true", help="do not touch images")
    p.add_argument("--snapshots", action="store_true", help="also drop expired snapshots now")
    p.add_argument("--dry-run", action="store_true", help="report only, delete nothing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("audit", help="recompute the audit chain and check the anchor")
    p.add_argument("--limit", type=int, default=None, help="check only the newest N rows")
    p.add_argument("--strict", action="store_true",
                   help="a missing or trimmed anchor is a failure too")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_audit)

    return parser


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
