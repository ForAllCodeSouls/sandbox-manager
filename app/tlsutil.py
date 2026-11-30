"""Built-in TLS: generate a self-signed pair and keep the plain port redirected.

No nginx, no Caddy: the manager is the reverse proxy. Two pieces:

- `ensure_cert` writes a self-signed certificate (SANs from SANDBOX_TLS_HOSTS
  plus the machine's own hostname) when none is configured, so a fresh box gets
  https after one restart without any external tooling. Drop your own
  fullchain/privkey at the configured paths to replace it.
- `Starter` runs a second uvicorn server on the plain port whose only job is to
  answer `301 -> https://<host><path>`, because browsers still type `http://`.

The TLS listener itself is uvicorn's (`--ssl-certfile/--ssl-keyfile`), wired up
by docker/entrypoint-manager.sh, so no TLS code lives in the request path.
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import logging
import os
import socket
import threading
from typing import Iterable, Optional

from . import config

log = logging.getLogger("sandbox.tls")


def _sans(hosts: Iterable[str]) -> tuple[list, list]:
    dns: list[str] = []
    ips: list = []
    for raw in hosts:
        host = raw.strip()
        if not host:
            continue
        try:
            ips.append(ipaddress.ip_address(host))
        except ValueError:
            dns.append(host)
    return dns, ips


def ensure_cert(hosts: Optional[list[str]] = None) -> tuple[str, str]:
    """Create the self-signed pair when it is missing; return (cert, key) paths."""
    cert_path, key_path = config.TLS_CERT, config.TLS_KEY
    if os.path.exists(cert_path) and os.path.exists(key_path):
        return cert_path, key_path

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    host_list = list(hosts or [])
    host_list.extend(h for h in config.TLS_HOSTS.split(",") if h.strip())
    host_list.append(socket.gethostname())
    dns, ips = _sans(host_list)
    if not dns:
        dns = ["localhost"]
    if not ips:
        ips = [ipaddress.ip_address("127.0.0.1")]

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, dns[0]),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "sandbox-manager"),
        ]
    )
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + _dt.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(d) for d in dns] + [
            x509.IPAddress(i) for i in ips
        ]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    for path in (cert_path, key_path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(key_path, "wb") as handle:
        handle.write(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
    os.chmod(key_path, 0o600)
    with open(cert_path, "wb") as handle:
        handle.write(cert.public_bytes(serialization.Encoding.PEM))
    log.info("self-signed certificate written for %s", ", ".join(dns + [str(i) for i in ips]))
    return cert_path, key_path


def certificate_info() -> Optional[dict]:
    if not (os.path.exists(config.TLS_CERT) and os.path.exists(config.TLS_KEY)):
        return None
    try:
        from cryptography import x509

        with open(config.TLS_CERT, "rb") as handle:
            cert = x509.load_pem_x509_certificate(handle.read())
        return {
            "subject": cert.subject.rfc4514_string(),
            "issued_at": cert.not_valid_before_utc.isoformat(),
            "expires_at": cert.not_valid_after_utc.isoformat(),
            "self_signed": cert.subject == cert.issuer,
        }
    except Exception:  # noqa: BLE001 - reporting must never break the app
        return {"subject": None, "error": "unreadable certificate"}


class RedirectServer:
    """Second uvicorn listener: plain http in, 301 https out."""

    def __init__(self, port: Optional[int] = None) -> None:
        self.port = port or config.PLAIN_PORT
        self._thread: Optional[threading.Thread] = None
        self._server = None

    def _app(self):
        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await receive()
                await send({"type": "lifespan.shutdown.complete"})
                return
            host = ""
            for name, value in scope.get("headers", []):
                if name == b"host":
                    host = value.decode("latin-1")
                    break
            target = "https://" + (host.split(":")[0] or "localhost") + scope.get("path", "/")
            query = scope.get("query_string", b"")
            if query:
                target += "?" + query.decode("latin-1")
            headers = [(b"location", target.encode("latin-1")), (b"content-length", b"0")]
            await send({"type": "http.response.start", "status": 301,
                        "headers": headers})
            await send({"type": "http.response.body", "body": b""})

        return app

    def start(self) -> bool:
        try:
            import uvicorn
        except ImportError:
            return False

        config_ = uvicorn.Config(self._app(), host="0.0.0.0", port=self.port, log_level="warning")
        self._server = uvicorn.Server(config_)

        def run() -> None:
            try:
                self._server.run()
            except Exception:  # noqa: BLE001 - the redirect port is best effort
                log.debug("redirect server stopped", exc_info=True)

        self._thread = threading.Thread(target=run, name="tls-redirect", daemon=True)
        self._thread.start()
        log.info("plain http on :%d now redirects to https", self.port)
        return True

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True


if __name__ == "__main__":  # `python -m app.tlsutil ensure` from the entrypoint
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "ensure":
        ensure_cert()
        print(config.TLS_CERT, config.TLS_KEY)
