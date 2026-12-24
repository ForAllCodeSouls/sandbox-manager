"""A stand-in for the parts of `docker.DockerClient` the manager actually uses.

Read paths, exec/archive, container lifecycle, volumes, networks and image
pulls all live here, on top of `app/dockerapi.py`. Anything else raises instead
of guessing — a half-migrated client that silently returns the wrong shape is
worse than one that says "not migrated yet".

This module is also where the engine's exception surface is defined. `sandbox`,
`snapshots` and `update` catch the two tuples below, never a concrete class, so
the shape of a failure stays one thing even if the transport changes.
"""

from __future__ import annotations

from typing import Any, Optional

from .dockerapi import Conflict, DockerAPI, DockerAPIError, NotFound

__all__ = [
    "ApiClient", "Container", "Conflict", "DockerAPIError", "ENGINE_ERRORS",
    "NOT_FOUND_ERRORS", "NotFound",
]

# Since 1.8.6 there is one engine client, so there is one family per case.
# Callers keep catching the tuples (never a concrete class) because that is what
# makes the call sites transport-agnostic.
ENGINE_ERRORS: tuple = (DockerAPIError,)
NOT_FOUND_ERRORS: tuple = (NotFound,)


def _pick_labels(attrs: dict) -> dict:
    """Summary JSON puts labels at the top, inspect JSON nests them in Config."""
    labels = attrs.get("Labels")
    if isinstance(labels, dict):
        return labels
    config = attrs.get("Config")
    if isinstance(config, dict) and isinstance(config.get("Labels"), dict):
        return config["Labels"]
    return {}


def _pick_status(attrs: dict) -> str:
    """`list` returns State as a string, `inspect` as {"Status": ...}."""
    state = attrs.get("State")
    if isinstance(state, str):
        return state
    if isinstance(state, dict):
        return str(state.get("Status") or "unknown")
    return "unknown"


def _pick_name(attrs: dict) -> str:
    raw = attrs.get("Name") or ""
    if not raw:
        names = attrs.get("Names") or []
        raw = names[0] if names else ""
    return str(raw).lstrip("/")


class Container:
    """The container surface `sandbox.py` expects, shaped like docker-py's."""

    def __init__(self, attrs: dict, api: Optional[DockerAPI] = None) -> None:
        self.attrs: dict = attrs
        ident = attrs.get("Id") or attrs.get("ID") or ""
        self.id: str = str(ident)
        self.short_id: str = self.id[:12]
        self.name: str = _pick_name(attrs)
        self.status: str = _pick_status(attrs)
        self.labels: dict = _pick_labels(attrs)
        self.image: Any = _ImageRef(self)
        self._api = api

    def reload(self) -> None:
        """Re-read the container from the engine, like docker-py does."""
        api = self._require_api("reload")
        fresh = api.container(self.id)
        self.attrs = fresh
        self.status = _pick_status(fresh)
        self.labels = _pick_labels(fresh)
        self.name = _pick_name(fresh)

    # --- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        self._require_api("start").container_start(self.id)
        self.attrs = {**self.attrs, "State": {"Status": "running"}}
        self.status = "running"

    def stop(self, timeout: int = 10) -> None:
        self._require_api("stop").container_stop(self.id, timeout=timeout)
        self.attrs = {**self.attrs, "State": {"Status": "exited"}}
        self.status = "exited"

    def kill(self, signal: Optional[str] = None) -> None:
        self._require_api("kill").container_kill(self.id, signal=signal)

    def remove(self, force: bool = False, v: bool = False, **kwargs: Any) -> None:
        if kwargs:
            raise DockerAPIError(
                f"remove({', '.join(kwargs)}) is not migrated to the api client yet", 501)
        self._require_api("remove").container_remove(self.id, force=force, volumes=v)

    def wait(self, timeout: Optional[float] = None, condition: str = "not-running",
             **kwargs: Any) -> dict:
        if kwargs or condition != "not-running":
            raise DockerAPIError(
                "wait(condition=...) other than not-running is not migrated yet", 501)
        return self._require_api("wait").container_wait(self.id, timeout=timeout)

    def restart(self, timeout: int = 10) -> None:
        api = self._require_api("restart")
        api.container_stop(self.id, timeout=timeout)
        api.container_start(self.id)

    # --- exec / archive (the first write paths that are migrated) -----------
    def exec_run(self, cmd: Any, stdout: bool = True, stderr: bool = True,
                 demux: bool = False, tty: bool = False, user: Optional[str] = None,
                 workdir: Optional[str] = None, environment: Optional[dict] = None,
                 **kwargs: Any) -> "ExecResult":
        api = self._require_api("exec_run")
        if kwargs:
            raise DockerAPIError(
                f"exec_run({', '.join(kwargs)}) is not migrated to the api client yet", 501)
        argv = cmd if isinstance(cmd, list) else ["sh", "-c", str(cmd)]
        exec_id = str(api.exec_create(self.id, argv, stdout=stdout, stderr=stderr, tty=tty,
                                      user=user, workdir=workdir,
                                      environment=environment)["Id"])
        out = bytearray()
        err = bytearray()
        combined = bytearray()
        for chunk_out, chunk_err in api.exec_stream(exec_id):
            if chunk_out:
                out += chunk_out
                combined += chunk_out
            if chunk_err:
                err += chunk_err
                combined += chunk_err
        code = -1
        try:
            code = int(api.exec_inspect(exec_id).get("ExitCode") or 0)
        except DockerAPIError:
            pass
        if demux:
            return ExecResult(code, (bytes(out), bytes(err)))
        # The SDK hands back interleaved bytes, in arrival order, not out-then-err.
        return ExecResult(code, bytes(combined))

    def put_archive(self, path: str, data: bytes) -> bool:
        return self._require_api("put_archive").put_archive(self.id, path, data)

    def get_archive(self, path: str):
        return self._require_api("get_archive").get_archive(self.id, path)

    def logs(self, tail: int = -1, timestamps: bool = False, **kwargs: Any) -> bytes:
        if kwargs:
            raise DockerAPIError(f"logs({', '.join(kwargs)}) is not migrated yet", 501)
        # docker-py's logs() returns everything by default; -1 means "all".
        return self._require_api("logs").logs(self.id, tail=tail,
                                              timestamps=timestamps).encode()

    def _require_api(self, what: str) -> DockerAPI:
        if self._api is None:
            raise DockerAPIError(f"{what}() needs the api client", 501)
        return self._api

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        # Everything else (start/stop/remove/attach/...) stays unmigrated, and
        # says so: returning None would let a caller believe work happened.
        raise DockerAPIError(
            f"containers.{name}() is not migrated to the api client yet "
            "(see docs/ROADMAP.md P2-6 stage 2)", 501)


class ExecResult:
    """What `docker` returns from exec_run: exit_code plus combined output."""

    def __init__(self, exit_code: int, output: Any) -> None:
        self.exit_code = exit_code
        self.output = output

    def __repr__(self) -> str:
        return f"ExecResult(exit_code={self.exit_code}, output={self.output!r})"


class _ImageRef:
    """`container.image.tags` is the only image attribute the read paths touch."""

    def __init__(self, container: Container) -> None:
        self._container = container

    @property
    def tags(self) -> list[str]:
        image = self._container.attrs.get("Image") or ""
        config = self._container.attrs.get("Config") or {}
        image = config.get("Image") or image
        return [image] if image else []


class _Containers:
    def __init__(self, api: DockerAPI) -> None:
        self._api = api

    def list(self, all: bool = False, filters: Optional[dict] = None, **kwargs: Any) -> list[Container]:
        if kwargs:
            raise DockerAPIError(
                f"containers.list({', '.join(kwargs)}) is not migrated to the api client yet", 501)
        return [Container(row, self._api) for row in self._api.containers(all=all, filters=filters)]

    def get(self, ident: str) -> Container:
        return Container(self._api.container(ident), self._api)

    def create(self, image: str, command: Any = None, name: Optional[str] = None,
               **kwargs: Any) -> Container:
        payload, netname = _create_payload(image, command, kwargs)
        if netname:
            payload["NetworkingConfig"] = {"EndpointsConfig": {netname: {}}}
        data = self._api.container_create(name, payload)
        return Container({"Id": data["Id"], "State": {"Status": "created"}}, self._api)

    def run(self, image: str, command: Any = None, name: Optional[str] = None,
            detach: bool = True, **kwargs: Any) -> Container:
        if not detach:
            raise DockerAPIError(
                "containers.run(detach=False) is not migrated to the api client yet", 501)
        container = self.create(image, command, name=name, **kwargs)
        container.start()
        return container

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise DockerAPIError(
            f"containers.{name}() is not migrated to the api client yet "
            "(see docs/ROADMAP.md P2-6 stage 2)", 501)


# --- docker-py kwargs -> docker API payload --------------------------------
# docker-py does this translation internally. It is spelled out here so the
# mapping is reviewable and testable, not buried in a library we are removing.
def _binds(volumes: dict) -> list[str]:
    out = []
    for source, spec in (volumes or {}).items():
        if isinstance(spec, dict):
            out.append(f"{source}:{spec.get('bind', '')}:{spec.get('mode', 'rw')}")
        else:
            out.append(f"{source}:{spec}")
    return out


def _port_payload(ports: Optional[dict]) -> tuple[dict, dict]:
    exposed: dict[str, dict] = {}
    bindings: dict[str, list[dict]] = {}
    for key, value in (ports or {}).items():
        container_port = str(key)
        if "/" not in container_port:
            container_port = f"{container_port}/tcp"
        exposed[container_port] = {}
        targets = value if isinstance(value, list) else [value]
        rows = []
        for target in targets:
            if target is None:
                continue
            if isinstance(target, tuple):
                host_ip, host_port = (target + (None,))[:2] if len(target) == 1 else target
                rows.append({"HostIp": host_ip or "", "HostPort": str(host_port or "")})
            else:
                rows.append({"HostIp": "", "HostPort": str(target)})
        bindings[container_port] = rows
    return exposed, bindings


def _create_payload(image: str, command: Any, kwargs: dict) -> tuple[dict, Optional[str]]:
    unknown = set(kwargs) - {
        "labels", "environment", "working_dir", "hostname", "volumes", "ports",
        "mem_limit", "memswap_limit", "nano_cpus", "pids_limit", "read_only", "tmpfs",
        "cap_drop", "cap_add", "security_opt", "log_config", "init", "network",
        "network_mode", "user", "entrypoint", "extra_hosts", "stop_signal",
        "volumes_from", "remove", "auto_remove",
    }
    if unknown:
        raise DockerAPIError(
            f"containers.create({', '.join(sorted(unknown))}) is not migrated to the "
            "api client yet", 501)

    env = kwargs.get("environment") or {}
    env_list = [f"{k}={v}" for k, v in env.items()] if isinstance(env, dict) else list(env)

    host: dict[str, Any] = {}
    if kwargs.get("volumes"):
        host["Binds"] = _binds(kwargs["volumes"])
    exposed, bindings = _port_payload(kwargs.get("ports"))
    if exposed:
        host["PortBindings"] = bindings
    for py_name, api_name in (("mem_limit", "Memory"), ("memswap_limit", "MemorySwap"),
                              ("nano_cpus", "NanoCpus"), ("pids_limit", "PidsLimit"),
                              ("read_only", "ReadonlyRootfs"), ("init", "Init")):
        if kwargs.get(py_name) is not None:
            host[api_name] = kwargs[py_name]
    if kwargs.get("tmpfs"):
        host["Tmpfs"] = dict(kwargs["tmpfs"])
    if kwargs.get("cap_drop"):
        host["CapDrop"] = list(kwargs["cap_drop"])
    if kwargs.get("cap_add"):
        host["CapAdd"] = list(kwargs["cap_add"])
    if kwargs.get("security_opt"):
        host["SecurityOpt"] = list(kwargs["security_opt"])
    if kwargs.get("log_config"):
        cfg = kwargs["log_config"]
        # docker-py's LogConfig is a dict with capitalised keys; a plain dict is
        # what we ask for now that the SDK is gone, so read both.
        host["LogConfig"] = {
            "Type": cfg.get("type") or cfg.get("Type") or "json-file",
            "Config": dict(cfg.get("config") or cfg.get("Config") or {}),
        }
    if kwargs.get("network_mode"):
        host["NetworkMode"] = kwargs["network_mode"]
    elif kwargs.get("network"):
        host["NetworkMode"] = kwargs["network"]
    if kwargs.get("extra_hosts"):
        extra = kwargs["extra_hosts"]
        host["ExtraHosts"] = ([f"{k}:{v}" for k, v in extra.items()]
                              if isinstance(extra, dict) else list(extra))
    if kwargs.get("volumes_from"):
        host["VolumesFrom"] = list(kwargs["volumes_from"])
    if kwargs.get("remove") or kwargs.get("auto_remove"):
        # docker-py's run(remove=True) means "let the daemon delete it on exit".
        host["AutoRemove"] = True
    if kwargs.get("stop_signal"):
        host["StopSignal"] = kwargs["stop_signal"]

    payload: dict[str, Any] = {"Image": image, "HostConfig": host}
    if command is not None:
        payload["Cmd"] = command if isinstance(command, list) else ["sh", "-c", str(command)]
    if kwargs.get("entrypoint") is not None:
        payload["Entrypoint"] = kwargs["entrypoint"]
    if kwargs.get("labels"):
        payload["Labels"] = dict(kwargs["labels"])
    if env_list:
        payload["Env"] = env_list
    if kwargs.get("working_dir"):
        payload["WorkingDir"] = kwargs["working_dir"]
    if kwargs.get("hostname"):
        payload["Hostname"] = kwargs["hostname"]
    if kwargs.get("user"):
        payload["User"] = kwargs["user"]
    if exposed:
        payload["ExposedPorts"] = exposed

    network = kwargs.get("network")
    return payload, network


class _Images:
    def __init__(self, api: DockerAPI) -> None:
        self._api = api

    def list(self, all: bool = False, name: Optional[str] = None,
             filters: Optional[dict] = None, **kwargs: Any) -> list[_Image]:
        if kwargs:
            raise DockerAPIError(
                f"images.list({', '.join(kwargs)}) is not migrated to the api client yet", 501)
        rows = self._api.images(all=all, filters=filters)
        if name:
            # docker-py's `name=` is a client-side match on the repo part of a tag.
            repo = name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name
            rows = [r for r in rows
                    if any(t == name or t.rsplit(":", 1)[0] == repo
                           for t in (r.get("RepoTags") or []))]
        return [_Image.from_attrs(row, self._api) for row in rows]

    def prune(self, filters: Optional[dict] = None, **kwargs: Any) -> dict:
        if kwargs:
            raise DockerAPIError(
                f"images.prune({', '.join(kwargs)}) is not migrated to the api client yet", 501)
        return self._api.image_prune(filters=filters)

    def pull(self, ref: str, tag: Optional[str] = None, **kwargs: Any) -> "_Image":
        if kwargs:
            raise DockerAPIError(
                f"images.pull({', '.join(kwargs)}) is not migrated to the api client yet", 501)
        resolved = self._api.image_pull(ref, tag=tag)
        return _Image(resolved, self._api)

    def remove(self, image: str, force: bool = False, noprune: bool = False,
               **kwargs: Any) -> list:
        if kwargs:
            raise DockerAPIError(
                f"images.remove({', '.join(kwargs)}) is not migrated to the api client yet", 501)
        return self._api.image_remove(image, force=force, noprune=noprune)

    def get(self, name: str) -> "_Image":
        """Look one image up by reference or id, the way `docker images get` does."""
        for row in self._api.images():
            tags = list(row.get("RepoTags") or [])
            if name in tags or row.get("Id") == name or str(row.get("Id", "")).startswith(name):
                return _Image.from_attrs(row, self._api)
        raise NotFound(f"no such image: {name}")

    def get_registry_data(self, ref: str) -> "_Image":
        """Registry-side digest, no layer download (used by the update check).

        `docker-py` exposes it as `.id`; we keep that name and also answer
        `.attrs["RepoDigests"]` so both digest readers agree.
        """
        digest = self._api.image_registry_data(ref)
        image = _Image(ref, self._api,
                       attrs={"RepoDigests": [f"{ref}@{digest}"] if digest else []})
        image.id = digest
        return image

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise DockerAPIError(f"images.{name}() is not migrated to the api client yet", 501)


class _Image:
    def __init__(self, ref: str, api: DockerAPI, attrs: Optional[dict] = None) -> None:
        self.id = ref
        self.short_id = ref.split(":")[-1][:12]
        self.tags = [ref]
        self.attrs = attrs or {}
        self._api = api

    @classmethod
    def from_attrs(cls, attrs: dict, api: DockerAPI) -> "_Image":
        ident = str(attrs.get("Id") or "")
        tags = list(attrs.get("RepoTags") or [])
        image = cls(tags[0] if tags else ident, api, attrs=attrs)
        image.id = ident
        image.short_id = ident.split(":")[-1][:12]
        image.tags = tags
        return image

    def __repr__(self) -> str:
        return f"<Image: {self.tags[0] if self.tags else self.id}>"


class _Volume:
    def __init__(self, attrs: dict, api: DockerAPI) -> None:
        self.attrs = attrs
        self.name = str(attrs.get("Name") or "")
        self.id = self.name
        self._api = api

    def remove(self, force: bool = False) -> None:
        self._api.volume_remove(self.name, force=force)

    def reload(self) -> None:
        rows = self._api.volumes()
        for row in rows:
            if row.get("Name") == self.name:
                self.attrs = row
                return
        raise NotFound(f"no such volume: {self.name}")


class _Volumes:
    def __init__(self, api: DockerAPI) -> None:
        self._api = api

    def list(self, filters: Optional[dict] = None, **kwargs: Any) -> list[_Volume]:
        if kwargs:
            raise DockerAPIError("volumes.list() options are not migrated yet", 501)
        # Objects, not rows: callers read `.attrs`/`.name` and call `.remove()`.
        return [_Volume(row, self._api) for row in self._api.volumes(filters=filters)]

    def create(self, name: Optional[str] = None, labels: Optional[dict] = None,
               driver: Optional[str] = None, **kwargs: Any) -> _Volume:
        if kwargs or not name:
            raise DockerAPIError("volumes.create() without a name is not migrated yet", 501)
        attrs = self._api.volume_create(name, labels=labels, driver=driver)
        return _Volume(attrs, self._api)

    def get(self, name: str) -> _Volume:
        for row in self._api.volumes():
            if row.get("Name") == name:
                return _Volume(row, self._api)
        raise NotFound(f"no such volume: {name}")

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise DockerAPIError(f"volumes.{name}() is not migrated to the api client yet", 501)


class _Network:
    def __init__(self, attrs: dict, api: DockerAPI) -> None:
        self.attrs = attrs
        self.name = str(attrs.get("Name") or attrs.get("Id") or "")
        self.id = str(attrs.get("Id") or self.name)
        self.short_id = self.id[:12]
        self._api = api

    def remove(self) -> None:
        self._api.network_remove(self.name)

    def connect(self, container: Any) -> None:
        cid = getattr(container, "id", container)
        self._api.network_connect(self.name, str(cid))

    def reload(self) -> None:
        self.attrs = self._api.network(self.name)


class _Networks:
    def __init__(self, api: DockerAPI) -> None:
        self._api = api

    def list(self, names: Optional[list[str]] = None, filters: Optional[dict] = None,
             **kwargs: Any) -> list[_Network]:
        if kwargs:
            raise DockerAPIError("networks.list() options are not migrated yet", 501)
        rows = self._api.networks(filters=filters)
        # docker-py's `names=` is a client-side filter over the same listing.
        if names:
            wanted = set(names)
            rows = [r for r in rows
                    if r.get("Name") in wanted or str(r.get("Id", ""))[:12] in wanted]
        return [_Network(row, self._api) for row in rows]

    def create(self, name: str, driver: str = "bridge", internal: bool = False,
               labels: Optional[dict] = None, **kwargs: Any) -> _Network:
        if kwargs:
            raise DockerAPIError(
                f"networks.create({', '.join(kwargs)}) is not migrated to the api client yet", 501)
        attrs = self._api.network_create(name, driver=driver, internal=internal, labels=labels)
        return _Network({"Id": attrs.get("Id", ""), "Name": name}, self._api)

    def get(self, name: str, **kwargs: Any) -> _Network:
        if kwargs:
            raise DockerAPIError("networks.get() options are not migrated yet", 501)
        return _Network(self._api.network(name), self._api)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise DockerAPIError(f"networks.{name}() is not migrated to the api client yet", 501)


class ApiClient:
    """Drop-in for `docker.DockerClient` on the read-only paths."""

    def __init__(self, base_url: Optional[str] = None, timeout: float = 30.0) -> None:
        self.api = DockerAPI(host=base_url, timeout=timeout)
        self.containers = _Containers(self.api)
        self.images = _Images(self.api)
        self.volumes = _Volumes(self.api)
        self.networks = _Networks(self.api)

    def ping(self) -> bool:
        return self.api.ping()

    def version(self) -> dict:
        return self.api.version()

    def info(self) -> dict:
        return self.api.info()

    def df(self) -> dict:
        return self.api.df()

    def close(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise DockerAPIError(
            f"DockerClient.{name}() is not migrated to the api client yet "
            "(see docs/ROADMAP.md P2-6 stage 2)", 501)
