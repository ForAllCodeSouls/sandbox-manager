"""Volume snapshots: tar up /workspace + /home/sandbox, restore them later.

Everything happens inside a short-lived helper container built from the same
runtime image the sandboxes use. The helper mounts the two named volumes plus the
snapshot directory and runs one `tar`. Nothing runs on the host, and the manager
never needs the host filesystem either — it only hands docker a bind of its own
data volume.

Archives stay on the data volume by default (`/data/snapshots`). Point
SANDBOX_S3_BUCKET at a bucket and they are also uploaded there, which is what
makes a snapshot survive the host being replaced.
"""

from __future__ import annotations

import hashlib
import logging
import os
import posixpath
import threading
import time
import uuid
from typing import Optional


from . import config
from .dockercompat import ENGINE_ERRORS, NOT_FOUND_ERRORS

log = logging.getLogger("sandbox.snapshot")

_HELPER_IMAGE_CACHE: dict[str, bool] = {}
_CREATE_LOCK = threading.Lock()


def _local_path(sandbox_id: str, name: str) -> str:
    return posixpath.join(config.SNAPSHOT_DIR, sandbox_id, name)


def _snap_source() -> str:
    """Where the archives physically live, seen from the docker daemon.

    A named volume is the only thing both the manager and the short-lived tar
    helper can mount, so prefer it; a plain path only works when it happens to
    exist on the host (local runs, the fake engine in tests).
    """
    if config.SNAPSHOT_VOLUME:
        return config.SNAPSHOT_VOLUME
    return config.SNAPSHOT_DIR


def _ensure_helper_image(client) -> None:
    """The runtime image doubles as our tar helper; pull it once if missing."""
    ref = config.IMAGE
    if _HELPER_IMAGE_CACHE.get(ref):
        return
    try:
        client.images.get(ref)
    except NOT_FOUND_ERRORS:
        log.info("pulling %s for the snapshot helper", ref)
        client.images.pull(ref)
    _HELPER_IMAGE_CACHE[ref] = True


def _run_helper(
    client, script: str, volumes: dict, timeout: int = 900, volumes_from: Optional[list] = None
) -> tuple[int, str]:
    _ensure_helper_image(client)
    container = None
    kwargs = {}
    if volumes_from:
        # Reuse the manager's own mounts: a container path such as
        # /data/snapshots is not reachable as a bind source on the host.
        kwargs["volumes_from"] = list(volumes_from)
    try:
        container = client.containers.create(
            image=config.IMAGE,
            entrypoint=["bash", "-lc", script],
            user="root",
            network_mode="none",
            volumes=volumes,
            working_dir="/",
            labels={"sandbox.helper": "snapshot"},
            cap_drop=["ALL"],
            cap_add=["DAC_OVERRIDE", "CHOWN", "FOWNER"],
            security_opt=["no-new-privileges:true"],
            init=True,
            detach=True,
            **kwargs,
        )
        container.start()
        result = container.wait(timeout=timeout)
        code = int(result.get("StatusCode", 1))
        logs = container.logs().decode("utf-8", "replace")[-2000:]
        return code, logs
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except ENGINE_ERRORS:
                pass


def _s3_client():
    if not config.S3_BUCKET:
        return None
    try:
        import boto3  # type: ignore
        from botocore.config import Config as BotoConfig  # type: ignore
    except ImportError:
        log.warning("boto3 is not installed; keeping the snapshot local only")
        return None
    kwargs = {"region_name": config.S3_REGION}
    if config.S3_ENDPOINT:
        kwargs["endpoint_url"] = config.S3_ENDPOINT
    if config.S3_ACCESS_KEY and config.S3_SECRET_KEY:
        kwargs["aws_access_key_id"] = config.S3_ACCESS_KEY
        kwargs["aws_secret_access_key"] = config.S3_SECRET_KEY
    return boto3.client("s3", config=BotoConfig(retries={"max_attempts": 3}), **kwargs)


def _parse_remote(uri: str) -> Optional[tuple[str, str]]:
    """``s3://bucket/key`` -> (bucket, key). Anything else is ignored."""
    if not uri.startswith("s3://"):
        return None
    bucket, _, key = uri[5:].partition("/")
    if not bucket or not key:
        return None
    return bucket, key


def _download(remote: str, dest: str) -> bool:
    """Pull an archive back from S3. True when the file is on disk afterwards."""
    parsed = _parse_remote(remote)
    s3 = _s3_client()
    if parsed is None or s3 is None:
        return False
    bucket, key = parsed
    tmp = f"{dest}.part"
    try:
        os.makedirs(posixpath.dirname(dest), exist_ok=True)
        s3.download_file(bucket, key, tmp)
        os.replace(tmp, dest)
        log.info("snapshot pulled back from %s", remote)
        return True
    except Exception as exc:  # noqa: BLE001 - caller decides what to do
        log.warning("s3 download failed for %s: %s", remote, exc)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def _upload(local: str, sandbox_id: str) -> Optional[str]:
    s3 = _s3_client()
    if s3 is None:
        return None
    key = "/".join(
        [config.S3_PREFIX.strip("/"), sandbox_id, os.path.basename(local)]
    )
    try:
        s3.upload_file(local, config.S3_BUCKET, key)
        uri = f"s3://{config.S3_BUCKET}/{key}"
        log.info("snapshot uploaded to %s", uri)
        return uri
    except Exception as exc:  # noqa: BLE001 - local copy is still useful
        log.warning("s3 upload failed: %s", exc)
        return None


def refetch(snapshot: dict) -> dict:
    """Put a missing local archive back, without touching any volume.

    `restore()` already learns how to pull a tar back, but only as a step inside
    a rollback — you cannot run it just to heal the shelf without first picking a
    live sandbox to roll back. This is that step on its own: same destination
    path, same checksum rule, no container started and no database row changed
    (the row already points at the path; only the file was missing).

    Returns ``{"path", "bytes", "verified"}``; raises ``SnapshotError`` when the
    copy cannot be trusted, because a silent half-download is worse than a 409.
    """
    archive = snapshot.get("path") or ""
    if not archive:
        raise SnapshotError("snapshot has no local path recorded; nothing to refill", 409)
    if os.path.exists(archive):
        return {"path": archive, "bytes": os.path.getsize(archive), "verified": True,
                "already": True}
    remote = snapshot.get("remote")
    if not remote:
        raise SnapshotError("no remote copy to pull from; this snapshot is unrecoverable", 409)
    if not _download(remote, archive):
        raise SnapshotError(f"could not pull {remote} back", 502)
    expected = snapshot.get("sha256")
    actual = digest(archive) if expected else None
    if expected and actual != expected:
        # Same rule as restore: a copy we cannot verify does not get to sit on
        # the shelf pretending to be a backup.
        try:
            os.unlink(archive)
        except OSError:
            pass
        raise SnapshotError(
            "pulled archive failed its checksum "
            f"(expected {expected[:12]}…, got {(actual or 'unreadable')[:12]}…)",
            409,
        )
    return {"path": archive, "bytes": os.path.getsize(archive), "verified": bool(expected),
            "already": False}


def digest(path: str) -> Optional[str]:
    """sha256 of an archive, or None when it cannot be read.

    Reading in 1 MiB chunks keeps a multi-gigabyte workspace from turning into a
    multi-gigabyte allocation; snapshots are taken once and restored rarely, so
    the extra pass over the file is cheaper than the risk of restoring a
    truncated tar over a live workspace.
    """
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def create(client, record: dict, label: Optional[str] = None, self_id: Optional[str] = None) -> dict:
    """Snapshot both volumes of one sandbox and record it."""
    sandbox_id = record["id"]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    name = f"{stamp}-{_safe(label) or 'snap'}.tar.gz"
    target = _local_path(sandbox_id, name)

    os.makedirs(posixpath.dirname(target), exist_ok=True)
    snap_root = config.SNAPSHOT_DIR if self_id else "/snap"
    script = (
        "set -eu; "
        f"mkdir -p {snap_root}/{sandbox_id}; "
        f"tar -czf {snap_root}/{sandbox_id}/{name} -C /vol work home; "
        "echo tar-ok"
    )
    volumes = {
        record["work_volume"]: {"bind": "/vol/work", "mode": "ro"},
        record["home_volume"]: {"bind": "/vol/home", "mode": "ro"},
    }
    if not self_id:
        volumes[_snap_source()] = {"bind": "/snap", "mode": "rw"}
    code, logs = _run_helper(
        client, script, volumes, volumes_from=[self_id] if self_id else None
    )
    if code != 0:
        raise SnapshotError(f"tar helper failed (exit {code}): {logs.strip()[-800:]}")

    try:
        size = os.path.getsize(target)
    except OSError:
        size = 0
    if size > config.SNAPSHOT_MAX_BYTES:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise SnapshotError(
            f"snapshot is {size} bytes, over SANDBOX_SNAPSHOT_MAX_BYTES "
            f"({config.SNAPSHOT_MAX_BYTES}); raise the limit or clean the workspace"
        )

    remote = _upload(target, sandbox_id)
    snap_id = uuid.uuid4().hex[:12]
    row = {
        "id": snap_id,
        "sandbox_id": sandbox_id,
        "label": label,
        "created_at": int(time.time()),
        "size_bytes": size,
        "path": target,
        "remote": remote,
        "sha256": digest(target),
    }
    log.info("snapshot %s of %s: %s bytes", snap_id, sandbox_id, size)
    return row


def restore(
    client,
    record: dict,
    snapshot: dict,
    self_id: Optional[str] = None,
    archive_owner: Optional[str] = None,
) -> None:
    """Stop the sandbox, spread the archive back over both volumes, start it.

    ``archive_owner`` is the sandbox whose snapshot directory holds the tar; it
    only differs from ``record`` when cloning, where the archive belongs to the
    source and the volumes belong to the new sandbox.
    """
    archive = snapshot["path"]
    pulled = False
    if not os.path.exists(archive):
        remote = snapshot.get("remote")
        if not remote:
            raise SnapshotError(f"snapshot archive is gone: {archive}", 404)
        if not _download(remote, archive):
            raise SnapshotError(
                f"snapshot archive is gone locally and could not be pulled from {remote}",
                404,
            )
        pulled = True
    expected = snapshot.get("sha256")
    if expected:
        actual = digest(archive)
        if actual != expected:
            # A half-written archive restored over a live workspace is the one
            # failure mode that loses data, so refuse it and drop the bad copy:
            # a snapshot with a remote can be pulled again cleanly next try.
            if pulled:
                try:
                    os.unlink(archive)
                except OSError:
                    pass
            raise SnapshotError(
                "snapshot archive failed its checksum "
                f"(expected {expected[:12]}…, got {(actual or 'unreadable')[:12]}…)",
                409,
            )
    sandbox_id = record["id"]
    archive_sid = archive_owner or sandbox_id
    container = None
    try:
        container = client.containers.get(record["container_id"])
    except NOT_FOUND_ERRORS:
        container = None

    was_running = False
    if container is not None:
        was_running = container.status == "running"
        if was_running:
            container.stop(timeout=10)

    snap_root = config.SNAPSHOT_DIR if self_id else "/snap"
    script = (
        "set -eu; "
        "mkdir -p /vol; "
        "rm -rf /vol/work/* /vol/work/.[!.]* /vol/home/* /vol/home/.[!.]* 2>/dev/null || true; "
        f"tar -xzf {snap_root}/{archive_sid}/{os.path.basename(archive)} -C /vol; "
        "echo restored"
    )

    volumes = {
        record["work_volume"]: {"bind": "/vol/work", "mode": "rw"},
        record["home_volume"]: {"bind": "/vol/home", "mode": "rw"},
    }
    if not self_id:
        volumes[_snap_source()] = {"bind": "/snap", "mode": "ro"}
    code, logs = _run_helper(
        client, script, volumes, volumes_from=[self_id] if self_id else None
    )
    if code != 0:
        raise SnapshotError(f"restore helper failed (exit {code}): {logs.strip()[-800:]}")

    if container is not None and was_running:
        container.start()
        log.info("restored %s into %s; container restarted", snapshot["id"], sandbox_id)


def _safe(label: Optional[str]) -> str:
    if not label:
        return ""
    cleaned = "".join(ch for ch in label if ch.isalnum() or ch in "-_")[:24]
    return cleaned.strip("-_")


def delete(snapshot: dict) -> None:
    path = snapshot.get("path")
    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except OSError as exc:
            log.warning("could not delete %s: %s", path, exc)
    remote = snapshot.get("remote")
    parsed = _parse_remote(remote) if remote else None
    s3 = _s3_client() if parsed else None
    if parsed and s3 is not None:
        try:
            s3.delete_object(Bucket=parsed[0], Key=parsed[1])
            log.info("deleted remote snapshot %s", remote)
        except Exception as exc:  # noqa: BLE001 - local delete already succeeded
            log.warning("could not delete remote %s: %s", remote, exc)


class SnapshotError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code
