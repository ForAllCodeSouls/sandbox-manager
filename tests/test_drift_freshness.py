#!/usr/bin/env python3
"""A drift reading is only worth as much as its age (1.9.26).

    python3 tests/test_drift_freshness.py

The counts (`missing`, `orphan_*`) say "clean". They do not say *when* anyone
looked. A GC loop stuck behind a 40-minute image pull leaves a reading from
before lunch on the panel, and "一致 · 看护 3 个沙箱" from 40 minutes ago looks
exactly like one measured a second ago.

So the summary's `checked_at` becomes a number three readers can share: the
console line, `/api/maintenance`, and `/metrics`. This file pins the arithmetic
(never negative, absent when there is no reading) and the fact that all three
report the same age.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from tests.harness import AUTH, build_engine, check  # noqa: E402
from app.main import app  # noqa: E402
from app import sandbox  # noqa: E402

MANAGER = sandbox.manager


def age_from(client: TestClient) -> int | None:
    body = client.get("/api/maintenance", headers=AUTH).json()
    return (body.get("drift") or {}).get("age_seconds")


def main() -> None:
    build_engine()
    api = TestClient(app)

    # ------------------------------------------------------- the fresh case
    fresh = age_from(api)
    check("a startup reading is seconds old, not minutes",
          isinstance(fresh, int) and 0 <= fresh <= 10, str(fresh))

    metrics = api.get("/metrics", headers=AUTH).text
    check("the age reaches /metrics", "sandbox_manager_drift_age_seconds" in metrics)

    # ------------------------------------------------------- an old reading
    MANAGER._last_drift["checked_at"] = time.time() - 3600
    old = age_from(api)
    check("an hour-old reading reports about an hour",
          isinstance(old, int) and 3595 <= old <= 3605, str(old))
    drift = api.get("/api/maintenance/drift", headers=AUTH).json()
    check("...and the drift endpoint agrees with the panel",
          drift.get("age_seconds") == old, str(drift.get("age_seconds")))
    check("...keeping check_seconds alongside it",
          isinstance(drift.get("check_seconds"), int))

    # Re-scrape: the earlier body was taken before the summary was aged.
    metrics = api.get("/metrics", headers=AUTH).text
    line = [ln for ln in metrics.splitlines()
            if ln.startswith("sandbox_manager_drift_age_seconds")]
    check("...and the metric carries the same number",
          bool(line) and line[0].split()[-1].startswith(str(old)[:3]),
          str(line[:1]))

    # ------------------------------------------------------- clock skew
    MANAGER._last_drift["checked_at"] = time.time() + 600
    check("a summary from the future reads as just now, never negative",
          age_from(api) == 0, str(age_from(api)))

    # ------------------------------------------------------- no reading at all
    MANAGER._last_drift = None
    body = api.get("/api/maintenance", headers=AUTH).json()
    check("with no reading the age is null, not zero",
          (body.get("drift") or {}).get("age_seconds") is None, str(body.get("drift")))
    metrics = api.get("/metrics", headers=AUTH).text
    check("...and the metric disappears instead of reporting 0",
          "sandbox_manager_drift_age_seconds" not in metrics)

    print(f"\n{len(__import__('tests.harness', fromlist=['PASSED']).PASSED)} checks passed")


if __name__ == "__main__":
    main()
