#!/bin/sh
# Manager entrypoint. With SANDBOX_TLS=true the app itself terminates TLS (no
# nginx in front): a missing certificate is generated before uvicorn starts, so
# `https://host:55221` works right after the first boot.
set -eu

PORT="${PORT:-8000}"

case "$(printf '%s' "${SANDBOX_TLS:-false}" | tr '[:upper:]' '[:lower:]')" in
    true|1|yes|on)
        echo "tls on: checking ${SANDBOX_TLS_CERT:-/data/tls/fullchain.pem}" >&2
        python -m app.tlsutil ensure || echo "tls: could not prepare a certificate, serving plain http" >&2
        CERT="${SANDBOX_TLS_CERT:-/data/tls/fullchain.pem}"
        KEY="${SANDBOX_TLS_KEY:-/data/tls/privkey.pem}"
        if [ -f "$CERT" ] && [ -f "$KEY" ]; then
            exec uvicorn app.main:app --host 0.0.0.0 --port "$PORT" \
                --ssl-certfile "$CERT" --ssl-keyfile "$KEY"
        fi
        ;;
esac

exec uvicorn app.main:app --host 0.0.0.0 --port "$PORT"
