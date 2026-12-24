"""A rolling in-process history of the gauges the console draws.

The console used to know only "right now": one number, no trend, so a memory
climb or a sandbox pile-up was invisible until it hurt. Sampling docker for a
chart would be absurd (one stats call per container per point), so this sampler
records only things that cost nothing:

* counts the manager already keeps (sandboxes, jobs),
* the manager's own RSS and CPU time,
* ``statvfs`` of the data directory.

Docker-side numbers stay in ``/api/host`` where they are pulled on demand. The
buffer is a ``deque`` capped at ``SANDBOX_HISTORY_POINTS``; nothing is written to
disk, so a restart starts a fresh, honestly empty chart.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from collections import deque
from typing import Any, Deque, Optional

try:  # POSIX only; on Windows the two cpu/rss fields stay null
    import resource
except ImportError:  # pragma: no cover - exercised on Windows
    resource = None  # type: ignore[assignment]

from . import config, health, jobs, profile

log = logging.getLogger("sandbox.history")

_SAMPLES: Deque[dict] = deque(maxlen=max(10, int(config.HISTORY_POINTS)))
_LOCK = threading.Lock()
_THREAD: Optional[threading.Thread] = None
_STOP = threading.Event()
_MANAGER: Any = None
_last_cpu: Optional[tuple[float, float]] = None


def _rss_bytes() -> Optional[int]:
    """Resident set size of this process, via procfs when it exists."""
    try:
        with open("/proc/self/statm", "r", encoding="ascii") as fh:
            pages = int(fh.read().split()[1])
        return pages * int(os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, AttributeError, IndexError):
        return None


def _cpu_percent() -> Optional[float]:
    """CPU use since the previous sample, in percent of one core (capped)."""
    global _last_cpu
    if resource is None:
        return None
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        cpu_seconds = float(usage.ru_utime) + float(usage.ru_stime)
    except (OSError, ValueError, AttributeError):
        return None
    now = time.monotonic()
    previous = _last_cpu
    _last_cpu = (now, cpu_seconds)
    if previous is None:
        return None
    elapsed = now - previous[0]
    if elapsed <= 0:
        return None
    percent = (cpu_seconds - previous[1]) / elapsed * 100.0
    ceiling = 100.0 * max(1, os.cpu_count() or 1)
    return round(max(0.0, min(ceiling, percent)), 1)


def _data_used_percent() -> Optional[float]:
    root = config.SNAPSHOT_DIR or os.path.dirname(config.DB_PATH) or "/"
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return None
    if not usage.total:
        return None
    return round(usage.used * 100.0 / usage.total, 1)


def sample(manager: Any = None) -> dict:
    """Take one point now and append it to the ring. Never raises."""
    mgr = manager if manager is not None else _MANAGER
    row: dict = {
        "t": int(time.time()),
        "sandboxes": None,
        "running": None,
        "jobs_queued": 0,
        "jobs_running": 0,
        "rss_bytes": None,
        "cpu_percent": None,
        "data_used_percent": None,
    }
    try:
        queued = jobs.pending()
        row["jobs_queued"] = queued
        row["jobs_running"] = max(0, jobs.inflight() - queued)
    except Exception:  # noqa: BLE001 - a chart is never worth a 500
        log.debug("job counts unavailable", exc_info=True)
    if mgr is not None:
        try:
            row["sandboxes"] = int(mgr.store.count())
        except Exception:  # noqa: BLE001
            log.debug("sandbox count unavailable", exc_info=True)
        try:
            row["running"] = int(mgr.status_counts().get("running") or 0)
        except Exception:  # noqa: BLE001
            log.debug("running count unavailable", exc_info=True)
    row["rss_bytes"] = _rss_bytes()
    row["cpu_percent"] = _cpu_percent()
    row["data_used_percent"] = _data_used_percent()
    with _LOCK:
        _SAMPLES.append(row)
    return row


def enabled() -> bool:
    """Whether sampling is configured to run at all.

    The sampler is a convenience, not a subsystem: ``SANDBOX_HISTORY_INTERVAL=0``
    turns it off and the console hides the trend strip instead of drawing an
    empty frame forever.
    """
    return int(config.HISTORY_INTERVAL) > 0


def series(points: Optional[int] = None) -> dict:
    """The newest ``points`` samples (all of them when omitted)."""
    with _LOCK:
        rows = list(_SAMPLES)
        capacity = int(_SAMPLES.maxlen or config.HISTORY_POINTS)
    if points is not None and points > 0:
        rows = rows[-points:]
    return {
        "interval": int(config.HISTORY_INTERVAL),
        "capacity": capacity,
        "count": len(rows),
        "enabled": enabled(),
        "running": _worker_alive(),
        "items": rows,
    }


def _worker_alive() -> bool:
    thread = _THREAD
    return thread is not None and thread.is_alive()


def reset() -> None:
    """Drop everything; used by tests and by nothing else.

    The CPU baseline is dropped too: keeping it would make the first point after
    a reset report the CPU burnt while the ring was empty, which reads as a
    spike that never happened.
    """
    global _last_cpu
    with _LOCK:
        _SAMPLES.clear()
    _last_cpu = None


def _loop() -> None:
    last_health = 0.0
    while not _STOP.is_set():
        try:
            sample()
        except Exception:  # noqa: BLE001 - the sampler outlives its mistakes
            log.debug("sample failed", exc_info=True)
        # One sandbox per tick feeds the sizing hint (app/profile.py). One
        # `docker stats` per interval regardless of how many sandboxes exist;
        # the ring above is node-wide and cannot answer "was this sandbox too
        # big or too small".
        try:
            profile.poll(_MANAGER)
        except Exception:  # noqa: BLE001 - a hint is never worth a loop death
            log.debug("profile poll failed", exc_info=True)
        # Health verdicts for the cards, at a slower cadence and on this same
        # thread: one inspect per HEALTH_INTERVAL, never per poll. A second
        # thread would be 8 MB of stack to save a subtraction of two clocks.
        if config.HEALTH_INTERVAL > 0 and time.monotonic() - last_health >= config.HEALTH_INTERVAL:
            last_health = time.monotonic()
            try:
                health.patrol(_MANAGER)
            except Exception:  # noqa: BLE001 - ditto
                log.debug("health patrol failed", exc_info=True)
        _STOP.wait(max(5, int(config.HISTORY_INTERVAL)))


def start(manager: Any) -> None:
    """Begin sampling. Idempotent, and a no-op when the interval is 0."""
    global _THREAD, _MANAGER
    _MANAGER = manager
    if int(config.HISTORY_INTERVAL) <= 0:
        log.info("metric history disabled (SANDBOX_HISTORY_INTERVAL=0)")
        return
    if _THREAD is not None and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, name="history", daemon=True)
    _THREAD.start()
    log.info(
        "metric history every %ss, keeping %s points",
        config.HISTORY_INTERVAL,
        config.HISTORY_POINTS,
    )


def stop() -> None:
    _STOP.set()
    thread = _THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=2)
