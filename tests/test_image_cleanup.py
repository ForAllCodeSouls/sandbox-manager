"""Snapshot/image cleanup must never untag an image the manager still uses.

`prune(images=True)` deletes: dangling images (engine-side) plus "stale" runtime
tags (our side, `select_stale_tags`). The stale-tag half used to be "keep the N
newest tags of the base repo", with no idea which refs matter — so an old
`sandbox-runtime:latest` could be untagged while it was the default for every new
sandbox. Running containers survive an untag; the *next* `create` does not.

This file tests the pure selector plus the protection set the manager feeds it, so
neither side can regress without a red build.

Run: python3 tests/test_image_cleanup.py     (prints "N checks passed")
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config  # noqa: E402
from app.sandbox import SandboxManager, select_stale_tags  # noqa: E402

CHECKS = 0
FAILED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global CHECKS, FAILED
    CHECKS += 1
    if not ok:
        FAILED += 1
        print(f"FAIL  {name}  {detail}")


def img(created: object, *tags: str) -> tuple[dict, list[str]]:
    return ({"Created": created}, list(tags))


# --- the pure selector ------------------------------------------------------
def test_selector() -> None:
    images = [
        img("2026-12-01T00:00:00Z", "sandbox-runtime:20261201"),
        img("2026-12-10T00:00:00Z", "sandbox-runtime:20261210"),
        img("2026-12-20T00:00:00Z", "sandbox-runtime:20261220"),
        img("2026-12-22T00:00:00Z", "sandbox-runtime:latest"),
    ]
    stale = select_stale_tags(images, keep=2)
    check("keep=2 keeps the two newest tags of a repo",
          stale == ["sandbox-runtime:20261201", "sandbox-runtime:20261210"], stale)

    check("keep larger than the number of tags drops nothing",
          select_stale_tags(images, keep=9) == [])

    # The bug this file exists for: `latest` is the oldest timestamp but is the
    # ref new sandboxes launch with.
    stale = select_stale_tags(images, keep=1, protected={"sandbox-runtime:latest"})
    check("a protected ref is never stale, even when it is the oldest",
          "sandbox-runtime:latest" not in stale, stale)
    check("a protected ref does not consume a keep slot",
          stale == ["sandbox-runtime:20261201", "sandbox-runtime:20261210"], stale)

    # Two repos are ranked independently; a big repo must not evict a small one.
    multi = [
        img("2026-12-01", "sandbox-runtime:a"),
        img("2026-12-02", "sandbox-runtime:b"),
        img("2026-12-03", "sandbox-runtime-python:x"),
        img("2026-12-04", "sandbox-runtime-python:y"),
        img("2026-12-05", "sandbox-runtime-python:z"),
    ]
    stale = select_stale_tags(multi, keep=1)
    check("each repository keeps its own N",
          stale == ["sandbox-runtime:a", "sandbox-runtime-python:x",
                    "sandbox-runtime-python:y"], stale)

    check("`<none>:<none>` rows are not tags",
          select_stale_tags([img("2026-12-01", "<none>:<none>")], keep=0) == [])
    check("digest refs are not tags",
          select_stale_tags([img("2026-12-01", "sha256:" + "a" * 64)], keep=0) == [])
    check("a bare repo name without a tag is skipped",
          select_stale_tags([img("2026-12-01", "sandbox-runtime")], keep=0) == [])

    # Created can be epoch seconds or an ISO string, and can be missing entirely.
    mixed = [
        img(1766000000, "sandbox-runtime:epoch"),
        img("2026-12-20T10:00:00Z", "sandbox-runtime:iso"),
        img(None, "sandbox-runtime:none"),
    ]
    stale = select_stale_tags(mixed, keep=1)
    check("epoch / ISO / missing timestamps order sensibly",
          stale and "sandbox-runtime:iso" not in stale, stale)

    # Deterministic: same input twice, same output (used as a dry-run report).
    twice = select_stale_tags(images, keep=1)
    check("ordering is deterministic", twice == select_stale_tags(images, keep=1), twice)

    # A tag that appears on two image rows (same digest pulled twice) is reported
    # once per row by the engine; the caller dedupes by removing, but the selector
    # must at least not crash.
    dupe = [img("2026-12-01", "sandbox-runtime:dup"), img("2026-12-02", "sandbox-runtime:dup")]
    check("a duplicated tag does not break the sort", isinstance(select_stale_tags(dupe, keep=1), list))


# --- what the manager protects --------------------------------------------
def test_protection() -> None:
    manager = SandboxManager.__new__(SandboxManager)  # no engine, no db

    class Store:
        def list(self) -> list[dict]:
            return [{"image": "sandbox-runtime:20261101"},
                    {"image": "sandbox-runtime:latest"},
                    {"image": None}]

    manager._store = Store()  # bypass the lazy property; no db is opened
    refs = manager._protected_image_refs()
    check("the default IMAGE is protected", config.IMAGE in refs, refs)
    check("a sandbox's own image is protected", "sandbox-runtime:20261101" in refs, refs)
    check("templates are protected",
          all((spec or {}).get("image") in refs
              for spec in config.TEMPLATES.values() if (spec or {}).get("image")), refs)
    check("empty / <none> refs are not carried around",
          all(ref and "<none>" not in ref for ref in refs), refs)

    class Broken:
        def list(self) -> list[dict]:
            raise RuntimeError("db is on fire")

    manager._store = Broken()
    refs = manager._protected_image_refs()
    check("a broken store still yields the static refs (cleanup keeps working)",
          config.IMAGE in refs, refs)


def main() -> int:
    test_selector()
    test_protection()
    print(f"{CHECKS} checks passed" if not FAILED else f"{FAILED} FAILED of {CHECKS}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
