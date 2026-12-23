"""Prometheus text metrics, no dependency required.

Counters live in this module and are bumped by the HTTP middleware plus the
sandbox manager. `/metrics` renders them in the exposition format Prometheus
scrapes; labels are kept to the small set that is actually useful (method,
status class) so the series count stays bounded.
"""

from __future__ import annotations

import threading
import time
from typing import Dict, Tuple

from . import config

_started = time.time()
_lock = threading.Lock()
_counters: Dict[Tuple[str, str], int] = {}
_gauges: Dict[str, float] = {}
# name -> per-label-set bucket counts, running sum and total observations
_hist: Dict[str, Dict[str, dict]] = {}
# Upper bounds in seconds: the resolution a human actually needs when asking
# "is the console slow", from a cache hit to a snapshot tar taking half a minute.
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)


def inc(name: str, labels: str = "", amount: int = 1) -> None:
    with _lock:
        _counters[(name, labels)] = _counters.get((name, labels), 0) + amount


def observe(name: str, value: float, labels: str = "") -> None:
    """Record one duration sample (seconds) into a cumulative histogram.

    Prometheus has no histograms without a client library, so this keeps the
    smallest thing that behaves like one: a fixed bucket ladder, a running sum
    and a count. Fixed buckets also cap the memory: the ladder is the same for
    every label set, so the series count cannot grow with traffic.
    """
    with _lock:
        slot = _hist.setdefault(name, {}).get(labels)
        if slot is None:
            slot = {"buckets": [0] * len(BUCKETS), "sum": 0.0, "count": 0}
            _hist[name][labels] = slot
        slot["sum"] += float(value)
        slot["count"] += 1
        for index, bound in enumerate(BUCKETS):
            if value <= bound:
                slot["buckets"][index] += 1


def _escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def gauge(name: str, value: float) -> None:
    with _lock:
        _gauges[name] = float(value)


def uptime() -> float:
    return time.time() - _started


def render(extra_gauges: Dict[str, float] | None = None) -> str:
    """Exposition text. Stable ordering so diffs stay readable."""
    lines: list[str] = []
    lines.append("# HELP sandbox_manager_up 1 while the manager serves requests")
    lines.append("# TYPE sandbox_manager_up gauge")
    lines.append("sandbox_manager_up 1")
    lines.append("# HELP sandbox_manager_uptime_seconds Seconds since the process started")
    lines.append("# TYPE sandbox_manager_uptime_seconds gauge")
    lines.append(f"sandbox_manager_uptime_seconds {uptime():.0f}")

    with _lock:
        items = sorted(_counters.items())
        gauges = dict(_gauges)
    gauges.update(extra_gauges or {})

    # Group counters by metric name so each family gets one TYPE line.
    by_name: dict[str, list[tuple[str, int]]] = {}
    for (name, labels), value in items:
        by_name.setdefault(name, []).append((labels, value))
    for name, entries in sorted(by_name.items()):
        help_text = _HELP.get(name, name.replace("_", " "))
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} counter")
        for labels, value in entries:
            suffix = "{" + labels + "}" if labels else ""
            lines.append(f"{name}{suffix} {value}")

    for name, value in sorted(gauges.items()):
        lines.append(f"# HELP {name} {_HELP.get(name, name.replace('_', ' '))}")
        lines.append(f"# TYPE {name} gauge")
        lines.append(f"{name} {value:g}")

    with _lock:
        hist = {name: {labels: dict(slot) for labels, slot in sets.items()}
                for name, sets in _hist.items()}
    for name in sorted(hist):
        lines.append(f"# HELP {name} {_HELP.get(name, name.replace('_', ' '))}")
        lines.append(f"# TYPE {name} histogram")
        for labels in sorted(hist[name]):
            slot = hist[name][labels]
            for index, bound in enumerate(BUCKETS):
                merged = f'{labels},le="{bound:g}"' if labels else f'le="{bound:g}"'
                lines.append(f"{name}_bucket{{{merged}}} {slot['buckets'][index]}")
            merged = f'{labels},le="+Inf"' if labels else 'le="+Inf"'
            lines.append(f"{name}_bucket{{{merged}}} {slot['count']}")
            suffix = "{" + labels + "}" if labels else ""
            lines.append(f"{name}_sum{suffix} {slot['sum']:.6f}")
            lines.append(f"{name}_count{suffix} {slot['count']}")

    return "\n".join(lines) + "\n"


_HELP = {
    "sandbox_manager_requests_total": "HTTP requests handled, by method and status class",
    "sandbox_manager_auth_failures_total": "Requests rejected for a bad or missing API key",
    "sandbox_manager_sandboxes_created_total": "Sandboxes created since the process started",
    "sandbox_manager_sandboxes_deleted_total": "Sandboxes destroyed since the process started",
    "sandbox_manager_exec_total": "Shell commands executed through the API",
    "sandbox_manager_snapshots_total": "Snapshots taken",
    "sandbox_manager_terminal_sessions_total": "Browser terminal sessions opened",
    "sandbox_manager_sandboxes": "Sandboxes currently recorded",
    "sandbox_manager_sandboxes_running": "Sandboxes currently running",
    "sandbox_manager_sandboxes_paused": "Sandboxes currently paused by a freeze",
    "sandbox_manager_snapshots_stored": "Snapshot archives recorded in the database",
    "sandbox_manager_snapshots_bytes": "Total size of the recorded snapshot archives",
    "sandbox_manager_snapshots_without_digest": "Snapshots stored before digests were recorded",
    "sandbox_manager_jobs_pending": "Jobs waiting for a worker",
    "sandbox_manager_jobs_inflight": "Jobs currently running",
    "sandbox_manager_jobs_failed": "Jobs that ended in failure",
    "sandbox_manager_drift_missing": "Sandbox rows whose container no longer exists",
    "sandbox_manager_drift_orphan_containers": "Managed containers with no database row",
    "sandbox_manager_drift_orphan_volumes": "Managed volumes owned by a gone sandbox",
    "sandbox_manager_request_seconds": "Wall time spent serving a request, by path family",
}


def snapshot_gauges(total: int, running: int) -> str:
    if not config.METRICS_ENABLED:
        return ""
    return render({"sandbox_manager_sandboxes": total, "sandbox_manager_sandboxes_running": running})
