"""Container health, remembered between polls.

`/api/sandboxes` comes from the database and never inspects a container: the list
is polled every 15 seconds and an inspect per sandbox per poll would cost more
than the answer is worth. `/api/sandboxes/{id}` does inspect — but only when
somebody opens one sandbox.

The gap that leaves: a card says `running` while the `HEALTHCHECK` inside has
been failing for an hour. Someone has to look. So this module looks at exactly
**one** container per `SANDBOX_HEALTH_INTERVAL` (60s by default), always the one
whose verdict is oldest, and remembers `healthy` / `unhealthy` / `starting` /
`unknown` in RAM. The list then attaches that remembered verdict for free, and
the console can put a chip on the card that is actually sick.

Cost, stated plainly: one `inspect` per minute regardless of how many sandboxes
exist, one dict entry each (~100 bytes, capped at 512, dropped when the sandbox
is deleted). No thread of its own — `history._loop` already ticks and calls it.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

# A verdict per sandbox, dropped on delete. 512 entries * ~120 bytes: this stays
# smaller than one of the 36 KB static assets even on a pathological deployment.
CAP = 512

_CACHE: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()


def note(sid: str, status: Optional[str], health: Optional[str]) -> None:
    """Record a verdict somebody already paid for (a single-sandbox read)."""
    with _LOCK:
        if len(_CACHE) >= CAP and sid not in _CACHE:
            # Oldest first: the point of the cache is freshness, not history.
            oldest = min(_CACHE, key=lambda k: _CACHE[k]["checked_at"])
            _CACHE.pop(oldest, None)
        _CACHE[sid] = {"health": health, "status": status, "checked_at": time.time()}


def lookup(sid: str, status: Optional[str] = None) -> Optional[str]:
    """The remembered verdict, or None when it does not describe the sandbox now.

    A verdict is only ever about a **running** container, and only about the run
    it was measured in: freeze a box that failed its healthcheck and the cached
    `unhealthy` would otherwise keep putting a chip on a card that is plainly
    `paused`. So: the entry must have been taken while running, and — when the
    caller passes the current status — that status must be `running` too.
    """
    entry = _CACHE.get(sid)
    if entry is None:
        return None
    if entry["status"] != "running":
        return None
    if status is not None and status != "running":
        return None
    return entry["health"]


def entry(sid: str) -> Optional[dict[str, Any]]:
    got = _CACHE.get(sid)
    return None if got is None else dict(got)


def forget(sid: str) -> None:
    """Called on delete, so a re-created id never inherits an old verdict."""
    _CACHE.pop(sid, None)


def _stale(record_items: list, manager: Any) -> Optional[str]:
    """The sandbox whose verdict is oldest (never-checked first)."""
    best: Optional[str] = None
    best_at = float("inf")
    for info in record_items:
        if getattr(info, "status", None) != "running":
            continue
        got = _CACHE.get(info.id)
        at = -1.0 if got is None else got["checked_at"]
        if at < best_at:
            best, best_at = info.id, at
    return best


def patrol(manager: Any) -> Optional[str]:
    """Inspect one running sandbox. Returns its id, or None when there was none.

    Never raises: a broken engine must not be able to kill the caller's loop.
    """
    try:
        items = manager.list()
    except Exception:  # noqa: BLE001 - a cached hint is never worth a loop death
        return None
    sid = _stale(items, manager)
    if sid is None:
        return None
    try:
        info = manager.get(sid)
    except Exception:  # noqa: BLE001 - container raced us; leave the old verdict
        return None
    note(sid, getattr(info, "status", None), getattr(info, "health", None))
    return sid


def reset() -> None:
    """Drop everything; tests only."""
    with _LOCK:
        _CACHE.clear()


def size() -> int:
    return len(_CACHE)
