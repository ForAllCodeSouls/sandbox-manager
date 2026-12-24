"""Talk to dockerd over its unix socket with nothing but the standard library.

Why this exists: `docker` pulled in requests + urllib3 + charset-normalizer,
which was most of the image's third-party weight and several MB of RSS once
imported — for what is, from our side, a handful of HTTP calls on a unix socket
plus JSON we already know the shape of. Since 1.8.6 this module is the only
transport and the SDK is no longer installed; `docs/FOOTPRINT.md` has the
measured numbers.

It is deliberately narrow. It knows the endpoints the manager actually uses and
returns plain dicts, never SDK objects, so nothing here can silently grow a
compatibility shim. `docs/FOOTPRINT.md` has the measured numbers.
"""

from __future__ import annotations

import base64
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


class HijackedSocket:
    """The byte stream docker hands over after a `101 UPGRADED`.

    Two deliberate choices:

    * the underlying socket lives in `_raw`, **not** `_sock`. Callers (the
      browser terminal) unwrap `_sock` when the SDK gives them a
      `socket.SocketIO`; keeping that name free means they keep using this
      object and therefore keep getting the replay buffer below.
    * `recv()` replays whatever `read_upgrade()` already pulled off the socket
      before returning to the daemon. dockerd sometimes writes the first bytes
      of terminal output in the same packet as the 101 headers.

    `getattr(sock, "_sock", sock)` therefore yields this object, and its
    `recv/sendall/settimeout/close` are the four calls the terminal makes.
    """

    def __init__(self, raw: socket.socket, pending: bytes = b"", path: str = "") -> None:
        self._raw = raw
        self._pending = pending
        self.path = path
        self.timeout: Optional[float] = None

    def recv(self, size: int = 4096) -> bytes:
        if self._pending:
            chunk, self._pending = self._pending[:size], self._pending[size:]
            return chunk
        return self._raw.recv(size)

    def sendall(self, data: bytes) -> None:
        self._raw.sendall(data)

    def settimeout(self, value: Optional[float]) -> None:
        self.timeout = value
        self._raw.settimeout(value)

    def fileno(self) -> int:
        return self._raw.fileno()

    def close(self) -> None:
        try:
            self._raw.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._raw.close()
        except OSError:
            pass

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<HijackedSocket {self.path} pending={len(self._pending)}>"


_MAX_UPGRADE_HEADER = 64 * 1024


def _read_upgrade(raw: socket.socket, path: str) -> tuple[bytes, bytes]:
    """Read the response head of an upgrade request; return `(status_line, leftover)`.

    Written by hand rather than through `http.client` on purpose: http.client
    owns the socket it just upgraded and gives no supported way to take it back,
    which is exactly what a terminal needs.
    """
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = raw.recv(4096)
        if not chunk:
            raise DockerAPIError(f"engine closed the connection during upgrade: {path}", 502)
        buffer += chunk
        if len(buffer) > _MAX_UPGRADE_HEADER:
            raise DockerAPIError(f"upgrade response head too large: {path}", 502)
    head, _, leftover = buffer.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = lines[0].decode("latin-1")
    parts = status.split(" ", 2)
    try:
        code = int(parts[1])
    except (IndexError, ValueError):
        raise DockerAPIError(f"unparsable upgrade reply {status!r}", 502) from None
    if code != 101:
        # dockerd answers a refused start with a normal JSON error body; read the
        # rest of it so the message is the engine's, not a truncated fragment.
        length = 0
        for line in lines[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                try:
                    length = int(value.strip())
                except ValueError:
                    length = 0
        body = bytearray(leftover)
        while len(body) < length:
            chunk = raw.recv(min(4096, length - len(body)))
            if not chunk:
                break
            body += chunk
        raise DockerAPIError(_error_text(bytes(body)) or f"upgrade refused ({code})", code)
    return status.encode("latin-1"), leftover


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

    @staticmethod
    def _filter_query(filters: Optional[dict]) -> str:
        """Encode a `filters` query parameter the way the engine wants it.

        The engine's wire format is `{"key": ["value", ...]}` — every value is a
        list of strings. docker-py silently accepted `{"dangling": True}` and
        `{"label": "a=b"}` and normalised them on the way out; we have to do the
        same, or the daemon answers 500 for a filter it cannot parse.
        """
        if not filters:
            return ""
        flat: dict[str, list[str]] = {}
        for key, value in filters.items():
            if isinstance(value, (list, tuple, set)):
                flat[str(key)] = [str(v) for v in value]
            else:
                flat[str(key)] = [("true" if value is True else
                                   "false" if value is False else str(value))]
        return json.dumps(flat, separators=(",", ":"))

    def containers(self, all: bool = True, filters: Optional[dict] = None,
                   limit: Optional[int] = None) -> list[dict]:
        query: dict[str, str] = {"all": "1" if all else "0"}
        if filters:
            query["filters"] = self._filter_query(filters)
        if limit is not None:
            query["limit"] = str(limit)
        return self._json("GET", "/containers/json?" + urllib.parse.urlencode(query)) or []

    def container(self, name: str) -> dict:
        return self._json("GET", f"/containers/{urllib.parse.quote(name)}/json") or {}

    def logs(self, name: str, tail: int = 200, timestamps: bool = False) -> str:
        query = {"stdout": "1", "stderr": "1",
                 "tail": "all" if int(tail) < 0 else str(int(tail))}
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
            query["filters"] = self._filter_query(filters)
        return self._json("GET", "/images/json?" + urllib.parse.urlencode(query)) or []

    def volumes(self, filters: Optional[dict] = None) -> list[dict]:
        query = {}
        if filters:
            query["filters"] = self._filter_query(filters)
        suffix = ("?" + urllib.parse.urlencode(query)) if query else ""
        body = self._json("GET", "/volumes" + suffix) or {}
        return body.get("Volumes") or []

    def networks(self, filters: Optional[dict] = None) -> list[dict]:
        query = {}
        if filters:
            query["filters"] = self._filter_query(filters)
        suffix = ("?" + urllib.parse.urlencode(query)) if query else ""
        return self._json("GET", "/networks" + suffix) or []

    def df(self) -> dict:
        return self._json("GET", "/system/df") or {}

    # --- container lifecycle -----------------------------------------------
    def container_create(self, name: Optional[str], payload: dict) -> dict:
        query = f"?{urllib.parse.urlencode({'name': name})}" if name else ""
        status, raw, _ = self._request(
            "POST", "/containers/create" + query, body=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        if status == 404:
            raise NotFound(_error_text(raw) or "no such image")
        if status == 409:
            raise Conflict(_error_text(raw) or f"name already in use: {name}")
        if status >= 400:
            raise DockerAPIError(_error_text(raw) or f"create failed ({status})", status)
        data = json.loads(raw or b"{}")
        if not data.get("Id"):
            raise DockerAPIError("dockerd returned no container id", 502)
        return data

    def container_start(self, name: str) -> bool:
        return self._simple("POST", f"/containers/{urllib.parse.quote(name)}/start")

    def container_stop(self, name: str, timeout: int = 10) -> bool:
        query = urllib.parse.urlencode({"t": str(int(timeout))})
        return self._simple("POST", f"/containers/{urllib.parse.quote(name)}/stop?{query}")

    def container_kill(self, name: str, signal: Optional[str] = None) -> bool:
        query = f"?{urllib.parse.urlencode({'signal': signal})}" if signal else ""
        return self._simple("POST", f"/containers/{urllib.parse.quote(name)}/kill{query}")

    def container_remove(self, name: str, force: bool = False, volumes: bool = False) -> bool:
        query = urllib.parse.urlencode({"force": "1" if force else "0",
                                        "v": "1" if volumes else "0"})
        return self._simple("DELETE", f"/containers/{urllib.parse.quote(name)}?{query}")

    def container_wait(self, name: str, timeout: Optional[float] = None) -> dict:
        """`{"StatusCode": n}` — blocks until the container exits.

        A caller-supplied timeout is the HTTP timeout: docker holds the request
        open, so this is the only place where our timeout has to be generous.
        """
        status, raw, _ = self._request(
            "POST", f"/containers/{urllib.parse.quote(name)}/wait", timeout=timeout)
        if status == 404:
            raise NotFound(_error_text(raw) or "no such container")
        if status >= 400:
            raise DockerAPIError(_error_text(raw) or f"wait failed ({status})", status)
        try:
            return json.loads(raw or b"{}")
        except ValueError as exc:
            raise DockerAPIError("docker sent non-JSON for wait", 502) from exc

    def _simple(self, method: str, path: str, body: Any = None) -> bool:
        payload = None
        headers = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers = {"Content-Type": "application/json"}
        status, raw, _ = self._request(method, path, payload, headers)
        if status == 404:
            raise NotFound(_error_text(raw) or "no such object")
        if status == 409:
            raise Conflict(_error_text(raw) or "conflict")
        if status in (204, 304, 200):
            return True
        raise DockerAPIError(_error_text(raw) or f"docker returned {status}", status)

    # --- images / volumes / networks (write) -------------------------------
    def image_pull(self, ref: str, tag: Optional[str] = None) -> str:
        """Pull, consuming the progress stream so failures actually surface.

        dockerd answers 200 immediately and reports errors *inside* the JSON
        stream, so "did the pull work" can only be answered by reading it.
        """
        image, _, default_tag = ref.partition(":")
        query = {"fromImage": image, "tag": tag or default_tag or "latest"}
        conn = _UnixHTTPConnection(self.socket_path, max(self.timeout, 300))
        try:
            conn.request("POST", "/images/create?" + urllib.parse.urlencode(query),
                         headers={"Host": "docker"})
            resp = conn.getresponse()
            if resp.status >= 400:
                raise DockerAPIError(_error_text(resp.read()) or "pull failed", resp.status)
            while True:
                line = resp.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("error"):
                    raise DockerAPIError(str(event["error"]), 500)
        finally:
            conn.close()
        return ref if ":" in ref else f"{ref}:latest"

    def image_registry_data(self, ref: str) -> str:
        """The digest the registry currently serves, without downloading layers.

        `GET /distribution/{name}/json` is what `docker manifest inspect` uses;
        it answers "is there a newer build?" for ~1 KB instead of a pull.
        """
        status, raw, _ = self._request(
            "GET", f"/distribution/{urllib.parse.quote(ref, safe=':')}/json")
        if status == 404:
            raise NotFound(_error_text(raw) or f"no such image: {ref}")
        if status >= 400:
            raise DockerAPIError(_error_text(raw) or f"registry lookup failed ({status})", status)
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            return ""
        descriptor = data.get("Descriptor") or {}
        digest = descriptor.get("digest") or data.get("Digest") or ""
        return str(digest)

    def image_prune(self, filters: Optional[dict] = None) -> dict:
        """`docker image prune`: the engine decides what is dangling; we pass the
        filter through and return its report (`ImagesDeleted`, `SpaceReclaimed`)."""
        suffix = ""
        if filters:
            suffix = "?" + urllib.parse.urlencode({"filters": self._filter_query(filters)})
        return self._json("POST", "/images/prune" + suffix) or {}

    def image_remove(self, ref: str, force: bool = False, noprune: bool = False) -> list:
        query = urllib.parse.urlencode({"force": "1" if force else "0",
                                        "noprune": "1" if noprune else "0"})
        return self._json("DELETE", f"/images/{urllib.parse.quote(ref, safe=':')}?{query}") or []

    def volume_create(self, name: str, labels: Optional[dict] = None,
                      driver: Optional[str] = None) -> dict:
        body: dict[str, Any] = {"Name": name}
        if labels:
            body["Labels"] = labels
        if driver:
            body["Driver"] = driver
        return self._json("POST", "/volumes/create", body) or {}

    def volume_remove(self, name: str, force: bool = False) -> bool:
        query = urllib.parse.urlencode({"force": "1" if force else "0"})
        return self._simple("DELETE", f"/volumes/{urllib.parse.quote(name)}?{query}")

    def network_create(self, name: str, driver: str = "bridge", internal: bool = False,
                       labels: Optional[dict] = None, attachable: bool = True) -> dict:
        body: dict[str, Any] = {"Name": name, "Driver": driver, "Internal": internal,
                                "Attachable": attachable, "CheckDuplicate": True}
        if labels:
            body["Labels"] = labels
        return self._json("POST", "/networks/create", body) or {}

    def network_remove(self, name: str) -> bool:
        return self._simple("DELETE", f"/networks/{urllib.parse.quote(name)}")

    def network(self, name: str) -> dict:
        return self._json("GET", f"/networks/{urllib.parse.quote(name)}") or {}

    def network_connect(self, name: str, container: str) -> bool:
        """Join an existing container to a network (used by the port proxy)."""
        return self._simple("POST", f"/networks/{urllib.parse.quote(name)}/connect",
                            {"Container": container})

    # --- exec --------------------------------------------------------------
    def exec_create(self, container: str, cmd: list[str], stdin: bool = False,
                    stdout: bool = True, stderr: bool = True, tty: bool = False,
                    user: Optional[str] = None, workdir: Optional[str] = None,
                    environment: Optional[dict[str, str]] = None) -> dict:
        body: dict[str, Any] = {
            "AttachStdout": stdout, "AttachStderr": stderr, "Tty": tty, "Cmd": cmd,
        }
        if stdin:
            # The browser terminal types into the shell, so stdin must be
            # attached — docker rejects writes to an exec created without it.
            body["AttachStdin"] = True
        if user:
            body["User"] = user
        if workdir:
            body["WorkingDir"] = workdir
        if environment:
            body["Env"] = [f"{k}={v}" for k, v in environment.items()]
        data = self._json("POST", f"/containers/{urllib.parse.quote(container)}/exec", body) or {}
        if not data.get("Id"):
            raise DockerAPIError("dockerd returned no exec id", 502)
        return data

    def exec_stream(self, exec_id: str, chunk_size: int = 8192):
        """Yield `(stdout, stderr)` byte pairs, decoded from docker's frame stream.

        Reads the response incrementally: a command that prints for ten minutes
        must not be buffered in memory just to be handed back as one blob.
        """
        conn = _UnixHTTPConnection(self.socket_path, self.timeout)
        payload = json.dumps({"Detach": False, "Tty": False}).encode()
        try:
            conn.request("POST", f"/exec/{urllib.parse.quote(exec_id)}/start", body=payload,
                         headers={"Host": "docker", "Content-Type": "application/json"})
            resp = conn.getresponse()
            if resp.status >= 400:
                raise DockerAPIError(
                    _error_text(resp.read()) or "exec start failed", resp.status)
            pending = b""
            while True:
                block = resp.read(chunk_size)
                if not block:
                    break
                pending += block
                while len(pending) >= _STREAM_HEADER:
                    stream_id = pending[0]
                    size = int.from_bytes(pending[4:8], "big")
                    if len(pending) < _STREAM_HEADER + size:
                        break
                    payload_bytes = pending[_STREAM_HEADER:_STREAM_HEADER + size]
                    pending = pending[_STREAM_HEADER + size:]
                    if stream_id == 2:
                        yield (b"", payload_bytes)
                    else:
                        yield (payload_bytes, b"")
        finally:
            conn.close()

    def exec_inspect(self, exec_id: str) -> dict:
        return self._json("GET", f"/exec/{urllib.parse.quote(exec_id)}/json") or {}

    def exec_resize(self, exec_id: str, height: int, width: int) -> bool:
        """Tell the tty how big the browser window is (`SIGWINCH` in the shell)."""
        query = urllib.parse.urlencode({"h": int(height), "w": int(width)})
        return self._simple("POST", f"/exec/{urllib.parse.quote(exec_id)}/resize?" + query)

    def exec_attach(self, exec_id: str, tty: bool = True) -> HijackedSocket:
        """Start the exec with an `Upgrade: tcp` and take the socket over.

        This is what `docker exec -it` does; the response is `101 UPGRADED` and
        from that byte onwards the connection is a plain duplex pipe carrying
        terminal bytes, not HTTP.
        """
        body = json.dumps({"Detach": False, "Tty": bool(tty)}).encode()
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.settimeout(self.timeout)
        try:
            raw.connect(self.socket_path)
        except OSError:
            raw.close()
            raise
        path = f"/exec/{urllib.parse.quote(exec_id)}/start"
        head = (
            f"POST {path} HTTP/1.1\r\n"
            "Host: docker\r\n"
            "Connection: Upgrade\r\n"
            "Upgrade: tcp\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode()
        try:
            raw.sendall(head + body)
            _, leftover = _read_upgrade(raw, path)
        except Exception:
            raw.close()
            raise
        # The terminal wants a 1s read timeout so it can poll `finished`.
        raw.settimeout(1.0)
        return HijackedSocket(raw, leftover, path)

    def exec_start(self, exec_id: str, stream: bool = True, demux: bool = True,
                   socket: bool = False, tty: bool = False) -> Any:
        """SDK-shaped `exec_start`; `socket=True` returns the hijacked tty."""
        if socket:
            return self.exec_attach(exec_id, tty=tty)
        if stream:
            if demux:
                return _primed(self.exec_stream(exec_id))

            def merged():
                for out, err in self.exec_stream(exec_id):
                    if out:
                        yield out
                    if err:
                        yield err

            return _primed(merged())
        out = bytearray()
        err = bytearray()
        for chunk_out, chunk_err in self.exec_stream(exec_id):
            out += chunk_out
            err += chunk_err
        return (bytes(out), bytes(err)) if demux else bytes(out) + bytes(err)

    # --- archives ----------------------------------------------------------
    def put_archive(self, container: str, path: str, data: bytes) -> bool:
        """Upload a tar. Content-Length is known up front on purpose: dockerd's
        handling of chunked request bodies is inconsistent across versions."""
        query = urllib.parse.urlencode({"path": path})
        status, raw, _ = self._request(
            "PUT", f"/containers/{urllib.parse.quote(container)}/archive?{query}",
            body=data, headers={"Content-Type": "application/x-tar"})
        if status == 404:
            raise NotFound(_error_text(raw) or "no such container")
        if status >= 400:
            raise DockerAPIError(_error_text(raw) or f"put_archive failed ({status})", status)
        return True

    def get_archive(self, container: str, path: str, chunk_size: int = 65536):
        """`(iterator_of_chunks, stat)` — the tar is streamed, never held whole."""
        query = urllib.parse.urlencode({"path": path})
        conn = _UnixHTTPConnection(self.socket_path, self.timeout)
        try:
            conn.request("GET", f"/containers/{urllib.parse.quote(container)}/archive?{query}",
                         headers={"Host": "docker", "Accept": "application/x-tar"})
            resp = conn.getresponse()
            if resp.status == 404:
                raise NotFound(_error_text(resp.read()) or "no such path")
            if resp.status >= 400:
                raise DockerAPIError(
                    _error_text(resp.read()) or f"get_archive failed ({resp.status})", resp.status)
            stat = _path_stat(resp.getheader("X-Docker-Container-Path-Stat") or "")

            def chunks():
                try:
                    while True:
                        block = resp.read(chunk_size)
                        if not block:
                            return
                        yield block
                finally:
                    conn.close()

            return chunks(), stat
        except BaseException:
            conn.close()
            raise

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


def _primed(gen):
    """Pull the first item eagerly so a failing request raises at the call site.

    `docker` raises from exec_start() itself when the daemon refuses; a bare
    generator would defer that to the first next(), several frames away from the
    caller that needs to handle it. The first item is kept and replayed.
    """
    iterator = iter(gen)
    try:
        head = next(iterator)
    except StopIteration:
        def empty():
            return
            yield  # pragma: no cover - makes this a generator

        return empty()

    def replay():
        yield head
        yield from iterator

    return replay()


def _path_stat(header: str) -> dict:
    """Docker sends the archive's stat as base64 JSON in a header, not a body."""
    if not header:
        return {}
    try:
        return json.loads(base64.b64decode(header))
    except (ValueError, TypeError):
        return {}


def _error_text(raw: bytes) -> str:
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace").strip()[:300]
    if isinstance(payload, dict):
        return str(payload.get("message") or "")[:300]
    return ""
