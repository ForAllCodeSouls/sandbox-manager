"""HTTP API + built-in web console. Every /api/* endpoint except share links needs an API key."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config, logbuf
from .models import (
    CreateSandboxRequest,
    ExecRequest,
    ExecResult,
    RenewRequest,
    SandboxInfo,
    SandboxPublic,
    SshInfo,
    UpdateRequest,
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not config.API_KEY:
        raise RuntimeError("SANDBOX_API_KEY is empty; refusing to start an unauthenticated manager")
    await asyncio.to_thread(manager.startup)
    await manager.start_gc()
    await manager.start_updater()
    log.info("sandbox manager ready")
    try:
        yield
    finally:
        await manager.stop_updater()
        await manager.stop_gc()


app = FastAPI(
    title="Sandbox Manager",
    description="Issue throw-away, isolated development containers to any caller.",
    version="1.1.0",
    lifespan=lifespan,
)


_AUTH_FAILS: dict[str, list[float]] = {}
_AUTH_WINDOW = 60.0
_AUTH_MAX_FAILS = 10


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "?"


def require_api_key(request: Request) -> None:
    header = request.headers.get("authorization", "")
    token = header[7:] if header[:7].lower() == "bearer " else request.headers.get("x-api-key", "")
    token = token.strip()
    expected = (config.API_KEY or "").strip()
    if expected and token and secrets.compare_digest(token, expected):
        return

    # Throttle guessing: the console sits on a public port, and `docker exec`
    # style keys are not brute-force proof on their own.
    ip = _client_ip(request)
    now = time.time()
    hits = [t for t in _AUTH_FAILS.get(ip, []) if now - t < _AUTH_WINDOW]
    hits.append(now)
    _AUTH_FAILS[ip] = hits
    if len(hits) > _AUTH_MAX_FAILS:
        log.warning("auth throttled for %s (%d failures/min)", ip, len(hits))
        raise HTTPException(status_code=429, detail="too many failed auth attempts, wait a minute")
    raise HTTPException(status_code=401, detail="invalid or missing API key")


@app.exception_handler(SandboxError)
async def sandbox_error_handler(_request: Request, exc: SandboxError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Never hand back a bare 'Internal Server Error' - say what actually broke."""
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    detail = f"{type(exc).__name__}: {exc}"
    if len(detail) > 500:
        detail = detail[:497] + "..."
    return JSONResponse(status_code=500, content={"detail": detail})


# --------------------------------------------------------------------- UI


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


@app.get("/api/info", dependencies=[Depends(require_api_key)])
def api_info() -> dict:
    return {
        "name": "sandbox-manager",
        "endpoints": {
            "POST /api/sandboxes": "create a throw-away sandbox (returns ssh private key once)",
            "GET /api/sandboxes": "list live sandboxes",
            "GET /api/sandboxes/{id}": "inspect one sandbox",
            "POST /api/sandboxes/{id}/exec": "run a shell command inside the sandbox",
            "PUT /api/sandboxes/{id}/files?path=": "upload a file (raw body)",
            "GET /api/sandboxes/{id}/files?path=": "download a file",
            "POST /api/sandboxes/{id}/renew": "extend the lifetime",
            "POST /api/sandboxes/{id}/share": "issue a read/exec share link",
            "DELETE /api/sandboxes/{id}/share": "revoke the share link",
            "DELETE /api/sandboxes/{id}": "destroy the sandbox and its volumes",
            "GET /api/logs": "recent manager log lines (for copy/paste debugging)",
            "GET /api/sandboxes/{id}/ssh-key": "show the stored ssh private key again",
            "GET /api/update": "registry digest vs running digest (no pull)",
            "POST /api/update": "pull the manager image now; {restart: true} restarts it",
        },
        "workspace": "/workspace",
    }


@app.get("/api/logs", dependencies=[Depends(require_api_key)])
def api_logs(lines: int = Query(default=300, ge=1, le=2000)) -> dict:
    """Recent log lines, newest last. Handy for grabbing a traceback from the page."""
    rows = logbuf.tail(lines)
    return {"lines": rows, "text": "\n".join(rows), "count": len(rows)}


@app.get("/api/update", dependencies=[Depends(require_api_key)])
def api_update_status() -> dict:
    """Registry digest vs running digest. No pull, safe to poll."""
    try:
        return manager.update_status()
    except Exception as exc:  # noqa: BLE001 - surface docker's wording
        raise SandboxError(f"cannot check for updates: {scrub(exc)}", 500) from exc


@app.post("/api/update", dependencies=[Depends(require_api_key)])
def api_update_apply(req: UpdateRequest) -> dict:
    """Pull `:latest` now. With restart=true the manager restarts itself."""
    try:
        return manager.update_now(restart=req.restart)
    except Exception as exc:  # noqa: BLE001
        raise SandboxError(f"update failed: {scrub(exc)}", 500) from exc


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


@app.get("/api/sandboxes", response_model=list[SandboxInfo], dependencies=[Depends(require_api_key)])
def list_sandboxes(request: Request) -> list[SandboxInfo]:
    return [_rehost(info, request) for info in manager.list()]


@app.post("/api/sandboxes", status_code=201, dependencies=[Depends(require_api_key)])
def create_sandbox(req: CreateSandboxRequest, request: Request) -> dict:
    info, private_key = manager.create(req)
    payload = _rehost(info, request).model_dump()
    if payload.get("ssh") and private_key:
        payload["ssh"]["private_key"] = private_key
    return payload


@app.get(
    "/api/sandboxes/{sid}", response_model=SandboxInfo, dependencies=[Depends(require_api_key)]
)
def get_sandbox(sid: str, request: Request) -> SandboxInfo:
    return _rehost(manager.get(sid), request)


@app.delete("/api/sandboxes/{sid}", status_code=204, dependencies=[Depends(require_api_key)])
def delete_sandbox(sid: str) -> Response:
    manager.delete(sid)
    return Response(status_code=204)


@app.post(
    "/api/sandboxes/{sid}/renew",
    response_model=SandboxInfo,
    dependencies=[Depends(require_api_key)],
)
def renew_sandbox(sid: str, req: RenewRequest, request: Request) -> SandboxInfo:
    return _rehost(manager.renew(sid, req.ttl_seconds), request)


@app.post(
    "/api/sandboxes/{sid}/exec",
    response_model=ExecResult,
    dependencies=[Depends(require_api_key)],
)
def exec_in_sandbox(sid: str, req: ExecRequest) -> ExecResult:
    return ExecResult(**manager.exec_command(sid, req.command, req.timeout, req.workdir))


@app.get("/api/sandboxes/{sid}/files", dependencies=[Depends(require_api_key)])
def download_file(
    sid: str,
    path: str = Query(..., description="Absolute (/workspace/...) or workspace-relative path"),
) -> Response:
    data = manager.read_file(sid, path)
    return Response(content=data, media_type="application/octet-stream")


@app.put("/api/sandboxes/{sid}/files", dependencies=[Depends(require_api_key)])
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


@app.get("/api/sandboxes/{sid}/ssh-key", dependencies=[Depends(require_api_key)])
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
    dependencies=[Depends(require_api_key)],
)
def rotate_ssh_key(sid: str, request: Request) -> SshInfo:
    info = manager.get(sid)
    if not info.ssh:
        raise HTTPException(status_code=400, detail="this sandbox has no ssh endpoint")
    private_key = manager.rotate_ssh_key(sid)
    # Re-read the record: the stored public key has just been replaced, and the
    # console shows it next to the private one.
    fresh = _rehost(manager.get(sid), request)
    return fresh.ssh.model_copy(update={"private_key": private_key})


@app.post("/api/sandboxes/{sid}/share", dependencies=[Depends(require_api_key)])
def create_share(sid: str, request: Request) -> dict:
    token = manager.rotate_share(sid)
    base = str(request.base_url).rstrip("/")
    return {
        "token": token,
        "path": f"/s/{token}",
        "url": f"{base}/s/{token}",
        "scope": "exec + file read/write only; cannot delete or renew the sandbox",
    }


@app.delete("/api/sandboxes/{sid}/share", status_code=204, dependencies=[Depends(require_api_key)])
def revoke_share(sid: str) -> Response:
    manager.revoke_share(sid)
    return Response(status_code=204)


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
