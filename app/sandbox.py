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
import io
import json
import logging
import posixpath
import re
import secrets
import socket
import tarfile
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import docker
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from docker.errors import APIError, DockerException, ImageNotFound, NotFound

from . import config, harden, update
from .models import CreateSandboxRequest, SandboxInfo, SandboxPublic, SshInfo
from .store import Store

log = logging.getLogger("sandbox")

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

ALLOWED_ROOTS = ("/workspace", "/home/sandbox")


class SandboxError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _new_ssh_keypair() -> tuple[str, str]:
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


def _sanitize(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value.strip().lower()).strip("-._")
    return cleaned


def _clean_label_key(key: str) -> str:
    return _sanitize(key)[:40] or "label"


class SandboxManager:
    def __init__(self) -> None:
        self._client: Optional[docker.DockerClient] = None
        self._store: Optional[Store] = None
        self._gc_task: Optional[asyncio.Task] = None
        self._cwd: dict[str, str] = {}
        self._egress_ready = False
        self._update_task: Optional[asyncio.Task] = None

    # ---------------------------------------------------------------- infra

    @property
    def client(self) -> docker.DockerClient:
        if self._client is None:
            self._client = docker.DockerClient(base_url=config.DOCKER_HOST)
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
        except DockerException as exc:
            raise SandboxError(f"docker unreachable: {scrub(exc)}", 500) from exc
        self._reconcile()
        self._sweep_orphan_containers()
        self._sweep_orphan_volumes()
        try:
            self._ensure_image()
        except SandboxError as exc:
            # Not fatal: the image is pulled on first create instead.
            log.warning("sandbox image not cached yet: %s", exc)
        else:
            self._apply_egress_guard(config.SHARED_NETWORK)

    def _reconcile(self) -> None:
        """Drop records whose container no longer exists, clean their volumes."""
        for record in self.store.list():
            try:
                self.client.containers.get(record["container_id"])
            except NotFound:
                log.warning("container for %s is gone, dropping record", record["id"])
                self._remove_volumes_quietly(record)
                self._remove_network_quietly(record)
                self.store.delete(record["id"])
            except DockerException:
                log.exception("reconcile: docker error for %s", record["id"])

    def _sweep_orphan_containers(self) -> None:
        """Containers created by us but with no DB row (crash between create and insert)."""
        live_ids = {r["id"] for r in self.store.list()}
        try:
            containers = self.client.containers.list(
                all=True, filters={"label": f"{MANAGED_LABEL}=true"}
            )
        except DockerException:
            log.exception("cannot list containers")
            return
        for container in containers:
            owner = (container.labels or {}).get(SANDBOX_LABEL)
            if owner and owner not in live_ids:
                log.info("removing orphan container %s", container.name)
                try:
                    container.remove(force=True)
                except DockerException:
                    log.warning("could not remove orphan container %s", container.name)

    def _sweep_orphan_volumes(self) -> None:
        live_ids = {r["id"] for r in self.store.list()}
        try:
            volumes = self.client.volumes.list(filters={"label": f"{MANAGED_LABEL}=true"})
        except DockerException:
            log.exception("cannot list volumes")
            return
        for volume in volumes:
            owner = (volume.attrs.get("Labels") or {}).get(SANDBOX_LABEL)
            if owner and owner not in live_ids:
                log.info("removing orphan volume %s", volume.name)
                try:
                    volume.remove(force=True)
                except DockerException:
                    log.warning("could not remove orphan volume %s", volume.name)

    @staticmethod
    def _is_mutable(ref: str) -> bool:
        """True when ``ref`` points at a tag that can move (`:latest`, or no tag at all)."""
        if "@sha256:" in ref:
            return False
        last = ref.rsplit("/", 1)[-1]
        if ":" not in last:
            return True
        return last.split(":", 1)[1] == "latest"

    def _ensure_image(self, pull: bool = False) -> None:
        ref = config.IMAGE
        try:
            self.client.images.get(ref)
            present = True
        except ImageNotFound:
            present = False
        except DockerException as exc:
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
        log.info("pulling sandbox image %s", ref)
        try:
            self.client.images.pull(ref)
        except DockerException as exc:
            if present:
                log.warning("could not refresh %s, using the local copy: %s", ref, scrub(exc))
                return
            raise SandboxError(f"cannot pull {ref}: {scrub(exc)}", 500) from exc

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

    # ---------------------------------------------------------------- create

    def create(self, req: CreateSandboxRequest) -> tuple[SandboxInfo, Optional[str]]:
        self._ensure_image(pull=True)

        if self.store.count() >= config.MAX_TOTAL:
            raise SandboxError(
                f"sandbox limit reached ({config.MAX_TOTAL}); delete an old sandbox first", 409
            )
        if req.network == "none" and req.ssh:
            raise SandboxError("ssh requires network=default (network=none disables networking)", 400)

        if req.ttl_seconds is None:
            ttl = config.DEFAULT_TTL
        elif req.ttl_seconds == 0:
            ttl = 0  # 0 = keep it until deleted by hand
        else:
            ttl = max(60, min(int(req.ttl_seconds), config.MAX_TTL))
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

        for vol_name in (home_volume, work_volume):
            self.client.volumes.create(name=vol_name, labels=labels)

        container = None
        try:
            container = self.client.containers.create(
                image=config.IMAGE,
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
                init=True,
                detach=True,
                **network_kwargs,
            )
            container.start()
            container.reload()
        except (APIError, DockerException) as exc:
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
        }
        self.store.insert(record)

        info = self._to_info(record, include_key=False)
        return info, private_key

    def _build_name(self, requested: Optional[str], sid: str) -> str:
        base = _sanitize(requested or "")[:20] or sid[:8]
        return f"{config.NAME_PREFIX}-{base}-{sid[:4]}"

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
            except DockerException:
                log.warning("partial cleanup: container remove failed")
        for vol in volumes:
            try:
                self.client.volumes.get(vol).remove(force=True)
            except DockerException:
                pass
        if network:
            try:
                self.client.networks.get(network).remove()
            except DockerException:
                pass

    # ---------------------------------------------------------------- read

    def list(self) -> list[SandboxInfo]:
        return [self._to_info(r) for r in self.store.list()]

    def get(self, sid: str) -> SandboxInfo:
        return self._to_info(self._must_get(sid))

    def _must_get(self, sid: str) -> dict:
        record = self.store.get(sid)
        if record is None:
            raise SandboxError(f"sandbox {sid} not found", 404)
        return record

    def _to_info(self, record: dict, include_key: bool = False) -> SandboxInfo:
        status = "unknown"
        try:
            container = self.client.containers.get(record["container_id"])
            status = container.status
        except NotFound:
            status = "missing"
        except DockerException:
            log.exception("status probe failed for %s", record["id"])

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
        )

    def public_info(self, record: dict) -> SandboxPublic:
        status = "unknown"
        try:
            status = self.client.containers.get(record["container_id"]).status
        except NotFound:
            status = "missing"
        except DockerException:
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
        container = self._container(record)
        base = self._resolve(workdir) if workdir else self._cwd_for(sid)
        timeout = max(1, min(int(timeout), config.EXEC_MAX_TIMEOUT))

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
        except APIError as exc:
            # The remembered cwd may have been removed (or made unreadable) by
            # an earlier command; fall back to the workspace instead of failing.
            if base == "/workspace":
                raise SandboxError(f"exec failed: {scrub(exc)}", 500) from exc
            log.warning("cwd %s unusable for %s, falling back to /workspace", base, sid)
            self._cwd[sid] = "/workspace"
            base = "/workspace"
            try:
                exec_id = _create(base)
            except APIError as exc2:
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
        except (APIError, DockerException) as exc:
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
        except (APIError, DockerException):
            log.warning("exec_inspect failed for %s", exec_id)

        duration_ms = int((time.time() - started) * 1000)
        timed_out = exit_code in (124, 137)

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
        container = self._container(record)
        full = self._resolve(path)
        try:
            stream, _stat = container.get_archive(full)
        except NotFound as exc:
            raise SandboxError(f"no such file: {full}", 404) from exc
        except APIError as exc:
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

    def write_file(self, sid: str, path: str, data: bytes, mode: int = 0o644) -> str:
        record = self._must_get(sid)
        container = self._container(record)
        full = self._resolve(path)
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
        except APIError as exc:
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
        except (APIError, NotFound) as exc:
            raise SandboxError(f"cannot write {full}: {scrub(exc)}", 400) from exc

        try:
            container.exec_run(
                ["chown", "1000:1000", full], user="root"
            )
        except APIError:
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
        except (APIError, NotFound) as exc:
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

    def rotate_share(self, sid: str) -> str:
        self._must_get(sid)
        token = secrets.token_urlsafe(24)
        self.store.update_share_token(sid, token)
        return token

    def revoke_share(self, sid: str) -> None:
        self._must_get(sid)
        self.store.update_share_token(sid, None)

    def find_by_share(self, token: str) -> dict:
        record = self.store.get_by_share_token(token)
        if record is None:
            raise SandboxError("share link is invalid or has been revoked", 404)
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

    def delete(self, sid: str) -> None:
        record = self.store.get(sid)
        if record is None:
            raise SandboxError(f"sandbox {sid} not found", 404)
        self._teardown(record)
        self.store.delete(sid)

    def _teardown(self, record: dict) -> None:
        container = None
        try:
            container = self.client.containers.get(record["container_id"])
        except NotFound:
            log.info("container %s already gone", record["container_id"])
        except DockerException:
            log.exception("cannot look up container %s", record["container_id"])

        if container is not None:
            try:
                container.remove(force=True)
            except DockerException:
                log.exception("force-remove failed for %s", record["container_id"])

        self._remove_volumes_quietly(record)
        self._remove_network_quietly(record)

    def _remove_volumes_quietly(self, record: dict) -> None:
        for vol_name in (record.get("home_volume"), record.get("work_volume")):
            if not vol_name:
                continue
            try:
                self.client.volumes.get(vol_name).remove(force=True)
            except (NotFound, DockerException):
                log.debug("volume %s already gone", vol_name)

    def _remove_network_quietly(self, record: dict) -> None:
        name = record.get("network_name")
        if not name:
            return
        try:
            self.client.networks.get(name).remove()
        except (NotFound, DockerException):
            log.debug("network %s already gone", name)

    # ---------------------------------------------------------------- gc

    def collect_garbage(self) -> int:
        removed = 0
        for record in self.store.expired(time.time()):
            log.info("reaping expired sandbox %s (%s)", record["id"], record["name"])
            try:
                self._teardown(record)
                self.store.delete(record["id"])
                removed += 1
            except SandboxError:
                pass
            except Exception:
                log.exception("reap failed for %s", record["id"])
        return removed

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
        while True:
            try:
                await asyncio.to_thread(self.collect_garbage)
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

    # ---------------------------------------------------------------- helpers

    def _container(self, record: dict):
        try:
            return self.client.containers.get(record["container_id"])
        except NotFound as exc:
            raise SandboxError(
                f"container for sandbox {record['id']} no longer exists", 404
            ) from exc


manager = SandboxManager()

