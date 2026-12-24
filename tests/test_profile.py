"""The sizing hint: peaks go up, samples are bounded, recommendations are pure.

`app/profile.py` exists because every sandbox was created with whatever number
the caller typed and nobody ever looked back. The numbers needed to answer "too
big or too small?" were already flowing through `stats()` — this module just
remembers them, in RAM, for a while.

What this file pins down:

* peaks are maxima (a quiet minute cannot erase the spike), but `*_requested`
  follows the latest observation;
* the table is bounded (256) and evicts by last activity, and dead sandboxes are
  dropped on the next poll;
* `recommend()` is pure: no clock unless passed, defaults when there is nothing
  to go on, docker-spelled memory, cpu rounded to a value the create dialog can
  actually accept, TTL only extrapolated when the window is long enough;
* `poll()` profiles exactly one sandbox per call and survives a broken engine.

Run: python3 tests/test_profile.py     (prints "N checks passed")
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config, profile  # noqa: E402

CHECKS = 0
FAILED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global CHECKS, FAILED
    CHECKS += 1
    if not ok:
        FAILED += 1
        print(f"FAIL  {name}  {detail}")


def stats(cpu: float, mem_mib: float, pids: int = 4, cpus=None, memory=None) -> dict:
    return {
        "cpu_percent": cpu,
        "memory_bytes": int(mem_mib * 1024 * 1024),
        "pids": pids,
        "cpus_requested": cpus,
        "memory_requested": memory,
    }


# --- peaks ------------------------------------------------------------------
def test_peaks() -> None:
    profile.reset()
    profile.observe("a", stats(10, 100), now=1000)
    profile.observe("a", stats(90, 50), now=1010)
    entry = profile.peaks("a")
    check("cpu peak remembers the max, not the last", entry["cpu_peak_percent"] == 90.0, entry)
    check("memory peak remembers the max, not the last",
          entry["memory_peak_bytes"] == 100 * 1024 * 1024, entry)
    check("samples counts every observation", entry["samples"] == 2, entry)
    check("first_seen is the first stamp", entry["first_seen"] == 1000.0, entry)
    check("last_seen follows the newest stamp", entry["last_seen"] == 1010.0, entry)

    profile.observe("a", stats(10, 10, cpus=2.0, memory="2g"), now=1020)
    entry = profile.peaks("a")
    check("requested cpus follow the latest observation", entry["cpus_requested"] == 2.0, entry)
    check("requested memory follows the latest observation",
          entry["memory_requested"] == "2g", entry)

    check("peaks() returns a copy, not the live dict",
          profile.peaks("a") is not profile.peaks("a"))
    check("an unknown sandbox has no peaks", profile.peaks("nope") is None)
    check("garbage observations are ignored", profile.observe("b", {"cpu_percent": "x"}) is None)
    check("a None payload is ignored", profile.observe("b", None) is None)
    check("observe ignores an empty sid", profile.observe("", stats(1, 1)) is None)


def test_bounded() -> None:
    profile.reset()
    original = profile.MAX_ENTRIES
    profile.MAX_ENTRIES = 3
    try:
        for i in range(5):
            profile.observe(f"s{i}", stats(i, i), now=1000 + i)
        snap = profile.snapshot()
        check("the table never grows past its cap", snap["count"] == 3, snap["count"])
        check("eviction drops the least recently seen", profile.peaks("s0") is None)
        check("eviction keeps the newest", profile.peaks("s4") is not None)
        check("snapshot reports capacity", snap["capacity"] == 3, snap["capacity"])
        check("snapshot is newest-activity-first",
              [r["id"] for r in snap["items"]] == ["s4", "s3", "s2"],
              [r["id"] for r in snap["items"]])
    finally:
        profile.MAX_ENTRIES = original

    profile.reset()
    profile.observe("a", stats(1, 1))
    profile.forget("a")
    check("forget drops one sandbox", profile.peaks("a") is None)


def test_poll() -> None:
    """One sandbox per call, least recently seen first, dead ones pruned."""
    profile.reset()

    class Store:
        def __init__(self, ids):
            self.ids = ids

        def list(self):
            return [{"id": i} for i in self.ids]

    class Manager:
        def __init__(self, ids, fail=()):
            self.store = Store(ids)
            self.calls = []
            self._fail = set(fail)

        def stats(self, sid):
            self.calls.append(sid)
            if sid in self._fail:
                raise RuntimeError("engine said no")
            return stats(5, 8)

    mgr = Manager(["a", "b", "c"])
    first = profile.poll(mgr)
    check("poll profiles exactly one sandbox", len(mgr.calls) == 1, mgr.calls)
    check("the first poll picks a sandbox", first in {"a", "b", "c"}, first)
    second = profile.poll(mgr)
    check("the second poll is a different sandbox", second != first, (first, second))
    profile.poll(mgr)
    check("round-robin covers everything before repeating",
          sorted(mgr.calls[:3]) == ["a", "b", "c"], mgr.calls)

    profile.reset()
    dead = Manager([], fail=())
    check("poll with no sandboxes returns None", profile.poll(dead) is None)
    check("poll with no sandboxes makes no stats call", dead.calls == [], dead.calls)

    broken = Manager(["x"], fail={"x"})
    check("poll survives a failing stats call", profile.poll(broken) is None)
    check("a failing sandbox leaves no half entry", profile.peaks("x") is None)

    class NoStore:
        @property
        def store(self):
            raise RuntimeError("db gone")

    check("poll survives a broken store", profile.poll(NoStore()) is None)

    # A sandbox that is gone from the store must not keep its entry forever.
    profile.reset()
    profile.observe("ghost", stats(1, 1))
    profile.poll(Manager(["alive"]))
    check("poll prunes sandboxes that no longer exist", profile.peaks("ghost") is None)


# --- recommendations --------------------------------------------------------
def test_recommend_empty() -> None:
    out = profile.recommend(None)
    check("no data -> source=default", out["source"] == "default", out)
    check("no data -> confidence none", out["confidence"] == "none", out)
    check("no data -> the configured defaults",
          out["recommended"] == {"cpus": config.DEFAULT_CPUS,
                                 "memory": config.DEFAULT_MEMORY,
                                 "ttl": config.DEFAULT_TTL}, out["recommended"])
    check("no data -> a human reason", bool(out["notes"]), out["notes"])
    # The console needs the threshold to say "再采 2 次"; hard-coding 3 in the JS
    # would silently lie the day MIN_SAMPLES moves.
    check("every answer carries the sample threshold", out["min_samples"] == profile.MIN_SAMPLES, out)


def test_recommend_too_few_samples() -> None:
    profile.reset()
    profile.observe("a", stats(50, 900), now=1000)
    out = profile.recommend(profile.peaks("a"), default_cpus=1.0, default_memory="1g",
                            default_ttl=1800)
    check("one sample is not a measurement", out["source"] == "default", out)
    check("one sample -> low confidence", out["confidence"] == "low", out)
    check("one sample -> still reports the peak it saw",
          out["peaks"]["memory_mib"] == 900.0, out["peaks"])
    check("one sample -> default TTL", out["recommended"]["ttl"] == 1800, out["recommended"])
    check("too-few branch also carries the threshold",
          out["min_samples"] == profile.MIN_SAMPLES, out)


def test_recommend_measured() -> None:
    entry = {
        "id": "a", "samples": 30, "first_seen": 1000.0, "last_seen": 2200.0,
        "cpu_peak_percent": 210.0, "memory_peak_bytes": 700 * 1024 * 1024,
        "pids_peak": 30, "cpus_requested": 4.0, "memory_requested": "4g",
    }
    out = profile.recommend(entry, default_cpus=1.0, default_memory="1g", default_ttl=3600)
    check("measured -> source=measured", out["source"] == "measured", out)
    check("measured branch carries the threshold too",
          out["min_samples"] == profile.MIN_SAMPLES, out)
    check("measured -> high confidence at 30 samples / 1200s",
          out["confidence"] == "high", out)
    # 700 MiB * 1.5 = 1050 MiB -> next step 1536
    check("memory gets 1.5x headroom and rounds up to a step",
          out["recommended"]["memory"] == "1536m", out["recommended"])
    # 210% = 2.1 cores * 1.25 = 2.63 -> next step 3.0
    check("cpu gets 1.25x headroom and rounds up to a step",
          out["recommended"]["cpus"] == 3.0, out["recommended"])
    check("peaks report cores as well as percent",
          out["peaks"]["cpus"] == 2.1, out["peaks"])
    # 1200s lived * 1.5 = 1800s -> already on the 900s grid
    check("ttl extrapolates from the observed window",
          out["recommended"]["ttl"] == 1800, out["recommended"])
    check("shrinking the current cpus is mentioned, not enforced",
          any("4" in n for n in out["notes"]), out["notes"])


def test_recommend_steps() -> None:
    base = {"id": "a", "samples": 20, "first_seen": 0.0, "last_seen": 0.0,
            "cpu_peak_percent": 0.0, "memory_peak_bytes": 0, "pids_peak": 0,
            "cpus_requested": None, "memory_requested": None}
    check("whole GiB is spelled like docker", profile.format_memory(1024) == "1g")
    check("fractions of a GiB use m", profile.format_memory(512) == "512m")
    check("0-level peak still asks for the smallest step",
          profile.recommend(dict(base), default_cpus=1.0, default_memory="1g",
                            default_ttl=600)["recommended"]["memory"] == "256m")

    tiny = dict(base, cpu_peak_percent=3.0, memory_peak_bytes=10 * 1024 * 1024)
    out = profile.recommend(tiny, default_cpus=1.0, default_memory="1g", default_ttl=600)
    check("a tiny workload is offered the floor, not 0",
          out["recommended"]["cpus"] == 0.5 and out["recommended"]["memory"] == "256m",
          out["recommended"])

    huge = dict(base, cpu_peak_percent=900.0, memory_peak_bytes=30 * 1024 ** 3)
    out = profile.recommend(huge, default_cpus=1.0, default_memory="1g", default_ttl=600)
    check("an absurd peak is clamped to the largest step",
          out["recommended"]["cpus"] == 4.0 and out["recommended"]["memory"] == "8g",
          out["recommended"])

    longrun = dict(base, first_seen=0.0, last_seen=10 * 86400.0, cpu_peak_percent=80.0)
    out = profile.recommend(longrun, default_cpus=1.0, default_memory="1g", default_ttl=600)
    check("ttl never exceeds SANDBOX_MAX_TTL",
          out["recommended"]["ttl"] == int(config.MAX_TTL), out["recommended"])

    short = dict(base, first_seen=0.0, last_seen=120.0, cpu_peak_percent=80.0)
    out = profile.recommend(short, default_cpus=1.0, default_memory="1g", default_ttl=1200)
    check("a short window keeps the default ttl and says why",
          out["recommended"]["ttl"] == 1200 and any("观测窗口" in n for n in out["notes"]),
          (out["recommended"], out["notes"]))

    low = dict(base, samples=8, first_seen=0.0, last_seen=300.0, cpu_peak_percent=50.0)
    out = profile.recommend(low)
    check("8 samples is medium, not high", out["confidence"] == "medium", out)


def main() -> int:
    test_peaks()
    test_bounded()
    test_poll()
    test_recommend_empty()
    test_recommend_too_few_samples()
    test_recommend_measured()
    test_recommend_steps()
    print(f"{CHECKS} checks passed" if not FAILED else f"{FAILED} FAILED of {CHECKS}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
