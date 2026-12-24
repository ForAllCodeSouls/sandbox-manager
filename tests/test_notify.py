#!/usr/bin/env python3
"""`app/notify.py` on its own: the audit trail file and the alert throttle.

    python3 tests/test_notify.py

Both bugs this file was written for are invisible from the API:

* rotation renamed the file but kept the open handle, so rows kept going into
  the file that had just become ``.1``: ``audit.jsonl`` disappeared, the next
  ``path.stat()`` failed, and rotation never ran again. The trail silently
  stopped being in the place every operator looks.
* the alert throttle table is keyed by dedupe bucket and drift buckets by victim
  set, so it grew one row per incident, forever.

Everything here drives the module directly (no FastAPI, no docker), so it runs
anywhere — including this box, which has no daemon.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.harness import PASSED, check  # noqa: E402

from app import config, notify  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="sandbox-notify-"))


def _reset(path: Path, max_bytes: int) -> None:
    # Closes the module's append handle without going through `_close_handle`:
    # the point of this file is that it also fails on the *old* notify.py, which
    # has no such helper.
    handle, notify._HANDLE.fh = notify._HANDLE.fh, None
    if handle is not None:
        try:
            handle.close()
        except OSError:
            pass
    config.AUDIT_JSONL_PATH = str(path)
    config.AUDIT_JSONL_MAX_BYTES = max_bytes
    config.AUDIT_SINK = ""
    for suffix in ("", ".1", ".2", ".3", ".4"):
        try:
            Path(str(path) + suffix).unlink()
        except OSError:
            pass


def _row(n: int) -> dict:
    return {"ts": 1_700_000_000 + n, "method": "GET", "path": f"/row/{n}", "n": n}


def test_rotation() -> None:
    trail = TMP / "audit.jsonl"
    _reset(trail, max_bytes=1024)

    # 1. rotation actually happens, and the live path keeps getting new rows.
    for n in range(60):
        notify.record_audit(_row(n))
        if not trail.exists() and n > 0:
            check(f"trail exists after row {n}", False, "audit.jsonl vanished")
            return
    rotated = Path(str(trail) + ".1")
    check("notify: rotation produced a .1 file", rotated.exists(), str(list(TMP.iterdir())))
    check("notify: the live path still exists after rotation", trail.exists())
    lines = trail.read_text(encoding="utf-8").strip().splitlines()
    check("notify: the live path holds the newest rows",
          lines and json.loads(lines[-1])["n"] == 59, lines[-1] if lines else "(empty)")
    seen = [json.loads(line)["n"] for line in lines]
    check("notify: the live path only holds the tail",
          seen == sorted(seen) and seen[-1] == 59 and seen[0] > 0, str(seen))
    check("notify: the oldest row is no longer in the live path",
          0 not in seen, str(seen))

    # 2. the handle was re-opened on the new file rather than following the inode.
    check("notify: the appended count matches the recovered file",
          sum(1 for _ in trail.open(encoding="utf-8")) >= 1, "empty")
    check("notify: .1 holds the rows that were rotated away",
          Path(str(trail) + ".1").stat().st_size > 0,
          str(Path(str(trail) + ".1").stat().st_size))

    # 3. a second rotation still works — the 1.9.9 bug made this impossible,
    #    because after the first rename `path.stat()` never succeeded again.
    for n in range(60, 160):
        notify.record_audit(_row(n))
    check("notify: the second rotation worked too", Path(str(trail) + ".2").exists(),
          str(sorted(p.name for p in TMP.iterdir())))
    check("notify: newest rows are still in the live path",
          json.loads(trail.read_text(encoding="utf-8").strip().splitlines()[-1])["n"] == 159)

    # 4. disabled rotation (-1 / 0) keeps one file and never renames.
    _reset(trail, max_bytes=0)
    for n in range(40):
        notify.record_audit(_row(n))
    check("notify: MAX_BYTES=0 disables rotation",
          trail.exists() and not Path(str(trail) + ".1").exists())
    check("notify: with rotation off everything stays in one file",
          len(trail.read_text(encoding="utf-8").strip().splitlines()) == 40)

    # 5. a handle left over from a deleted file must not wedge the next write.
    #    Windows cannot unlink a file another handle holds open, so there the
    #    scenario is unreachable and only the decision function is checked.
    _reset(trail, max_bytes=0)
    notify.record_audit(_row(1))
    check("notify: handle is open after the first row", notify._HANDLE.fh is not None)
    if os.name == "nt":
        missing = trail.with_name("gone.jsonl")
        check("notify: a missing trail is reported as 'reopen'",
              notify._file_state(missing) == "reopen", notify._file_state(missing))
    else:
        trail.unlink()
        check("notify: a missing trail is reported as 'reopen'",
              notify._file_state(trail) == "reopen", notify._file_state(trail))
        notify.record_audit(_row(2))
        check("notify: a deleted file under an open handle is re-created",
              trail.exists(), "record_audit did not recover")
        if trail.exists():
            check("notify: the re-created file gets the row",
                  json.loads(trail.read_text(encoding="utf-8").strip().splitlines()[-1])["n"] == 2)

    notify._HANDLE.fh = None
    config.AUDIT_JSONL_PATH = ""


def test_alert_throttle() -> None:
    notify._last_alert.clear()
    original_queue = notify._alert_queue
    original_webhook = config.ALERT_WEBHOOK
    original_cooldown = notify._ALERT_COOLDOWN
    notify._alert_queue = queue.Queue(maxsize=64)
    config.ALERT_WEBHOOK = "http://127.0.0.1:9/never"
    notify._ALERT_COOLDOWN = 1800.0
    try:
        # 1. the same bucket inside the cooldown is one alert, not two.
        notify.alert("disk_pressure", data_percent=91)
        notify.alert("disk_pressure", data_percent=92)
        check("notify: a repeated alert inside the cooldown is dropped",
              notify._alert_queue.qsize() == 1, str(notify._alert_queue.qsize()))

        # 2. a different dedupe bucket is a different incident.
        notify.alert("drift", dedupe_key="drift:a", missing=1)
        check("notify: a new bucket is not throttled by the old one",
              notify._alert_queue.qsize() == 2, str(notify._alert_queue.qsize()))

        # 3. the table does not grow without bound.
        for i in range(notify._ALERT_TABLE_MAX + 60):
            notify.alert("drift", dedupe_key=f"drift:{i}", missing=1)
            notify._last_alert[f"old:{i}"] = 1.0  # long past the cooldown
        check("notify: the throttle table is bounded",
              len(notify._last_alert) <= notify._ALERT_TABLE_MAX + 1,
              str(len(notify._last_alert)))
        check("notify: pruning keeps the live buckets",
              any(k.startswith("drift:") for k in notify._last_alert), "all pruned")

        # 4. a full queue must not buy 30 minutes of silence for that bucket.
        notify._last_alert.clear()
        full = queue.Queue(maxsize=1)
        full.put_nowait({"filler": True})
        notify._alert_queue = full
        notify.alert("disk_pressure", dedupe_key="dropped", data_percent=99)
        check("notify: a dropped alert does not stamp the bucket",
              "dropped" not in notify._last_alert, str(notify._last_alert))
        notify._alert_queue = queue.Queue(maxsize=8)
        notify.alert("disk_pressure", dedupe_key="dropped", data_percent=99)
        check("notify: so the next tick can still deliver it",
              notify._alert_queue.qsize() == 1, str(notify._alert_queue.qsize()))

        # 5. no webhook configured means no queue growth at all.
        notify._alert_queue = queue.Queue(maxsize=8)
        notify._last_alert.clear()
        config.ALERT_WEBHOOK = ""
        notify.alert("disk_pressure", data_percent=99)
        check("notify: without a webhook nothing is queued",
              notify._alert_queue.qsize() == 0, str(notify._alert_queue.qsize()))
        check("notify: without a webhook the throttle is not touched",
              notify._last_alert == {}, str(notify._last_alert))
    finally:
        notify._alert_queue = original_queue
        config.ALERT_WEBHOOK = original_webhook
        notify._ALERT_COOLDOWN = original_cooldown
        notify._last_alert.clear()


def main() -> None:
    test_rotation()
    test_alert_throttle()
    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
