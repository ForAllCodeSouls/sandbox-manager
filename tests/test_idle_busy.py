#!/usr/bin/env python3
"""The idle sweep must not stop a container that is in the middle of work.

    python3 tests/test_idle_busy.py

`exec_command` writes `last_activity` once, *before* the command starts, and a
snapshot copy never writes it at all. Anything running longer than
IDLE_SECONDS therefore looked idle to `_idle_sweep`: the sweep stopped the
container under a 40-minute build and the caller got exit code 137 with no
explanation. This file reproduces exactly that with a blocked exec stream.

The engine half needs a host that can create the fake engine's symlinks
(Linux, or Windows with Developer Mode). On a Windows box without that
privilege only the bookkeeping half runs, and says so.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, PASSED, build_engine, check  # noqa: E402
from app import config, sandbox  # noqa: E402
from app.main import app  # noqa: E402

MANAGER = sandbox.manager


def logic_checks() -> None:
    """Pure bookkeeping: no docker, no engine, runs anywhere."""
    MANAGER._busy_mark("ghost", 600)
    check("a mark says busy", MANAGER._is_busy("ghost") is True)
    check("a spent mark says idle", MANAGER._is_busy("ghost", now=time.time() + 601) is False)
    check("...and drops its row", "ghost" not in MANAGER._busy_until, str(MANAGER._busy_until))

    MANAGER._busy_mark("ghost", 600)
    MANAGER._busy_mark("ghost", 5)
    check("a shorter mark cannot shorten a longer one",
          MANAGER._is_busy("ghost", now=time.time() + 300) is True, str(MANAGER._busy_until))
    MANAGER._busy_mark("ghost", 900)
    check("a longer mark extends the deadline",
          MANAGER._is_busy("ghost", now=time.time() + 800) is True, str(MANAGER._busy_until))

    MANAGER._busy_release("ghost")
    check("release clears the row", "ghost" not in MANAGER._busy_until, str(MANAGER._busy_until))
    check("...and it reads idle", MANAGER._is_busy("ghost") is False)
    MANAGER._busy_release("ghost")
    check("releasing twice is harmless", "ghost" not in MANAGER._busy_until)

    MANAGER._forget_sandbox("never-existed")
    check("forgetting an unknown id is harmless", "never-existed" not in MANAGER._busy_until)

    MANAGER._busy_mark("gone", 600)
    MANAGER._forget_sandbox("gone")
    check("forgetting a sandbox drops its busy row", "gone" not in MANAGER._busy_until,
          str(MANAGER._busy_until))
    check("...and its meta row too", "gone" not in MANAGER._busy_meta,
          str(MANAGER._busy_meta))

    # --------------------------------------------- what it is busy with (1.9.19)
    started = time.time()
    MANAGER._busy_mark("meta", 600, "snapshot")
    info = MANAGER._busy_value("meta")
    check("busy_value names the kind", info.get("kind") == "snapshot", str(info))
    check("...and stamps when it started",
          isinstance(info.get("since"), float) and started - 1 <= info["since"] <= time.time(),
          str(info))
    MANAGER._busy_mark("meta", 60)  # a second, shorter call on the same box
    again = MANAGER._busy_value("meta")
    check("a second call does not restart the clock", again.get("since") == info.get("since"),
          f"{again} vs {info}")
    check("...nor rename the first kind", again.get("kind") == "snapshot", str(again))
    MANAGER._busy_release("meta")
    check("release leaves no meta behind", MANAGER._busy_value("meta") == {})
    check("an idle sandbox has empty busy_value", MANAGER._busy_value("ghost") == {})
    MANAGER._busy_mark("spent", 5)
    MANAGER._busy_until["spent"] = time.time() - 1
    check("a spent mark reports nothing at all", MANAGER._busy_value("spent") == {})
    check("...and takes its meta row with it", "spent" not in MANAGER._busy_meta,
          str(MANAGER._busy_meta))


def engine_checks(api: TestClient) -> None:
    def create(name: str) -> str:
        response = api.post("/api/sandboxes", headers=AUTH,
                            json={"name": name, "ttl_seconds": 3600})
        assert response.status_code in (200, 201), response.text
        return response.json()["id"]

    def age_out(sid: str) -> None:
        """Pretend nobody touched the sandbox for longer than IDLE_SECONDS."""
        MANAGER.store.touch_activity(sid, int(time.time()) - config.IDLE_SECONDS - 120)

    def status(sid: str) -> str:
        return MANAGER._container(MANAGER._must_get(sid)).status

    # ---------------------------------------------------------------- baseline
    victim = create("busy-baseline")
    age_out(victim)
    check("an idle sandbox really is stopped by the sweep", MANAGER._idle_sweep() == 1)
    check("...and it is stopped, not just counted", status(victim) == "exited", status(victim))
    check("...and the row remembers when", bool(MANAGER._must_get(victim)["idle_stopped_at"]))

    # ------------------------------------------------------------ marked busy
    busy = create("busy-marked")
    age_out(busy)
    MANAGER._busy_mark(busy, 60)
    check("a marked sandbox survives the sweep", MANAGER._idle_sweep() == 0)
    check("...container still running", status(busy) == "running", status(busy))
    check("...and no idle timestamp was written", not MANAGER._must_get(busy)["idle_stopped_at"])

    MANAGER._busy_release(busy)
    check("releasing the mark lets the sweep do its job again", MANAGER._idle_sweep() == 1)
    check("...the container is stopped now", status(busy) == "exited", status(busy))

    # --------------------------------------------------------- real long exec
    slow = create("busy-exec")
    age_out(slow)
    gate = threading.Event()
    handle: dict[str, object] = {}

    def run() -> None:
        try:
            handle["result"] = MANAGER.exec_command(slow, "echo hello", 600, None)
        except Exception as exc:  # noqa: BLE001 - surfaced through the assert below
            handle["error"] = exc

    api_obj = MANAGER.client.api
    original = api_obj.exec_start

    def blocking_start(exec_id, **kwargs):
        stream = original(exec_id, **kwargs)
        gate.wait(20)
        return stream

    api_obj.exec_start = blocking_start  # type: ignore[method-assign]
    thread = threading.Thread(target=run, daemon=True)
    try:
        thread.start()
        deadline = time.time() + 10
        while not MANAGER._is_busy(slow) and time.time() < deadline:
            time.sleep(0.02)
        check("a running exec marks the sandbox busy", MANAGER._is_busy(slow) is True)

        # The chip on the card reads this field. It must be true *while* the call
        # is running, from a plain list read the console already polls.
        listed = {row["id"]: row for row in api.get("/api/sandboxes", headers=AUTH).json()}
        check("the list carries `busy` for the working sandbox",
              listed[slow].get("busy") is True, str(listed[slow].get("busy")))
        check("...and `false` for the ones that are not",
              all(row.get("busy") is False for sid, row in listed.items()
                  if sid != slow and row.get("status") != "exited"),
              str({k: v.get("busy") for k, v in listed.items()}))
        single = api.get(f"/api/sandboxes/{slow}", headers=AUTH).json()
        check("the single read agrees", single.get("busy") is True, str(single.get("busy")))
        # 1.9.19: the chip wants to say how long. Kind + start must ride along.
        check("the row says what it is busy with",
              listed[slow].get("busy_kind") == "exec", str(listed[slow].get("busy_kind")))
        check("...and since when",
              isinstance(listed[slow].get("busy_since"), float),
              str(listed[slow].get("busy_since")))
        check("an idle row carries nulls, not zeros",
              single.get("busy_kind") is not None and
              all(row.get("busy_since") is None for sid, row in listed.items() if sid != slow))

        check("the sweep leaves the executing sandbox alone", MANAGER._idle_sweep() == 0)
        check("...its container is untouched", status(slow) == "running", status(slow))
    finally:
        gate.set()
        thread.join(20)
        api_obj.exec_start = original  # type: ignore[method-assign]

    check("the exec came back alive", "result" in handle, repr(handle.get("error"))[:160])
    result = handle.get("result") or {}
    check("...with the command's own exit code", result.get("exit_code") == 0, str(result))
    check("...and its stdout intact", "hello" in str(result.get("stdout", "")), str(result)[:120])
    check("a finished exec releases its mark", MANAGER._is_busy(slow) is False)
    check("...and the table is empty again", slow not in MANAGER._busy_until,
          str(MANAGER._busy_until))
    after = api.get(f"/api/sandboxes/{slow}", headers=AUTH).json()
    check("...and the API stops saying busy", after.get("busy") is False, str(after.get("busy")))
    check("...with no leftover kind/since",
          after.get("busy_kind") is None and after.get("busy_since") is None, str(after))

    # ------------------------------------------- what one sweep costs (1.9.20)
    # The SSH probe is a real exec inside the container. It used to run for every
    # sandbox with a port *before* the free age check, so the sweep's own cost
    # grew with the number of *active* sandboxes — the ones it would never touch.
    fresh = [create(f"cost-fresh-{i}") for i in range(3)]
    aged = create("cost-aged")
    age_out(aged)
    probes: list[str] = []
    real_probe = MANAGER._has_ssh_session

    def counting_probe(record: dict) -> bool:
        probes.append(record["id"])
        return real_probe(record)

    MANAGER._has_ssh_session = counting_probe  # type: ignore[method-assign]
    try:
        stopped = MANAGER._idle_sweep()
    finally:
        MANAGER._has_ssh_session = real_probe  # type: ignore[method-assign]
    if not any(MANAGER._must_get(sid).get("ssh_port") for sid in fresh + [aged]):
        print("skipped cost assertions: ssh is not enabled here")
    else:
        check("a sweep never probes a sandbox it is not about to stop",
              [p for p in probes if p in fresh] == [], str(probes))
        check("...but it does probe the one that is already past the threshold",
              aged in probes, str(probes))
        check("...and then stops it",
              MANAGER._must_get(aged).get("idle_stopped_at") is not None, str(stopped))
        print(f"  probes this sweep: {len(probes)} for {len(fresh) + 1} sandboxes")

    # ------------------------------------------------------------- teardown
    MANAGER._busy_mark(slow, 600)
    check("deleting a busy sandbox succeeds",
          api.delete(f"/api/sandboxes/{slow}", headers=AUTH).status_code == 204)
    check("a deleted sandbox leaves no busy row", slow not in MANAGER._busy_until,
          str(MANAGER._busy_until))


def main() -> None:
    logic_checks()
    build_engine()
    api = TestClient(app)
    if not config.IDLE_STOP or config.IDLE_SECONDS <= 0:
        print("idle stop is disabled in this config, engine half not applicable")
        print(f"\n{len(PASSED)} checks passed")
        return
    try:
        engine_checks(api)
    except OSError as exc:
        if "1314" not in str(exc):
            raise
        print("skipped engine half: this host cannot create symlinks (WinError 1314)")
    print(f"\n{len(PASSED)} checks passed")


if __name__ == "__main__":
    main()
