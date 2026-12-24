"""A read-only stand-in for the parts of `docker.DockerClient` we actually use.

The manager's read paths (`startup` reconcile, `list`, the drift check, status
probes) only need a handful of SDK behaviours: `.containers.list/get`, `.images
.list`, `.volumes.list`, `.networks.list`, `.df`, `.info`, `.ping`, and objects
that expose `.id/.short_id/.name/.status/.labels/.attrs`.

`dockercompat` provides exactly that on top of `app/dockerapi.py`. Anything not
in that set raises instead of guessing — a half-migrated client that silently
returns the wrong shape is worse than one that says "not migrated yet".

Selection is `SANDBOX_DOCKER_CLIENT=api` (default stays `sdk` until every write
path is migrated and the full e2e suite passes on both).
"""

from __future__ import annotations

from typing import Any, Optional

from .dockerapi import Conflict, DockerAPI, DockerAPIError, NotFound

__all__ = ["ApiClient", "Container", "Conflict", "DockerAPIError", "NotFound"]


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
    """The SDK container surface, read-only plus exec/archive."""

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

    def reload(self) -> None:  # pragma: no cover - nothing to do without an api ref
        raise DockerAPIError("reload() is not offered by the api client", 501)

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

    def logs(self, tail: int = 100, timestamps: bool = False, **kwargs: Any) -> bytes:
        if kwargs:
            raise DockerAPIError(f"logs({', '.join(kwargs)}) is not migrated yet", 501)
        return self._require_api("logs").logs(self.id, tail=tail, timestamps=timestamps).encode()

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

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise DockerAPIError(
            f"containers.{name}() is not migrated to the api client yet "
            "(see docs/ROADMAP.md P2-6 stage 2)", 501)


class _Images:
    def __init__(self, api: DockerAPI) -> None:
        self._api = api

    def list(self, all: bool = False, name: Optional[str] = None,
             filters: Optional[dict] = None, **kwargs: Any) -> list[dict]:
        if kwargs or name:
            raise DockerAPIError("images.list(name=...) is not migrated yet", 501)
        return self._api.images(all=all, filters=filters)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise DockerAPIError(f"images.{name}() is not migrated to the api client yet", 501)


class _Volumes:
    def __init__(self, api: DockerAPI) -> None:
        self._api = api

    def list(self, filters: Optional[dict] = None, **kwargs: Any) -> list[dict]:
        if kwargs:
            raise DockerAPIError("volumes.list() options are not migrated yet", 501)
        return self._api.volumes(filters=filters)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise DockerAPIError(f"volumes.{name}() is not migrated to the api client yet", 501)


class _Networks:
    def __init__(self, api: DockerAPI) -> None:
        self._api = api

    def list(self, names: Optional[list[str]] = None, filters: Optional[dict] = None,
             **kwargs: Any) -> list[dict]:
        if names:
            raise DockerAPIError("networks.list(names=...) is not migrated yet", 501)
        return self._api.networks(filters=filters)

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
