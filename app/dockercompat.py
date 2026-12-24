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
    """The SDK container surface, read-only."""

    def __init__(self, attrs: dict) -> None:
        self.attrs: dict = attrs
        ident = attrs.get("Id") or attrs.get("ID") or ""
        self.id: str = str(ident)
        self.short_id: str = self.id[:12]
        self.name: str = _pick_name(attrs)
        self.status: str = _pick_status(attrs)
        self.labels: dict = _pick_labels(attrs)
        self.image: Any = _ImageRef(self)

    def reload(self) -> None:  # pragma: no cover - nothing to do without an api ref
        raise DockerAPIError("reload() is not offered by the api client", 501)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        # Writes (start/stop/remove/exec_run/logs/put_archive) live here on the
        # SDK object. Raising beats returning None: a silent None would let a
        # caller believe a container was stopped when nothing happened.
        raise DockerAPIError(
            f"containers.{name}() is not migrated to the api client yet "
            "(see docs/ROADMAP.md P2-6 stage 2)", 501)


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
        return [Container(row) for row in self._api.containers(all=all, filters=filters)]

    def get(self, ident: str) -> Container:
        return Container(self._api.container(ident))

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
