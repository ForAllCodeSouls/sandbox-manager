"""API keys, scopes, throttling and the audit trail.

Two kinds of callers exist:

- the bootstrap key in ``SANDBOX_API_KEY``, always a full admin. It is what the
  console uses, and the only thing you need on a fresh install.
- issued keys, stored hashed in sqlite, each with a label, a scope and a
  revocation timestamp. Several can live at once, which makes rotation pleasant:
  issue the new one, move the caller over, revoke the old one.

Scopes are deliberately coarse: ``read`` (list/inspect/logs/metrics),
``write`` (create/exec/files/renew/share/snapshot), ``admin`` (keys, update,
TLS, delete). A key with ``write`` implies ``read``; ``admin`` implies both.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException, Request

from . import config

SCOPES = ("read", "write", "admin")
_RANK = {"read": 1, "write": 2, "admin": 3}


def scope_allows(have: str, need: str) -> bool:
    return _RANK.get(have, 0) >= _RANK.get(need, 99)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def mint_key() -> tuple[str, str, str]:
    """(plaintext, hash, display prefix) — plaintext is shown exactly once."""
    raw = "sbx_" + secrets.token_urlsafe(32)
    return raw, hash_key(raw), raw[:12] + "…"


@dataclass
class Principal:
    label: str
    scope: str
    source: str  # "env" | "key"
    key_id: Optional[str] = None


ENV_PRINCIPAL = Principal(label="bootstrap", scope="admin", source="env")

_FAILS: dict[str, list[float]] = {}
_FAIL_LOCK = threading.Lock()
_WINDOW = 60.0
_MAX_FAILS = 10


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "?"


def _throttle(ip: str) -> None:
    now = time.time()
    with _FAIL_LOCK:
        hits = [t for t in _FAILS.get(ip, []) if now - t < _WINDOW]
        hits.append(now)
        _FAILS[ip] = hits
        too_many = len(hits) > _MAX_FAILS
    if too_many:
        raise HTTPException(status_code=429, detail="too many failed auth attempts, wait a minute")


def _token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header[:7].lower() == "bearer ":
        return header[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def resolve(request: Request) -> Optional[Principal]:
    """Who is calling, or None when the key is unknown."""
    token = _token(request)
    if not token:
        return None
    if config.API_KEY and secrets.compare_digest(token, config.API_KEY):
        return ENV_PRINCIPAL

    # Issued keys: look the hash up, then compare digests to keep the compare
    # constant-time even if the row lookup itself is fast.
    store = _store()
    if store is None:
        return None
    row = store.key_by_hash(hash_key(token))
    if row is None:
        return None
    if not secrets.compare_digest(row["hash"], hash_key(token)):
        return None
    store.touch_key(row["id"], int(time.time()))
    return Principal(label=row["label"], scope=row["scope"], source="key", key_id=row["id"])


def authenticate_token(token: str) -> Optional[Principal]:
    """Same rules as `resolve`, for callers that cannot send headers (websocket)."""
    token = (token or "").strip()
    if not token:
        return None
    if config.API_KEY and secrets.compare_digest(token, config.API_KEY):
        return ENV_PRINCIPAL
    store = _store()
    if store is None:
        return None
    row = store.key_by_hash(hash_key(token))
    if row is None or not secrets.compare_digest(row["hash"], hash_key(token)):
        return None
    store.touch_key(row["id"], int(time.time()))
    return Principal(label=row["label"], scope=row["scope"], source="key", key_id=row["id"])


_STORE_HOLDER: list = []


def bind_store(store) -> None:
    _STORE_HOLDER.clear()
    _STORE_HOLDER.append(store)


def _store():
    return _STORE_HOLDER[0] if _STORE_HOLDER else None


def principal(request: Request) -> Principal:
    """Dependency: any valid key (``read`` is the floor)."""
    who = getattr(request.state, "principal", None) or resolve(request)
    if who is None:
        _throttle(_client_ip(request))
        raise HTTPException(status_code=401, detail="invalid or missing API key")
    request.state.principal = who
    return who


def require_read(request: Request) -> Principal:
    """Dependency: read-only callers are fine."""
    return principal(request)


def require_write(request: Request) -> Principal:
    """Dependency: needs `write` or better."""
    who = principal(request)
    if not scope_allows(who.scope, "write"):
        raise HTTPException(
            status_code=403,
            detail=f"key '{who.label}' has scope '{who.scope}', needs 'write'",
        )
    return who


def require_admin(request: Request) -> Principal:
    """Dependency: needs `admin`."""
    who = principal(request)
    if not scope_allows(who.scope, "admin"):
        raise HTTPException(
            status_code=403,
            detail=f"key '{who.label}' has scope '{who.scope}', needs 'admin'",
        )
    return who
