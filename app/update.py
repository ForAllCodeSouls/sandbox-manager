"""Pick up new builds of the manager image without touching the host.

The manager is deployed from a moving tag (`ghcr.io/.../sandbox-manager:latest`),
so a CI run finishes and the running process keeps serving the old code until
somebody pulls. This module closes that gap:

- ask the registry what `:latest` points at now (manifest inspect, no layers)
- compare with the digest of the image we are running from
- pull when they differ, and optionally restart our own container so the new
  code actually loads (restarting is what makes an update "taken", since the
  process cannot swap its own binary)

Nothing here needs a privileged container: the manager already holds
docker.sock, which is all `pull` and `restart` require.
"""

from __future__ import annotations

import logging
import shlex
import socket
import time
from typing import Optional

from docker.errors import DockerException, NotFound

from . import config

log = logging.getLogger("sandbox.update")

# Last outcome, so GET /api/update can answer without hammering the registry.
_state: dict[str, object] = {
    "checked_at": None,
    "local_digest": "",
    "remote_digest": "",
    "update_available": False,
    "last_result": "",
}


def _short(digest: str) -> str:
    """`sha256:abcdef...` -> `sha256:abcdef` (enough to eyeball in the console)."""
    if not digest:
        return ""
    algo, _, hexpart = digest.partition(":")
    return f"{algo}:{hexpart[:12]}" if hexpart else digest[:12]


def local_digest(client, ref: str) -> str:
    """Digest of the local copy of ``ref``; falls back to the image id."""
    try:
        image = client.images.get(ref)
    except (NotFound, DockerException):
        return ""
    attrs = getattr(image, "attrs", {}) or {}
    for repo_digest in attrs.get("RepoDigests") or []:
        if "@" in repo_digest:
            return repo_digest.split("@", 1)[1]
    return attrs.get("Id", "") or ""


def remote_digest(client, ref: str) -> str:
    """Digest the registry currently serves for ``ref`` (no layer download)."""
    try:
        data = client.images.get_registry_data(ref)
    except AttributeError:  # older docker-py
        return ""
    except (NotFound, DockerException) as exc:
        log.debug("registry lookup failed for %s: %s", ref, exc)
        return ""
    return getattr(data, "id", "") or ""


def _self_container(client):
    """The container we are running in, found by the hostname docker assigns."""
    for candidate in (socket.gethostname(), config.SELF_CONTAINER_ID):
        if not candidate:
            continue
        try:
            return client.containers.get(candidate)
        except (NotFound, DockerException):
            continue
    return None


def manager_image(client) -> str:
    """Image reference this manager was started from (`:<tag>` included)."""
    container = _self_container(client)
    if container is None:
        return config.MANAGER_IMAGE
    return ((container.attrs or {}).get("Config") or {}).get("Image") or config.MANAGER_IMAGE


def status(client) -> dict:
    """Report local vs registry digest without pulling anything."""
    ref = manager_image(client)
    local = local_digest(client, ref)
    remote = remote_digest(client, ref)
    available = bool(local and remote and remote != local)
    _state.update(
        checked_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        local_digest=_short(local),
        remote_digest=_short(remote),
        update_available=available,
    )
    return {
        "image": ref,
        "local_digest": _short(local),
        "remote_digest": _short(remote),
        "update_available": available,
        "checked_at": _state["checked_at"],
        "auto_update": config.AUTO_UPDATE,
        "interval_seconds": config.UPDATE_INTERVAL,
    }


def pull(client) -> dict:
    """Pull the manager image; report whether the tag actually moved."""
    ref = manager_image(client)
    before = local_digest(client, ref)
    log.info("updating manager image %s", ref)
    try:
        client.images.pull(ref)
    except DockerException as exc:
        message = f"pull failed: {exc}"
        _state["last_result"] = message
        return {
            "image": ref,
            "changed": False,
            "error": message,
            "local_digest": _short(before),
        }
    after = local_digest(client, ref)
    changed = bool(before and after and after != before) or (bool(after) and not before)
    _state.update(
        local_digest=_short(after),
        update_available=False,
        checked_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        last_result="pulled new build" if changed else "already up to date",
    )
    log.info("%s: %s -> %s", ref, _short(before) or "(none)", _short(after) or "(none)")
    return {"image": ref, "changed": changed, "before": _short(before), "after": _short(after)}


def restart_self(client) -> dict:
    """Load the new build.

    `container.restart()` is not enough: a restart reuses the container's
    original image id, so the old code would keep running. We hand the job to a
    short-lived helper container instead — it survives our stop/start because the
    daemon owns it, and it can run `docker compose up -d --force-recreate` on the
    stack we were launched from. That is the same thing Dockge's Update button
    does, just without the human.
    """
    container = _self_container(client)
    if container is None:
        return {"restarted": False, "error": "cannot find own container"}

    labels = (container.attrs or {}).get("Config", {}).get("Labels") or {}
    workdir = labels.get("com.docker.compose.project.working_dir")
    config_files = labels.get("com.docker.compose.project.config_files")
    service = labels.get("com.docker.compose.service")
    if not (workdir and config_files and service):
        # No compose labels (docker run, or an older deployment): everything we
        # could do from inside would restart the stale image, so say so instead
        # of pretending the update took effect.
        message = (
            "container is not compose-managed; pull succeeded but the new build "
            "needs a recreate (docker compose up -d)"
        )
        log.warning(message)
        return {"restarted": False, "error": message}

    files = [part.strip() for part in config_files.split(",") if part.strip()]
    args = " ".join(f"-f {shlex.quote(f)}" for f in files)
    inner = (
        "sleep 3; cd " + shlex.quote(workdir) + "; "
        + "docker compose " + args + " up -d --force-recreate --no-deps "
        + shlex.quote(service)
    )
    helper_name = f"sandbox-manager-updater-{int(time.time())}"
    try:
        client.containers.run(
            "docker:cli",
            command=["sh", "-lc", inner],
            name=helper_name,
            detach=True,
            remove=True,
            volumes={
                "/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"},
                workdir: {"bind": workdir, "mode": "rw"},
            },
            environment={"DOCKER_HOST": "unix:///var/run/docker.sock"},
        )
    except NotFound:
        # First run on a host that never had the CLI image cached.
        try:
            client.images.pull("docker:cli")
            client.containers.run("docker:cli", command=["sh", "-lc", inner], name=helper_name,
                                  detach=True, remove=True,
                                  volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"},
                                           workdir: {"bind": workdir, "mode": "rw"}},
                                  environment={"DOCKER_HOST": "unix:///var/run/docker.sock"})
        except DockerException as exc:
            log.warning("cannot start the update helper: %s", exc)
            return {"restarted": False, "error": f"helper failed: {exc}"}
    except DockerException as exc:
        log.warning("cannot start the update helper: %s", exc)
        return {"restarted": False, "error": f"helper failed: {exc}"}

    log.info("update helper %s will recreate %s in %s", helper_name, service, workdir)
    return {"restarted": True, "method": "compose", "helper": helper_name}


def check_and_update(client) -> dict:
    """One poll cycle: only pull (and restart) when the registry moved."""
    info = status(client)
    if not info["update_available"]:
        _state["last_result"] = "already up to date"
        return {**info, "changed": False, "restarted": False}
    result = pull(client)
    restarted = False
    if result.get("changed") and config.AUTO_UPDATE_RESTART:
        restart = restart_self(client)
        restarted = bool(restart.get("restarted"))
        result["restart"] = restart
    return {**info, **result, "restarted": restarted}


def last_result() -> Optional[str]:
    return _state.get("last_result")  # type: ignore[return-value]
