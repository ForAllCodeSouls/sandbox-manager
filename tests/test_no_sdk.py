"""The docker SDK must not come back — not in code, not in any lock file.

1.8.6 removed `docker` (and the `requests`/`urllib3`/`charset-normalizer` stack it
dragged in) from `requirements.lock`. That lock is only half the story: the image
installs `requirements-s3.lock` on top of it when `MANAGER_WITH_S3=1` (the
default), and that second lock is compiled from `requirements-s3.txt` **plus**
`requirements.txt` — so it kept installing `docker==7.2.0` after the main lock
stopped listing it. Nothing failed: the app simply talked to its own client while
the SDK sat in the image doing nothing, which is exactly the "收益为 0" state
1.8.0–1.8.5 were stuck in. The image layer size was the only thing that showed it.

So the guard is a file test, not a runtime test: a regression here costs megabytes
and is invisible to e2e (the fake engine never touches the SDK).

Run: python3 tests/test_no_sdk.py     (prints "N checks passed")
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKS = 0
FAILED = 0

# Packages that only ever existed here to serve the SDK.
BANNED = ("docker", "requests", "charset-normalizer")

SCAN = ("app", "scripts", "tests")


def check(name: str, ok: bool, detail: object = "") -> None:
    global CHECKS, FAILED
    CHECKS += 1
    if not ok:
        FAILED += 1
        print(f"FAIL  {name}  {detail}")


def _py_files() -> list[Path]:
    files: list[Path] = []
    for folder in SCAN:
        files.extend(sorted((ROOT / folder).rglob("*.py")))
    return files


IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+docker\b", re.M)
# The outgoing test double is allowed to *mention* docker in prose, never import it.


def main() -> int:
    offending: list[str] = []
    for path in _py_files():
        text = path.read_text(encoding="utf-8")
        if IMPORT_RE.search(text):
            offending.append(str(path.relative_to(ROOT)))
    check("no module under app/scripts/tests imports the docker SDK", not offending, offending)

    for lock in ("requirements.txt", "requirements.lock",
                 "requirements-s3.txt", "requirements-s3.lock"):
        path = ROOT / lock
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        listed = [name for name in BANNED
                  if re.search(rf"^{re.escape(name)}==", text, re.M)]
        check(f"{lock} does not pin the SDK stack", not listed, listed)

    # The runtime tree we ship is `app/`; a stray top-level `docker/` here is the
    # sandbox image directory, not a package, and must stay a directory.
    sandbox_dir = ROOT / "docker"
    if sandbox_dir.exists():
        check("the top-level docker/ is our sandbox assets, not a package",
              (sandbox_dir / "__init__.py").exists() is False)

    print(f"{CHECKS} checks passed" if not FAILED else f"{FAILED} FAILED of {CHECKS}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
