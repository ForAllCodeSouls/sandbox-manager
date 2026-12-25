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
# Optional: when set, ssh private keys are encrypted at rest with AES-GCM
# derived from this passphrase. Empty = plaintext (pre-1.6.1 behaviour).
SECRET_KEY = _str("SANDBOX_SECRET_KEY")
# Background job pool: two tars at a time is enough for one disk, and a queue
# deeper than this only delays failures.
JOB_WORKERS = _int("SANDBOX_JOB_WORKERS", 2)
JOB_MAX_PENDING = _int("SANDBOX_JOB_MAX_PENDING", 32)
# A moving tag is re-checked at most this often, so a burst of creates does not
# become a burst of registry pulls.
IMAGE_PULL_TTL = _int("SANDBOX_IMAGE_PULL_TTL", 60)
DOCKER_HOST = _str("DOCKER_HOST", "unix:///var/run/docker.sock")
# Which client talks to that socket. Since 1.8.6 there is exactly one:
# "api" (app/dockerapi.py, standard library only) — the docker package is no
# longer installed. The knob survives for two reasons: an old docker-compose.yml
# that still exports SANDBOX_DOCKER_CLIENT must not fail, and /api/info echoes
# whatever the container was started with, which is useful when reading logs
# from a deployment nobody remembers the flags of. Any value behaves the same.
# See docs/OPERATIONS.md 7.1b and docs/ROADMAP.md P2-6.
DOCKER_CLIENT = _str("SANDBOX_DOCKER_CLIENT", "api").strip().lower()
DB_PATH = _str("SANDBOX_DB_PATH", "/data/sandbox.db")
LOG_LEVEL = _str("SANDBOX_LOG_LEVEL", "INFO").upper()
# Only these peers may set X-Forwarded-For; otherwise we take the socket address.
# Comma separated CIDRs or plain IPs, e.g. "10.0.0.0/8,172.16.0.0/12".
TRUSTED_PROXIES = _str("SANDBOX_TRUSTED_PROXIES")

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

# --- self update ------------------------------------------------------------
# The manager runs from a moving tag. When enabled it asks the registry what
# that tag points at, pulls the new build and (with AUTO_UPDATE_RESTART) restarts
# its own container so the new code loads.
AUTO_UPDATE = _bool("SANDBOX_AUTO_UPDATE", False)
AUTO_UPDATE_RESTART = _bool("SANDBOX_AUTO_UPDATE_RESTART", True)
UPDATE_INTERVAL = _int("SANDBOX_UPDATE_INTERVAL", 900)  # seconds between checks
MANAGER_IMAGE = _str("SANDBOX_MANAGER_IMAGE")  # empty: read from our own container
SELF_CONTAINER_ID = _str("SANDBOX_SELF_CONTAINER")  # empty: use the hostname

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

# --- templates -------------------------------------------------------------
# `template` in POST /api/sandboxes picks an image. The defaults map to the
# images CI publishes next to the plain runtime one; override the whole map with
# SANDBOX_TEMPLATES='{"go": {"image": "golang:1.23", "description": "..."}}'.
BASE_REPO = IMAGE.rsplit(":", 1)[0] if IMAGE.rsplit("/", 1)[-1].count(":") else IMAGE


def _default_templates() -> dict:
    return {
        "base": {"image": IMAGE, "description": "debian + python3 + node + git, the plain image"},
        "python": {
            "image": f"{BASE_REPO}-python:latest" if BASE_REPO != IMAGE else IMAGE,
            "description": "base + pip, venv, numpy/pandas/requests preinstalled",
        },
        "node": {
            "image": f"{BASE_REPO}-node:latest" if BASE_REPO != IMAGE else IMAGE,
            "description": "base + node/npm, TypeScript, pnpm, yarn preinstalled",
        },
    }


def _load_templates() -> dict:
    raw = _str("SANDBOX_TEMPLATES")
    if not raw:
        return _default_templates()
    import json

    try:
        data = json.loads(raw)
        cleaned = {}
        for name, value in data.items():
            if isinstance(value, str):
                cleaned[str(name)] = {"image": value, "description": ""}
            elif isinstance(value, dict) and value.get("image"):
                cleaned[str(name)] = {
                    "image": str(value["image"]),
                    "description": str(value.get("description", "")),
                }
        return cleaned or _default_templates()
    except (ValueError, TypeError):
        return _default_templates()


TEMPLATES = _load_templates()

# --- web terminal ------------------------------------------------------------
TERMINAL_ENABLED = _bool("SANDBOX_TERMINAL_ENABLED", True)
TERMINAL_SHELL = _str("SANDBOX_TERMINAL_SHELL", "/bin/bash")

# --- snapshots ---------------------------------------------------------------
SNAPSHOT_DIR = _str("SANDBOX_SNAPSHOT_DIR", "/data/snapshots")
# Named volume mounted at SNAPSHOT_DIR (compose does this); the tar helper needs
# a volume, a bare container path is not reachable from the docker daemon.
SNAPSHOT_VOLUME = _str("SANDBOX_SNAPSHOT_VOLUME", "")
SNAPSHOT_TTL = _int("SANDBOX_SNAPSHOT_TTL", 30 * 86400)  # 0 = keep until deleted by hand
SNAPSHOT_MAX_BYTES = _int("SANDBOX_SNAPSHOT_MAX_BYTES", 2 * 1024 * 1024 * 1024)
# Optional object storage. Without these the archives stay on the data volume.
S3_BUCKET = _str("SANDBOX_S3_BUCKET")
S3_PREFIX = _str("SANDBOX_S3_PREFIX", "snapshots")
S3_REGION = _str("SANDBOX_S3_REGION", "us-east-1")
S3_ENDPOINT = _str("SANDBOX_S3_ENDPOINT")
S3_ACCESS_KEY = _str("SANDBOX_S3_ACCESS_KEY")
S3_SECRET_KEY = _str("SANDBOX_S3_SECRET_KEY")

# --- built-in TLS ------------------------------------------------------------
# With a certificate present the manager serves https directly (no reverse
# proxy needed) and answers plain http with a redirect.
TLS_ENABLED = _bool("SANDBOX_TLS", False)
TLS_CERT = _str("SANDBOX_TLS_CERT", "/data/tls/fullchain.pem")
TLS_KEY = _str("SANDBOX_TLS_KEY", "/data/tls/privkey.pem")
TLS_SELF_SIGNED = _bool("SANDBOX_TLS_SELF_SIGNED", True)  # generate when missing
TLS_HOSTS = _str("SANDBOX_TLS_HOSTS", "")  # extra SANs, comma separated
PLAIN_PORT = _int("SANDBOX_PLAIN_PORT", 8001)  # http -> https redirect listener

# --- observability -----------------------------------------------------------
METRICS_ENABLED = _bool("SANDBOX_METRICS_ENABLED", True)
AUDIT_ENABLED = _bool("SANDBOX_AUDIT_ENABLED", True)
AUDIT_LIMIT = _int("SANDBOX_AUDIT_LIMIT", 20000)  # rows kept in sqlite

# --- per-key quotas ----------------------------------------------------------
# Defaults for newly minted keys; a key can also carry its own values, and 0
# always means "no limit" (the global MAX_TOTAL still applies).
KEY_MAX_SANDBOXES = _int("SANDBOX_KEY_MAX_SANDBOXES", 0)
KEY_MAX_TTL = _int("SANDBOX_KEY_MAX_TTL", 0)  # seconds
KEY_RPM = _int("SANDBOX_KEY_RPM", 0)  # requests per minute

# --- idle stop / resume ------------------------------------------------------
# A sandbox that sees no exec/file/terminal traffic for IDLE_SECONDS is
# stopped in place; the next exec or terminal starts it again and its TTL is
# pushed back by the time it slept, so pausing never eats the user's budget.
IDLE_STOP = _bool("SANDBOX_IDLE_STOP", True)
IDLE_SECONDS = _int("SANDBOX_IDLE_SECONDS", 1800)
IDLE_CHECK = _int("SANDBOX_IDLE_CHECK", 60)

# --- maintenance -------------------------------------------------------------
# How many runtime image tags (ghcr.io/.../sandbox-runtime:*) to keep around.
KEEP_IMAGES = _int("SANDBOX_KEEP_IMAGES", 2)
DISK_WARN_PERCENT = _int("SANDBOX_DISK_WARN_PERCENT", 80)
# How often to compare the database with the docker engine (0 disables).
# A row whose container vanished is a 404 on every exec that looks like a bug in
# the manager, so it is worth noticing within minutes rather than at next restart.
DRIFT_CHECK = _int("SANDBOX_DRIFT_CHECK", 300)
# Never on by default: repairing deletes volumes, and volumes are user data.
DRIFT_AUTOREPAIR = _bool("SANDBOX_DRIFT_AUTOREPAIR", False)
COMPOSE_PATH = _str("SANDBOX_COMPOSE_PATH", "/data/compose.rendered.yaml")
NODE_NAME = _str("SANDBOX_NODE", "local")

# --- port proxy --------------------------------------------------------------
# `/p/{sandbox}/{port}/...` forwards http to a service inside the sandbox.
PORT_PROXY_ENABLED = _bool("SANDBOX_PORT_PROXY", True)
PORT_PROXY_TIMEOUT = _int("SANDBOX_PORT_PROXY_TIMEOUT", 30)

# --- snapshots (policy) ------------------------------------------------------
SNAPSHOT_ON_DELETE = _bool("SANDBOX_SNAPSHOT_ON_DELETE", False)
# 1.11.0: the recycle bin. How many deleted sandboxes to remember; `0` turns
# the bin off (deleting then forgets, exactly like before). A row is only
# *restorable* when SNAPSHOT_ON_DELETE is on -- otherwise the bin knows the
# shape but has no files to put back, and the console says so instead of
# offering a button that cannot work.
TRASH_MAX = _int("SANDBOX_TRASH_MAX", 50)

# --- console session cookie --------------------------------------------------
SESSION_SECRET_PATH = _str("SANDBOX_SESSION_SECRET_PATH", "/data/session.secret")

# --- audit trail: JSONL file + optional external sink -------------------------
# The sqlite trail is what /api/audit reads; the JSONL file is what survives a
# database loss, and AUDIT_SINK ships the same rows to an external collector.
AUDIT_JSONL_PATH = _str("SANDBOX_AUDIT_JSONL", "/data/audit.jsonl")
AUDIT_JSONL_MAX_BYTES = _int("SANDBOX_AUDIT_JSONL_MAX_BYTES", 32 * 1024 * 1024)
AUDIT_SINK = _str("SANDBOX_AUDIT_SINK")  # POST {"items": [...]} per batch
# The newest audit hash is stamped to a one-line file (default: `audit.anchor`
# beside the database) every AUDIT_ANCHOR_SECONDS. Rewriting the table means
# rebuilding the whole chain; the anchor is the copy that rebuild does not touch,
# so /api/audit/verify can still say "this head was never here". Empty or `on`
# means the default path, `off` / `none` / `0` disable it.
AUDIT_ANCHOR = _str("SANDBOX_AUDIT_ANCHOR", "")
AUDIT_ANCHOR_SECONDS = _int("SANDBOX_AUDIT_ANCHOR_SECONDS", 30)
ALERT_WEBHOOK = _str("SANDBOX_ALERT_WEBHOOK")  # POST one JSON object per event
WEBHOOK_TIMEOUT = _int("SANDBOX_WEBHOOK_TIMEOUT", 8)

# --- in-process metric history (console sparklines) --------------------------
# Cheap gauges only: counts, the manager's own rss/cpu, statvfs of the data dir.
# 0 seconds disables sampling entirely.
HISTORY_INTERVAL = _int("SANDBOX_HISTORY_INTERVAL", 20)
HISTORY_POINTS = _int("SANDBOX_HISTORY_POINTS", 720)

# One `inspect` per this many seconds feeds the health chip on the cards
# (app/health.py). 0 disables the patrol; the verdict is then only known for a
# sandbox someone actually opened.
HEALTH_INTERVAL = _int("SANDBOX_HEALTH_INTERVAL", 60)

# --- terminal recording (asciinema v2 cast files) -----------------------------
RECORD_ENABLED = _bool("SANDBOX_RECORD_TERMINAL", True)
RECORD_DIR = _str("SANDBOX_RECORD_DIR", "/data/recordings")
RECORD_MAX_BYTES = _int("SANDBOX_RECORD_MAX_BYTES", 16 * 1024 * 1024)
# Terminal casts are one file per session; without a window they eat the data dir.
RECORD_TTL = _int("SANDBOX_RECORD_TTL", 7 * 86400)  # 0 = keep forever
RECORD_KEEP = _int("SANDBOX_RECORD_KEEP", 200)      # 0 = no count cap

# The bootstrap key is the one everybody forgets to rate limit.
BOOTSTRAP_RPM = _int("SANDBOX_BOOTSTRAP_RPM", 600)  # per key, per minute
IP_RPM = _int("SANDBOX_IP_RPM", 1200)               # per client ip, per minute
BACKUP_SHA256 = _bool("SANDBOX_BACKUP_SHA256", True)

# --- sqlite backups ----------------------------------------------------------
BACKUP_DIR = _str("SANDBOX_BACKUP_DIR", "/data/backups")
BACKUP_KEEP = _int("SANDBOX_BACKUP_KEEP", 7)
BACKUP_INTERVAL = _int("SANDBOX_BACKUP_INTERVAL", 86400)  # 0 disables the timer
# Total bytes kept across all backups; the oldest are pruned first. 0 = no cap.
BACKUP_MAX_BYTES = _int("SANDBOX_BACKUP_MAX_BYTES", 10 * 1024 * 1024 * 1024)

# --- port proxy extras -------------------------------------------------------
PORT_PROXY_WS = _bool("SANDBOX_PORT_PROXY_WS", True)  # websocket passthrough
PORT_PROXY_RPM = _int("SANDBOX_PORT_PROXY_RPM", 0)  # per sandbox+port, 0 = off
# Request bodies through /p/ are buffered before being forwarded; anything
# larger is refused so a single upload cannot exhaust the manager.
PORT_PROXY_MAX_BODY = _int("SANDBOX_PORT_PROXY_MAX_BODY", 16 * 1024 * 1024)

# --- OIDC single sign-on (optional; keys still work) -------------------------
OIDC_ENABLED = _bool("SANDBOX_OIDC_ENABLED", False)
OIDC_ISSUER = _str("SANDBOX_OIDC_ISSUER")  # https://id.example.com
OIDC_CLIENT_ID = _str("SANDBOX_OIDC_CLIENT_ID")
OIDC_CLIENT_SECRET = _str("SANDBOX_OIDC_CLIENT_SECRET")
OIDC_REDIRECT_URI = _str("SANDBOX_OIDC_REDIRECT_URI")  # .../api/oidc/callback
OIDC_SCOPE = _str("SANDBOX_OIDC_SCOPE", "openid email profile")
# What a logged-in user may do; the bootstrap API key stays 'admin'.
OIDC_GRANT_SCOPE = _str("SANDBOX_OIDC_GRANT_SCOPE", "write")
OIDC_ALLOWED_DOMAINS = _str("SANDBOX_OIDC_ALLOWED_DOMAINS")  # comma separated, empty = any
