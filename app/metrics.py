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


def inc(name: str, labels: str = "", amount: int = 1) -> None:
    with _lock:
        _counters[(name, labels)] = _counters.get((name, labels), 0) + amount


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
}


def snapshot_gauges(total: int, running: int) -> str:
    if not config.METRICS_ENABLED:
        return ""
    return render({"sandbox_manager_sandboxes": total, "sandbox_manager_sandboxes_running": running})
