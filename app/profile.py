"""Per-sandbox usage peaks, kept in RAM, so a rebuild can be sized from evidence.

Why this exists: the console happily lets you pick 1 CPU / 1 GiB for everything,
and nobody ever looks back at what the workload actually used. The numbers are
already flowing through `GET /api/sandboxes/{id}/stats`; this module just
remembers the peaks for a while and turns them into a suggestion.

Deliberate limits, because this is a helper and not a subsystem:

* **RAM only, nothing in sqlite.** A peak is worth something for the lifetime of
  the process, and writing a row per sample would be a much bigger change than
  the problem deserves. A restart empties the table; the recommendation then
  falls back to the configured defaults, which is exactly what a cold manager
  should say.
* **One bounded dict, 256 sandboxes.** Each entry is 8 numbers (~200 bytes), so
  the whole table is ~50 KB worst case. `observe` evicts the least recently seen
  sandbox when it is full.
* **No sampler of its own.** `history.sample()` calls `poll()` once per tick and
  profiles *one* running sandbox (round-robin, least recently seen first), so
  the cost is one `docker stats` per interval no matter how many sandboxes run.
  Console clicks on the stats panel feed the same table, so a watcher makes the
  picture fresher without any extra machinery.
* **Shrinking is not automatic.** `recommend()` never touches an existing
  sandbox; it only answers "if you rebuilt this today, what would I pick".

The pure part (`recommend`) is where the judgement lives and where the tests
mostly point, so the thresholds can be argued with without a docker daemon.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from . import config

log = logging.getLogger(__name__)

# 256 sandboxes * 8 numbers. Eviction is by `last_seen`, so an actively polled
# sandbox can never be pushed out by a crowd of dead ones.
MAX_ENTRIES = 256

# docker-style memory steps. Sizes are MiB. Powers of two up to 4 GiB, then the
# sizes people actually ask for above that.
MEM_STEPS_MIB = (256, 384, 512, 768, 1024, 1536, 2048, 3072, 4096, 6144, 8192)
# CPU steps mirror what the create dialog offers, so a suggestion is always
# something the caller can actually pass back in.
CPU_STEPS = (0.5, 1.0, 2.0, 3.0, 4.0)
# Below this many observations a peak is a rumour, not a measurement.
MIN_SAMPLES = 3
# Headroom: a peak is a point sample, not the maximum that will ever happen.
MEM_HEADROOM = 1.5
CPU_HEADROOM = 1.25
# TTL suggestions are rounded to 15 minutes; below 5 minutes of observed life
# there is nothing to extrapolate from.
TTL_STEP = 900
TTL_MIN_SPAN = 300

_LOCK = threading.Lock()
_PEAKS: dict[str, dict] = {}


def _empty(sid: str) -> dict:
    return {
        "id": sid,
        "samples": 0,
        "first_seen": None,
        "last_seen": None,
        "cpu_peak_percent": 0.0,
        "memory_peak_bytes": 0,
        "pids_peak": 0,
        "cpus_requested": None,
        "memory_requested": None,
    }


def observe(sid: str, stats: Optional[dict], now: Optional[float] = None) -> Optional[dict]:
    """Fold one `stats()` payload into the peak table. Never raises.

    Peaks only ever go up: a quiet minute must not erase the spike that caused
    the OOM. `cpus_requested` / `memory_requested` follow the last observation
    instead, because those describe the sandbox *now*, not a historical max.
    """
    if not sid or not isinstance(stats, dict):
        return None
    stamp = time.time() if now is None else float(now)
    try:
        cpu = float(stats.get("cpu_percent") or 0.0)
        mem = int(stats.get("memory_bytes") or 0)
        pids = int(stats.get("pids") or 0)
    except (TypeError, ValueError):
        return None
    with _LOCK:
        entry = _PEAKS.get(sid)
        if entry is None:
            if len(_PEAKS) >= MAX_ENTRIES:
                oldest = min(_PEAKS.items(), key=lambda kv: kv[1].get("last_seen") or 0.0)
                _PEAKS.pop(oldest[0], None)
            entry = _empty(sid)
            entry["first_seen"] = stamp
            _PEAKS[sid] = entry
        entry["samples"] = int(entry["samples"]) + 1
        entry["last_seen"] = stamp
        entry["cpu_peak_percent"] = round(max(float(entry["cpu_peak_percent"]), cpu), 2)
        entry["memory_peak_bytes"] = max(int(entry["memory_peak_bytes"]), mem)
        entry["pids_peak"] = max(int(entry["pids_peak"]), pids)
        if stats.get("cpus_requested") is not None:
            entry["cpus_requested"] = float(stats["cpus_requested"])
        if stats.get("memory_requested") is not None:
            entry["memory_requested"] = str(stats["memory_requested"])
        return dict(entry)


def peaks(sid: str) -> Optional[dict]:
    with _LOCK:
        entry = _PEAKS.get(sid)
        return dict(entry) if entry else None


def forget(sid: str) -> None:
    with _LOCK:
        _PEAKS.pop(sid, None)


def snapshot() -> dict:
    """The whole table, newest activity first. Bounded by `MAX_ENTRIES`."""
    with _LOCK:
        rows = sorted(_PEAKS.values(), key=lambda e: e.get("last_seen") or 0.0, reverse=True)
        return {"count": len(rows), "capacity": MAX_ENTRIES, "items": [dict(r) for r in rows]}


def reset() -> None:
    """Drop everything; used by tests and by nothing else."""
    with _LOCK:
        _PEAKS.clear()


def poll(manager: Any) -> Optional[str]:
    """Profile one running sandbox: the least recently seen one. Never raises.

    Round-robin on purpose. Profiling all N sandboxes every interval would cost
    N × ~1 s of engine time per tick for a hint; one per tick covers a handful
    of long-lived sandboxes in a couple of minutes and stays free.
    """
    if manager is None:
        return None
    try:
        records = manager.store.list()
    except Exception:  # noqa: BLE001 - a hint is never worth a 500
        log.debug("profile: store unavailable", exc_info=True)
        return None
    live = {r["id"] for r in records}
    with _LOCK:
        for stale in [sid for sid in _PEAKS if sid not in live]:
            _PEAKS.pop(stale, None)
        last_seen = {sid: float(e.get("last_seen") or 0.0) for sid, e in _PEAKS.items()}
    if not records:
        return None
    candidate = min(records, key=lambda r: last_seen.get(r["id"], 0.0))
    try:
        data = manager.stats(candidate["id"])
    except Exception:  # noqa: BLE001 - paused / exited / engine hiccup
        log.debug("profile: stats for %s unavailable", candidate["id"], exc_info=True)
        return None
    observe(candidate["id"], data)
    return candidate["id"]


# ---------------------------------------------------------------- recommend


def _round_up(value: float, steps) -> float:
    for step in steps:
        if value <= step:
            return step
    return steps[-1]


def format_memory(mib: int) -> str:
    """docker's own spelling: whole GiB as `1g`, everything else as `512m`."""
    if mib >= 1024 and mib % 1024 == 0:
        return f"{mib // 1024}g"
    return f"{mib}m"


def recommend(
    entry: Optional[dict],
    *,
    default_cpus: Optional[float] = None,
    default_memory: Optional[str] = None,
    default_ttl: Optional[int] = None,
    now: Optional[float] = None,
) -> dict:
    """Turn peaks into a create-shaped suggestion. Pure; no clock unless asked.

    Returns `source="default"` with a reason when there is nothing to go on, so
    the caller never has to special-case "no data" itself.
    """
    cpus_default = float(config.DEFAULT_CPUS if default_cpus is None else default_cpus)
    memory_default = str(config.DEFAULT_MEMORY if default_memory is None else default_memory)
    ttl_default = int(config.DEFAULT_TTL if default_ttl is None else default_ttl)
    fallback = {
        "cpus": cpus_default,
        "memory": memory_default,
        "ttl": ttl_default,
    }
    if not entry:
        return {
            "source": "default",
            "confidence": "none",
            "sample_count": 0,
            "min_samples": MIN_SAMPLES,
            "span_seconds": 0,
            "recommended": dict(fallback),
            "peaks": None,
            "notes": ["这个沙箱还没有采样，按默认配额给：每次看 stats 或后台巡检都会记一次"],
        }
    samples = int(entry.get("samples") or 0)
    first = entry.get("first_seen")
    last = entry.get("last_seen")
    # `0.0` is a legal stamp (tests use it), so compare against None, not truthiness.
    span = 0
    if first is not None and last is not None:
        span = int(max(0.0, float(last) - float(first)))
    cpu_peak = float(entry.get("cpu_peak_percent") or 0.0)
    mem_peak = int(entry.get("memory_peak_bytes") or 0)
    pids_peak = int(entry.get("pids_peak") or 0)
    peaks_out = {
        "cpu_percent": round(cpu_peak, 2),
        "cpus": round(cpu_peak / 100.0, 3),
        "memory_bytes": mem_peak,
        "memory_mib": round(mem_peak / (1024 * 1024), 1),
        "pids": pids_peak,
    }
    notes: list[str] = []
    if samples < MIN_SAMPLES:
        return {
            "source": "default",
            "confidence": "low",
            "sample_count": samples,
            "min_samples": MIN_SAMPLES,
            "span_seconds": span,
            "recommended": dict(fallback),
            "peaks": peaks_out,
            "notes": [f"只有 {samples} 个样本（至少 {MIN_SAMPLES} 个才敢按实测给），先用默认配额"],
        }

    # memory: 1.5x the peak, rounded up to a docker-friendly step
    mem_target_mib = mem_peak / (1024 * 1024) * MEM_HEADROOM
    mem_mib = int(_round_up(mem_target_mib, MEM_STEPS_MIB))
    if mem_peak == 0:
        mem_mib = MEM_STEPS_MIB[0]
        notes.append("采样期间没用到内存（可能在空转），按最小档给")

    # cpu: 1.25x the peak; 100% == one core
    cpu_target = cpu_peak / 100.0 * CPU_HEADROOM
    cpus = float(_round_up(cpu_target, CPU_STEPS))

    # ttl: extrapolate from how long it actually lived, on a 15-minute grid
    ttl = ttl_default
    if span >= TTL_MIN_SPAN:
        ttl = int(_round_up(span * 1.5, [s * TTL_STEP for s in range(1, 97)]))
        ttl = max(TTL_STEP, min(ttl, int(config.MAX_TTL)))
    else:
        notes.append(f"观测窗口只有 {span}s，TTL 用默认值")

    # Confidence is about sample count and window, and it is what tells the
    # caller whether to trust the numbers or just try them once.
    if samples >= 20 and span >= 600:
        confidence = "high"
    elif samples >= 8:
        confidence = "medium"
    else:
        confidence = "low"
    if confidence != "high":
        notes.append(f"{samples} 个样本 / {span}s 窗口，建议当参考值看")

    recommended = {"cpus": cpus, "memory": format_memory(mem_mib), "ttl": ttl}
    current_cpus = entry.get("cpus_requested")
    current_memory = entry.get("memory_requested")
    if current_cpus is not None and cpus < float(current_cpus):
        notes.append(f"比现在开的 {current_cpus:g} 核松，可以缩；要不要缩自己定")
    if current_memory is not None and current_memory != recommended["memory"]:
        notes.append(f"现在是 {current_memory}，建议 {recommended['memory']}")
    return {
        "source": "measured",
        "confidence": confidence,
        "sample_count": samples,
        "min_samples": MIN_SAMPLES,
        "span_seconds": span,
        "recommended": recommended,
        "peaks": peaks_out,
        "notes": notes,
    }
