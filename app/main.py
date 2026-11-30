"""HTTP API + built-in web console.

Auth is per-key with scopes (`read` / `write` / `admin`). The bootstrap key in
SANDBOX_API_KEY is always admin; issued keys live hashed in sqlite so several
can exist at once and rotation is a two-step dance instead of a restart.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import auth, config, logbuf, metrics, terminal, tlsutil
from .auth import (
    Principal,
    authenticate_token,
    require_admin,
    require_read,
    require_write,
    scope_allows,
)
from .models import (
    CreateSandboxRequest,
    ExecRequest,
    ExecResult,
    KeyCreateRequest,
    RenewRequest,
    SandboxInfo,
    SandboxPublic,
    SnapshotRequest,
    SshInfo,
    TLSRequest,
    UpdateRequest,
    RestoreRequest,
)
from .sandbox import SandboxError, manager, scrub, ssh_command

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("manager")
logbuf.install(getattr(logging, config.LOG_LEVEL, logging.INFO))

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = STATIC_DIR / "index.html"

_redirect = tlsutil.RedirectServer()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not config.API_KEY:
        raise RuntimeError("SANDBOX_API_KEY is empty; refusing to start an unauthenticated manager")
    await asyncio.to_thread(manager.startup)
    auth.bind_store(manager.store)
    await manager.start_gc()
    await manager.start_updater()
    if config.TLS_ENABLED:
        if config.TLS_SELF_SIGNED:
            try:
                await asyncio.to_thread(tlsutil.ensure_cert)
            except Exception:  # noqa: BLE001 - keep serving even without a cert
                log.exception("could not generate a self-signed certificate")
        if _redirect.start():
            log.info("https enabled; plain http redirects on port %d", _redirect.port)
    log.info("sandbox manager ready")
    try:
        yield
    finally:
        _redirect.stop()
        await manager.stop_updater()
        await manager.stop_gc()


app = FastAPI(
    title="Sandbox Manager",
    description="Issue throw-away, isolated development containers to any caller.",
    version="1.2.0",
    lifespan=lifespan,
)


@app.exception_handler(SandboxError)
async def sandbox_error_handler(_request: Request, exc: SandboxError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.middleware("http")
async def audit_and_metrics(request: Request, call_next):
    started = time.time()
    response = await call_next(request)
    elapsed_ms = int((time.time() - started) * 1000)
    path = request.url.path
    if path.startswith("/api/") or path.startswith("/ws/"):
        klass = f"{response.status_code // 100}xx"
        metrics.inc("sandbox_manager_requests_total", f'method="{request.method}",status="{klass}"')
        if response.status_code in (401, 403, 429):
            metrics.inc("sandbox_manager_auth_failures_total")
        if config.AUDIT_ENABLED:
            who = getattr(request.state, "principal", None)
            try:
                manager.store.audit(
                    {
                        "ts": int(started),
                        "actor": who.label if who else "anonymous",
                        "scope": who.scope if who else "",
                        "ip": auth._client_ip(request),
                        "method": request.method,
                        "path": path,
                        "status": response.status_code,
                        "ms": elapsed_ms,
                    }
                )
            except Exception:  # noqa: BLE001 - auditing must never break a request
                log.debug("audit insert failed", exc_info=True)
    return response


@app.middleware("http")
async def static_cache(request: Request, call_next):
    """Give the console assets a real cache lifetime.

    Without Cache-Control the browser revalidates every icon/script on each
    open, which shows up as a stream of 304s (and a visible flicker in the
    terminal panel); vendored bundles never change under their URL, so they can
    be cached hard.
    """
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/"):
        if path.startswith("/static/vendor/"):
            response.headers.setdefault("cache-control", "public, max-age=31536000, immutable")
        else:
            response.headers.setdefault("cache-control", "public, max-age=3600")
        response.headers.setdefault("x-content-type-options", "nosniff")
    elif path == "/":
        response.headers.setdefault("cache-control", "no-cache")
    return response


@app.get("/", include_in_schema=False)
def console() -> FileResponse:
    return FileResponse(INDEX_HTML, media_type="text/html")


@app.get("/s/{token}", include_in_schema=False)
def shared_console(token: str) -> FileResponse:
    return FileResponse(INDEX_HTML, media_type="text/html")


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# --------------------------------------------------------------------- meta


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/metrics", include_in_schema=False)
def prometheus() -> Response:
    if not config.METRICS_ENABLED:
        raise HTTPException(status_code=404, detail="metrics disabled")
    totals = {"total": 0, "running": 0}
    try:
        infos = manager.list()
        totals["total"] = len(infos)
        totals["running"] = sum(1 for i in infos if i.status == "running")
    except Exception:  # noqa: BLE001 - scrape must not fail because docker is slow
        log.debug("metrics: could not count sandboxes", exc_info=True)
    body = metrics.render(
        {
            "sandbox_manager_sandboxes": totals["total"],
            "sandbox_manager_sandboxes_running": totals["running"],
        }
    )
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4")


@app.get("/api/info", dependencies=[Depends(require_read)])
def api_info(request: Request) -> dict:
    who = request.state.principal
    tel = None
    if config.TLS_ENABLED:
        tel = {"enabled": True, "redirect_port": config.PLAIN_PORT, "cert": tlsutil.certificate_info()}
    return {
        "name": "sandbox-manager",
        "version": "1.2.0",
        "caller": {"label": who.label, "scope": who.scope},
        "endpoints": {
            "POST /api/sandboxes": "create a throw-away sandbox (returns ssh private key once)",
            "GET /api/templates": "image presets available to create",
            "GET /api/sandboxes": "list live sandboxes",
            "GET /api/sandboxes/{id}": "inspect one sandbox",
            "GET /api/sandboxes/{id}/stats": "live cpu / memory / pids / disk for one sandbox",
            "GET /api/host": "host capacity and totals",
            "POST /api/sandboxes/{id}/exec": "run a shell command inside the sandbox",
            "PUT /api/sandboxes/{id}/files?path=": "upload a file (raw body)",
            "GET /api/sandboxes/{id}/files?path=": "download a file",
            "POST /api/sandboxes/{id}/renew": "extend the lifetime",
            "POST /api/sandboxes/{id}/share": "issue a read/exec share link",
            "DELETE /api/sandboxes/{id}/share": "revoke the share link",
            "DELETE /api/sandboxes/{id}": "destroy the sandbox and its volumes",
            "GET /api/sandboxes/{id}/snapshots": "list snapshots of a sandbox",
            "POST /api/sandboxes/{id}/snapshots": "tar both volumes now",
            "POST /api/sandboxes/{id}/restore": "restore a snapshot into the sandbox",
            "GET /api/snapshots/{id}/download": "download the archive",
            "DELETE /api/snapshots/{id}": "delete a snapshot",
            "GET /api/logs": "recent manager log lines (for copy/paste debugging)",
            "GET /api/audit": "recent API calls with actor and status",
            "GET /api/keys": "issued API keys (hashes never leave the box)",
            "POST /api/keys": "mint a new key, plaintext shown once",
            "DELETE /api/keys/{id}": "revoke a key immediately",
            "GET /api/update": "registry digest vs running digest (no pull)",
            "POST /api/update": "pull the manager image now; {restart: true} recreates it",
            "GET /api/tls": "certificate state",
            "POST /api/tls": "generate a self-signed pair",
            "POST /api/sandboxes/{id}/terminal": "mint a 60s single-use websocket ticket",
            "/ws/term/{id}?ticket=": "interactive terminal over websocket (ticket or ?key=)",
        },
        "workspace": "/workspace",
        "tls": tel,
    }


@app.get("/api/logs", dependencies=[Depends(require_read)])
def api_logs(lines: int = Query(default=300, ge=1, le=2000)) -> dict:
    """Recent log lines, newest last. Handy for grabbing a traceback from the page."""
    rows = logbuf.tail(lines)
    return {"lines": rows, "text": "\n".join(rows), "count": len(rows)}


@app.get("/api/audit", dependencies=[Depends(require_admin)])
def api_audit(limit: int = Query(default=100, ge=1, le=500), actor: Optional[str] = None) -> dict:
    rows = manager.store.audit_tail(limit, actor)
    return {"items": rows, "count": len(rows)}


@app.get("/api/host", dependencies=[Depends(require_read)])
def api_host() -> dict:
    return manager.host_stats()


@app.get("/api/update", dependencies=[Depends(require_admin)])
def api_update_status() -> dict:
    """Registry digest vs running digest. No pull, safe to poll."""
    try:
        return manager.update_status()
    except Exception as exc:  # noqa: BLE001 - surface docker's wording
        raise SandboxError(f"cannot check for updates: {scrub(exc)}", 500) from exc


@app.post("/api/update", dependencies=[Depends(require_admin)])
def api_update_apply(req: UpdateRequest) -> dict:
    """Pull `:latest` now. With restart=true the manager recreates itself."""
    try:
        return manager.update_now(restart=req.restart)
    except Exception as exc:  # noqa: BLE001
        raise SandboxError(f"update failed: {scrub(exc)}", 500) from exc


# --------------------------------------------------------------------- keys


@app.get("/api/keys", dependencies=[Depends(require_admin)])
def list_keys() -> dict:
    rows = manager.store.keys()
    items = [
        {
            "id": row["id"],
            "label": row["label"],
            "prefix": row["prefix"],
            "scope": row["scope"],
            "created_at": row["created_at"],
            "last_used_at": row["last_used_at"],
            "bootstrap": False,
        }
        for row in rows
    ]
    items.insert(
        0,
        {
            "id": "env",
            "label": "bootstrap (SANDBOX_API_KEY)",
            "prefix": (config.API_KEY[:6] + "…") if config.API_KEY else "",
            "scope": "admin",
            "created_at": None,
            "last_used_at": None,
            "bootstrap": True,
        },
    )
    return {"items": items, "count": len(items)}


@app.post("/api/keys", status_code=201, dependencies=[Depends(require_admin)])
def create_key(req: KeyCreateRequest) -> dict:
    raw, digest, prefix = auth.mint_key()
    key_id = secrets.token_hex(8)
    manager.store.insert_key(
        {
            "id": key_id,
            "label": req.label.strip(),
            "hash": digest,
            "prefix": prefix,
            "scope": req.scope,
            "created_at": int(time.time()),
        }
    )
    log.info("issued API key '%s' (scope=%s)", req.label, req.scope)
    return {
        "id": key_id,
        "label": req.label,
        "scope": req.scope,
        "prefix": prefix,
        "key": raw,  # shown exactly once, never retrievable again
    }


@app.delete("/api/keys/{key_id}", status_code=204, dependencies=[Depends(require_admin)])
def revoke_key(key_id: str) -> Response:
    if key_id == "env":
        raise HTTPException(
            status_code=400,
            detail="the bootstrap key is SANDBOX_API_KEY itself; rotate it in .env and restart",
        )
    if not manager.store.revoke_key(key_id, int(time.time())):
        raise HTTPException(status_code=404, detail="no such key (already revoked?)")
    log.info("revoked API key %s", key_id)
    return Response(status_code=204)


# --------------------------------------------------------------------- admin API


def _ssh_host(request: Request) -> str:
    """Where the browser reached us, so the copied ssh command actually works."""
    if config.SSH_HOST:
        return config.SSH_HOST
    forwarded = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    host = forwarded or request.url.hostname or ""
    # A loopback address is only meaningful if you really are on that machine.
    return host or "127.0.0.1"


def _rehost(info: SandboxInfo, request: Request) -> SandboxInfo:
    if not info.ssh:
        return info
    host = _ssh_host(request)
    if host == info.ssh.host:
        return info
    ssh = info.ssh.model_copy(
        update={
            "host": host,
            "command": ssh_command(info.id, host, info.ssh.port, info.ssh.user),
        }
    )
    return info.model_copy(update={"ssh": ssh})


@app.get("/api/templates", dependencies=[Depends(require_read)])
def list_templates() -> dict:
    return {"items": manager.templates()}


@app.get("/api/sandboxes", response_model=list[SandboxInfo], dependencies=[Depends(require_read)])
def list_sandboxes(request: Request) -> list[SandboxInfo]:
    return [_rehost(info, request) for info in manager.list()]


@app.post("/api/sandboxes", status_code=201, dependencies=[Depends(require_write)])
def create_sandbox(req: CreateSandboxRequest, request: Request) -> dict:
    info, private_key = manager.create(req)
    metrics.inc("sandbox_manager_sandboxes_created_total")
    payload = _rehost(info, request).model_dump()
    if payload.get("ssh") and private_key:
        payload["ssh"]["private_key"] = private_key
    return payload


@app.get(
    "/api/sandboxes/{sid}", response_model=SandboxInfo, dependencies=[Depends(require_read)]
)
def get_sandbox(sid: str, request: Request) -> SandboxInfo:
    return _rehost(manager.get(sid), request)


@app.delete("/api/sandboxes/{sid}", status_code=204, dependencies=[Depends(require_admin)])
def delete_sandbox(sid: str) -> Response:
    manager.delete(sid)
    metrics.inc("sandbox_manager_sandboxes_deleted_total")
    return Response(status_code=204)


@app.post(
    "/api/sandboxes/{sid}/renew",
    response_model=SandboxInfo,
    dependencies=[Depends(require_write)],
)
def renew_sandbox(sid: str, req: RenewRequest, request: Request) -> SandboxInfo:
    return _rehost(manager.renew(sid, req.ttl_seconds), request)


@app.get("/api/sandboxes/{sid}/stats", dependencies=[Depends(require_read)])
def sandbox_stats(sid: str) -> dict:
    return manager.stats(sid)


@app.post(
    "/api/sandboxes/{sid}/exec",
    response_model=ExecResult,
    dependencies=[Depends(require_write)],
)
def exec_in_sandbox(sid: str, req: ExecRequest) -> ExecResult:
    result = manager.exec_command(sid, req.command, req.timeout, req.workdir)
    metrics.inc("sandbox_manager_exec_total")
    return ExecResult(**result)


@app.post("/api/sandboxes/{sid}/terminal")
def mint_terminal_ticket(sid: str, principal: Principal = Depends(require_write)) -> dict:
    """Trade an API key for a 60s single-use ticket for the terminal socket."""
    if not config.TERMINAL_ENABLED:
        raise SandboxError("terminal is disabled", 404)
    manager.get(sid)  # 404 when the sandbox is unknown
    ticket = terminal.mint_ticket(sid, principal.label)
    return {
        "ticket": ticket,
        "ttl": 60,
        "ws_path": f"/ws/term/{sid}?ticket={ticket}",
    }


@app.get("/api/sandboxes/{sid}/files", dependencies=[Depends(require_read)])
def download_file(
    sid: str,
    path: str = Query(..., description="Absolute (/workspace/...) or workspace-relative path"),
) -> Response:
    data = manager.read_file(sid, path)
    return Response(content=data, media_type="application/octet-stream")


@app.put("/api/sandboxes/{sid}/files", dependencies=[Depends(require_write)])
async def upload_file(
    sid: str,
    request: Request,
    path: str = Query(..., description="Absolute (/workspace/...) or workspace-relative path"),
    mode: Optional[int] = Query(default=None, ge=0o000, le=0o777),
) -> dict:
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="empty body")
    written = await asyncio.to_thread(
        manager.write_file, sid, path, body, mode if mode is not None else 0o644
    )
    return {"path": written, "bytes": len(body)}


@app.get("/api/sandboxes/{sid}/ssh-key", dependencies=[Depends(require_admin)])
def get_ssh_key(sid: str, request: Request) -> dict:
    """Show the stored private key again (admin only, never via share links)."""
    info = _rehost(manager.get(sid), request)
    if not info.ssh:
        raise HTTPException(status_code=400, detail="this sandbox has no ssh endpoint")
    key = manager.ssh_key(sid)
    return {
        "private_key": key,
        "command": info.ssh.command,
        "host": info.ssh.host,
        "port": info.ssh.port,
        "user": info.ssh.user,
    }


@app.post(
    "/api/sandboxes/{sid}/ssh",
    response_model=SshInfo,
    dependencies=[Depends(require_admin)],
)
def rotate_ssh_key(sid: str, request: Request) -> SshInfo:
    info = manager.get(sid)
    if not info.ssh:
        raise HTTPException(status_code=400, detail="this sandbox has no ssh endpoint")
    private_key = manager.rotate_ssh_key(sid)
    fresh = _rehost(manager.get(sid), request)
    return fresh.ssh.model_copy(update={"private_key": private_key})


@app.post("/api/sandboxes/{sid}/share", dependencies=[Depends(require_write)])
def create_share(sid: str, request: Request) -> dict:
    token = manager.rotate_share(sid)
    base = str(request.base_url).rstrip("/")
    return {
        "token": token,
        "path": f"/s/{token}",
        "url": f"{base}/s/{token}",
        "scope": "exec + file read/write only; cannot delete or renew the sandbox",
    }


@app.delete("/api/sandboxes/{sid}/share", status_code=204, dependencies=[Depends(require_write)])
def revoke_share(sid: str) -> Response:
    manager.revoke_share(sid)
    return Response(status_code=204)


# --------------------------------------------------------------------- snapshots


@app.get("/api/sandboxes/{sid}/snapshots", dependencies=[Depends(require_read)])
def list_snapshots(sid: str) -> dict:
    rows = manager.snapshots(sid)
    return {"items": rows, "count": len(rows)}


@app.post("/api/sandboxes/{sid}/snapshots", dependencies=[Depends(require_write)])
def create_snapshot(sid: str, req: SnapshotRequest) -> dict:
    row = manager.snapshot_create(sid, req.label)
    metrics.inc("sandbox_manager_snapshots_total")
    return row


@app.post("/api/sandboxes/{sid}/restore", dependencies=[Depends(require_write)])
def restore_snapshot(sid: str, req: RestoreRequest) -> dict:
    return manager.snapshot_restore(sid, req.snapshot_id)


@app.get("/api/snapshots/{snap_id}/download", dependencies=[Depends(require_admin)])
def download_snapshot(snap_id: str) -> FileResponse:
    snap, path = manager.snapshot_path(snap_id)
    return FileResponse(path, media_type="application/gzip", filename=Path(path).name)


@app.delete("/api/snapshots/{snap_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_snapshot(snap_id: str) -> Response:
    manager.snapshot_delete(snap_id)
    return Response(status_code=204)


# --------------------------------------------------------------------- TLS


@app.get("/api/tls", dependencies=[Depends(require_admin)])
def tls_state() -> dict:
    return {
        "enabled": config.TLS_ENABLED,
        "redirect_port": config.PLAIN_PORT,
        "cert_path": config.TLS_CERT,
        "key_path": config.TLS_KEY,
        "info": tlsutil.certificate_info(),
        "hosts": [h for h in config.TLS_HOSTS.split(",") if h.strip()],
    }


@app.post("/api/tls", dependencies=[Depends(require_admin)])
def tls_generate(req: TLSRequest) -> dict:
    """Write a self-signed pair. Takes effect on the next manager restart."""
    if req.regenerate:
        for path in (config.TLS_CERT, config.TLS_KEY):
            try:
                Path(path).unlink()
            except OSError:
                pass
    cert, key = tlsutil.ensure_cert(req.hosts or None)
    return {
        "cert_path": cert,
        "key_path": key,
        "info": tlsutil.certificate_info(),
        "note": "restart the manager (POST /api/update {restart:true} or compose restart) "
        "for the new certificate to be served",
    }


# --------------------------------------------------------------------- terminal


@app.websocket("/ws/term/{sid}")
async def terminal_ws(websocket: WebSocket, sid: str) -> None:
    if not config.TERMINAL_ENABLED:
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR, reason="terminal disabled")
        return
    # Preferred: a single-use ticket minted over the authenticated HTTP API, so
    # the long-lived key never appears in a URL. `key=` stays for scripts.
    ticket = websocket.query_params.get("ticket", "")
    if ticket:
        label = terminal.consume_ticket(ticket, sid)
        if label is None:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="bad ticket")
            return
        who = Principal(label=label, scope="write", source="ticket")
    else:
        who = authenticate_token(websocket.query_params.get("key", ""))
        if who is None or not scope_allows(who.scope, "write"):
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="bad key")
            return

    try:
        cols = int(websocket.query_params.get("cols") or 100)
        rows = int(websocket.query_params.get("rows") or 30)
    except ValueError:
        cols, rows = 100, 30

    await websocket.accept()
    try:
        session = await asyncio.to_thread(manager.open_terminal, sid, cols, rows)
    except SandboxError as exc:
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
        return
    except Exception as exc:  # noqa: BLE001
        await websocket.send_json({"type": "error", "message": scrub(exc)})
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
        return

    metrics.inc("sandbox_manager_terminal_sessions_total")
    log.info("terminal opened for %s by '%s'", sid, who.label)
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def pump() -> None:
        while not session.finished:
            data = session.recv()
            if data:
                loop.call_soon_threadsafe(queue.put_nowait, data)

    reader = asyncio.create_task(asyncio.to_thread(pump))

    async def send_output() -> None:
        while True:
            chunk = await queue.get()
            await websocket.send_bytes(chunk)

    writer = asyncio.create_task(send_output())

    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            if message.get("bytes"):
                session.write(message["bytes"])
                continue
            text = message.get("text") or ""
            if not text:
                continue
            if text.startswith('{"type":"resize"'):
                import json as _json

                try:
                    payload = _json.loads(text)
                    session.resize(int(payload.get("cols", 100)), int(payload.get("rows", 30)))
                except (ValueError, TypeError):
                    pass
                continue
            session.write(text.encode())
    except WebSocketDisconnect:
        pass
    finally:
        for task in (writer, reader):
            task.cancel()
        await asyncio.to_thread(session.close)
        log.info("terminal closed for %s", sid)
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------- share API


@app.get("/api/share/{token}", response_model=SandboxPublic)
def share_info(token: str) -> SandboxPublic:
    return manager.public_info(manager.find_by_share(token))


@app.post("/api/share/{token}/exec", response_model=ExecResult)
def share_exec(token: str, req: ExecRequest) -> ExecResult:
    record = manager.find_by_share(token)
    return ExecResult(**manager.exec_command(record["id"], req.command, req.timeout, req.workdir))


@app.get("/api/share/{token}/files")
def share_download(token: str, path: str = Query(...)) -> Response:
    record = manager.find_by_share(token)
    return Response(content=manager.read_file(record["id"], path), media_type="application/octet-stream")


@app.put("/api/share/{token}/files")
async def share_upload(token: str, request: Request, path: str = Query(...)) -> dict:
    record = manager.find_by_share(token)
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="empty body")
    written = await asyncio.to_thread(manager.write_file, record["id"], path, body, 0o644)
    return {"path": written, "bytes": len(body)}
