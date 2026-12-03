#!/usr/bin/env python3
"""Shared bootstrap for the fake-engine end-to-end suite.

The suite is still a single script on purpose: `python3 tests/test_e2e.py`
must work on a bare box with no docker daemon. This module only holds what a
future test module would also need — the temp dir, the fake engine wiring and
the check() reporter.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

TMP = Path(tempfile.mkdtemp(prefix="sandbox-test-"))
os.environ.setdefault("SANDBOX_API_KEY", "test-key")
os.environ["SANDBOX_DB_PATH"] = str(TMP / "sandbox.db")
os.environ["SANDBOX_SSH_HOST"] = "127.0.0.1"

from app import config  # noqa: E402
from app.store import Store  # noqa: E402

AUTH = {"Authorization": f"Bearer {config.API_KEY}"}
PASSED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        print(f"FAIL  {name}  {detail}")
        raise SystemExit(1)
    PASSED.append(name)
    print(f"ok    {name}" + (f"  ({detail})" if detail else ""))


def build_engine():
    """Point the manager at a fresh fake docker engine and start it."""
    from tests.fake_docker import FakeDockerClient
    from app import sandbox

    engine = FakeDockerClient(TMP / "engine", image=config.IMAGE)
    sandbox.manager._client = engine
    sandbox.manager._store = Store(str(TMP / "sandbox.db"))
    sandbox.manager.startup()
    return engine
