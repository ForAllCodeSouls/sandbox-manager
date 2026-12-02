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

import base64
import hashlib
import hmac
import os
import secrets
import threading
from collections import deque
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException, Request

from . import config

SCOPES = ("read", "write", "admin")
_RANK = {"read": 1, "write": 2, "admin": 3}

SESSION_COOKIE = "sbx_session"
SESSION_TTL = 12 * 3600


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
    source: str  # "env" | "key" | "ticket" | "session"
    key_id: Optional[str] = None
    max_sandboxes: Optional[int] = None
    max_ttl: Optional[int] = None
    rpm: Optional[int] = None


ENV_PRINCIPAL = Principal(label="bootstrap", scope="admin", source="env")

_FAILS: dict[str, list[float]] = {}
_FAIL_LOCK = threading.Lock()
_WINDOW = 60.0
_MAX_FAILS = 10

_CALLS: dict[str, "deque[float]"] = {}
_CALL_LOCK = threading.Lock()


def _peer_trusted(peer: str) -> bool:
    """True when the TCP peer is listed in SANDBOX_TRUSTED_PROXIES."""
    if not config.TRUSTED_PROXIES or not peer:
        return False
    import ipaddress

    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    for entry in config.TRUSTED_PROXIES.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    # An untrusted peer must not be able to pick its own rate-limit bucket.
    if forwarded and _peer_trusted(peer):
        return forwarded
    return peer or "?"


def _throttle(ip: str) -> None:
    now = time.time()
    with _FAIL_LOCK:
        hits = [t for t in _FAILS.get(ip, []) if now - t < _WINDOW]
        hits.append(now)
        _FAILS[ip] = hits
        # One bucket per source IP, forever, is a slow leak on a public listener.
        if len(_FAILS) > 2048:
            for key in [k for k, v in _FAILS.items() if not v or now - v[-1] > _WINDOW]:
                _FAILS.pop(key, None)
        too_many = len(hits) > _MAX_FAILS
    if too_many:
        raise HTTPException(status_code=429, detail="too many failed auth attempts, wait a minute")


def _token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header[:7].lower() == "bearer ":
        return header[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def _principal_from_row(row: dict) -> Principal:
    return Principal(
        label=row["label"],
        scope=row["scope"],
        source="key",
        key_id=row["id"],
        max_sandboxes=row.get("max_sandboxes") or None,
        max_ttl=row.get("max_ttl") or None,
        rpm=row.get("rpm") or None,
    )


def _rate_limit(who: Principal, request: Request) -> None:
    """Sliding one-minute window per key *and* per client address.

    A key without `rpm` used to mean "no limit at all", which quietly exempted
    the bootstrap key and every key minted before rpm existed.
    """
    rpm = int(who.rpm or config.BOOTSTRAP_RPM or 0)
    now = time.time()
    with _CALL_LOCK:
        if len(_CALLS) > 2048:
            for key in [k for k, v in _CALLS.items() if not v or now - v[-1] > 60.0]:
                _CALLS.pop(key, None)
        if rpm > 0:
            ident = who.key_id or who.label
            hits = _CALLS.setdefault(ident, deque())
            while hits and now - hits[0] >= 60.0:
                hits.popleft()
            if len(hits) >= rpm:
                raise HTTPException(
                    status_code=429,
                    detail=f"rate limit reached ({rpm} requests per minute for '{who.label}')",
                    headers={"Retry-After": "60"},
                )
            hits.append(now)
        ip_rpm = int(config.IP_RPM or 0)
        if ip_rpm > 0:
            bucket = "ip:" + _client_ip(request)
            hits = _CALLS.setdefault(bucket, deque())
            while hits and now - hits[0] >= 60.0:
                hits.popleft()
            if len(hits) >= ip_rpm:
                raise HTTPException(
                    status_code=429,
                    detail=f"rate limit reached ({ip_rpm} requests per minute per address)",
                    headers={"Retry-After": "60"},
                )
            hits.append(now)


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
    return _principal_from_row(row)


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
    return _principal_from_row(row)


# ---------------------------------------------------------------- console session
# The browser console should not keep the raw API key in localStorage forever:
# POST /api/session trades a valid key for a signed HttpOnly cookie.

_SECRET_LOCK = threading.Lock()
_SECRET_CACHE: list[bytes] = []


def _session_secret() -> bytes:
    with _SECRET_LOCK:
        if _SECRET_CACHE:
            return _SECRET_CACHE[0]
        path = config.SESSION_SECRET_PATH
        try:
            with open(path, "rb") as handle:
                data = handle.read().strip()
        except OSError:
            data = b""
        if len(data) < 32:
            data = base64.urlsafe_b64encode(secrets.token_bytes(32)).strip()
            try:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "wb") as handle:
                    handle.write(data)
                os.chmod(path, 0o600)
            except OSError:
                pass  # read-only data dir: fall back to an in-memory secret
        _SECRET_CACHE.append(data)
        return data


def _sign(payload: str) -> str:
    digest = hmac.new(_session_secret(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def issue_session(who: Principal) -> tuple[str, int]:
    expires = int(time.time()) + SESSION_TTL
    payload = "|".join([who.label, who.scope, who.key_id or "", str(expires), who.source])
    token = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=") + "." + _sign(payload)
    return token, SESSION_TTL


def read_session(token: str) -> Optional[Principal]:
    token = (token or "").strip()
    if "." not in token:
        return None
    body, signature = token.rsplit(".", 1)
    try:
        padded = body + "=" * (-len(body) % 4)
        payload = base64.urlsafe_b64decode(padded.encode()).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    if not hmac.compare_digest(_sign(payload), signature):
        return None
    parts = payload.split("|")
    if len(parts) != 5:
        return None
    label, scope, key_id, expires, source = parts
    try:
        if int(expires) < int(time.time()):
            return None
    except ValueError:
        return None
    # The session must not outlive the key it was minted from.
    if key_id:
        store = _store()
        row = store.key_by_id(key_id)
        if row is None or row.get("revoked_at"):
            return None
        principal = _principal_from_row(row)
        principal.source = "session"
        return principal
    if source in ("env", "oidc"):
        # 'env' is the bootstrap key; 'oidc' is a signed-in user whose identity
        # already lives inside the signed cookie, so no store lookup is needed.
        principal = Principal(label=label, scope=scope, source="session")
        return principal
    return None


_STORE_HOLDER: list = []


def bind_store(store) -> None:
    _STORE_HOLDER.clear()
    _STORE_HOLDER.append(store)


def _store():
    return _STORE_HOLDER[0] if _STORE_HOLDER else None


def principal(request: Request) -> Principal:
    """Dependency: any valid key (``read`` is the floor)."""
    who = getattr(request.state, "principal", None)
    if who is None:
        who = resolve(request)
    if who is None:
        cookie = request.cookies.get(SESSION_COOKIE)
        if cookie:
            who = read_session(cookie)
    if who is None:
        _throttle(_client_ip(request))
        raise HTTPException(status_code=401, detail="invalid or missing API key")
    request.state.principal = who
    _rate_limit(who, request)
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
