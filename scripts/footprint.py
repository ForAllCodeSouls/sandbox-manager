"""What does this build actually cost? Wheel bytes and startup memory, measured.

Two numbers matter for a manager that is supposed to sit quietly next to docker:
how many megabytes of wheels it drags around, and how much RSS a fresh process
takes before it has served anything. Both are easy to regress by adding a
convenient dependency, so this script pins them down and the numbers in
`docs/FOOTPRINT.md` come from running it.

Standard library only, no imports of the app in this process (a clean baseline
needs an honest one). Usage:

    python scripts/footprint.py            # human table
    python scripts/footprint.py --json     # machine readable
    python scripts/footprint.py --top 20   # longer package list

Exit code is 1 when the process failed to start, so CI can gate on it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

try:  # POSIX only; Windows reports the memory columns as n/a
    import resource
except ImportError:  # pragma: no cover - exercised on every Windows run
    resource = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
OPTIONAL = ("cryptography", "uvloop", "httptools", "yaml", "uvicorn", "docker")

PROBE = """
import sys, time
t0 = time.perf_counter()
import app.main  # noqa: F401
elapsed = time.perf_counter() - t0
lazy = [m for m in %r if m in sys.modules]
print("%%.3f|%%d|%%s" %% (elapsed, len(sys.modules), ",".join(lazy)))
""" % (OPTIONAL,)


def site_packages() -> Path:
    """The directory pip installed into, whichever interpreter runs this."""
    import sysconfig

    return Path(sysconfig.get_paths()["purelib"])


def du(path: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.stat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return total


def packages(root: Path) -> list[tuple[str, int]]:
    rows: list[tuple[str, int]] = []
    if not root.is_dir():
        return rows
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name in {"__pycache__"}:
            continue
        rows.append((entry.name, du(entry)))
    rows.sort(key=lambda row: row[1], reverse=True)
    return rows


def child_peak_rss(command: list[str], env: dict) -> tuple[int, float, str, str]:
    """(peak KB, seconds, stdout, stderr) for one child process."""
    if resource is None:
        before = after = 0
    else:
        before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    started = time.perf_counter()
    proc = subprocess.run(
        command, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120
    )
    elapsed = time.perf_counter() - started
    if resource is None:
        return 0, elapsed, proc.stdout.strip(), proc.stderr.strip()
    after = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    # ru_maxrss is a high-water mark across *all* children, so this is a lower
    # bound for this one process and an upper bound for the whole run. Good
    # enough for "did adding a wheel cost me 10 MB".
    return max(after - before, 0), elapsed, proc.stdout.strip(), proc.stderr.strip()


def mb(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"


def main() -> int:
    as_json = "--json" in sys.argv
    top = 12
    if "--top" in sys.argv:
        top = int(sys.argv[sys.argv.index("--top") + 1])

    root = site_packages()
    rows = packages(root)
    wheels = sum(size for _name, size in rows)

    env = dict(os.environ)
    env["SANDBOX_API_KEY"] = env.get("SANDBOX_API_KEY", "footprint-probe")
    env["PYTHONPATH"] = str(ROOT)
    env.pop("SANDBOX_SECRET_KEY", None)

    peak_kb, seconds, out, err = child_peak_rss([sys.executable, "-c", PROBE], env)
    if not out:
        print("probe failed:", err or "(no output)", file=sys.stderr)
        return 1
    import_s, modules, lazy = out.split("|")
    lazy_loaded = [name for name in lazy.split(",") if name]

    report = {
        "interpreter": sys.version.split()[0],
        "site_packages": str(root),
        "wheels_bytes": wheels,
        "wheels_mb": round(wheels / 1024 / 1024, 1),
        "packages": [{"name": n, "mb": round(s / 1024 / 1024, 1)} for n, s in rows[:top]],
        "import_seconds": float(import_s),
        "startup_peak_rss_mb": round(peak_kb / 1024, 1),
        "wall_seconds": round(seconds, 2),
        "modules_loaded": int(modules),
        "heavy_modules_at_startup": lazy_loaded,
    }

    if as_json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"python            {report['interpreter']}")
    print(f"site-packages     {report['site_packages']}")
    print(f"wheels on disk    {mb(wheels)}")
    print(f"import app.main   {report['import_seconds'] * 1000:.0f} ms, {modules} modules")
    print(f"startup peak RSS  {report['startup_peak_rss_mb']} MB (peak of a fresh process)")
    print()
    print("heaviest packages:")
    for name, size in rows[:top]:
        print(f"  {mb(size):>9}  {name}")
    print()
    if lazy_loaded:
        print(f"loaded at startup: {', '.join(lazy_loaded)}")
        print("  (anything listed here is paid by every process, used or not)")
    else:
        print("loaded at startup: none of the optional heavy modules")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
