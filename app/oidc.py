"""Single sign-on: a small OIDC authorization-code flow with PKCE.

Deliberately dependency-free: discovery and token exchange use `httpx`, and the
ID token signature is verified here with `cryptography` (RS256 against the
provider's JWKS) instead of pulling in a whole JWT library.

The result is a `Principal`-shaped dict that `POST /api/oidc/callback` turns into
the same signed session cookie the API-key login uses, so every existing
endpoint keeps working unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlencode

from . import config

if TYPE_CHECKING:  # type-only: never imported at runtime, so `cryptography`
    # stays optional for deployments that do not use single sign-on.
    from cryptography.hazmat.primitives.asymmetric import rsa

log = logging.getLogger("sandbox.oidc")

_STATE_LOCK = threading.Lock()
_STATES: dict[str, dict] = {}
_STATE_TTL = 600.0

_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY: dict[str, object] = {"at": 0.0, "doc": {}}
_DISCOVERY_TTL = 3600.0

_JWKS: dict[str, object] = {"at": 0.0, "keys": {}}
_JWKS_TTL = 3600.0


def enabled() -> bool:
    return bool(config.OIDC_ENABLED and config.OIDC_ISSUER and config.OIDC_CLIENT_ID)


def _discovery() -> dict:
    now = time.time()
    with _DISCOVERY_LOCK:
        if _DISCOVERY["doc"] and now - float(_DISCOVERY["at"] or 0) < _DISCOVERY_TTL:
            return dict(_DISCOVERY["doc"])  # type: ignore[arg-type]
    issuer = config.OIDC_ISSUER.rstrip("/")
    import httpx

    response = httpx.get(f"{issuer}/.well-known/openid-configuration", timeout=10)
    response.raise_for_status()
    doc = response.json()
    with _DISCOVERY_LOCK:
        _DISCOVERY["doc"] = doc
        _DISCOVERY["at"] = now
    return doc


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _public_key(jwk: dict) -> "rsa.RSAPublicKey":
    # Imported where it is used: a deployment without OIDC never loads
    # `cryptography`, which is the heaviest wheel in the image.
    from cryptography.hazmat.primitives.asymmetric import rsa

    n = int.from_bytes(_b64url_decode(jwk["n"]), "big")
    e = int.from_bytes(_b64url_decode(jwk["e"]), "big")
    return rsa.RSAPublicNumbers(e, n).public_key()


def _jwks() -> "dict[str, rsa.RSAPublicKey]":
    # `rsa` is only needed by `_public_key`, which imports it on first use.
    now = time.time()
    with _DISCOVERY_LOCK:
        if _JWKS["keys"] and now - float(_JWKS["at"] or 0) < _JWKS_TTL:
            return dict(_JWKS["keys"])  # type: ignore[arg-type]
    import httpx

    uri = _discovery().get("jwks_uri")
    if not uri:
        raise RuntimeError("provider did not advertise a jwks_uri")
    response = httpx.get(uri, timeout=10)
    response.raise_for_status()
    keys: dict[str, rsa.RSAPublicKey] = {}
    for jwk in response.json().get("keys", []):
        if jwk.get("kty") == "RSA" and jwk.get("use", "sig") == "sig":
            try:
                keys[jwk["kid"]] = _public_key(jwk)
            except (KeyError, ValueError):
                continue
    with _DISCOVERY_LOCK:
        _JWKS["keys"] = keys
        _JWKS["at"] = now
    return keys


def verify_id_token(token: str, nonce: Optional[str] = None) -> dict:
    """Check signature, issuer, audience, expiry and nonce; return the claims."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(payload_b64))
        signature = _b64url_decode(signature_b64)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"malformed id_token: {exc}") from exc
    if header.get("alg") != "RS256":
        raise ValueError(f"unsupported id_token alg {header.get('alg')!r}")
    key = _jwks().get(str(header.get("kid")))
    if key is None:
        raise ValueError("id_token signed by an unknown key")
    try:
        key.verify(
            signature,
            f"{header_b64}.{payload_b64}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature as exc:
        raise ValueError("id_token signature is not valid") from exc

    issuer = config.OIDC_ISSUER.rstrip("/")
    if str(claims.get("iss", "")).rstrip("/") != issuer:
        raise ValueError("id_token issuer mismatch")
    audience = claims.get("aud")
    aud_ok = (
        audience == config.OIDC_CLIENT_ID
        if isinstance(audience, str)
        else isinstance(audience, list) and config.OIDC_CLIENT_ID in audience
    )
    if not aud_ok:
        raise ValueError("id_token audience mismatch")
    if int(claims.get("exp") or 0) < int(time.time()):
        raise ValueError("id_token expired")
    if nonce and claims.get("nonce") != nonce:
        raise ValueError("id_token nonce mismatch")
    return claims


def start(redirect_back: str = "/") -> str:
    """Remember a state/nonce/verifier triple and return the provider URL."""
    nonce = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    state = secrets.token_urlsafe(24)
    now = time.time()
    with _STATE_LOCK:
        for key, entry in list(_STATES.items()):
            if entry["at"] + _STATE_TTL < now:
                _STATES.pop(key, None)
        _STATES[state] = {
            "at": now,
            "nonce": nonce,
            "verifier": verifier,
            "back": redirect_back[:200] or "/",
        }
    params = {
        "response_type": "code",
        "client_id": config.OIDC_CLIENT_ID,
        "redirect_uri": redirect_uri(),
        "scope": config.OIDC_SCOPE,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{_discovery()['authorization_endpoint']}?{urlencode(params)}"


def redirect_uri() -> str:
    if config.OIDC_REDIRECT_URI:
        return config.OIDC_REDIRECT_URI
    return "/api/oidc/callback"


def finish(code: str, state: str) -> tuple[dict, str]:
    """Exchange the code and return (principal fields, redirect target)."""
    with _STATE_LOCK:
        entry = _STATES.pop(state, None)
    if entry is None or entry["at"] + _STATE_TTL < time.time():
        raise ValueError("unknown or expired OIDC state")

    import httpx

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri(),
        "client_id": config.OIDC_CLIENT_ID,
        "code_verifier": entry["verifier"],
    }
    headers = {"accept": "application/json"}
    auth = None
    if config.OIDC_CLIENT_SECRET:
        auth = (config.OIDC_CLIENT_ID, config.OIDC_CLIENT_SECRET)
    response = httpx.post(
        _discovery()["token_endpoint"], data=data, headers=headers, auth=auth, timeout=15
    )
    if response.status_code >= 300:
        raise ValueError(f"token endpoint answered {response.status_code}: {response.text[:200]}")
    payload = response.json()
    id_token = payload.get("id_token")
    if not id_token:
        raise ValueError("provider returned no id_token (openid scope required)")
    claims = verify_id_token(id_token, entry["nonce"])

    email = str(claims.get("email") or claims.get("preferred_username") or claims.get("sub"))
    allowed = [d.strip().lower() for d in config.OIDC_ALLOWED_DOMAINS.split(",") if d.strip()]
    if allowed:
        domain = email.rsplit("@", 1)[-1].lower() if "@" in email else ""
        if domain not in allowed:
            raise ValueError(f"{email} is not in an allowed domain")
    principal = {
        "label": email,
        "scope": config.OIDC_GRANT_SCOPE,
        "source": "oidc",
        "name": claims.get("name") or email,
        "subject": claims.get("sub"),
    }
    return principal, entry["back"]
