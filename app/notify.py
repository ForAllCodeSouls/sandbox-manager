"""Outbound side channels: audit JSONL, audit sink and alert webhook.

Three independent things live here, all best-effort:

- ``record_audit(row)`` appends one line per API call to ``SANDBOX_AUDIT_JSONL``
  (rotating at ``SANDBOX_AUDIT_JSONL_MAX_BYTES``) so the trail survives losing
  sqlite, and forwards the same row to ``SANDBOX_AUDIT_SINK`` in batches.
- ``alert(event, **fields)`` posts a single JSON object to
  ``SANDBOX_ALERT_WEBHOOK``: disk pressure, idle stops, new images, a sandbox
  that died on its own.
- Both use one daemon thread per destination with a bounded queue, so a slow or
  dead receiver can never block an API request. Failures only reach the log.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import config

log = logging.getLogger("sandbox.notify")

_FILE_LOCK = threading.Lock()
_QUEUE_SIZE = 1024

_audit_queue: "queue.Queue[dict]" = queue.Queue(maxsize=_QUEUE_SIZE)
_alert_queue: "queue.Queue[dict]" = queue.Queue(maxsize=256)
_started = False
_start_lock = threading.Lock()

# alerts are noisy things; remember the last time we sent one per key so a
# repeated disk warning does not turn into a request per GC tick.
_ALERT_COOLDOWN = 1800.0
_last_alert: dict[str, float] = {}
_last_alert_lock = threading.Lock()

# The table is keyed by dedupe bucket, and drift buckets by "the set of victims",
# so on a box where containers keep dying the table would collect one row per
# incident for the lifetime of the process — a slow leak in the one code path
# that runs when things are already going wrong.
_ALERT_TABLE_MAX = 256


def _prune_alerts_locked(now: float) -> None:
    """Drop buckets that are past their cooldown, so they cannot grow forever.

    A row older than the cooldown is indistinguishable from a missing row: the
    next call passes the throttle either way. Called with ``_last_alert_lock``.
    """
    if len(_last_alert) <= _ALERT_TABLE_MAX:
        return
    cutoff = now - _ALERT_COOLDOWN
    for key in [k for k, at in _last_alert.items() if at < cutoff]:
        _last_alert.pop(key, None)


# ---------------------------------------------------------------- audit trail


def _file_state(path: Path) -> str:
    """Whether the trail needs rotating, re-opening, or nothing.

    Three answers, because the caller has to act differently:

    * ``"rotate"`` — the file is over the cap and has to be renamed.
    * ``"reopen"`` — the file we remember is gone (deleted by hand, moved by an
      external log shifter). The handle still points at the unnamed inode, so
      every later row would go to a file nobody can open; re-open instead.
    * ``"keep"`` — nothing to do.
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return "reopen"
    except OSError:
        return "keep"
    if config.AUDIT_JSONL_MAX_BYTES > 0 and size >= config.AUDIT_JSONL_MAX_BYTES:
        return "rotate"
    return "keep"


def _rotate_files(path: Path) -> bool:
    """Rename the trail to ``.1``, sliding ``.1``–``.4`` and dropping the oldest.

    The caller MUST have closed the append handle first: on Windows a file that
    is still open cannot be renamed, so rotation would fail there every time.
    """
    try:
        if path.with_name(path.name + ".4").exists():
            path.with_name(path.name + ".4").unlink()
        for index in (4, 3, 2):
            newer = path.with_name(path.name + f".{index}")
            older = path.with_name(path.name + f".{index - 1}")
            if older.exists():
                older.replace(newer)
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        log.debug("audit rotation failed", exc_info=True)
        return False
    return True


class _AuditHandle:
    """One open append handle instead of open/close on every request."""

    fh = None


_HANDLE = _AuditHandle()


def _close_handle() -> None:
    """Close the append handle, if any. Never raises."""
    handle, _HANDLE.fh = _HANDLE.fh, None
    if handle is not None:
        try:
            handle.close()
        except OSError:
            log.debug("cannot close the audit handle", exc_info=True)


def record_audit(row: dict) -> None:
    """Append the row to the JSONL trail and queue it for the sink."""
    if not config.AUDIT_JSONL_PATH:
        return
    line = json.dumps(row, ensure_ascii=False, default=str)
    try:
        path = Path(config.AUDIT_JSONL_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _FILE_LOCK:
            state = _file_state(path)
            if state != "keep":
                # Close first, always. Two reasons, both learned the hard way:
                # renaming a file does not re-open the descriptor we already
                # hold, so new rows would keep landing in the file that just
                # became ``.1`` and ``audit.jsonl`` would vanish; and on Windows
                # an open file cannot be renamed at all, so rotation would fail
                # every single time. The trail is the thing nobody looks at
                # until there is an incident, so this has to be right rather
                # than merely quiet.
                _close_handle()
            if state == "rotate":
                _rotate_files(path)
            if _HANDLE.fh is None:
                _HANDLE.fh = path.open("a", encoding="utf-8")
            _HANDLE.fh.write(line + "\n")
            # flush() hands the bytes to the page cache (no fsync), so readers
            # and the tail-following UI see the row immediately.
            _HANDLE.fh.flush()
    except OSError:
        log.debug("cannot append to %s", config.AUDIT_JSONL_PATH, exc_info=True)
        _close_handle()
    if config.AUDIT_SINK:
        try:
            _audit_queue.put_nowait(row)
        except queue.Full:
            log.warning("audit sink queue is full, dropping a row")


# ---------------------------------------------------------------- alerts


def alert(event: str, dedupe_key: Optional[str] = None, **fields: Any) -> None:
    """Fire-and-forget event, throttled per event name.

    ``dedupe_key`` overrides the throttle bucket. That matters for drift: two
    different sandboxes dying inside one cooldown window are two incidents, not
    one, so the caller passes the set of victims as the key and a *new* victim
    alerts immediately while the same one stays quiet. It is never sent in the
    payload — receivers only see ``event`` and the fields.
    """
    payload = {
        "ts": int(time.time()),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "node": config.NODE_NAME,
        "event": event,
        **fields,
    }
    log.info("alert %s %s", event, json.dumps(fields, ensure_ascii=False, default=str))
    if not config.ALERT_WEBHOOK:
        return
    key = dedupe_key or event
    now = time.time()
    with _last_alert_lock:
        if now - _last_alert.get(key, 0.0) < _ALERT_COOLDOWN:
            return
        _last_alert[key] = now
        _prune_alerts_locked(now)
    try:
        _alert_queue.put_nowait(payload)
    except queue.Full:
        # Stamping the bucket before the enqueue is what stops two threads from
        # both firing the same alert; but a dropped alert must not also buy 30
        # minutes of silence, so hand the bucket back and let the next tick try.
        with _last_alert_lock:
            _last_alert.pop(key, None)
        log.debug("alert queue is full, dropping %s", event)


# ---------------------------------------------------------------- workers


def _post(url: str, body: bytes) -> None:
    try:
        import httpx

        response = httpx.post(
            url,
            content=body,
            headers={"content-type": "application/json", "user-agent": "sandbox-manager"},
            timeout=config.WEBHOOK_TIMEOUT,
        )
        if response.status_code >= 300:
            log.warning("webhook %s answered %s", url, response.status_code)
    except Exception as exc:  # noqa: BLE001 - never fatal
        log.warning("webhook %s failed: %s", url, exc)


def _audit_worker() -> None:
    while True:
        batch = [_audit_queue.get()]
        deadline = time.time() + 0.5
        while time.time() < deadline and len(batch) < 50:
            try:
                batch.append(_audit_queue.get(timeout=0.05))
            except queue.Empty:
                break
        if not config.AUDIT_SINK:
            continue
        _post(config.AUDIT_SINK, json.dumps({"items": batch}, default=str).encode())


def _alert_worker() -> None:
    while True:
        payload = _alert_queue.get()
        if not config.ALERT_WEBHOOK:
            continue
        _post(config.ALERT_WEBHOOK, json.dumps(payload, default=str).encode())


def start() -> None:
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
        for target in (_audit_worker, _alert_worker):
            thread = threading.Thread(target=target, name=f"notify-{target.__name__}", daemon=True)
            thread.start()


def sink_state() -> dict:
    return {
        "jsonl": config.AUDIT_JSONL_PATH or None,
        "sink": bool(config.AUDIT_SINK),
        "alert_webhook": bool(config.ALERT_WEBHOOK),
        "audit_queue": _audit_queue.qsize(),
        "alert_queue": _alert_queue.qsize(),
    }


def last_alert_at() -> Optional[float]:
    with _last_alert_lock:
        return max(_last_alert.values()) if _last_alert else None
