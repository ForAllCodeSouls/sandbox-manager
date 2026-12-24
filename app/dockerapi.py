"""Talk to dockerd over its unix socket with nothing but the standard library.

Why this exists: `docker` pulls in requests + urllib3, which is most of the
image's third-party weight and 6-10 MB of RSS once imported — for what is, from
our side, a handful of HTTP calls on a unix socket plus JSON we already know the
shape of. This module is that transport, self-contained and dependency-free.

It is deliberately narrow. It knows the endpoints the manager actually uses and
returns plain dicts, never SDK objects, so nothing here can silently grow a
compatibility shim. `docs/FOOTPRINT.md` has the measured numbers.
"""

from __future__ import annotations

import http.client
import json
import socket
import urllib.parse
from typing import Any, Optional

from . import config

# Docker frames its multiplexed stream (logs, exec) with 8-byte headers:
# [stream:1][padding:3][size:4 big-endian]. Anything that forgets this shows up
# as a NUL-riddled wall of text in the console, which is how you know.
_STREAM_HEADER = 8


class DockerAPIError(Exception):
    """A dockerd call that did not produce an answer we can use."""

    def __init__(self, message: str, status_code: int = 503) -> None:
        super().__init__(message)
        self.status_code = status_code


class NotFound(DockerAPIError):
    """404 from dockerd: the container/image/network is simply not there."""

    def __init__(self, message: str = "not found") -> None:
        super().__init__(message, 404)


class Conflict(DockerAPIError):
    """409 from dockerd: the engine is busy with, or refuses, this object."""

    def __init__(self, message: str = "conflict") -> None:
        super().__init__(message, 409)


def unix_path(host: Optional[str] = None) -> str:
    """`unix:///var/run/docker.sock` -> `/var/run/docker.sock`."""
    raw = (host if host is not None else config.DOCKER_HOST or "").strip()
    if not raw:
        raise DockerAPIError("DOCKER_HOST is empty; expected unix:///path/to/docker.sock")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme in ("unix", ""):
        # `unix://var/run/x.sock` (two slashes) parses as netloc+path; both forms
        # are in the wild, so stitch them back together.
        path = (parsed.netloc + parsed.path) if parsed.netloc and not parsed.netloc.startswith("/") \
            else parsed.path
        path = "/" + path.lstrip("/") if path else ""
        if path:
            return path
    raise DockerAPIError(
        f"DOCKER_HOST={raw!r} is not a unix socket; this client only speaks unix"
        " (tcp:// would need TLS handling the SDK does for us)")


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP over AF_UNIX: the only unusual part of talking to dockerd."""

    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._unix_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._unix_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


def demux(raw: bytes) -> str:
    """Strip docker's 8-byte frame headers from a multiplexed stdout/stderr stream."""
    if not raw:
        return ""
    # A non-multiplexed (tty) container sends bare bytes; detect that instead of
    # eating the first 8 bytes of real output.
    if len(raw) < _STREAM_HEADER or raw[1:4] != b"\x00\x00\x00" or raw[0] not in (0, 1, 2):
        return raw.decode("utf-8", "replace")
    out = bytearray()
    pos = 0
    while pos + _STREAM_HEADER <= len(raw):
        size = int.from_bytes(raw[pos + 4:pos + 8], "big")
        start = pos + _STREAM_HEADER
        out += raw[start:start + size]
        pos = start + size
    return out.decode("utf-8", "replace")


class DockerAPI:
    """A thin, typed slice of the docker engine HTTP API."""

    def __init__(self, host: Optional[str] = None, timeout: float = 30.0) -> None:
        self.socket_path = unix_path(host)
        self.timeout = timeout

    # --- transport ---------------------------------------------------------
    def _request(self, method: str, path: str, body: Optional[bytes] = None,
                 headers: Optional[dict[str, str]] = None,
                 timeout: Optional[float] = None) -> tuple[int, bytes, dict[str, str]]:
        conn = _UnixHTTPConnection(self.socket_path, timeout or self.timeout)
        hdrs = {"Host": "docker", "Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, raw, {k.lower(): v for k, v in resp.getheaders()}
        except FileNotFoundError as exc:
            raise DockerAPIError(f"docker socket {self.socket_path} does not exist") from exc
        except (ConnectionRefusedError, PermissionError) as exc:
            raise DockerAPIError(f"cannot connect to {self.socket_path}: {exc}") from exc
        except (socket.timeout, TimeoutError) as exc:
            raise DockerAPIError(f"docker call {method} {path} timed out", 504) from exc
        except OSError as exc:
            raise DockerAPIError(f"docker call {method} {path} failed: {exc}") from exc
        finally:
            conn.close()

    def _json(self, method: str, path: str, body: Any = None,
              timeout: Optional[float] = None) -> Any:
        payload = None
        headers = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers = {"Content-Type": "application/json"}
        status, raw, _ = self._request(method, path, payload, headers, timeout)
        if status == 404:
            raise NotFound(_error_text(raw) or "not found")
        if status == 409:
            raise Conflict(_error_text(raw) or "conflict")
        if status >= 400:
            raise DockerAPIError(_error_text(raw) or f"docker returned {status}", status)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise DockerAPIError(f"docker sent non-JSON for {path}", 502) from exc

    # --- read paths --------------------------------------------------------
    def ping(self) -> bool:
        status, raw, _ = self._request("GET", "/_ping", timeout=5)
        return status == 200 and raw.strip() in (b"OK", b"")

    def version(self) -> dict:
        return self._json("GET", "/version") or {}

    def info(self) -> dict:
        return self._json("GET", "/info") or {}

    def containers(self, all: bool = True, filters: Optional[dict] = None,
                   limit: Optional[int] = None) -> list[dict]:
        query: dict[str, str] = {"all": "1" if all else "0"}
        if filters:
            query["filters"] = json.dumps(filters, separators=(",", ":"))
        if limit is not None:
            query["limit"] = str(limit)
        return self._json("GET", "/containers/json?" + urllib.parse.urlencode(query)) or []

    def container(self, name: str) -> dict:
        return self._json("GET", f"/containers/{urllib.parse.quote(name)}/json") or {}

    def logs(self, name: str, tail: int = 200, timestamps: bool = False) -> str:
        query = {"stdout": "1", "stderr": "1", "tail": str(tail)}
        if timestamps:
            query["timestamps"] = "1"
        status, raw, _ = self._request(
            "GET", f"/containers/{urllib.parse.quote(name)}/logs?" + urllib.parse.urlencode(query))
        if status == 404:
            raise DockerAPIError("no such container", 404)
        if status >= 400:
            raise DockerAPIError(_error_text(raw) or f"docker returned {status}", status)
        return demux(raw)

    def stats(self, name: str) -> dict:
        """One non-streaming sample, the same shape `docker stats --no-stream` gets."""
        return self._json(
            "GET", f"/containers/{urllib.parse.quote(name)}/stats?stream=false&one-shot=true") or {}

    def images(self, all: bool = False, filters: Optional[dict] = None) -> list[dict]:
        query: dict[str, str] = {"all": "1" if all else "0"}
        if filters:
            query["filters"] = json.dumps(filters, separators=(",", ":"))
        return self._json("GET", "/images/json?" + urllib.parse.urlencode(query)) or []

    def volumes(self, filters: Optional[dict] = None) -> list[dict]:
        query = {}
        if filters:
            query["filters"] = json.dumps(filters, separators=(",", ":"))
        suffix = ("?" + urllib.parse.urlencode(query)) if query else ""
        body = self._json("GET", "/volumes" + suffix) or {}
        return body.get("Volumes") or []

    def networks(self, filters: Optional[dict] = None) -> list[dict]:
        query = {}
        if filters:
            query["filters"] = json.dumps(filters, separators=(",", ":"))
        suffix = ("?" + urllib.parse.urlencode(query)) if query else ""
        return self._json("GET", "/networks" + suffix) or []

    def df(self) -> dict:
        return self._json("GET", "/system/df") or {}

    # --- one call that answers "can this client replace the SDK here?" ------
    def probe(self) -> dict:
        """A single cheap round trip plus the counts the console shows.

        The fields are chosen so the same call works against a real daemon and
        against the test harness, and so a broken socket produces a clear
        reason instead of a stack trace.
        """
        report: dict[str, Any] = {"client": "api", "socket": self.socket_path}
        try:
            report["ping"] = self.ping()
            version = self.version()
            report["version"] = version.get("Version")
            report["api_version"] = version.get("ApiVersion")
            report["containers"] = len(self.containers(all=True))
            report["images"] = len(self.images())
            report["volumes"] = len(self.volumes())
            report["ok"] = True
        except DockerAPIError as exc:
            report.update({"ok": False, "reason": str(exc), "status": exc.status_code})
        return report


def _error_text(raw: bytes) -> str:
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace").strip()[:300]
    if isinstance(payload, dict):
        return str(payload.get("message") or "")[:300]
    return ""
