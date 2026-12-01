"""Browser terminal: a real PTY inside the sandbox, streamed over a websocket.

No ttyd, no extra port, no sidecar. The manager already holds docker.sock, so it
can `exec` with a tty and bridge that socket to a websocket. The terminal runs as
the `sandbox` user, exactly like `docker exec --user sandbox`, so nothing gains
privileges by being reachable from a browser.

docker-py's low-level socket wrapper gives us a socket that behaves like a file
descriptor: `recv` blocks, `send` writes. We keep the blocking calls in worker
threads and forward bytes to the websocket, and any resize goes back through
`exec_resize` so full-screen editors behave.
"""

from __future__ import annotations

import logging
import secrets
import socket
import threading
import time
from typing import Optional

log = logging.getLogger("sandbox.term")

# Short-lived single-use tickets so the API key never travels in a websocket
# URL (where it would land in the access log, browser history and Referer).
_TICKETS: dict[str, tuple[str, float, str]] = {}
_TICKET_LOCK = threading.Lock()
_TICKET_TTL = 60.0


def mint_ticket(sandbox_id: str, label: str, ttl: float = _TICKET_TTL) -> str:
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _TICKET_LOCK:
        for key, (_, exp, _) in list(_TICKETS.items()):
            if exp < now:
                _TICKETS.pop(key, None)
        _TICKETS[token] = (sandbox_id, now + ttl, label)
    return token


def consume_ticket(token: str, sandbox_id: str) -> Optional[str]:
    """Return the actor label when the ticket is valid for this sandbox."""
    with _TICKET_LOCK:
        entry = _TICKETS.pop(token, None)
    if entry is None:
        return None
    sid, exp, label = entry
    if exp < time.time() or sid != sandbox_id:
        return None
    return label



class PtySession:
    """One `docker exec` tty, wrapped for a websocket."""

    def __init__(
        self,
        api,
        container_id: str,
        shell: str,
        user: str = "sandbox",
        workdir: str = "/workspace",
        cols: int = 100,
        rows: int = 30,
    ) -> None:
        self._api = api
        self._container_id = container_id
        self._shell = shell
        self._user = user
        self._workdir = workdir
        self._cols = cols
        self._rows = rows
        self.exec_id: Optional[str] = None
        self._sock = None
        self._closed = threading.Event()
        self.on_close = None  # optional callable, fired once when the session ends

    # -- lifecycle ----------------------------------------------------------

    def open(self) -> None:
        self.exec_id = self._api.exec_create(
            self._container_id,
            [self._shell, "-l"],
            stdin=True,
            stdout=True,
            stderr=True,
            tty=True,
            user=self._user,
            workdir=self._workdir,
            environment={"TERM": "xterm-256color", "HOME": "/home/sandbox"},
        )["Id"]
        self._sock = self._api.exec_start(self.exec_id, socket=True, tty=True)
        raw = getattr(self._sock, "_sock", self._sock)
        try:
            raw.settimeout(1.0)
        except (AttributeError, OSError):
            pass
        self.resize(self._cols, self._rows)

    def recv(self, timeout: float = 1.0) -> bytes:
        """Bytes produced by the shell, or b"" when the read timed out."""
        if self._sock is None:
            return b""
        raw = getattr(self._sock, "_sock", self._sock)
        try:
            data = raw.recv(4096)
        except socket.timeout:
            return b""
        except (OSError, TypeError):
            self._closed.set()
            return b""
        if not data:
            self._closed.set()
        return data or b""

    def write(self, data: bytes) -> None:
        if self._sock is None or self._closed.is_set():
            return
        raw = getattr(self._sock, "_sock", self._sock)
        try:
            raw.sendall(data)
        except OSError:
            self._closed.set()

    def resize(self, cols: int, rows: int) -> None:
        self._cols, self._rows = max(20, int(cols)), max(5, int(rows))
        if not self.exec_id:
            return
        try:
            self._api.exec_resize(self.exec_id, height=self._rows, width=self._cols)
        except Exception:  # noqa: BLE001 - resizing is cosmetic, never fatal
            log.debug("exec_resize failed for %s", self.exec_id)

    @property
    def finished(self) -> bool:
        return self._closed.is_set()

    def close(self) -> None:
        already = self._closed.is_set()
        self._closed.set()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
        callback = self.on_close
        if callback is not None and not already:
            self.on_close = None
            try:
                callback()
            except Exception:  # noqa: BLE001 - bookkeeping only
                log.debug("terminal on_close callback failed", exc_info=True)
        self._sock_closed()

    def _sock_closed(self) -> None:
        return None
