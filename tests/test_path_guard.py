"""Path guard: string normalisation plus the in-container realpath check.

The file API is the one place where the manager turns a user-supplied string
into a `docker get_archive` / `put_archive` call, so it has to hold two lines of
defence at once:

1. `_resolve` - pure string work: relative paths land in /workspace, `..` cannot
   climb out, anything outside the allowed roots is a 400.
2. `_live_path` - canonicalise inside the container, because a symlink
   (`/workspace/out -> /etc`) passes step 1 and would otherwise turn the API
   into a reader for the container's own /etc.

No docker daemon needed: the container is a stub that returns canned answers.
Run: SANDBOX_API_KEY=test-key python3 tests/test_path_guard.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("SANDBOX_API_KEY", "test-key")

from app.sandbox import ALLOWED_ROOTS, SandboxError, SandboxManager  # noqa: E402

CHECKS = {"pass": 0, "fail": 0}


def check(condition: bool, label: str) -> None:
    if condition:
        CHECKS["pass"] += 1
        print(f"  ok   {label}")
    else:
        CHECKS["fail"] += 1
        print(f"  FAIL {label}")


def expect_error(fn, status: int, label: str) -> None:
    try:
        fn()
    except SandboxError as exc:
        check(exc.status_code == status, f"{label} -> {exc.status_code} {exc}")
    else:
        check(False, f"{label} -> no error raised")


class StubContainer:
    """Only what `_live_path` touches: one exec that prints a path."""

    def __init__(self, output: bytes = b"", code: int = 0, boom: bool = False) -> None:
        self.output = output
        self.code = code
        self.boom = boom
        self.calls: list[list[str]] = []

    def exec_run(self, cmd, user="", workdir=None, **_kwargs):
        self.calls.append(list(cmd))
        if self.boom:
            from app.dockerapi import DockerAPIError as APIError

            raise APIError("exec refused")
        return SimpleNamespace(exit_code=self.code, output=self.output)


def main() -> int:
    # `_resolve` and `_live_path` are pure helpers, so the manager is never built.
    resolve = SandboxManager._resolve

    print("resolve: string level")
    check(resolve(None, "app.py") == "/workspace/app.py", "relative path lands in /workspace")
    check(resolve(None, " /workspace/x/../y ") == "/workspace/y", "whitespace + .. normalised")
    check(resolve(None, "/home/sandbox/.bashrc") == "/home/sandbox/.bashrc", "home root allowed")
    check(resolve(None, "/workspace") == "/workspace", "the root itself is allowed")
    expect_error(lambda: resolve(None, ""), 400, "empty path")
    expect_error(lambda: resolve(None, "   "), 400, "blank path")
    expect_error(lambda: resolve(None, "/etc/passwd"), 400, "absolute path outside the roots")
    expect_error(lambda: resolve(None, "/workspace/../etc/passwd"), 400, ".. climbs out of the root")
    expect_error(lambda: resolve(None, "/workspacex/a"), 400, "sibling prefix is not inside")
    expect_error(lambda: resolve(None, "/workspace/a/../../etc"), 400, "deep .. climbs out")

    print("live_path: container side")
    live = SandboxManager._live_path

    inside = StubContainer(b"/workspace/app.py\n")
    check(live(None, inside, "/workspace/app.py") == "/workspace/app.py", "in-root path kept")
    check(inside.calls and inside.calls[0][0] == "sh", "asks the container to canonicalise")

    escape = StubContainer(b"/etc/shadow\n")
    expect_error(lambda: live(None, escape, "/workspace/out"), 400, "symlink to /etc refused")

    sibling = StubContainer(b"/workspacex/notes\n")
    expect_error(lambda: live(None, sibling, "/workspace/out"), 400, "prefix sibling refused")

    dotdot = StubContainer(b"/workspace/../../etc\n")
    expect_error(lambda: live(None, dotdot, "/workspace/out"), 400, "returned .. refused")

    silent = StubContainer(b"", code=1)
    check(live(None, silent, "/workspace/new.txt") == "/workspace/new.txt", "no answer -> literal path")

    truncated = StubContainer(b"realpath: not found\n", code=0)
    check(
        live(None, truncated, "/workspace/new.txt") == "/workspace/new.txt",
        "non-path output -> literal path",
    )

    refused = StubContainer(boom=True)
    check(
        live(None, refused, "/workspace/app.py") == "/workspace/app.py",
        "engine error -> literal path (same as before the guard)",
    )

    home = StubContainer(b"/home/sandbox/app/.cache\n")
    check(
        live(None, home, "/home/sandbox/app/.cache") == "/home/sandbox/app/.cache",
        "home root still reachable",
    )

    print("roots")
    check(ALLOWED_ROOTS == ("/workspace", "/home/sandbox"), f"roots unchanged: {ALLOWED_ROOTS}")

    total = CHECKS["pass"] + CHECKS["fail"]
    print(f"\n{CHECKS['pass']}/{total} checks passed")
    if CHECKS["fail"]:
        print("FAILURES:", CHECKS["fail"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
