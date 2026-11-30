"""Runtime configuration, all values come from environment variables."""

from __future__ import annotations

import os


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# --- manager itself ---------------------------------------------------------

API_KEY = _str("SANDBOX_API_KEY")
DOCKER_HOST = _str("DOCKER_HOST", "unix:///var/run/docker.sock")
DB_PATH = _str("SANDBOX_DB_PATH", "/data/sandbox.db")
LOG_LEVEL = _str("SANDBOX_LOG_LEVEL", "INFO").upper()

# --- sandbox defaults -------------------------------------------------------

IMAGE = _str("SANDBOX_IMAGE", "sandbox-runtime:latest")
NAME_PREFIX = _str("SANDBOX_NAME_PREFIX", "sbx")
SHARED_NETWORK = _str("SANDBOX_NETWORK", "sandbox-net")
ISOLATED_NETWORK = _bool("SANDBOX_ISOLATED_NETWORK", False)
NETWORK_EXTERNAL = _bool("SANDBOX_NETWORK_EXTERNAL", True)

DEFAULT_TTL = _int("SANDBOX_DEFAULT_TTL", 3600)
MAX_TTL = _int("SANDBOX_MAX_TTL", 86400)
GC_INTERVAL = _int("SANDBOX_GC_INTERVAL", 30)
MAX_TOTAL = _int("SANDBOX_MAX_TOTAL", 20)

DEFAULT_CPUS = _float("SANDBOX_DEFAULT_CPUS", 1.0)
DEFAULT_MEMORY = _str("SANDBOX_DEFAULT_MEMORY", "1g")
DEFAULT_PIDS = _int("SANDBOX_DEFAULT_PIDS", 256)
READ_ONLY = _bool("SANDBOX_READ_ONLY", True)
# Install DOCKER-USER rules from a short-lived privileged helper container so a
# sandbox cannot reach the host's own addresses (manager :55221, host sshd).
HARDEN_EGRESS = _bool("SANDBOX_HARDEN_EGRESS", False)

SSH_ENABLED = _bool("SANDBOX_SSH_ENABLED", True)
SSH_PORT = _int("SANDBOX_SSH_PORT", 2222)
# 0.0.0.0 so the port is reachable from outside the host, not only from localhost.
SSH_BIND = _str("SANDBOX_SSH_BIND", "0.0.0.0")
# Leave empty to derive the host from the request, so the copied `ssh` command
# points at the address the browser actually reached us on (public IP, domain,
# or a tunnel). Set it explicitly to pin one host name.
SSH_HOST = _str("SANDBOX_SSH_HOST", "")

# --- limits ---------------------------------------------------------------

MAX_OUTPUT_BYTES = _int("SANDBOX_MAX_OUTPUT_BYTES", 400_000)
MAX_TRANSFER_BYTES = _int("SANDBOX_MAX_TRANSFER_BYTES", 32 * 1024 * 1024)
EXEC_DEFAULT_TIMEOUT = _int("SANDBOX_EXEC_DEFAULT_TIMEOUT", 120)
EXEC_MAX_TIMEOUT = _int("SANDBOX_EXEC_MAX_TIMEOUT", 1800)
