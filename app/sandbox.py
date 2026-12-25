"""Sandbox lifecycle: create / exec / file IO / delete / garbage collection.

Security model in one paragraph:
    The manager is the only component that holds docker.sock. Every sandbox is a
    throw-away container created from *this* manager with dropped capabilities,
    no-new-privileges, a pids/memory/cpu budget, a read-only root filesystem and
    TWO named volumes (home + workspace). Nothing from the host is bind-mounted,
    so whatever the model writes stays inside those volumes and dies with them.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import posixpath
import re
import secrets
import shlex
import shutil
import socket
import tarfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Collection, Optional

from . import (
    auth,
    config,
    dockercompat,
    harden,
    health,
    notify,
    profile,
    snapshots,
    terminal,
    update,
)
from .models import CreateSandboxRequest, SandboxInfo, SandboxPublic, SshInfo
from .store import Store

log = logging.getLogger("sandbox")

# The engine failure surface is defined once, in dockercompat: both the SDK and
# the api client land in the same two tuples, so callers never branch on which
# client is in play.
NOT_FOUND_ERRORS = dockercompat.NOT_FOUND_ERRORS
ENGINE_ERRORS = dockercompat.ENGINE_ERRORS

MANAGED_LABEL = "sandbox.managed"
SANDBOX_LABEL = "sandbox.id"

CAPS_NEEDED_BY_SSHD = [
    "CHOWN",
    "SETUID",
    "SETGID",
    "DAC_OVERRIDE",
    "FOWNER",
    "KILL",
    "SYS_CHROOT",
    "AUDIT_WRITE",
]

TMPFS = {
    "/tmp": "rw,exec,nosuid,nodev,size=1g,uid=1000,gid=1000",
    "/run": "rw,noexec,nosuid,nodev,size=64m",
    "/var/log": "rw,nosuid,nodev,size=64m",
}

# Every sandbox container keeps at most 3x10 MiB of stdout/stderr; without this
# one `print` loop can fill /var/lib/docker and take the host down.
LOG_CONFIG = {"type": "json-file", "config": {"max-size": "10m", "max-file": "3"}}


ALLOWED_ROOTS = ("/workspace", "/home/sandbox")


class SandboxError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _new_ssh_keypair() -> tuple[str, str]:
    # On demand: only sandboxes with an ssh endpoint need ed25519.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = ed25519.Ed25519PrivateKey.generate()
    private = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode()
    return private, public + " sandbox-manager"


def ssh_command(sid: str, host: str, port: int, user: str = "sandbox") -> str:
    """The one-liner the console shows; the key is saved as `<sid>.key`."""
    return f"ssh -i ./{sid}.key -p {port} {user}@{host}"


_DOCKER_URL = re.compile(r"http\+docker://[^\"'\s)]+")
_HEX_ID = re.compile(r"\b[0-9a-f]{64}\b")


def scrub(exc: object) -> str:
    """Keep docker's wording but hide the engine URL and container ids.

    Error text is returned to whoever holds the API key, but it still ends up in
    browser toasts and in screenshots people paste around, so keep it tidy.
    """
    text = str(exc)
    text = _DOCKER_URL.sub("docker://engine", text)
    text = _HEX_ID.sub("<container>", text)
    return " ".join(text.split())


def _find_free_port(ip: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((ip, 0))
        return int(sock.getsockname()[1])


def _cpu_percent(payload: dict) -> float:
    """Docker reports cumulative cpu time; the delta is what "now" looks like."""
    try:
        cpu = payload.get("cpu_stats") or {}
        pre = payload.get("precpu_stats") or {}
        total = int(cpu.get("cpu_usage", {}).get("total_usage") or 0)
        prev = int(pre.get("cpu_usage", {}).get("total_usage") or 0)
        system = int(cpu.get("system_cpu_usage") or 0)
        prev_system = int(pre.get("system_cpu_usage") or 0)
        online = int(cpu.get("online_cpus") or len(
            (cpu.get("cpu_usage") or {}).get("percpu_usage") or []
        ) or 1)
        delta_cpu = total - prev
        delta_system = system - prev_system
        if delta_cpu <= 0 or delta_system <= 0:
            return 0.0
        return delta_cpu / delta_system * online * 100.0
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _sanitize(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value.strip().lower()).strip("-._")
    return cleaned


def _clean_label_key(key: str) -> str:
    return _sanitize(key)[:40] or "label"


LABEL_LIMIT = 20


def _load_labels(raw: Optional[str]) -> dict:
    """labels_json back into a dict; a corrupt row must not break the listing."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        log.debug("unreadable labels_json: %r", raw)
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items()}


def _check_labels(pairs: dict) -> dict:
    """Operator labels are bookkeeping, so they are validated, not sanitised.

    A silently rewritten key ("gpu" -> "gpu-2") is worse than a 400: the person
    who typed it would keep filtering by the old name and never find it. Keys
    hold to [A-Za-z0-9_.-], 32 chars; values are free text up to 64 chars.
    """
    if not isinstance(pairs, dict):
        raise SandboxError("labels must be an object of key/value strings", 400)
    if len(pairs) > LABEL_LIMIT:
        raise SandboxError(f"at most {LABEL_LIMIT} labels", 400)
    clean: dict = {}
    for key, value in pairs.items():
        name = str(key).strip()
        if not name or len(name) > 32 or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise SandboxError(
                f"label key {key!r} must be 1-32 chars of letters, digits, dot, dash or underscore",
                400,
            )
        text = str(value).strip() if value is not None else ""
        if len(text) > 64:
            raise SandboxError(f"label {name!r} value is longer than 64 chars", 400)
        clean[name] = text
    return clean


def _snapshot_name(name: str) -> Optional[str]:
    """Map a tar member (`work/app.py`) to the path inside the sandbox."""
    if name.startswith("work/"):
        return "/workspace/" + name[5:].rstrip("/")
    if name.startswith("home/"):
        return "/home/sandbox/" + name[5:].rstrip("/")
    return None


def _tar_members(path: str) -> set[str]:
    result: set[str] = set()
    if not path or not os.path.exists(path):
        return result
    try:
        with tarfile.open(path, "r:*") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                mapped = _snapshot_name(member.name)
                if mapped:
                    result.add(mapped)
    except (tarfile.TarError, OSError) as exc:
        log.warning("cannot list snapshot %s: %s", path, exc)
    return result


def _live_members(manager: "SandboxManager", container) -> tuple[set[str], bool]:
    try:
        # A million-file workspace would otherwise be one giant string in RAM;
        # the diff is best-effort, so the first 20k entries are plenty.
        output = container.exec_run(
            ["sh", "-c", "find /workspace /home/sandbox -type f 2>/dev/null | head -n 20001"],
            user="root",
        ).output.decode("utf-8", "replace")
    except ENGINE_ERRORS:
        return set(), False

    # Inside a real container `find` prints /workspace/...; the fake engine used
    # by the tests hands back the host bind paths instead, so translate any
    # volume source prefix back to its container destination.
    mounts = ((getattr(container, "attrs", {}) or {}).get("Mounts") or [])

    def translate(path: str) -> str:
        for mount in mounts:
            source = (mount or {}).get("Source")
            target = (mount or {}).get("Destination")
            if source and target and path.startswith(source):
                return target + path[len(source):]
        return path

    members = {
        translate(line.strip())
        for line in output.splitlines()
        if line.strip().startswith("/")
    }
    # 20001 entries means `head` cut the list: totals below are a lower bound.
    return members, len(members) > 20000


class SandboxManager:
    def __init__(self) -> None:
        self._client: Optional[dockercompat.ApiClient] = None
        self._store: Optional[Store] = None
        self._gc_task: Optional[asyncio.Task] = None
        self._cwd: dict[str, str] = {}
        self._egress_ready = False
        self._update_task: Optional[asyncio.Task] = None
        self._terminals: dict[str, int] = {}
        # sid -> wall-clock deadline until which the idle sweep must keep its
        # hands off. A deadline (not a counter) so a call that dies without
        # unwinding frees the sandbox by itself instead of pinning it forever.
        self._busy_until: dict[str, float] = {}
        # sid -> {"kind": "exec"|"snapshot"|"restore", "since": epoch}. Only for
        # the UI: "执行中" alone gives no sense of whether a box has been busy
        # for eight seconds or forty minutes. Same lifetime as _busy_until.
        self._busy_meta: dict[str, dict] = {}

        # Sandbox ids whose container and volumes already exist but whose row is
        # not in the store yet. `create` spends a second or two between
        # `volumes.create` and `store.insert`, and during that window everything
        # wears our label with an owner no row claims: exactly what the orphan
        # sweeps call garbage. Autorepair runs on a timer, so without this set it
        # would delete the sandbox a user is still waiting for.
        self._creating: set[str] = set()
        self._term_lock = threading.Lock()
        self._prune_lock = threading.Lock()
        # One pull per tag per window: twenty concurrent creates must not turn
        # into twenty registry round trips (or twenty rate-limit failures).
        self._pull_locks: dict[str, threading.Lock] = {}
        self._pull_at: dict[str, float] = {}
        self._pull_guard = threading.Lock()

    # ---------------------------------------------------------------- infra

    @property
    def client(self) -> dockercompat.ApiClient:
        if self._client is None:
            # One client since 1.8.6: `app/dockerapi.py` speaks the engine's
            # HTTP API over AF_UNIX directly, and `dockercompat` gives it the
            # handful of docker-py shapes the rest of this file still speaks.
            # Anything the facade has not implemented raises a 501 instead of
            # returning a wrong answer.
            self._client = dockercompat.ApiClient(base_url=config.DOCKER_HOST)
        return self._client

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(config.DB_PATH)
        return self._store

    # ---------------------------------------------------------------- lifecycle

    def startup(self) -> None:
        """Validate docker access, reconcile leftovers, clean orphan volumes."""
        try:
            self.client.ping()
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"docker unreachable: {scrub(exc)}", 500) from exc
        # 1.9.25: this is the first and often the only full look at the host, so
        # its result becomes the first drift summary. It used to be thrown away,
        # and for up to DRIFT_CHECK seconds after every restart the console
        # claimed "还没扫过" -- denying a check that had just finished.
        names = {r["id"]: r["name"] for r in self.store.list()}
        skips: list[str] = []
        dropped = self._reconcile(skips)
        gone_containers = self._sweep_orphan_containers(skips=skips)
        gone_volumes = self._sweep_orphan_volumes(skips=skips)
        self._seed_drift(dropped, names, gone_containers, gone_volumes, skips)
        # The key registry lives in the same sqlite file; wire it up before any
        # request can arrive.
        auth.bind_store(self.store)
        try:
            self._ensure_image()
        except SandboxError as exc:
            # Not fatal: the image is pulled on first create instead.
            log.warning("sandbox image not cached yet: %s", exc)
        else:
            self._apply_egress_guard(config.SHARED_NETWORK)

    def _drift_summary(
        self,
        *,
        checked: float,
        sandboxes: int,
        missing: Optional[list[dict]] = None,
        orphans: Optional[list[str]] = None,
        orphan_volumes: Optional[list[str]] = None,
        dropped: Optional[list[str]] = None,
        gone_containers: Optional[list[str]] = None,
        gone_volumes: Optional[list[str]] = None,
        skips: Optional[list[str]] = None,
        unread: int = 0,
        origin: str,
        repaired: Optional[bool] = None,
    ) -> dict:
        """The one shape ``_last_drift`` takes, whoever measured it.

        Startup (1.9.25) and the GC loop both seed the summary that the console,
        `/metrics` and `/api/maintenance` read. They used to build the dict
        separately -- two literal copies of the same fifteen keys -- so every
        field added since 1.9.22 (detail, incomplete, origin, age) had to be
        added twice and forgotten twice. Counts first, samples capped at ten,
        then the repair story.

        `repaired` is passed in by the GC caller (it knows whether its passes
        ran); startup leaves it None because "found something" and "tried to
        clean it" are the same event there.
        """
        missing = list(missing or [])
        orphans = list(orphans or [])
        orphan_volumes = list(orphan_volumes or [])
        dropped = list(dropped or [])
        gone_containers = list(gone_containers or [])
        gone_volumes = list(gone_volumes or [])
        skips = list(skips or [])
        drifted = bool(missing or orphans or orphan_volumes or skips or unread)
        touched = bool(dropped or gone_containers or gone_volumes or skips)
        if repaired is None:
            repaired = drifted
        return {
            "checked_at": checked,
            "sandboxes": sandboxes,
            "missing": len(missing),
            "orphan_containers": len(orphans),
            "orphan_volumes": len(orphan_volumes),
            "missing_ids": [m["id"] for m in missing[:10]],
            # Startup photographs names before reconciling (the rows are gone by
            # the time it reports); the GC pass still has them, so it passes rows
            # that already carry `name`.
            "missing_names": [m.get("name") or m["id"] for m in missing[:10]],
            "orphan_container_names": sorted(orphans)[:10] or sorted(gone_containers)[:10],
            "orphan_volume_names": sorted(orphan_volumes)[:10] or sorted(gone_volumes)[:10],
            "drifted": drifted,
            "repaired": bool(repaired),
            "repair_detail": {
                "rows": dropped,
                "containers": gone_containers,
                "volumes": gone_volumes,
                "skipped": skips,
            } if touched else None,
            "repair_incomplete": bool(skips),
            # 1.9.28: records whose container state docker refused to answer for.
            # They are kept (deleting on a guess is worse), but the count travels
            # so "一致" cannot quietly include rows nobody could look at.
            "unread": int(unread),
            "origin": origin,
        }

    def _seed_drift(
        self,
        dropped: list[str],
        names: dict[str, str],
        gone_containers: list[str],
        gone_volumes: list[str],
        skips: list[str],
    ) -> None:
        """Record what startup just cleaned, in the shape the GC loop writes."""
        self._last_drift = self._drift_summary(
            checked=time.time(),
            sandboxes=len(self.store.list()),
            missing=[{"id": i, "name": names.get(i, i)} for i in dropped],
            dropped=dropped,
            gone_containers=gone_containers,
            gone_volumes=gone_volumes,
            skips=skips,
            origin="startup",
        )

    def _reconcile(self, skips: Optional[list[str]] = None) -> list[str]:
        """Drop records whose container no longer exists, clean their volumes.

        Returns the ids it dropped: a repair that cannot say *what* it removed
        is a repair nobody can audit afterwards.

        1.9.24: it also reports what it *could not* look at. A record is kept
        when docker errors on it, which is right, but a silent keep is
        indistinguishable from "healthy" in the report -- and during an
        unattended repair that is exactly the assumption an operator will make.
        """
        dropped: list[str] = []
        unread = 0
        for record in self.store.list():
            try:
                self.client.containers.get(record["container_id"])
            except NOT_FOUND_ERRORS:
                log.warning("container for %s is gone, dropping record", record["id"])
                leftover = self._teardown(record)
                self.store.delete(record["id"])
                dropped.append(record["id"])
                if leftover:
                    log.warning(
                        "record %s dropped; leftovers still on host: %s",
                        record["id"], ", ".join(sorted(set(leftover))),
                    )
            except ENGINE_ERRORS:
                log.exception("reconcile: docker error for %s", record["id"])
                unread += 1
        if unread and skips is not None:
            skips.append(
                f"{unread} 条记录的容器状态没查成（docker 报错），原地保留"
            )
        return dropped

    def _sweep_orphan_containers(
        self,
        live_ids: Optional[set[str]] = None,
        skips: Optional[list[str]] = None,
    ) -> list[str]:
        """Containers created by us but with no DB row (crash between create and insert).

        "No row" is not the same as "garbage": a create that is still running has
        a container with no row for a second or two (see `_creating`).

        1.9.24: a listing failure used to `return removed` -- an empty list that
        reads exactly like "nothing to clean". It is not: it means this pass did
        not run. `skips` is where that distinction is recorded (see `drift`).
        """
        live_ids = self._live_ids() if live_ids is None else live_ids
        removed: list[str] = []
        try:
            containers = self.client.containers.list(
                all=True, filters={"label": f"{MANAGED_LABEL}=true"}
            )
        except ENGINE_ERRORS:
            log.exception("cannot list containers")
            if skips is not None:
                skips.append("容器列表读不到（docker 没响应），这轮没删无主容器")
            return removed
        for container in containers:
            owner = (container.labels or {}).get(SANDBOX_LABEL)
            if owner and owner not in live_ids:
                log.info("removing orphan container %s", container.name)
                try:
                    container.remove(force=True)
                    removed.append(container.name)
                except ENGINE_ERRORS:
                    log.warning("could not remove orphan container %s", container.name)
                    if skips is not None:
                        skips.append(f"无主容器 {container.name} 删不掉（docker 报错）")
        return removed

    def _sweep_orphan_volumes(
        self,
        live_ids: Optional[set[str]] = None,
        skips: Optional[list[str]] = None,
    ) -> list[str]:
        """Remove labelled volumes nothing claims. See `_sweep_orphan_containers`.

        Volumes are the expensive half -- a skipped volume pass silently keeps
        gigabytes around while the report says the host is clean.
        """
        live_ids = self._live_ids() if live_ids is None else live_ids
        removed: list[str] = []
        try:
            volumes = self.client.volumes.list(filters={"label": f"{MANAGED_LABEL}=true"})
        except ENGINE_ERRORS:
            log.exception("cannot list volumes")
            if skips is not None:
                skips.append("卷列表读不到（docker 没响应），这轮没删无主卷")
            return removed
        for volume in volumes:
            owner = (volume.attrs.get("Labels") or {}).get(SANDBOX_LABEL)
            if owner and owner not in live_ids:
                log.info("removing orphan volume %s", volume.name)
                try:
                    volume.remove(force=True)
                    removed.append(volume.name)
                except ENGINE_ERRORS:
                    log.warning("could not remove orphan volume %s", volume.name)
                    if skips is not None:
                        skips.append(f"无主卷 {volume.name} 删不掉（docker 报错）")
        return removed

    # ---------------------------------------------------------------- drift

    def drift(self, repair: bool = False) -> dict:
        """Compare the database with what the engine actually holds.

        Startup reconciles once, but a manager that runs for weeks needs the same
        answer on demand: a container can be removed by hand, by a stray
        ``docker system prune``, or by a daemon that restarted with a different
        data root. In all three cases the row stays and every exec on it turns
        into a 404 that looks like a bug in the manager, not like a missing
        container.

        Read-only by default. ``repair=True`` runs the same cleanup startup does,
        which is destructive (it deletes volumes), so it is never implicit.
        """
        live = {r["id"]: r for r in self.store.list()}
        # 1.9.29: "claimed" is rows *plus* creates still in flight. The read pass
        # used to compare against rows alone, so a normal `create` -- container and
        # volumes tagged, row not written yet -- was reported as one orphan
        # container and two orphan volumes, complete with a drift webhook. The
        # sweeps were taught this in 1.9.21; the eyeballs were not.
        claimed = self._live_ids()
        missing: list[dict] = []
        orphans: list[str] = []
        orphan_volumes: list[str] = []
        unread = 0
        try:
            for record in live.values():
                try:
                    self.client.containers.get(record["container_id"])
                except NOT_FOUND_ERRORS:
                    missing.append({
                        "id": record["id"],
                        "name": record["name"],
                        "container_id": record["container_id"],
                        "expires_at": record["expires_at"],
                    })
                except ENGINE_ERRORS:
                    # 1.9.28: one container the daemon will not answer for used
                    # to abort the whole read (the ENGINE_ERRORS handler sat
                    # outside this loop), so a single flaky container turned the
                    # self-check into a 500 and left the console with no reading
                    # at all. Count it and keep going -- the sweeps learned the
                    # same lesson in 1.9.24. A daemon that is really down still
                    # fails the list calls below, so that case stays a 500.
                    log.warning("drift: docker will not describe %s", record["id"])
                    unread += 1
            for container in self.client.containers.list(
                all=True, filters={"label": f"{MANAGED_LABEL}=true"}
            ):
                owner = (container.labels or {}).get(SANDBOX_LABEL)
                if owner and owner not in claimed:
                    orphans.append(container.name)
            for volume in self.client.volumes.list(filters={"label": f"{MANAGED_LABEL}=true"}):
                owner = (volume.attrs.get("Labels") or {}).get(SANDBOX_LABEL)
                if owner and owner not in claimed:
                    orphan_volumes.append(volume.name)
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot inspect the docker engine: {scrub(exc)}", 500) from exc
        report = {
            "checked_at": time.time(),
            "sandboxes": len(live),
            "missing": missing,
            "orphan_containers": sorted(orphans),
            "orphan_volumes": sorted(orphan_volumes),
            "drifted": bool(missing or orphans or orphan_volumes or unread),
            "repaired": False,
            "unread": unread,
        }
        if repair and report["drifted"]:
            # One snapshot of "who is alive" for the whole repair: the three
            # passes below all ask the same question, and asking it three times
            # is three SQLite reads plus three chances to see a different answer
            # (a create finishing mid-repair would make the sweeps look at a set
            # the reconcile pass no longer matches).
            live_ids = self._live_ids()
            skips: list[str] = []
            dropped = self._reconcile(skips)
            gone_containers = self._sweep_orphan_containers(live_ids, skips)
            gone_volumes = self._sweep_orphan_volumes(live_ids, skips)
            report["repaired"] = True
            # `repaired` stays a bool (scripts test it); the detail says what was
            # actually removed, which is what a human asks next.
            report["repair_detail"] = {
                "rows": dropped,
                "containers": gone_containers,
                "volumes": gone_volumes,
                "skipped": skips,
            }
            # 1.9.24: `repaired` means "the repair pass ran", not "the host is
            # clean". When docker died halfway the pass still ran and still
            # deleted nothing -- so carry that separately instead of letting a
            # caller read `repaired: true` as success.
            report["repair_incomplete"] = bool(skips)
            log.warning(
                "drift repaired: %d rows dropped (%s), %d orphan containers, %d orphan volumes, %d skipped",
                len(dropped), ", ".join(dropped) or "-",
                len(gone_containers), len(gone_volumes), len(skips),
            )
            if skips:
                log.warning("drift repair skipped work: %s", "; ".join(skips))
        # Counts are what /metrics and the console badges read; the samples are
        # what a human needs at 03:00 ("which one is gone?"). Ten is enough to
        # recognise the pattern and small enough to keep the summary SQLite-free
        # and cheap to render.
        # 1.9.23/1.9.24: the summary has to carry what the repair removed, what it
        # skipped, and that it ran at all; 1.9.25 adds who measured it; 1.9.28 adds
        # how many rows docker would not describe. One builder, so the next field
        # cannot land in only one of the two producers.
        detail = report.get("repair_detail") or {}
        self._last_drift = self._drift_summary(
            checked=report["checked_at"],
            sandboxes=report["sandboxes"],
            missing=missing,
            orphans=orphans,
            orphan_volumes=orphan_volumes,
            dropped=detail.get("rows"),
            gone_containers=detail.get("containers"),
            gone_volumes=detail.get("volumes"),
            skips=detail.get("skipped"),
            unread=unread,
            origin="gc",
            repaired=report["repaired"],
        )
        return report

    def last_drift(self) -> Optional[dict]:
        """The GC loop's last look, or None when it has not run yet."""
        return getattr(self, "_last_drift", None)

    @staticmethod
    def _is_mutable(ref: str) -> bool:
        """True when ``ref`` points at a tag that can move (`:latest`, or no tag at all)."""
        if "@sha256:" in ref:
            return False
        last = ref.rsplit("/", 1)[-1]
        if ":" not in last:
            return True
        return last.split(":", 1)[1] == "latest"

    _PULL_TABLES_MAX = 64

    def _trim_pull_tables(self) -> None:
        """Keep the per-ref pull bookkeeping bounded by images, not by history.

        `_pull_at` only answers "did we refresh this tag recently", so an entry
        can be dropped at any time. A lock goes with its entry when nobody holds
        it: if two callers then race on the same tag, docker serialises the pull
        and the only cost is one extra manifest read.
        """
        with self._pull_guard:
            overflow = len(self._pull_at) - self._PULL_TABLES_MAX
            if overflow <= 0:
                return
            oldest = sorted(self._pull_at.items(), key=lambda pair: pair[1])[:overflow]
            for ref, _stamp in oldest:
                self._pull_at.pop(ref, None)
                lock = self._pull_locks.get(ref)
                if lock is not None and not lock.locked():
                    self._pull_locks.pop(ref, None)

    def _ensure_image(self, pull: bool = False, ref: Optional[str] = None) -> None:
        ref = ref or config.IMAGE
        try:
            self.client.images.get(ref)
            present = True
        except NOT_FOUND_ERRORS:
            # "no such image" — the only not-found this probe can hit.
            present = False
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot talk to the docker engine: {scrub(exc)}", 500) from exc

        # A local copy of a moving tag can be arbitrarily stale — that is how an
        # old runtime image kept sandbox accounts locked long after the fix shipped.
        # Re-pull while we are allowed to, and fall back to the local copy if the
        # registry is unreachable (rate limits must not block creating sandboxes).
        if present and not (pull and self._is_mutable(ref)):
            return
        if not pull:
            raise SandboxError(
                f"sandbox image {ref!r} not found; build it with: "
                f"docker build -t {ref} ./sandbox "
                f"(the manager pulls it automatically when it is published to a registry)",
                500,
            )
        if present and time.time() - self._pull_at.get(ref, 0.0) < config.IMAGE_PULL_TTL:
            return
        with self._pull_guard:
            lock = self._pull_locks.get(ref)
            if lock is None:
                lock = self._pull_locks[ref] = threading.Lock()
        with lock:
            # Someone else may have refreshed it while we waited on the lock.
            if present and time.time() - self._pull_at.get(ref, 0.0) < config.IMAGE_PULL_TTL:
                return
            log.info("pulling sandbox image %s", ref)
            try:
                self.client.images.pull(ref)
            except ENGINE_ERRORS as exc:
                if present:
                    log.warning("could not refresh %s, using the local copy: %s", ref, scrub(exc))
                    self._pull_at[ref] = time.time()
                    self._trim_pull_tables()
                    return
                raise SandboxError(f"cannot pull {ref}: {scrub(exc)}", 500) from exc
            self._pull_at[ref] = time.time()
            self._trim_pull_tables()

    # ---------------------------------------------------------------- egress

    def _apply_egress_guard(self, network_name: str) -> None:
        """Install the sandbox -> host DROP rules once per process (best effort).

        Failures are logged, never fatal: a broken firewall must not stop the
        manager from creating sandboxes.
        """
        if not config.HARDEN_EGRESS or self._egress_ready:
            return
        try:
            output = harden.apply(self.client, config.IMAGE, network_name)
        except Exception as exc:  # noqa: BLE001 - any docker/OS error is non-fatal
            log.warning("egress guard not applied: %s", scrub(str(exc)))
            return
        if output:
            self._egress_ready = True

    # ---------------------------------------------------------------- activity

    def _note_activity(self, sid: str) -> None:
        try:
            self.store.touch_activity(sid, int(time.time()))
        except Exception:  # noqa: BLE001 - bookkeeping must never fail a request
            log.debug("activity bookkeeping failed for %s", sid)

    def _term_open(self, sid: str) -> None:
        with self._term_lock:
            self._terminals[sid] = self._terminals.get(sid, 0) + 1

    def _term_close(self, sid: str) -> None:
        with self._term_lock:
            left = self._terminals.get(sid, 1) - 1
            if left > 0:
                self._terminals[sid] = left
            else:
                self._terminals.pop(sid, None)

    def _has_terminal(self, sid: str) -> bool:
        with self._term_lock:
            return self._terminals.get(sid, 0) > 0

    def _claim_creation(self, sid: str) -> None:
        """Mark a sid as being built, so the orphan sweeps look past it."""
        with self._term_lock:
            self._creating.add(sid)

    def _release_creation(self, sid: str) -> None:
        with self._term_lock:
            self._creating.discard(sid)

    def _live_ids(self) -> set[str]:
        """Ids the sweeps must leave alone: rows, plus rows still being written."""
        with self._term_lock:
            building = set(self._creating)
        return {r["id"] for r in self.store.list()} | building


    def _busy_mark(self, sid: str, seconds: float, kind: str = "exec") -> None:
        """Keep the idle sweep away while a long call works on this sandbox.

        `exec_command` only writes `last_activity` *before* the command starts,
        and a snapshot copy only writes it never; both can run longer than
        IDLE_SECONDS. Without this the sweep stops the container in the middle
        of a 40-minute build and the exec comes back 137.

        `kind` is for the card only ("执行中" says nothing about whether it has
        been eight seconds or forty minutes); it never changes the decision.
        """
        now = time.time()
        until = now + max(1.0, float(seconds))
        meta = getattr(self, "_busy_meta", None)
        with self._term_lock:
            if until > self._busy_until.get(sid, 0.0):
                self._busy_until[sid] = until
            if meta is not None and sid not in meta:
                # First mark wins: a second, shorter call starting on the same
                # box must not restart the clock — it has been busy since the
                # first one began.
                meta[sid] = {"kind": kind, "since": now}

    def _busy_release(self, sid: str) -> None:
        with self._term_lock:
            self._busy_until.pop(sid, None)
            meta = getattr(self, "_busy_meta", None)
            if meta is not None:
                meta.pop(sid, None)

    def _busy_value(self, sid: str, now: Optional[float] = None) -> dict:
        """What this sandbox is busy with, or {} when it is not busy."""
        if not self._is_busy(sid, now):
            return {}
        meta = getattr(self, "_busy_meta", None) or {}
        return dict(meta.get(sid) or {})

    def _is_busy(self, sid: str, now: Optional[float] = None) -> bool:
        table = getattr(self, "_busy_until", None)
        if not table:
            return False
        stamp = time.time() if now is None else float(now)
        guard = getattr(self, "_term_lock", None)
        meta = getattr(self, "_busy_meta", None)

        def _forget():
            table.pop(sid, None)
            if meta is not None:
                meta.pop(sid, None)

        if guard is None:  # half-built manager (tests): no readers, no lock
            until = table.get(sid, 0.0)
            if until and until <= stamp:
                _forget()
                return False
            return bool(until)
        with guard:
            until = table.get(sid, 0.0)
            if not until:
                return False
            if until <= stamp:
                # The call never released (thread killed mid-stream, process
                # restarted): the deadline is spent, drop the row.
                _forget()
                return False
            return True

    def ensure_running(self, record: dict):
        """Start a sandbox that was stopped for idleness and give its TTL back.

        TTL accounting: while a sandbox sleeps, the clock inside `expires_at`
        keeps ticking, which would silently burn the user's budget. On wake we
        add the slept interval back, so a 1h sandbox stopped after 10 minutes
        still has its full remaining hour.
        """
        try:
            container = self.client.containers.get(record["container_id"])
        except NOT_FOUND_ERRORS as exc:
            raise SandboxError(
                f"container for sandbox {record['id']} no longer exists", 404
            ) from exc
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot reach container: {scrub(exc)}", 500) from exc

        if container.status == "running":
            return container

        sid = record["id"]
        slep = int(record.get("idle_stopped_at") or 0)
        try:
            if getattr(container, "status", "") == "paused":
                container.unpause()
                self._invalidate_status()
            else:
                container.start()
            self._invalidate_status()
            container.reload()
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot resume sandbox: {scrub(exc)}", 500) from exc

        self.store.mark_idle_stopped(sid, None)
        record["idle_stopped_at"] = None
        if slep:
            now = int(time.time())
            slept = max(0, now - slep)
            expires_at = int(record["expires_at"])
            if expires_at > 0:
                new_expires = expires_at + slept
                self.store.update_expires(sid, new_expires)
                record["expires_at"] = new_expires
            log.info("sandbox %s resumed after %ds idle", sid, slept)
        self._note_activity(sid)
        return container

    def _idle_sweep(self) -> int:
        """Stop sandboxes that nobody touched for IDLE_SECONDS."""
        if not config.IDLE_STOP or config.IDLE_SECONDS <= 0:
            return 0
        now = int(time.time())
        stopped = 0
        for record in self.store.list():
            sid = record["id"]
            if record.get("idle_stopped_at") or self._has_terminal(sid):
                continue
            if self._is_busy(sid, now):
                continue
            last = int(record.get("last_activity") or record["created_at"] or 0)
            if now - last < config.IDLE_SECONDS:
                continue
            # The SSH probe below is a real `exec_run`, i.e. a process inside the
            # container. It used to run for every sandbox with a port *before*
            # the free age check, so fifty active sandboxes meant fifty shells
            # forked every tick just to learn they were all too young to stop.
            # Ask the clock first; only a box already past the threshold is worth
            # paying for an answer.
            if record.get("ssh_port") and self._has_ssh_session(record):
                continue
            try:
                container = self.client.containers.get(record["container_id"])
                if container.status != "running":
                    continue
                container.stop(timeout=10)
            except NOT_FOUND_ERRORS:
                continue
            except ENGINE_ERRORS as exc:
                log.warning("idle stop failed for %s: %s", sid, scrub(exc))
                continue
            self.store.mark_idle_stopped(sid, now)
            stopped += 1
            log.info("stopped idle sandbox %s (%ds without activity)", sid, now - last)
            notify.alert("sandbox_idle_stopped", sandbox=sid, idle_seconds=now - last)
        return stopped

    def _has_ssh_session(self, record: dict) -> bool:
        """True when something is connected to the in-container sshd.

        /proc/net/tcp is the only interface guaranteed in a minimal image; port
        22 is 0x0016 and 01 means ESTABLISHED.
        """
        script = (
            "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | "
            "awk 'NR>1 && $2 ~ /:0016$/ && $4==\"01\" {print; exit}'"
        )
        try:
            result = self.client.containers.get(record["container_id"]).exec_run(
                ["sh", "-c", script], user="root"
            )
        except NOT_FOUND_ERRORS:
            return False
        output = getattr(result, "output", b"") or b""
        return bool(output.strip())

    # ---------------------------------------------------------------- freeze / thaw

    def freeze(self, sid: str) -> dict:
        """`docker pause`: memory stays, cpu stops. Cheap way to park a sandbox.

        The pause timestamp doubles as `idle_stopped_at`, so thawing gives the
        frozen time back to the TTL exactly like an idle stop does.
        """
        record = self._must_get(sid)
        container = self._container(record)
        if container.status == "paused":
            return {"id": sid, "status": "paused", "changed": False}
        try:
            container.pause()
            self._invalidate_status()
            container.reload()
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot freeze sandbox: {scrub(exc)}", 500) from exc
        self.store.mark_idle_stopped(sid, int(time.time()))
        notify.alert("sandbox_frozen", sandbox=sid, actor="api")
        return {"id": sid, "status": container.status, "changed": True}

    def thaw(self, sid: str) -> dict:
        record = self._must_get(sid)
        container = self._container(record)
        if container.status != "paused":
            return {"id": sid, "status": container.status, "changed": False}
        slep = int(record.get("idle_stopped_at") or 0)
        try:
            container.unpause()
            container.reload()
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot thaw sandbox: {scrub(exc)}", 500) from exc
        self._give_time_back(record, slep)
        self._note_activity(sid)
        self._invalidate_status()
        return {"id": sid, "status": container.status, "changed": True}

    def _give_time_back(self, record: dict, slept_from: int) -> int:
        """Push `expires_at` forward by the time a sandbox spent asleep."""
        sid = record["id"]
        self.store.mark_idle_stopped(sid, None)
        record["idle_stopped_at"] = None
        if not slept_from:
            return 0
        slept = max(0, int(time.time()) - int(slept_from))
        expires_at = int(record["expires_at"] or 0)
        if expires_at > 0:
            new_expires = expires_at + slept
            self.store.update_expires(sid, new_expires)
            record["expires_at"] = new_expires
        return slept

    # ---------------------------------------------------------------- create

    def create(
        self, req: CreateSandboxRequest, principal: Optional[object] = None
    ) -> tuple[SandboxInfo, Optional[str]]:
        template_name, image = self._template(req.template)
        self._ensure_image(pull=True, ref=image)

        if self.store.count() >= config.MAX_TOTAL:
            raise SandboxError(
                f"sandbox limit reached ({config.MAX_TOTAL}); delete an old sandbox first", 409
            )
        if req.network == "none" and req.ssh:
            raise SandboxError("ssh requires network=default (network=none disables networking)", 400)

        owner = getattr(principal, "label", None) or req.requested_by
        max_sandboxes = getattr(principal, "max_sandboxes", None)
        if max_sandboxes and owner and self.store.count_by_owner(owner) >= int(max_sandboxes):
            raise SandboxError(
                f"key '{owner}' already owns {max_sandboxes} sandboxes (its quota); "
                "delete one or raise the quota",
                429,
            )

        if req.ttl_seconds is None:
            ttl = config.DEFAULT_TTL
        elif req.ttl_seconds == 0:
            ttl = 0  # 0 = keep it until deleted by hand
        else:
            ttl = max(60, min(int(req.ttl_seconds), config.MAX_TTL))
        key_ttl = getattr(principal, "max_ttl", None)
        if key_ttl:
            if ttl == 0:
                ttl = int(key_ttl)
            else:
                ttl = min(ttl, int(key_ttl))
        now = int(time.time())
        expires_at = 0 if ttl == 0 else now + ttl
        sid = uuid.uuid4().hex[:12]
        name = self._build_name(req.name, sid)
        home_volume = f"{name}-home"
        work_volume = f"{name}-work"

        labels = {
            MANAGED_LABEL: "true",
            SANDBOX_LABEL: sid,
            "sandbox.created_at": str(now),
            "sandbox.expires_at": str(expires_at),
            "sandbox.expires_ttl": str(ttl),
        }
        for key, value in req.labels.items():
            labels[f"sandbox.meta.{_clean_label_key(key)}"] = str(value)[:63]

        private_key: Optional[str] = None
        public_key: Optional[str] = None
        ssh_port: Optional[int] = None
        port_bindings: dict = {}

        use_ssh = bool(req.ssh and config.SSH_ENABLED)
        if use_ssh:
            private_key, public_key = _new_ssh_keypair()
            ssh_port = _find_free_port(config.SSH_BIND)
            port_bindings = {f"{config.SSH_PORT}/tcp": (config.SSH_BIND, ssh_port)}

        network_name: Optional[str] = None
        created_network = False
        network_kwargs: dict = {}
        if req.network == "none":
            network_kwargs["network_mode"] = "none"
        elif config.ISOLATED_NETWORK:
            network_name = f"{name}-net"
            self.client.networks.create(
                network_name,
                driver="bridge",
                internal=not config.NETWORK_EXTERNAL,
                labels={MANAGED_LABEL: "true", SANDBOX_LABEL: sid},
            )
            created_network = True
            network_kwargs["network"] = network_name
        else:
            network_name = self._ensure_shared_network()
            network_kwargs["network"] = network_name
            self._apply_egress_guard(network_name)

        env = {
            "HOME": "/home/sandbox",
            "USER": "sandbox",
            "LOGNAME": "sandbox",
            "SHELL": "/bin/bash",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "xterm-256color",
            "PIP_BREAK_SYSTEM_PACKAGES": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "NPM_CONFIG_FUND": "false",
            "SANDBOX_ID": sid,
            "SANDBOX_AUTHORIZED_KEYS": public_key or "",
        }

        # Everything from here to `store.insert` wears our label while no row
        # claims it yet; autorepair would read that as garbage and delete the
        # sandbox mid-create. The claim makes the sweeps look past this sid.
        self._claim_creation(sid)
        try:
            for vol_name in (home_volume, work_volume):
                self.client.volumes.create(name=vol_name, labels=labels)

            container = None
            try:
                container = self.client.containers.create(
                    image=image,
                    name=name,
                    labels=labels,
                    environment=env,
                    working_dir="/workspace",
                    hostname=name,
                    volumes={
                        home_volume: {"bind": "/home/sandbox", "mode": "rw"},
                        work_volume: {"bind": "/workspace", "mode": "rw"},
                    },
                    ports=port_bindings,
                    mem_limit=req.memory,
                    memswap_limit=req.memory,
                    nano_cpus=int(req.cpus * 1_000_000_000),
                    pids_limit=req.pids_limit,
                    read_only=config.READ_ONLY,
                    tmpfs=dict(TMPFS) if config.READ_ONLY else None,
                    cap_drop=["ALL"],
                    cap_add=list(CAPS_NEEDED_BY_SSHD),
                    security_opt=["no-new-privileges:true"],
                    log_config=LOG_CONFIG,
                    init=True,
                    detach=True,
                    **network_kwargs,
                )
                container.start()
                self._invalidate_status()
                container.reload()
            except ENGINE_ERRORS as exc:
                log.exception("create failed")
                self._cleanup_partial(container, [home_volume, work_volume], network_name if created_network else None)
                raise SandboxError(f"failed to create sandbox: {scrub(exc)}", 500) from exc

            record = {
                "id": sid,
                "share_token": secrets.token_urlsafe(24),
                "name": name,
                "container_id": container.id,
                "home_volume": home_volume,
                "work_volume": work_volume,
                "network_name": network_name if created_network else None,
                "created_at": now,
                "expires_at": expires_at,
                "ssh_port": ssh_port,
                "ssh_public_key": public_key,
                "ssh_private_key": private_key,
                "requested_by": req.requested_by,
                "labels_json": json.dumps(req.labels) if req.labels else None,
                "cpus": req.cpus,
                "memory": req.memory,
                "pids_limit": req.pids_limit,
                "image": image,
                "template": template_name,
                "owner": owner,
                "last_activity": now,
            }
            self.store.insert(record)
        finally:
            self._release_creation(sid)

        info = self._to_info(record, include_key=False)
        return info, private_key

    def _build_name(self, requested: Optional[str], sid: str) -> str:
        base = _sanitize(requested or "")[:20] or sid[:8]
        return f"{config.NAME_PREFIX}-{base}-{sid[:4]}"

    # ---------------------------------------------------------------- templates

    @staticmethod
    def templates() -> dict:
        return {name: dict(value) for name, value in config.TEMPLATES.items()}

    def _template(self, requested: Optional[str]) -> tuple[str, str]:
        """(template name, image ref). Unknown names are refused, not guessed."""
        name = (requested or "base").strip()
        templates = config.TEMPLATES
        if name not in templates:
            known = ", ".join(sorted(templates)) or "none configured"
            raise SandboxError(f"unknown template {name!r}; available: {known}", 400)
        return name, templates[name]["image"]

    def _ensure_shared_network(self) -> str:
        name = config.SHARED_NETWORK
        for network in self.client.networks.list(names=[name]):
            if network.name == name:
                return name
        self.client.networks.create(
            name,
            driver="bridge",
            internal=not config.NETWORK_EXTERNAL,
            labels={MANAGED_LABEL: "true"},
        )
        log.info("created shared network %s (external=%s)", name, config.NETWORK_EXTERNAL)
        return name

    def _cleanup_partial(self, container, volumes: list[str], network: Optional[str]) -> None:
        if container is not None:
            try:
                container.remove(force=True)
            except ENGINE_ERRORS:
                log.warning("partial cleanup: container remove failed")
        for vol in volumes:
            try:
                self.client.volumes.get(vol).remove(force=True)
            except ENGINE_ERRORS:
                pass
        if network:
            try:
                self.client.networks.get(network).remove()
            except ENGINE_ERRORS:
                pass

    # ---------------------------------------------------------------- read

    def _invalidate_status(self) -> None:
        """Any state change must not be hidden by the 5s status cache."""
        self._status_cache = None

    def _status_map(self) -> dict[str, str]:
        """container_id -> status, one `containers.list` per 5 seconds.

        Listing N sandboxes used to mean N round-trips to the docker socket; the
        console polls this list every few seconds, so that added up fast.
        """
        now = time.monotonic()
        cached = getattr(self, "_status_cache", None)
        if cached and now - cached[0] < 5.0:
            return cached[1]
        mapping: dict[str, str] = {}
        try:
            for container in self.client.containers.list(all=True):
                mapping[container.id] = container.status
        except ENGINE_ERRORS:
            log.debug("status batch failed", exc_info=True)
        self._status_cache = (now, mapping)
        return mapping

    def status_counts(self) -> dict:
        """Cheap totals for /metrics: no per-container probing."""
        mapping = self._status_map()
        # docker's own vocabulary: running / paused / exited / created. Anything
        # new lands in "other" so a scrape never shows a total smaller than the
        # sum of its parts.
        buckets = {"running": 0, "paused": 0, "exited": 0, "other": 0}
        for status in mapping.values():
            key = status if status in buckets else "other"
            buckets[key] += 1
        return {"total": self.store.count(), **buckets}

    def list(self) -> list[SandboxInfo]:
        mapping = self._status_map()
        return [self._to_info(r, status=mapping.get(r["container_id"])) for r in self.store.list()]

    def get(self, sid: str) -> SandboxInfo:
        record = self._must_get(sid)
        info = self._to_info(record)
        # docker only reports "running"; the image's HEALTHCHECK knows whether
        # the process inside still answers. One inspect on a single-sandbox read.
        try:
            container = self.client.containers.get(record["container_id"])
            state = container.attrs.get("State", {})
            health = (state.get("Health") or {}).get("Status")
            info.health = health or ("unknown" if container.status == "running" else None)
        except NOT_FOUND_ERRORS:
            pass
        return info

    def _must_get(self, sid: str) -> dict:
        record = self.store.get(sid)
        if record is None:
            raise SandboxError(f"sandbox {sid} not found", 404)
        return record

    def _to_info(
        self, record: dict, include_key: bool = False, status: "str | None" = None
    ) -> SandboxInfo:
        if status is None:
            mapping = self._status_map()
            status = mapping.get(record["container_id"], "missing")

        permanent = int(record["expires_at"]) == 0
        ttl_remaining = None if permanent else max(0, int(record["expires_at"] - time.time()))
        ssh = None
        if record.get("ssh_port"):
            host = config.SSH_HOST or "127.0.0.1"
            ssh = SshInfo(
                host=host,
                port=int(record["ssh_port"]),
                public_key=record.get("ssh_public_key"),
                private_key=None,
                command=ssh_command(record["id"], host, int(record["ssh_port"])),
            )
        # One lookup under a lock: the list is polled every 15s and must not
        # start inspecting containers just to answer this.
        busy = self._busy_value(record["id"])
        return SandboxInfo(
            id=record["id"],
            name=record["name"],
            container_id=record["container_id"],
            status=status,
            created_at=utc_iso(float(record["created_at"])),
            expires_at=None if permanent else utc_iso(float(record["expires_at"])),
            ttl_remaining=ttl_remaining,
            permanent=permanent,
            cpus=float(record["cpus"]),
            memory=record["memory"],
            pids_limit=int(record["pids_limit"]),
            workspace_volume=record["work_volume"],
            home_volume=record["home_volume"],
            requested_by=record.get("requested_by"),
            share_token=record.get("share_token"),
            ssh=ssh,
            image=record.get("image") or config.IMAGE,
            template=record.get("template") or "base",
            labels=_load_labels(record.get("labels_json")),
            note=record.get("note"),
            busy=bool(busy),
            busy_kind=busy.get("kind") if busy else None,
            busy_since=busy.get("since") if busy else None,
        )

    def public_info(self, record: dict) -> SandboxPublic:
        status = "unknown"
        try:
            status = self.client.containers.get(record["container_id"]).status
        except NOT_FOUND_ERRORS:
            status = "missing"
        except ENGINE_ERRORS:
            log.exception("status probe failed for %s", record["id"])
        permanent = int(record["expires_at"]) == 0
        return SandboxPublic(
            name=record["name"],
            status=status,
            created_at=utc_iso(float(record["created_at"])),
            expires_at=None if permanent else utc_iso(float(record["expires_at"])),
            ttl_remaining=None if permanent else max(0, int(record["expires_at"] - time.time())),
            permanent=permanent,
            cpus=float(record["cpus"]),
            memory=record["memory"],
        )

    # ---------------------------------------------------------------- exec

    def exec_command(self, sid: str, command: str, timeout: int, workdir: Optional[str]) -> dict:
        record = self._must_get(sid)
        container = self.ensure_running(record)
        self._note_activity(sid)
        base = self._resolve(workdir) if workdir else self._cwd_for(sid)
        timeout = max(1, min(int(timeout), config.EXEC_MAX_TIMEOUT))
        # `timeout` is enforced inside the container with the `timeout` binary
        # plus 5s of kill grace; the sweep window adds a little slack on top.
        self._busy_mark(sid, timeout + 15)

        # Keep a per-sandbox working directory: every command runs in a fresh
        # shell, so without this `cd /` would be forgotten immediately.
        marker = "__SBX_CWD__"
        wrapped = f'{command}\nprintf "\\n{marker}%s\\n" "$PWD"'

        api = self.client.api
        argv = ["timeout", "-k", "5", str(timeout), "bash", "-lc", wrapped]

        started = time.time()

        def _create(workdir: str) -> str:
            return api.exec_create(
                container.id,
                argv,
                stdout=True,
                stderr=True,
                tty=False,
                user="sandbox",
                workdir=workdir,
            )["Id"]

        try:
            exec_id = _create(base)
        except ENGINE_ERRORS as exc:
            # The remembered cwd may have been removed (or made unreadable) by
            # an earlier command; fall back to the workspace instead of failing.
            if base == "/workspace":
                raise SandboxError(f"exec failed: {scrub(exc)}", 500) from exc
            log.warning("cwd %s unusable for %s, falling back to /workspace", base, sid)
            self._cwd[sid] = "/workspace"
            base = "/workspace"
            try:
                exec_id = _create(base)
            except ENGINE_ERRORS as exc2:
                raise SandboxError(f"exec failed: {scrub(exc2)}", 500) from exc2

        limit = config.MAX_OUTPUT_BYTES
        out_buf = bytearray()
        err_buf = bytearray()
        truncated = False

        stream = api.exec_start(exec_id, stream=True, demux=True)
        try:
            for chunk in stream:
                if not chunk:
                    continue
                out, err = chunk if isinstance(chunk, tuple) else (chunk, None)
                if out:
                    room = limit - len(out_buf)
                    if room > 0:
                        out_buf.extend(out[:room])
                    if len(out) > room:
                        truncated = True
                if err:
                    room = limit - len(err_buf)
                    if room > 0:
                        err_buf.extend(err[:room])
                    if len(err) > room:
                        truncated = True
                if truncated:
                    break
        except ENGINE_ERRORS as exc:
            log.exception("exec stream failed")
            raise SandboxError(f"exec stream failed: {scrub(exc)}", 500) from exc
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

        exit_code = -1
        try:
            info = api.exec_inspect(exec_id)
            exit_code = info.get("ExitCode")
            if exit_code is None:
                exit_code = -1
        except ENGINE_ERRORS:
            log.warning("exec_inspect failed for %s", exec_id)

        duration_ms = int((time.time() - started) * 1000)
        timed_out = exit_code in (124, 137)
        # The command is over: let the sweep see the sandbox as idle again.
        self._busy_release(sid)

        text = out_buf.decode("utf-8", "replace")
        cwd = base
        idx = text.rfind(marker)
        if idx >= 0:
            tail = text[idx + len(marker):]
            new_cwd = tail.split("\n", 1)[0].strip()
            text = text[:idx]
            if text.endswith("\n"):
                text = text[:-1]
            if new_cwd.startswith("/") and len(new_cwd) <= 4096:
                cwd = new_cwd
                self._cwd[sid] = cwd

        return {
            "exit_code": int(exit_code),
            "stdout": text,
            "stderr": err_buf.decode("utf-8", "replace"),
            "timed_out": timed_out,
            "truncated": truncated,
            "duration_ms": duration_ms,
            "cwd": cwd,
        }

    def _cwd_for(self, sid: str) -> str:
        return self._cwd.get(sid, "/workspace")

    # ---------------------------------------------------------------- files

    def read_file(self, sid: str, path: str) -> bytes:
        record = self._must_get(sid)
        container = self.ensure_running(record)
        self._note_activity(sid)
        full = self._live_path(container, self._resolve(path))
        try:
            stream, _stat = container.get_archive(full)
        except NOT_FOUND_ERRORS as exc:
            raise SandboxError(f"no such file: {full}", 404) from exc
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot read {full}: {scrub(exc)}", 400) from exc

        payload = b"".join(stream)
        if len(payload) > config.MAX_TRANSFER_BYTES:
            raise SandboxError("file too large to read through the API", 413)
        with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
            members = tar.getmembers()
            if not members:
                raise SandboxError("empty archive", 404)
            handle = tar.extractfile(members[0])
            if handle is None:
                raise SandboxError("path is not a regular file", 400)
            return handle.read()

    def read_file_range(self, sid: str, path: str, start: int = 0, end: Optional[int] = None) -> tuple[bytes, int]:
        """(slice, total_size) — the whole file is read, then sliced.

        Docker's archive API has no offset, so this keeps one code path; the
        transfer cap still applies, which keeps range requests honest.
        """
        data = self.read_file(sid, path)
        total = len(data)
        start = max(0, min(int(start), total))
        stop = total if end is None else max(start, min(int(end) + 1, total))
        return data[start:stop], total

    def list_dir(self, sid: str, path: str = "/workspace") -> dict:
        """Directory listing straight from inside the sandbox."""
        record = self._must_get(sid)
        container = self.ensure_running(record)
        self._note_activity(sid)
        full = self._live_path(container, self._resolve(path))
        script = (
            "import json,os,sys\n"
            "p=sys.argv[1]\n"
            "out=[]\n"
            "with os.scandir(p) as it:\n"
            "    for e in it:\n"
            "        try:\n"
            "            st=e.stat(follow_symlinks=False)\n"
            "            out.append({'name':e.name,'type':'dir' if e.is_dir(follow_symlinks=False) else ('link' if e.is_symlink() else 'file'),'bytes':st.st_size,'mtime':int(st.st_mtime)})\n"
            "        except OSError:\n"
            "            out.append({'name':e.name,'type':'file','bytes':0,'mtime':0})\n"
            "out.sort(key=lambda x:(x['type']!='dir',x['name'].lower()))\n"
            "print(json.dumps({'path':p,'items':out},ensure_ascii=False))\n"
        )
        try:
            result = container.exec_run(
                ["python3", "-c", script, full], user="sandbox", workdir="/workspace"
            )
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot list {full}: {scrub(exc)}", 400) from exc
        code = int(getattr(result, "exit_code", 0))
        output = getattr(result, "output", b"")
        if code != 0:
            text = output.decode("utf-8", "replace") if isinstance(output, bytes) else str(output)
            if "No such file" in text or "NotADirectoryError" in text:
                raise SandboxError(f"no such directory: {full}", 404)
            raise SandboxError(f"cannot list {full}: {text.strip()[:200]}", 400)
        text = output.decode("utf-8", "replace") if isinstance(output, bytes) else str(output)
        try:
            listing = json.loads(text.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise SandboxError(f"unexpected listing output from {full}", 500)
        return listing


    def write_file(self, sid: str, path: str, data: bytes, mode: int = 0o644) -> str:
        record = self._must_get(sid)
        container = self.ensure_running(record)
        self._note_activity(sid)
        full = self._live_path(container, self._resolve(path))
        parent = posixpath.dirname(full)
        base = posixpath.basename(full)
        if not base:
            raise SandboxError("invalid target path", 400)
        if len(data) > config.MAX_TRANSFER_BYTES:
            raise SandboxError("payload too large", 413)

        try:
            container.exec_run(
                ["mkdir", "-p", parent], user="sandbox", workdir="/workspace"
            )
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot create parent dir: {scrub(exc)}", 500) from exc

        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            info = tarfile.TarInfo(name=base)
            info.size = len(data)
            info.mode = mode
            info.uid = 1000
            info.gid = 1000
            info.uname = "sandbox"
            info.gname = "sandbox"
            tar.addfile(info, io.BytesIO(data))

        try:
            container.put_archive(parent, buffer.getvalue())
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot write {full}: {scrub(exc)}", 400) from exc

        try:
            container.exec_run(
                ["chown", "1000:1000", full], user="root"
            )
        except ENGINE_ERRORS:
            log.warning("chown failed for %s", full)
        return full

    def _resolve(self, path: str) -> str:
        raw = path.strip()
        if not raw:
            raise SandboxError("path is required", 400)
        if not raw.startswith("/"):
            raw = "/workspace/" + raw
        normalized = posixpath.normpath(raw)
        if not any(
            normalized == root or normalized.startswith(root + "/")
            for root in ALLOWED_ROOTS
        ):
            raise SandboxError(
                f"path must stay inside {' or '.join(ALLOWED_ROOTS)}", 400
            )
        return normalized

    def _live_path(self, container, full: str) -> str:
        """Resolve symlinks *inside* the sandbox before touching a path.

        ``_resolve`` is pure string work, so ``/workspace/out`` pointing at
        ``/etc`` passes it and the archive API happily streams the container's
        ``/etc/shadow`` back to whoever holds a write key. One ``realpath`` exec
        is cheap next to the archive round trip that follows, and it keeps the
        promise the API makes: file access stays inside the workspace.

        Falls back to the literal path when the image has neither ``realpath``
        nor ``readlink`` - the same behaviour as before this guard existed.
        """
        script = (
            'p=$(realpath -m -- "$1" 2>/dev/null) || '
            'p=$(readlink -f -- "$1" 2>/dev/null) || p=""\n'
            '[ -n "$p" ] || p="$1"\n'
            'printf %s "$p"'
        )
        try:
            result = container.exec_run(
                ["sh", "-c", script, "sh", full], user="sandbox"
            )
        except ENGINE_ERRORS:
            return full
        code = int(getattr(result, "exit_code", 1))
        output = getattr(result, "output", b"") or b""
        text = output.decode("utf-8", "replace").strip() if isinstance(output, bytes) else str(output).strip()
        if code != 0 or not text.startswith("/"):
            return full
        live = posixpath.normpath(text)
        if not any(live == root or live.startswith(root + "/") for root in ALLOWED_ROOTS):
            raise SandboxError(
                f"{full} resolves to {live}, outside {' and '.join(ALLOWED_ROOTS)}", 400
            )
        return live

    # ---------------------------------------------------------------- renew / delete

    def rotate_ssh_key(self, sid: str) -> str:
        """Replace the authorized key inside the sandbox home volume."""
        record = self._must_get(sid)
        if not record.get("ssh_port"):
            raise SandboxError("this sandbox has no ssh endpoint", 400)
        container = self._container(record)
        private_key, public_key = _new_ssh_keypair()

        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            dir_info = tarfile.TarInfo(name=".ssh")
            dir_info.type = tarfile.DIRTYPE
            dir_info.mode = 0o700
            dir_info.uid = 1000
            dir_info.gid = 1000
            tar.addfile(dir_info)
            key_info = tarfile.TarInfo(name=".ssh/authorized_keys")
            payload = (public_key + "\n").encode()
            key_info.size = len(payload)
            key_info.mode = 0o600
            key_info.uid = 1000
            key_info.gid = 1000
            tar.addfile(key_info, io.BytesIO(payload))

        try:
            container.exec_run(["mkdir", "-p", "/home/sandbox/.ssh"], user="root")
            container.put_archive("/home/sandbox", buffer.getvalue())
            container.exec_run(
                ["chown", "-R", "1000:1000", "/home/sandbox/.ssh"], user="root"
            )
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot install new key: {scrub(exc)}", 500) from exc

        self.store.update_ssh_key(sid, public_key, private_key)
        return private_key

    def ssh_key(self, sid: str) -> str:
        """The private key, so the console can show and copy it any time."""
        record = self._must_get(sid)
        key = (record.get("ssh_private_key") or "").strip()
        if not key:
            raise SandboxError(
                "this sandbox has no ssh key on file (it was created with ssh disabled)", 404
            )
        return key

    def rotate_share(
        self,
        sid: str,
        ttl_seconds: int = 86400,
        scope: str = "exec",
        label: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> dict:
        """Mint one more share link. A link without a deadline is a leaked shell.

        Each call adds a row instead of overwriting the previous token, so two
        people can hold two links and one can be revoked without blindsiding the
        other. The old behaviour (one link per sandbox, rotate convulsively) is
        still available through ``revoke_share``.
        """
        record = self._must_get(sid)
        if scope not in ("read", "exec"):
            raise SandboxError("share scope must be 'read' or 'exec'", 400)
        token = secrets.token_urlsafe(24)
        ttl = int(ttl_seconds or 0)
        expires_at = int(time.time()) + ttl if ttl > 0 else None
        share_id = self.store.create_share_link(
            sid,
            token,
            scope,
            label=(label or "").strip()[:64] or None,
            expires_at=expires_at,
            created_by=actor,
        )
        return {
            "id": share_id,
            "token": token,
            "hint": token[:8],
            "expires_at": expires_at,
            "scope": scope,
            "label": (label or "").strip()[:64] or None,
            "url": f"/s/{token}",
            "sandbox": record["id"],
        }

    def shares(self, sid: str) -> list[dict]:
        """Every link this sandbox has issued, newest first, token never included."""
        record = self._must_get(sid)
        now = int(time.time())
        out: list[dict] = []
        for row in self.store.list_share_links(sid):
            expires_at = row.get("expires_at")
            if row.get("revoked_at"):
                state = "revoked"
            elif expires_at and int(expires_at) < now:
                state = "expired"
            else:
                state = "active"
            out.append({
                "id": row["id"],
                "hint": row["token_hint"],
                "scope": row["scope"],
                "label": row.get("label"),
                "created_at": row["created_at"],
                "expires_at": expires_at,
                "revoked_at": row.get("revoked_at"),
                "created_by": row.get("created_by"),
                "state": state,
            })
        legacy = record.get("share_token")
        if legacy:
            # A link minted before 1.7.0 lives in the sandboxes row, not in the
            # shares table. Keep showing it instead of silently dropping it.
            legacy_exp = record.get("share_expires_at")
            out.append({
                "id": "legacy",
                "hint": "legacy",
                "scope": (record.get("share_scope") or "exec"),
                "label": "1.7.0 之前的单个链接",
                "created_at": None,
                "expires_at": legacy_exp,
                "revoked_at": None,
                "created_by": None,
                "state": "expired" if legacy_exp and int(legacy_exp) < now else "active",
            })
        return out

    def revoke_share_link(self, sid: str, share_id: str) -> bool:
        self._must_get(sid)
        if share_id == "legacy":
            had = bool(self._must_get(sid).get("share_token"))
            self.store.update_share_token(sid, None)
            return had
        return self.store.revoke_share_link(sid, share_id)

    def revoke_share(self, sid: str) -> int:
        """Kill every link at once — the panic button."""
        self._must_get(sid)
        return self.store.revoke_all_share_links(sid)

    def find_by_share(self, token: str, need: str = "read") -> dict:
        link = self.store.get_share_link(token)
        if link is not None:
            if link.get("revoked_at"):
                raise SandboxError("share link is invalid or has been revoked", 404)
            expires_at = link.get("expires_at")
            if expires_at and int(expires_at) < int(time.time()):
                raise SandboxError("share link has expired", 410)
            record = self.store.get(link["sandbox_id"])
            if record is None:
                raise SandboxError("share link is invalid or has been revoked", 404)
            have = (link.get("scope") or "exec").lower()
            if need == "exec" and have != "exec":
                raise SandboxError("this share link is read-only", 403)
            return record
        record = self.store.get_by_share_token(token)
        if record is None:
            raise SandboxError("share link is invalid or has been revoked", 404)
        expires_at = record.get("share_expires_at")
        if expires_at and int(expires_at) < int(time.time()):
            raise SandboxError("share link has expired", 410)
        have = (record.get("share_scope") or "exec").lower()
        if need == "exec" and have != "exec":
            raise SandboxError("this share link is read-only", 403)
        return record

    def renew(self, sid: str, ttl_seconds: int) -> SandboxInfo:
        record = self._must_get(sid)
        if int(ttl_seconds) == 0:
            expires_at = 0  # make it permanent (never auto-collected)
        else:
            ttl = max(60, min(int(ttl_seconds), config.MAX_TTL))
            expires_at = int(time.time()) + ttl
        self.store.update_expires(sid, expires_at)
        record["expires_at"] = expires_at
        return self._to_info(record)

    def patch(
        self,
        sid: str,
        name: Optional[str] = None,
        note: Optional[str] = None,
        labels: Optional[dict] = None,
    ) -> SandboxInfo:
        """Change the bookkeeping fields. None means "leave it as it is"."""
        self._must_get(sid)
        new_name: Optional[str] = None
        new_note: Optional[str] = None
        labels_json: Optional[str] = None
        if name is not None:
            new_name = name.strip()
            if not new_name:
                raise SandboxError("name must not be empty", 400)
            if len(new_name) > 64:
                raise SandboxError("name is longer than 64 chars", 400)
            for other in self.store.list():
                if other["id"] != sid and other["name"] == new_name:
                    raise SandboxError(f"another sandbox is already called {new_name!r}", 409)
        if note is not None:
            new_note = note.strip()
            if len(new_note) > 200:
                raise SandboxError("note is longer than 200 chars", 400)
        if labels is not None:
            labels_json = json.dumps(_check_labels(labels), sort_keys=True)
        self.store.update_meta(sid, name=new_name, note=new_note, labels_json=labels_json)
        return self._to_info(self._must_get(sid))

    # ---------------------------------------------------------------- file ops

    def _shell(self, record: dict, script: str) -> tuple[int, str]:
        """Run a tiny housekeeping script inside the sandbox as the sandbox user."""
        container = self.ensure_running(record)
        result = container.exec_run(["sh", "-c", script], user="sandbox")
        output = (getattr(result, "output", b"") or b"").decode("utf-8", "replace")
        return getattr(result, "exit_code", 0) or 0, output

    def remove_path(self, sid: str, path: str) -> dict:
        record = self._must_get(sid)
        target = self._resolve(path)
        if target in ALLOWED_ROOTS:
            raise SandboxError("refusing to remove a mount root", 400)
        code, out = self._shell(record, f"rm -rf -- {shlex.quote(target)}")
        if code != 0:
            raise SandboxError(f"cannot remove {target}: {out.strip()[:200]}", 400)
        return {"removed": target}

    def make_dir(self, sid: str, path: str) -> dict:
        record = self._must_get(sid)
        target = self._resolve(path)
        code, out = self._shell(record, f"mkdir -p -- {shlex.quote(target)}")
        if code != 0:
            raise SandboxError(f"cannot create {target}: {out.strip()[:200]}", 400)
        return {"created": target}

    def rename_path(self, sid: str, path: str, new_path: str) -> dict:
        record = self._must_get(sid)
        source = self._resolve(path)
        target = self._resolve(new_path)
        code, out = self._shell(record, f"mv -- {shlex.quote(source)} {shlex.quote(target)}")
        if code != 0:
            raise SandboxError(f"cannot move {source}: {out.strip()[:200]}", 400)
        return {"from": source, "to": target}

    def delete(self, sid: str, trash: bool = True) -> None:
        """Tear the sandbox down; by default leave a line in the recycle bin.

        `trash=False` is for internal rollbacks (a clone or a restore that failed
        halfway): those shells were never the operator's, and parking them would
        grow the bin with things nobody asked to keep.
        """
        record = self.store.get(sid)
        if record is None:
            raise SandboxError(f"sandbox {sid} not found", 404)
        snap_id: Optional[str] = None
        if config.SNAPSHOT_ON_DELETE:
            try:
                made = self.snapshot_create(sid, f"pre-delete-{int(time.time())}")
                snap_id = made.get("id")
                log.info("pre-delete snapshot stored for %s", sid)
            except Exception as exc:  # noqa: BLE001 - deleting must still work
                # The bin keeps the row anyway: the shape is still worth
                # remembering, and "no snapshot" is what the console greys out.
                log.warning("pre-delete snapshot failed for %s: %s", sid, exc)
        leftovers = self._teardown(record)
        self.store.delete(sid)
        if trash:
            try:
                self.store.add_trash(sid, record, snap_id)
                if config.TRASH_MAX > 0:
                    self.store.prune_trash(int(config.TRASH_MAX))
            except Exception as exc:  # noqa: BLE001 - the delete already succeeded
                log.warning("could not park %s in the recycle bin: %s", sid, exc)
        if leftovers:
            # The record is gone on purpose: the container is gone too, so the
            # only thing left to clean is disk. `drift` reports orphan volumes,
            # so this warning and that endpoint tell the same story twice.
            log.warning(
                "sandbox %s deleted; host leftovers not cleaned yet: %s",
                sid, ", ".join(sorted(set(leftovers))),
            )
            notify.alert(
                "sandbox_leftovers",
                dedupe_key=sid,
                sandbox=sid,
                names=", ".join(sorted(set(leftovers)))[:400],
            )

    def _forget_sandbox(self, sid: str) -> None:
        """Drop every per-sandbox entry this manager keeps in memory.

        Each table below is keyed by sandbox id and nothing ever removes a key,
        so a manager that has seen a thousand sandboxes keeps a thousand entries
        forever: a `cwd` string (up to 4 KB, whatever the last `cd` printed), a
        lock object, a peak row, a health verdict. Deleting a sandbox is the one
        moment we know the id will never come back, so that is where they go.

        `_terminals` is deliberately not touched: a terminal pops its own counter
        when its socket closes, and clearing it here would let the idle sweep
        think a live shell had gone away.
        """
        if not sid:
            return
        # Every table is looked up with getattr: a half-built manager (tests build
        # one attribute at a time) must still be able to tear down a record.
        cwd = getattr(self, "_cwd", None)
        if cwd is not None:
            cwd.pop(sid, None)
        profile.forget(sid)
        health.forget(sid)
        # A half-built manager (tests, older pickle) may not carry the busy
        # table at all; same defensive read as `_snap_locks` below.
        busy = getattr(self, "_busy_until", None)
        meta = getattr(self, "_busy_meta", None)
        if meta is not None:
            meta.pop(sid, None)
        if busy is not None:
            guard = getattr(self, "_term_lock", None)
            if guard is None:
                busy.pop(sid, None)
            else:
                with guard:
                    busy.pop(sid, None)
        locks = getattr(self, "_snap_locks", None)
        if locks:
            locks.pop(sid, None)

    def _teardown(self, record: dict) -> list[str]:
        """Force-remove container, volumes and network; return what we could not remove.

        This **never raises**. The caller's next step is `store.delete`, and a
        record that outlives its own container is far worse than a leftover
        volume: `drift` reports it forever, `DELETE` fails on every retry, and
        only someone with sqlite access can clean it up. So every step
        degrades to "log it, keep going" and the leftovers come back as names
        the caller can report.
        """
        leftover: list[str] = []
        self._invalidate_status()
        self._forget_sandbox(record.get("id", ""))
        container = None
        try:
            container = self.client.containers.get(record["container_id"])
        except NOT_FOUND_ERRORS:
            log.info("container %s already gone", record["container_id"])
        except ENGINE_ERRORS:
            log.exception("cannot look up container %s", record["container_id"])
            leftover.append(record["container_id"])

        if container is not None:
            try:
                container.remove(force=True)
            except NOT_FOUND_ERRORS:
                log.debug("container %s vanished before remove", record["container_id"])
            except ENGINE_ERRORS:
                log.exception("force-remove failed for %s", record["container_id"])
                leftover.append(record["container_id"])

        leftover.extend(self._remove_volumes_quietly(record))
        leftover.extend(self._remove_network_quietly(record))
        return leftover

    def _remove_volumes_quietly(self, record: dict) -> list[str]:
        """Remove the data volumes; return names the engine refused to drop.

        `volumes.remove` answers 409 while *any* container still references the
        volume — the pre-delete snapshot helper, a restore that crashed, or the
        clone helper are all realistic. That is a "try again later", not a
        reason to fail the whole delete.
        """
        leftover: list[str] = []
        for vol_name in (record.get("home_volume"), record.get("work_volume")):
            if not vol_name:
                continue
            try:
                self.client.volumes.get(vol_name).remove(force=True)
            except NOT_FOUND_ERRORS:
                log.debug("volume %s already gone", vol_name)
            except ENGINE_ERRORS as exc:
                log.warning("cannot remove volume %s yet: %s", vol_name, scrub(exc))
                leftover.append(vol_name)
        return leftover

    def _remove_network_quietly(self, record: dict) -> list[str]:
        name = record.get("network_name")
        if not name:
            return []
        try:
            self.client.networks.get(name).remove()
        except NOT_FOUND_ERRORS:
            log.debug("network %s already gone", name)
        except ENGINE_ERRORS as exc:
            log.warning("cannot remove network %s yet: %s", name, scrub(exc))
            return [name]
        return []

    # ---------------------------------------------------------------- gc

    def collect_garbage(self) -> int:
        removed = 0
        deferred = 0
        for record in self.store.expired(time.time()):
            sid = record["id"]
            # An expiry is a contract, so this does not buy extra life — it only
            # waits for the *call* that is on the box right now. Tearing a
            # sandbox down under a running restore leaves the volume behind
            # (`volume rm` answers 409 while a helper has it mounted), the row
            # still gets deleted, and `drift` then reports that orphan forever.
            # One GC interval of grace, then it goes.
            if self._is_busy(sid):
                deferred += 1
                log.info(
                    "deferring expiry of %s: a call is still running on it (%.0fs left)",
                    sid, max(0.0, getattr(self, "_busy_until", {}).get(sid, 0.0) - time.time()),
                )
                continue
            log.info("reaping expired sandbox %s (%s)", sid, record["name"])
            try:
                self._teardown(record)
                self.store.delete(sid)
                removed += 1
                notify.alert("sandbox_expired", sandbox=sid, name=record.get("name"))
            except SandboxError:
                pass
            except Exception:
                log.exception("reap failed for %s", sid)
        if deferred:
            log.info("%d expired sandbox(es) deferred to the next sweep", deferred)
        self._prune_snapshots()
        # Dead links are history for a month, then they are just rows.
        try:
            self.store.purge_share_links(30 * 86400)
        except Exception:  # noqa: BLE001 - housekeeping must never kill the loop
            log.exception("share link purge failed")
        return removed

    def _prune_snapshots(self) -> int:
        """Drop snapshot archives older than SNAPSHOT_TTL (0 = keep forever)."""
        if config.SNAPSHOT_TTL <= 0:
            return 0
        cutoff = int(time.time()) - int(config.SNAPSHOT_TTL)
        dropped = 0
        for row in self.store.snapshots_before(cutoff):
            # Same reason as the expiry loop above: a restore is reading this
            # archive right now. Deleting the row under it turns a healthy
            # restore into a 404 on the retry path for no gain.
            if self._is_busy(row["sandbox_id"]):
                continue
            try:
                snapshots.delete(row)
                self.store.drop_snapshot(row["id"])
                dropped += 1
            except Exception:  # noqa: BLE001
                log.exception("snapshot expiry failed for %s", row["id"])
        return dropped

    async def start_gc(self) -> None:
        if self._gc_task is not None:
            return
        self._gc_task = asyncio.create_task(self._gc_loop())

    async def stop_gc(self) -> None:
        if self._gc_task is None:
            return
        self._gc_task.cancel()
        try:
            await self._gc_task
        except asyncio.CancelledError:
            pass
        self._gc_task = None

    async def _gc_loop(self) -> None:
        last_idle = 0.0
        last_backup = 0.0
        last_disk = 0.0
        last_drift = 0.0
        while True:
            try:
                await asyncio.to_thread(self.collect_garbage)
                now = time.time()
                if now - last_idle >= config.IDLE_CHECK:
                    await asyncio.to_thread(self._idle_sweep)
                    last_idle = now
                if config.DRIFT_CHECK > 0 and now - last_drift >= config.DRIFT_CHECK:
                    try:
                        report = await asyncio.to_thread(
                            self.drift, config.DRIFT_AUTOREPAIR
                        )
                    except SandboxError as exc:
                        log.warning("drift check skipped: %s", exc)
                    else:
                        if report["drifted"]:
                            # The digest is the throttle bucket: a new set of
                            # victims pages immediately, the same set does not
                            # repeat for 30 minutes.
                            digest = ",".join(
                                sorted(item["id"] for item in report["missing"])
                                + sorted(report["orphan_containers"])
                                + sorted(report["orphan_volumes"])
                            )
                            notify.alert(
                                "drift",
                                dedupe_key="drift:" + (digest or "unknown"),
                                sandboxes=report["sandboxes"],
                                missing=len(report["missing"]),
                                orphan_containers=len(report["orphan_containers"]),
                                orphan_volumes=len(report["orphan_volumes"]),
                                missing_ids=[item["id"] for item in report["missing"][:5]],
                                missing_names=[item["name"] for item in report["missing"][:5]],
                                orphan_container_names=report["orphan_containers"][:5],
                                orphan_volume_names=report["orphan_volumes"][:5],
                                repaired=report["repaired"],
                            )
                    last_drift = now
                if config.DISK_WARN_PERCENT > 0 and now - last_disk >= 300:
                    report = await asyncio.to_thread(self.disk_report)
                    if report.get("disk_pressure"):
                        notify.alert(
                            "disk_pressure",
                            data_percent=report.get("data_used_percent"),
                            docker_percent=report.get("docker_used_percent"),
                            images=report.get("images_count"),
                            volumes=report.get("volumes_count"),
                        )
                    last_disk = now
                if config.BACKUP_INTERVAL > 0 and now - last_backup >= config.BACKUP_INTERVAL:
                    try:
                        await asyncio.to_thread(self.backup_db)
                        log.info("database backup written to %s", config.BACKUP_DIR)
                    except Exception:  # noqa: BLE001 - never kill the loop
                        log.exception("scheduled backup failed")
                    last_backup = now
            except Exception:
                log.exception("gc iteration failed")
            await asyncio.sleep(config.GC_INTERVAL)

    # ---------------------------------------------------------------- self update

    def update_status(self) -> dict:
        """What the registry serves vs what we are running (no pull)."""
        return update.status(self.client)

    def update_now(self, restart: bool = False) -> dict:
        """Pull the manager image now; optionally restart this container."""
        result = update.pull(self.client)
        if result.get("changed"):
            # Refresh the sandbox runtime too, so the next sandbox gets the
            # matching build instead of waiting for create-time re-pull.
            try:
                self._ensure_image(pull=True)
            except SandboxError as exc:
                log.warning("runtime image refresh failed: %s", exc)
            if restart:
                outcome = update.restart_self(self.client)
                result["restart"] = outcome
                result["restarted"] = bool(outcome.get("restarted"))
        return result

    async def start_updater(self) -> None:
        if not config.AUTO_UPDATE or self._update_task is not None:
            return
        log.info("auto update on: checking every %ds", config.UPDATE_INTERVAL)
        self._update_task = asyncio.create_task(self._update_loop())

    async def stop_updater(self) -> None:
        if self._update_task is None:
            return
        self._update_task.cancel()
        try:
            await self._update_task
        except asyncio.CancelledError:
            pass
        self._update_task = None

    async def _update_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(update.check_and_update, self.client)
            except Exception:
                log.exception("update check failed")
            await asyncio.sleep(config.UPDATE_INTERVAL)

    # ---------------------------------------------------------------- stats

    def stats(self, sid: str) -> dict:
        """2s cache: the console polls this and docker stats costs ~1s per call."""
        cache = getattr(self, "_stats_cache", None)
        if cache is None:
            cache = self._stats_cache = {}
        entry = cache.get(sid)
        now = time.monotonic()
        if entry and now - entry[0] < 2.0:
            return entry[1]
        data = self._stats_uncached(sid)
        cache[sid] = (now, data)
        if len(cache) > 200:
            cache.clear()
        return data

    def _stats_uncached(self, sid: str) -> dict:
        """CPU / memory / pids / network for one sandbox, plus on-disk usage.

        `container.stats(stream=False)` is a blocking HTTP call that takes about
        a second (the engine needs two samples for cpu%), so callers run it in a
        thread. Disk usage comes from `du` inside the container, which is cheap
        on the two volumes we care about.
        """
        record = self._must_get(sid)
        container = self._container(record)
        payload: dict = {}
        try:
            payload = container.stats(stream=False) or {}
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"stats unavailable: {scrub(exc)}", 500) from exc

        cpu = _cpu_percent(payload)
        memory = payload.get("memory_stats") or {}
        usage = int(memory.get("usage") or 0)
        limit = int(memory.get("limit") or 0)
        cache = int((memory.get("stats") or {}).get("cache") or 0)
        net = payload.get("networks") or {}
        rx = sum(int(v.get("rx_bytes") or 0) for v in net.values())
        tx = sum(int(v.get("tx_bytes") or 0) for v in net.values())
        pids = int((payload.get("pids_stats") or {}).get("current") or 0)

        disk = self._disk_usage(container)
        return {
            "id": sid,
            "cpu_percent": round(cpu, 2),
            "memory_bytes": max(0, usage - cache),
            "memory_limit_bytes": limit,
            "memory_percent": round((usage - cache) / limit * 100, 2) if limit else None,
            "pids": pids,
            "net_rx_bytes": rx,
            "net_tx_bytes": tx,
            "disk": disk,
            "cpus_requested": float(record["cpus"]),
            "memory_requested": record["memory"],
        }

    def _disk_usage(self, container) -> dict:
        """`du -sk` on the two volumes; 0 when the command fails."""
        result = {"workspace_bytes": 0, "home_bytes": 0}
        try:
            output = container.exec_run(
                ["du", "-sk", "/workspace", "/home/sandbox"], user="root"
            ).output.decode("utf-8", "replace")
        except ENGINE_ERRORS:
            return result
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) != 2:
                continue
            try:
                kb = int(parts[0])
            except ValueError:
                continue
            if parts[1].startswith("/workspace"):
                result["workspace_bytes"] = kb * 1024
            elif parts[1].startswith("/home"):
                result["home_bytes"] = kb * 1024
        return result

    def host_stats(self) -> dict:
        """What the host looks like from inside the manager: capacity + totals."""
        info = {}
        try:
            info = self.client.info() or {}
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"docker info failed: {scrub(exc)}", 500) from exc
        sandboxes = self.store.list()
        running = 0
        cpu_total = 0.0
        mem_used = 0
        mem_limit = 0
        for record in sandboxes:
            try:
                container = self.client.containers.get(record["container_id"])
            except NOT_FOUND_ERRORS:
                continue
            if container.status != "running":
                continue
            running += 1
            try:
                stats = container.stats(stream=False) or {}
            except ENGINE_ERRORS:
                continue
            cpu_total += _cpu_percent(stats)
            memory = stats.get("memory_stats") or {}
            cache = int((memory.get("stats") or {}).get("cache") or 0)
            mem_used += max(0, int(memory.get("usage") or 0) - cache)
            mem_limit += int(memory.get("limit") or 0)
        disk = {}
        try:
            import shutil as _shutil

            usage = _shutil.disk_usage(config.SNAPSHOT_DIR if config.SNAPSHOT_DIR else "/")
            disk = {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free}
        except OSError:
            pass
        return {
            "docker_version": info.get("ServerVersion"),
            "host_cpus": info.get("NCPU"),
            "host_memory_bytes": info.get("MemTotal"),
            "containers_total": info.get("Containers"),
            "images": info.get("Images"),
            "sandboxes_total": len(sandboxes),
            "sandboxes_running": running,
            "sandbox_cpu_percent": round(cpu_total, 2),
            "sandbox_memory_bytes": mem_used,
            "sandbox_memory_limit_bytes": mem_limit,
            "disk": disk,
        }

    def _self_id(self) -> Optional[str]:
        """Container id of this manager, used to lend the snapshot helper our
        `/data` volume (the helper cannot bind a path that only exists here)."""
        cached = getattr(self, "_self_cached", None)
        if cached:
            return cached
        for candidate in (os.environ.get("HOSTNAME"), config.SELF_CONTAINER_ID):
            if not candidate:
                continue
            try:
                container = self.client.containers.get(candidate)
            except NOT_FOUND_ERRORS:
                continue
            self._self_cached = container.id
            return container.id
        return None

    # ---------------------------------------------------------------- snapshots

    def _snapshot_guard(self, sid: str) -> threading.Lock:
        """One tar in, one tar out per sandbox; two restores would interleave."""
        guard = getattr(self, "_snap_locks", None)
        if guard is None:
            guard = self._snap_locks = {}
        lock = guard.get(sid)
        if lock is None:
            lock = guard[sid] = threading.Lock()
        return lock

    def _snapshot_slot(self, sid: str):
        lock = self._snapshot_guard(sid)
        if not lock.acquire(blocking=False):
            raise SandboxError(
                "another snapshot or restore is already running for this sandbox", 409
            )
        return lock

    def snapshot_create(self, sid: str, label: Optional[str] = None) -> dict:
        record = self._must_get(sid)
        self._container(record)  # fail early when the container is gone
        lock = self._snapshot_slot(sid)
        # A multi-GB volume copy can outlive IDLE_SECONDS; the deadline is only
        # a safety net for a crash, the finally below is the real release.
        self._busy_mark(sid, 3600, "snapshot")
        try:
            row = snapshots.create(self.client, record, label, self_id=self._self_id())
        except snapshots.SnapshotError as exc:
            raise SandboxError(str(exc), exc.status_code) from exc
        finally:
            self._busy_release(sid)
            lock.release()
        self.store.add_snapshot(row)
        return row

    def snapshots(self, sid: Optional[str] = None) -> list[dict]:
        if sid:
            self._must_get(sid)
        return [
            {**row, "size_bytes": int(row["size_bytes"])}
            for row in self.store.snapshots(sid)
        ]

    def snapshot_retention(self) -> dict:
        """What the TTL sweep *would* do, without touching anything.

        `_prune_snapshots` deletes `created_at < now - SNAPSHOT_TTL` rows, so the
        console can answer "which of my snapshots disappears when" from this one
        call. `expires_in` is signed: negative means the row is already past its
        deadline and the next sweep takes it.
        """
        now = int(time.time())
        ttl = int(config.SNAPSHOT_TTL)
        keep_forever = ttl <= 0
        names: dict[str, Optional[str]] = {}
        items: list[dict] = []
        due = 0
        due_bytes = 0
        total = 0
        for row in self.store.snapshots():
            sid = row["sandbox_id"]
            if sid not in names:
                record = self.store.get(sid)
                names[sid] = record["name"] if record else None
            created = int(row["created_at"] or 0)
            size = int(row["size_bytes"] or 0)
            expires_at = None if keep_forever else created + ttl
            expires_in = None if expires_at is None else expires_at - now
            is_due = expires_in is not None and expires_in <= 0
            total += size
            if is_due:
                due += 1
                due_bytes += size
            path = row.get("path") or ""
            items.append({
                "id": row["id"],
                "sandbox_id": sid,
                "sandbox_name": names[sid],
                "label": row.get("label"),
                "size_bytes": size,
                "created_at": created,
                "expires_at": expires_at,
                "expires_in": expires_in,
                "due": is_due,
                # A remote-only snapshot still restores from S3; a missing local
                # file with no remote is the one case that is actually lost.
                "local_present": bool(path) and os.path.exists(path),
                "remote": row.get("remote") or None,
                "signed": bool(row.get("sha256")),
            })
        items.sort(key=lambda i: (i["expires_in"] is None, i["expires_in"] if i["expires_in"] is not None else 0))
        return {
            "policy": {
                "ttl_seconds": ttl,
                "ttl_days": round(ttl / 86400, 2) if ttl else None,
                "keep_forever": keep_forever,
                "sweep_seconds": int(config.GC_INTERVAL),
                "snapshot_on_delete": bool(config.SNAPSHOT_ON_DELETE),
                "max_bytes": int(config.SNAPSHOT_MAX_BYTES),
            },
            "count": len(items),
            "total_bytes": total,
            "due_count": due,
            "due_bytes": due_bytes,
            "items": items,
        }

    def snapshot_repair(self, dry_run: bool = False, snap_id: Optional[str] = None) -> dict:
        """Refill local archives that went missing but still exist remotely.

        The retention table can already *name* these rows (`local_present=false`
        with a `remote`). Until now the only cure was to trigger a restore, which
        also rolls a live workspace back — far too much action for "the file is
        not there". This walks the rows, pulls the safe ones, and reports the
        rest as unrecoverable instead of pretending they were fixed.

        Nothing is written to the database: the row already carries the path, the
        checksum and the remote URI, so the only thing that was wrong was the
        file. That also makes a second run a no-op rather than a duplicate.
        """
        if snap_id:
            one = self.store.get_snapshot(snap_id)
            if one is None:
                raise SandboxError(f"snapshot {snap_id} not found", 404)
            rows = [one]
        else:
            rows = self.store.snapshots()
        healthy = 0
        would_pull = 0
        repaired: list[dict] = []
        unrecoverable: list[dict] = []
        bytes_back = 0
        for row in rows:
            path = row.get("path") or ""
            if path and os.path.exists(path):
                healthy += 1
                continue
            if dry_run:
                if row.get("remote"):
                    would_pull += 1
                else:
                    unrecoverable.append(
                        {"id": row["id"], "sandbox_id": row["sandbox_id"],
                         "reason": "no remote copy"}
                    )
                continue
            try:
                result = snapshots.refetch(row)
            except snapshots.SnapshotError as exc:
                # A no-remote row and a bad checksum are different stories for an
                # operator, so the reason travels instead of a bare count.
                unrecoverable.append(
                    {"id": row["id"], "sandbox_id": row["sandbox_id"], "reason": str(exc)}
                )
                continue
            bytes_back += int(result["bytes"])
            repaired.append({
                "id": row["id"],
                "sandbox_id": row["sandbox_id"],
                "bytes": int(result["bytes"]),
                "verified": bool(result["verified"]),
            })
        return {
            "dry_run": dry_run,
            "checked": len(rows),
            "healthy": healthy,
            "would_pull": would_pull,
            "repaired": repaired,
            "repaired_count": len(repaired),
            "bytes_recovered": bytes_back,
            "unrecoverable": unrecoverable,
            "unrecoverable_count": len(unrecoverable),
        }

    def snapshot_seal(self, dry_run: bool = False, snap_id: Optional[str] = None) -> dict:
        """Backfill the sha256 of snapshots that were recorded without one.

        `signed` in the retention plan means "this row can be verified", and a row
        created before 1.7.0 (or one whose digest pass failed) has no digest — so
        `repair` can pull it back but has nothing to check it against. Sealing
        reads the archive once, in 1 MiB chunks, and writes the digest back;
        `restore`/`refetch` then verify it like any other.

        A row whose local file is gone is *not* an error here: sealing never pulls
        anything, it only reads what is on disk. It is reported so the operator
        runs `repair` first instead of wondering why the count is short.
        """
        if snap_id:
            one = self.store.get_snapshot(snap_id)
            if one is None:
                raise SandboxError(f"snapshot {snap_id} not found", 404)
            rows = [one]
        else:
            rows = self.store.snapshots()
        sealed: list[dict] = []
        missing: list[dict] = []
        already = 0
        for row in rows:
            if row.get("sha256"):
                already += 1
                continue
            path = row.get("path") or ""
            if not path or not os.path.exists(path):
                missing.append({
                    "id": row["id"],
                    "sandbox_id": row["sandbox_id"],
                    "reason": "local archive is gone; pull it back with snapshot repair first",
                })
                continue
            digest = snapshots.digest(path)
            if not digest:
                missing.append({
                    "id": row["id"],
                    "sandbox_id": row["sandbox_id"],
                    "reason": "archive could not be read",
                })
                continue
            if dry_run:
                sealed.append({"id": row["id"], "sandbox_id": row["sandbox_id"],
                               "digest": digest, "stored": False})
                continue
            stored = self.store.set_snapshot_digest(row["id"], digest)
            sealed.append({"id": row["id"], "sandbox_id": row["sandbox_id"],
                           "digest": digest, "stored": stored})
        return {
            "dry_run": dry_run,
            "checked": len(rows),
            "already_sealed": already,
            "sealed": sealed,
            "sealed_count": len(sealed),
            "missing": missing,
            "missing_count": len(missing),
        }

    def snapshot_restore(self, sid: str, snap_id: str) -> dict:
        record = self._must_get(sid)
        snap = self.store.get_snapshot(snap_id)
        if snap is None:
            raise SandboxError(f"snapshot {snap_id} not found", 404)
        if snap["sandbox_id"] != sid:
            raise SandboxError("snapshot belongs to a different sandbox", 400)
        lock = self._snapshot_slot(sid)
        self._busy_mark(sid, 3600, "restore")
        try:
            snapshots.restore(self.client, record, snap, self_id=self._self_id())
        except snapshots.SnapshotError as exc:
            raise SandboxError(str(exc), exc.status_code) from exc
        finally:
            self._busy_release(sid)
            lock.release()
        return {"restored": snap_id, "sandbox": sid}

    def snapshot_delete(self, snap_id: str) -> None:
        snap = self.store.get_snapshot(snap_id)
        if snap is None:
            raise SandboxError(f"snapshot {snap_id} not found", 404)
        snapshots.delete(snap)
        self.store.drop_snapshot(snap_id)

    def snapshot_path(self, snap_id: str) -> tuple[dict, str]:
        snap = self.store.get_snapshot(snap_id)
        if snap is None:
            raise SandboxError(f"snapshot {snap_id} not found", 404)
        path = snap["path"]
        if not path or not os.path.exists(path):
            raise SandboxError("snapshot archive is gone (local copy deleted?)", 404)
        return snap, path

    def clone(
        self,
        sid: str,
        snap_id: str,
        name: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        principal: Optional[object] = None,
    ) -> tuple[SandboxInfo, Optional[str]]:
        """A new sandbox with the same shape as `sid`, seeded from a snapshot.

        Not a container copy: a copy of a live container is a frozen half-write,
        while a snapshot tar is a consistent state. The clone gets its own id,
        volumes and ssh keypair, and is rolled back if the restore fails, so a
        failed clone never leaves a hollow sandbox behind.

        Sandboxes that own a private network are refused: the network is named
        after the container and, with SANDBOX_ISOLATED_NETWORK, carries its own
        egress rules; duplicating that is a decision, not a detail to guess.
        """
        source = self._must_get(sid)
        snap = self.store.get_snapshot(snap_id)
        if snap is None:
            raise SandboxError(f"snapshot {snap_id} not found", 404)
        if snap["sandbox_id"] != sid:
            raise SandboxError("snapshot belongs to a different sandbox", 400)
        if source.get("network_name"):
            raise SandboxError(
                "this sandbox has a private network of its own, so it cannot be cloned; "
                "run with the shared sandbox network (SANDBOX_ISOLATED_NETWORK=false) to enable cloning",
                400,
            )
        template = source.get("template")
        if not template or template not in config.TEMPLATES:
            raise SandboxError(
                "this sandbox was built from a custom image, not a named template; cloning needs a template",
                400,
            )
        owner = getattr(principal, "label", None) or source.get("requested_by")
        label = (name or "").strip() or f"clone-{sid[:4]}"
        req = CreateSandboxRequest(
            name=label[:40],
            ttl_seconds=ttl_seconds,
            cpus=float(source["cpus"]),
            memory=source["memory"],
            pids_limit=int(source["pids_limit"]),
            network="default",
            ssh=bool(source.get("ssh_port")),
            template=template,
            requested_by=owner,
            labels={"clone_of": sid, "snapshot": snap_id},
        )
        info, private_key = self.create(req, principal=principal)
        try:
            fresh = self._must_get(info.id)
            lock = self._snapshot_slot(info.id)
            try:
                snapshots.restore(self.client, fresh, snap, self_id=self._self_id(), archive_owner=sid)
            finally:
                lock.release()
        except snapshots.SnapshotError as exc:
            self._rollback_clone(info.id)
            raise SandboxError(f"clone failed while restoring the snapshot: {exc}", exc.status_code) from exc
        except Exception as exc:  # noqa: BLE001 - never leave the hollow shell
            self._rollback_clone(info.id)
            raise SandboxError(f"clone failed while restoring the snapshot: {scrub(exc)}", 500) from exc
        finally:
            self._invalidate_status()
        log.info("cloned sandbox %s from %s snapshot %s", info.id, sid, snap_id)
        return self._to_info(self._must_get(info.id), include_key=False), private_key

    # ------------------------------------------------------------- recycle bin
    def trash(self) -> list[dict]:
        """What the console lists: the shape of the gone sandbox, not its files.

        `restorable` is the honest flag -- a row whose pre-delete snapshot is
        gone (retention took it, or the copy failed) cannot be *restored*, and
        the button has to say so instead of failing after the click.
        """
        out = []
        for row in self.store.trashes():
            snap = self.store.get_snapshot(row["snapshot_id"]) if row.get("snapshot_id") else None
            full = self.store.get_trash(row["id"]) or {}
            rec = full.get("record") or {}
            out.append({
                "id": row["id"],
                "sandbox_id": row["sandbox_id"],
                "name": row.get("name"),
                "deleted_at": int(row["deleted_at"]),
                "snapshot_id": row.get("snapshot_id"),
                "restorable": bool(snap and snap.get("path")),
                "template": rec.get("template"),
                "cpus": rec.get("cpus"),
                "memory": rec.get("memory"),
                "expires_at": rec.get("expires_at"),
            })
        return out

    def restore_deleted(
        self,
        trash_id: str,
        name: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        principal: Optional[object] = None,
    ) -> tuple[SandboxInfo, Optional[str]]:
        """Build the sandbox back from the bin: same shape, same files.

        A new id, a new container, a new ssh key -- unavoidable, and also the
        point: what comes back is a fresh sandbox holding the old files, not a
        resurrected process.
        """
        row = self.store.get_trash(trash_id)
        if row is None:
            raise SandboxError(f"trash entry {trash_id} not found", 404)
        if row.get("restored_at"):
            raise SandboxError("this one was already restored", 409)
        rec = row.get("record") or {}
        if not row.get("snapshot_id"):
            raise SandboxError(
                "this sandbox was deleted without a snapshot, so there is nothing to "
                "restore; create a new sandbox instead",
                409,
            )
        snap = self.store.get_snapshot(row["snapshot_id"])
        if snap is None:
            raise SandboxError("its pre-delete snapshot is gone (retention keeps a window)", 409)
        template = rec.get("template")
        if not template or template not in config.TEMPLATES:
            raise SandboxError(
                "it was built from a custom image, not a named template; restoring needs a template",
                400,
            )
        owner = getattr(principal, "label", None) or rec.get("requested_by")
        label = (name or "").strip() or str(rec.get("name") or "") or f"restored-{row['id'][:4]}"
        req = CreateSandboxRequest(
            name=label[:40],
            ttl_seconds=ttl_seconds,
            cpus=float(rec.get("cpus") or 1.0),
            memory=str(rec.get("memory") or "512m"),
            pids_limit=int(rec.get("pids_limit") or 512),
            network="default",
            ssh=bool(rec.get("ssh_port")),
            template=template,
            requested_by=owner,
            labels={"restored_from": row["sandbox_id"], "snapshot": row["snapshot_id"]},
        )
        info, private_key = self.create(req, principal=principal)
        try:
            fresh = self._must_get(info.id)
            lock = self._snapshot_slot(info.id)
            try:
                snapshots.restore(
                    self.client, fresh, snap,
                    self_id=self._self_id(), archive_owner=row["sandbox_id"],
                )
            finally:
                lock.release()
        except snapshots.SnapshotError as exc:
            self._rollback_clone(info.id)
            raise SandboxError(
                f"restore failed while unpacking the snapshot: {exc}", exc.status_code
            ) from exc
        except Exception as exc:  # noqa: BLE001 - never leave the hollow shell
            self._rollback_clone(info.id)
            raise SandboxError(f"restore failed: {scrub(exc)}", 500) from exc
        finally:
            self._invalidate_status()
        self.store.mark_trash_restored(trash_id, info.id)
        log.info("restored %s from bin entry %s as %s", row["sandbox_id"], trash_id, info.id)
        return self._to_info(self._must_get(info.id), include_key=False), private_key

    def purge_trash(self, trash_id: str, drop_snapshot: bool = True) -> dict:
        """Throw the line away for good; optionally delete its pre-delete snapshot."""
        row = self.store.get_trash(trash_id)
        if row is None:
            raise SandboxError(f"trash entry {trash_id} not found", 404)
        dropped = 0
        if drop_snapshot and row.get("snapshot_id"):
            try:
                self.snapshot_delete(row["snapshot_id"])
                dropped = 1
            except SandboxError:
                dropped = 0
        self.store.drop_trash(trash_id)
        return {"purged": trash_id, "snapshots_deleted": dropped}

    def _rollback_clone(self, sid: str) -> None:
        try:
            self.delete(sid, trash=False)
        except Exception:  # noqa: BLE001 - the original error is the useful one
            log.warning("clone rollback failed for %s", sid, exc_info=True)

    # ---------------------------------------------------------------- terminal
    def open_terminal(self, sid: str, cols: int = 100, rows: int = 30) -> terminal.PtySession:
        record = self._must_get(sid)
        self.ensure_running(record)
        self._note_activity(sid)
        recorder = None
        if config.RECORD_ENABLED and config.RECORD_DIR:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            name = f"{sid}-{stamp}-{secrets.token_hex(3)}.cast"
            recorder = terminal.CastRecorder(
                os.path.join(config.RECORD_DIR, name),
                title=f"{sid} terminal",
                cols=cols,
                rows=rows,
                max_bytes=config.RECORD_MAX_BYTES,
            )
        # The terminal needs the *low-level* client: it creates a tty exec,
        # hijacks the start request into a raw socket and resizes it. Both
        # clients expose that triple, so `.api` picks the right one for the
        # mode in play (SDK APIClient in `sdk`, our DockerAPI in `api`).
        session = terminal.PtySession(
            self.client.api,
            record["container_id"],
            shell=config.TERMINAL_SHELL,
            user="sandbox",
            workdir=self._cwd_for(sid),
            cols=cols,
            rows=rows,
            recorder=recorder,
        )
        session.open()
        self._term_open(sid)
        session.on_close = lambda: self._term_close(sid)
        return session

    def _prune_recordings(self) -> int:
        """Keep RECORD_KEEP newest casts, drop anything past RECORD_TTL."""
        root = Path(config.RECORD_DIR)
        if not root.is_dir():
            return 0
        files = sorted(root.glob("*.cast"), key=lambda p: p.stat().st_mtime, reverse=True)
        cutoff = time.time() - config.RECORD_TTL if config.RECORD_TTL > 0 else 0
        removed = 0
        for index, entry in enumerate(files):
            too_many = config.RECORD_KEEP > 0 and index >= config.RECORD_KEEP
            too_old = bool(cutoff) and entry.stat().st_mtime < cutoff
            if not (too_many or too_old):
                continue
            try:
                entry.unlink()
                removed += 1
            except OSError:
                log.debug("cannot delete old recording %s", entry)
        return removed

    def recordings(self, sid: Optional[str] = None) -> list[dict]:
        """Cast files written by the browser terminal."""
        root = Path(config.RECORD_DIR)
        if not root.is_dir():
            return []
        items: list[dict] = []
        for entry in sorted(root.glob("*.cast"), key=lambda p: p.stat().st_mtime, reverse=True):
            name = entry.name
            if sid and not name.startswith(sid + "-"):
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            items.append(
                {
                    "name": name,
                    "sandbox": name.split("-")[0],
                    "bytes": stat.st_size,
                    "created_at": int(stat.st_mtime),
                    "download": f"/api/recordings/{name}",
                }
            )
        return items[:200]

    def recording_path(self, name: str) -> Path:
        safe = os.path.basename(name)
        if not safe.endswith(".cast"):
            raise SandboxError("not a recording", 400)
        path = Path(config.RECORD_DIR) / safe
        if not path.is_file():
            raise SandboxError(f"recording {safe} not found", 404)
        return path

    # ---------------------------------------------------------------- logs / maintenance

    def logs(self, sid: str, tail: int = 200, since: Optional[int] = None) -> dict:
        """Container stdout/stderr, for "why did my job die" questions."""
        record = self._must_get(sid)
        container = self._container(record)
        tail = max(1, min(int(tail), 5000))
        kwargs: dict = {"timestamps": True, "stdout": True, "stderr": True}
        if since:
            kwargs["since"] = int(since)
        else:
            kwargs["tail"] = tail
        try:
            raw = container.logs(**kwargs)
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"logs unavailable: {scrub(exc)}", 500) from exc
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        clipped = len(text) > config.MAX_OUTPUT_BYTES
        if clipped:
            text = text[-config.MAX_OUTPUT_BYTES:]
        lines = text.splitlines()
        if since is None:
            lines = lines[-tail:]
        return {
            "id": sid,
            "status": container.status,
            "tail": tail,
            "lines": len(lines),
            "truncated": clipped,
            "log": "\n".join(lines),
        }

    def disk_report(self, cache: bool = True) -> dict:
        """Where the bytes went: our data dir, snapshots, docker's own usage.

        `docker df` + image listing is an expensive call for the daemon, and the
        console polls it, so the answer is memoised for a few seconds unless the
        caller explicitly wants a fresh read (prune does).
        """
        if cache:
            cached = getattr(self, "_disk_cache", None)
            if cached and time.monotonic() - cached[0] < 15:
                return dict(cached[1])
        report = self._disk_report_uncached()
        self._disk_cache = (time.monotonic(), dict(report))
        return report

    def _disk_report_uncached(self) -> dict:
        report: dict = {"node": config.NODE_NAME}
        for label, path in (("data", "/data"), ("docker", "/var/lib/docker")):
            try:
                usage = shutil.disk_usage(path)
                report[f"{label}_total_bytes"] = usage.total
                report[f"{label}_used_bytes"] = usage.used
                report[f"{label}_free_bytes"] = usage.free
                report[f"{label}_used_percent"] = (
                    round(usage.used / usage.total * 100, 1) if usage.total else None
                )
            except OSError:
                continue
        try:
            df = self.client.df()
        except ENGINE_ERRORS:
            df = {}
        images = sum(int(item.get("Size") or 0) for item in df.get("Images") or [])
        volumes = 0
        for item in df.get("Volumes") or []:
            usage = (item.get("UsageData") or {}).get("Size")
            volumes += int(usage or 0)
        report["docker_images_bytes"] = images
        report["docker_volumes_bytes"] = volumes
        try:
            report["images_count"] = len(self.client.images.list())
            report["volumes_count"] = len(self.client.volumes.list())
        except ENGINE_ERRORS:
            pass
        warn = any(
            (report.get(f"{label}_used_percent") or 0) >= config.DISK_WARN_PERCENT
            for label in ("data", "docker")
        )
        report["disk_pressure"] = warn
        report["warn_percent"] = config.DISK_WARN_PERCENT
        return report

    def _protected_image_refs(self) -> set[str]:
        """Refs that must never be untagged, whatever `KEEP_IMAGES` says.

        Three sources: the image the manager launches by default, every template
        image, and every ref a live sandbox was created from. The old rule was
        "keep the N newest tags of the base repo", which happily dropped a tag
        that was merely *old* — e.g. `sandbox-runtime:latest` when CI had pushed
        newer sha-tagged builds on top of it. Untagging that is not harmless:
        running containers survive, but the next `create` finds no image and
        either pulls (needs network) or fails.
        """
        refs: set[str] = {config.IMAGE}
        for spec in (config.TEMPLATES or {}).values():
            image = (spec or {}).get("image")
            if image:
                refs.add(str(image))
        try:
            for record in self.store.list():
                image = record.get("image")
                if image:
                    refs.add(str(image))
        except Exception:  # noqa: BLE001 - a broken store must not block cleanup
            log.exception("cannot read sandboxes to protect image refs")
        return {ref for ref in refs if ref and "<none>" not in ref}

    def _runtime_tag_candidates(self) -> list[str]:
        """Runtime image tags beyond the KEEP_IMAGES newest ones, minus protected ones."""
        if config.KEEP_IMAGES < 0:
            return []
        repo = config.IMAGE.rsplit(":", 1)[0] if ":" in config.IMAGE.rsplit("/", 1)[-1] else None
        if not repo:
            return []
        try:
            images = self.client.images.list(name=repo)
        except ENGINE_ERRORS:
            return []
        if config.KEEP_IMAGES == 0:
            return []
        return select_stale_tags(
            [(image.attrs, list(image.tags or [])) for image in images],
            keep=config.KEEP_IMAGES,
            protected=self._protected_image_refs(),
        )

    def prune(self, images: bool = True, snapshots_too: bool = False, dry_run: bool = False) -> dict:
        """Delete dangling images, stale runtime tags and expired snapshots."""
        with self._prune_lock:
            before = self.disk_report(cache=False)
            deleted_images = 0
            freed = 0
            notes: list[str] = []
            stale_tags: list[str] = []
            if images:
                stale_tags = self._runtime_tag_candidates()
                if dry_run:
                    try:
                        candidates = self.client.images.list(filters={"dangling": True})
                    except ENGINE_ERRORS:
                        candidates = []
                    deleted_images = len(candidates) + len(stale_tags)
                else:
                    try:
                        result = self.client.images.prune(filters={"dangling": True})
                        deleted_images = len(result.get("ImagesDeleted") or [])
                        freed = int(result.get("SpaceReclaimed") or 0)
                    except ENGINE_ERRORS as exc:
                        log.warning("image prune failed: %s", scrub(exc))
                    for tag in stale_tags:
                        try:
                            self.client.images.remove(tag, force=False, noprune=True)
                            deleted_images += 1
                        except NOT_FOUND_ERRORS as exc:
                            log.debug("cannot drop image tag %s: %s", tag, scrub(exc))
                notes.append(f"stale_tags:{len(stale_tags)}")
            if snapshots_too:
                try:
                    notes.append(f"snapshots:{self._prune_snapshots()}")
                    notes.append(f"recordings:{self._prune_recordings()}")
                except Exception:  # noqa: BLE001
                    log.exception("snapshot prune failed")
            after = self.disk_report(cache=False)
            return {
                "dry_run": dry_run,
                "images_deleted": deleted_images,
                "space_reclaimed_bytes": freed,
                "stale_image_tags": stale_tags,
                "snapshots_removed": notes,
                "disk_before": before,
                "disk_after": after,
            }

    # ---------------------------------------------------------------- sqlite backups

    def backup_db(self) -> dict:
        """`VACUUM INTO` a consistent copy of the database, keep BACKUP_KEEP of them."""
        target_dir = Path(config.BACKUP_DIR)
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        target = target_dir / f"sandbox-{stamp}.db"
        source = getattr(self.store, "_path", None) or config.DB_PATH
        try:
            self.store.backup_to(str(target))
        except Exception as exc:  # noqa: BLE001
            raise SandboxError(f"backup failed: {scrub(exc)}", 500) from exc
        checksum = self._write_checksum(target)
        removed = self._prune_backups(keep_path=str(target))
        return {
            "path": str(target),
            "bytes": target.stat().st_size if target.exists() else 0,
            "sha256": checksum,
            "source": source,
            "pruned": removed,
            "keep": config.BACKUP_KEEP,
        }

    def backup_daily(self) -> dict:
        """At most one database backup per UTC day; a second call points at the first.

        `backup_db` always writes a new file, so a retry loop or a second click
        grows the rotation and quietly pushes yesterday out. This one is
        idempotent inside a day and says so with `skipped`.
        """
        target_dir = Path(config.BACKUP_DIR)
        day = time.strftime("%Y%m%d", time.gmtime())
        if target_dir.is_dir():
            for entry in sorted(target_dir.glob(f"sandbox-{day}T*.db")):
                return {
                    "skipped": True,
                    "day": day,
                    "name": entry.name,
                    "path": str(entry),
                    "bytes": entry.stat().st_size,
                    "keep": config.BACKUP_KEEP,
                }
        made = self.backup_db()
        made["skipped"] = False
        made["day"] = day
        made["name"] = Path(made["path"]).name
        return made

    def latest_backup(self) -> dict:
        """The newest archive, chosen by the stamp in its name.

        `backups()` already sorts by name (mtime lies after a copy); taking the
        first entry keeps the same rule instead of inventing a second one.
        """
        items = self.backups()
        if not items:
            raise SandboxError("no backups yet; run one first", 404)
        return items[0]

    def backup_bundle(self) -> dict:
        """DB snapshot plus recordings, audit trail, snapshots and TLS in one tar.

        A database-only backup restores the metadata and loses the work: the
        snapshots, casts and audit trail all live beside it on /data.
        """
        target_dir = Path(config.BACKUP_DIR)
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        target = target_dir / f"bundle-{stamp}.tar.gz"
        tmp_db = target_dir / f".sandbox-{stamp}.db"
        try:
            self.store.backup_to(str(tmp_db))
            with tarfile.open(target, "w:gz") as tar:
                tar.add(tmp_db, arcname="sandbox.db")
                for arc, path in (
                    ("recordings", config.RECORD_DIR),
                    ("snapshots", config.SNAPSHOT_DIR),
                    ("tls", str(Path(config.TLS_CERT).parent)),
                ):
                    if path and os.path.isdir(path):
                        tar.add(path, arcname=arc)
                audit = Path(config.AUDIT_JSONL_PATH)
                if config.AUDIT_JSONL_PATH and audit.exists():
                    tar.add(audit, arcname="audit.jsonl")
        finally:
            try:
                tmp_db.unlink()
            except OSError:
                pass
        checksum = self._write_checksum(target)
        removed = self._prune_backups(keep_path=str(target))
        return {
            "path": str(target),
            "bytes": target.stat().st_size if target.exists() else 0,
            "sha256": checksum,
            "pruned": removed,
            "keep": config.BACKUP_KEEP,
            "full": True,
        }

    def _write_checksum(self, path: Path) -> Optional[str]:
        """Sidecar .sha256: a backup you cannot verify is a hope."""
        if not config.BACKUP_SHA256:
            return None
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        sidecar = path.with_name(path.name + ".sha256")
        sidecar.write_text(digest.hexdigest() + "\n", encoding="ascii")
        return digest.hexdigest()

    def verify_backup(self, name: str) -> dict:
        path = Path(config.BACKUP_DIR) / Path(name).name
        if not path.is_file():
            raise SandboxError(f"backup {name} not found", 404)
        sidecar = path.with_name(path.name + ".sha256")
        if not sidecar.is_file():
            return {"name": path.name, "ok": None, "reason": "no checksum sidecar"}
        expected = sidecar.read_text(encoding="ascii").strip()
        actual = self._write_checksum(path)
        return {"name": path.name, "ok": actual == expected, "expected": expected, "actual": actual}

    def backup_age(self) -> float:
        """Seconds since the newest archive, for the backup_age metric."""
        root = Path(config.BACKUP_DIR)
        if not root.is_dir():
            return -1
        newest = 0.0
        for entry in root.iterdir():
            if entry.suffix not in (".db", ".gz"):
                continue
            try:
                newest = max(newest, entry.stat().st_mtime)
            except OSError:
                continue
        return max(0.0, time.time() - newest) if newest else -1

    def _prune_backups(self, keep_path: Optional[str] = None) -> list[str]:
        """Rotate each archive family separately.

        Mixing `sandbox-*.db` and `bundle-*.tar.gz` in one name-sorted list
        rotated the bundle straight out again ("sandbox-" sorts after "bundle-"),
        so a fresh full backup was deleted before the caller could see it.
        """
        if config.BACKUP_KEEP <= 0:
            return []
        target_dir = Path(config.BACKUP_DIR)
        if not target_dir.is_dir():
            return []
        removed: list[str] = []
        for pattern in ("sandbox-*.db", "bundle-*.tar.gz"):
            files = sorted(
                target_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True
            )
            for entry in files[config.BACKUP_KEEP:]:
                if keep_path and str(entry) == keep_path:
                    continue
                try:
                    entry.unlink()
                    removed.append(entry.name)
                except OSError:
                    log.debug("cannot delete old backup %s", entry)
        if config.BACKUP_MAX_BYTES > 0:
            removed.extend(self._prune_backups_by_size(keep_path=keep_path))
        return removed

    def _prune_backups_by_size(self, keep_path: str = "") -> list[str]:
        """Delete the oldest archives until the total fits BACKUP_MAX_BYTES."""
        target_dir = Path(config.BACKUP_DIR)
        archives = []
        for entry in target_dir.iterdir():
            if entry.suffix not in (".db", ".gz"):
                continue
            try:
                archives.append((entry.stat().st_mtime, entry.stat().st_size, entry))
            except OSError:
                continue
        archives.sort(reverse=True)
        total = sum(item[1] for item in archives)
        hard_limit = config.BACKUP_MAX_BYTES
        keep = Path(keep_path) if keep_path else None
        removed: list[str] = []
        for _, size, entry in reversed(archives):
            if total <= hard_limit:
                break
            if keep is not None and entry == keep:
                continue
            try:
                entry.unlink()
                total -= size
                removed.append(entry.name)
            except OSError:
                continue
        return removed

    @staticmethod
    def backup_path(name: str) -> Path:
        """Resolve a backup name to a file in BACKUP_DIR, refusing anything else.

        Names come from the URL, so only a plain basename that matches the
        manager's own archive patterns is accepted.
        """
        base = Path(name).name
        if base != name:
            raise SandboxError("invalid backup name", 400)
        if not (base.startswith("sandbox-") and base.endswith(".db")) and not (
            base.startswith("bundle-") and base.endswith(".tar.gz")
        ):
            raise SandboxError("invalid backup name", 400)
        path = Path(config.BACKUP_DIR) / base
        if not path.is_file():
            raise SandboxError(f"backup {base} not found", 404)
        return path

    def backups(self) -> list[dict]:
        target_dir = Path(config.BACKUP_DIR)
        if not target_dir.is_dir():
            return []
        items = []
        files = list(target_dir.glob("sandbox-*.db")) + list(target_dir.glob("bundle-*.tar.gz"))
        for entry in sorted(files, key=lambda p: p.name, reverse=True):
            try:
                stat = entry.stat()
            except OSError:
                continue
            items.append(
                {"name": entry.name, "bytes": stat.st_size, "created_at": int(stat.st_mtime)}
            )
        return items

    # ---------------------------------------------------------------- port proxy target

    def _attach_self(self, network_name: str) -> None:
        """Join the sandbox network so `/p/{id}/{port}/` can reach container IPs.

        The manager normally sits on its own compose network, which cannot route
        to `sandbox-net`; docker's own network connect makes the proxy work
        without publishing a host port per sandbox.
        """
        self_id = self._self_id()
        if not self_id:
            return
        try:
            network = self.client.networks.get(network_name)
            attached = (getattr(network, "attrs", {}) or {}).get("Containers") or {}
            if any(str(cid)[:12] == self_id[:12] for cid in attached):
                return
            network.connect(self_id)
            log.info("manager joined network %s for the port proxy", network_name)
        except NOT_FOUND_ERRORS as exc:
            log.warning("cannot join network %s: %s", network_name, scrub(exc))

    def container_address(self, sid: str) -> str:
        """Docker-network IP of a sandbox, for forwarding http into it."""
        record = self._must_get(sid)
        container = self._container(record)
        try:
            attrs = container.attrs or {}
        except ENGINE_ERRORS as exc:
            raise SandboxError(f"cannot inspect sandbox: {scrub(exc)}", 500) from exc
        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        for name, entry in networks.items():
            ip = (entry or {}).get("IPAddress")
            if ip:
                self._attach_self(name)
                return ip
        raise SandboxError(
            "sandbox has no docker-network address (network=none cannot be proxied)", 400
        )

    # ---------------------------------------------------------------- snapshots extra

    def snapshot_diff(self, snap_id: str, other_id: Optional[str] = None) -> dict:
        """Added/removed files between a snapshot and the live sandbox (or two snaps)."""
        snap = self.store.get_snapshot(snap_id)
        if snap is None:
            raise SandboxError(f"snapshot {snap_id} not found", 404)
        base = _tar_members(snap["path"])
        truncated = False
        if other_id:
            other = self.store.get_snapshot(other_id)
            if other is None:
                raise SandboxError(f"snapshot {other_id} not found", 404)
            compare = _tar_members(other["path"])
        else:
            record = self._must_get(snap["sandbox_id"])
            container = self._container(record)
            compare, truncated = _live_members(self, container)
        added = sorted(compare - base)
        removed = sorted(base - compare)
        return {
            "snapshot": snap_id,
            "compared_with": other_id or "live",
            "added": added[:500],
            "removed": removed[:500],
            "added_total": len(added),
            "removed_total": len(removed),
            # true when `find` hit its 20000-file cap: the totals are a floor
            "truncated": truncated,
        }


    def _container(self, record: dict):
        try:
            return self.client.containers.get(record["container_id"])
        except NOT_FOUND_ERRORS as exc:
            raise SandboxError(
                f"container for sandbox {record['id']} no longer exists", 404
            ) from exc


def select_stale_tags(images: list[tuple[Optional[dict], list[str]]], keep: int,
                      protected: Collection[str] = ()) -> list[str]:
    """Which runtime tags may be dropped: pure function, no engine, easy to test.

    `images` is (attrs, tags) per image. Per repository we keep the `keep` newest
    tags; `protected` refs are always kept and are not counted against the quota
    (so protecting the default image never causes a second tag to be dropped).
    Digest refs and ````<none>:<none>```` are ignored: they are not tags.
    """
    guarded = {ref for ref in protected if ref}
    per_repo: dict[str, list[tuple[float, str]]] = {}
    for attrs, tags in images:
        created = _image_created_at(attrs)
        for tag in tags or []:
            if not tag or "<none>" in tag or tag.startswith("sha256:"):
                continue
            if "/" in tag:
                last = tag.rsplit("/", 1)[-1]
                if ":" not in last:
                    continue
            elif ":" not in tag:
                continue  # not a tag at all, docker omits the implicit :latest
            if tag in guarded:
                continue
            per_repo.setdefault(tag.rsplit(":", 1)[0], []).append((created, tag))
    stale: list[str] = []
    for tags in per_repo.values():
        tags.sort(reverse=True)  # newest first, tag name breaks ties
        # Report oldest-first: that is the order an operator wants to read, and
        # it is the order `prune` deletes in, so a dry run matches the real one.
        stale.extend(tag for _, tag in reversed(tags[keep:]))
    return stale


def _image_created_at(attrs: Optional[dict]) -> float:
    """Docker reports `Created` either as epoch seconds or as an ISO timestamp."""
    raw = (attrs or {}).get("Created")
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw or "").strip()
    if not text:
        return 0.0
    text = text.replace("Z", "+00:00")
    if "." in text:
        head, rest = text.split(".", 1)
        digits = ""
        index = 0
        while index < len(rest) and rest[index].isdigit():
            digits += rest[index]
            index += 1
        text = f"{head}.{digits[:6].ljust(6, '0')}{rest[index:]}"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


manager = SandboxManager()

