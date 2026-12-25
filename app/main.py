"""HTTP API + built-in web console.

Auth is per-key with scopes (`read` / `write` / `admin`). The bootstrap key in
SANDBOX_API_KEY is always admin; issued keys live hashed in sqlite so several
can exist at once and rotation is a two-step dance instead of a restart.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import uuid
from urllib.parse import unquote, urlsplit
import re
import io
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
from typing import Optional

import httpx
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
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import (
    auth,
    config,
    health,
    history,
    jobs,
    logbuf,
    metrics,
    notify,
    oidc,
    profile,
    terminal,
    tlsutil,
)
from .auth import (
    Principal,
    authenticate_token,
    require_admin,
    require_read,
    require_write,
    scope_allows,
)
from .models import (
    CloneRequest,
    CreateSandboxRequest,
    ExecRequest,
    ExecResult,
    KeyCreateRequest,
    MkdirRequest,
    PruneRequest,
    RenameRequest,
    RenewRequest,
    SandboxInfo,
    RestoreRequest,
    RestoreTrashRequest,
    SandboxPatch,
    SandboxPublic,
    SnapshotNoteRequest,
    SessionRequest,
    SnapshotRequest,
    SshInfo,
    TLSRequest,
    UpdateRequest,
)
from .sandbox import SandboxError, manager, scrub, ssh_command
from .store import EXPORT_TABLES, status_bounds

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("manager")
logbuf.install(getattr(logging, config.LOG_LEVEL, logging.INFO))

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = STATIC_DIR / "index.html"

_redirect = tlsutil.RedirectServer()

# Job handlers are registered by kind, not passed in at submit time, so a job
# that was still queued when the manager restarted can be rebuilt from its saved
# payload instead of turning into "interrupted by manager restart".
jobs.register("snapshot", manager.snapshot_create)
jobs.register("restore", manager.snapshot_restore)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not config.API_KEY:
        raise RuntimeError("SANDBOX_API_KEY is empty; refusing to start an unauthenticated manager")
    await asyncio.to_thread(manager.startup)
    auth.bind_store(manager.store)
    # One connection pool for the whole proxy, not one per request.
    app.state.http = httpx.AsyncClient(
        timeout=httpx.Timeout(config.PORT_PROXY_TIMEOUT, connect=10.0),
        limits=httpx.Limits(max_connections=128, max_keepalive_connections=64),
        follow_redirects=False,
    )
    notify.start()
    jobs.init(manager.store)
    history.start(manager)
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
        history.stop()
        jobs.shutdown()
        try:
            manager.store.flush_audit()
        except Exception:  # noqa: BLE001 - a dying process still exits
            log.debug("final audit flush failed", exc_info=True)
        await app.state.http.aclose()


app = FastAPI(
    title="Sandbox Manager",
    description="Issue throw-away, isolated development containers to any caller.",
    version="1.12.0",
    lifespan=lifespan,
    # No anonymous schema: the endpoint inventory is an attacker's map, and the
    # console does not need /docs. Admins can still fetch it from /api/openapi.json.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# 84 KB console + JSON listings compress well; cheap on the manager's CPU.
app.add_middleware(GZipMiddleware, minimum_size=1024)


def _error_body(request: Request, detail) -> dict:
    """Error payload with the request id welded on.

    The console shows `detail` in a toast; without the id the user has no way to
    point at the exact line in /api/logs or the audit trail for the failure.
    """
    body = {"detail": detail}
    rid = getattr(request.state, "request_id", None)
    if rid:
        body["request_id"] = rid
    return body


@app.exception_handler(SandboxError)
async def sandbox_error_handler(request: Request, exc: SandboxError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=_error_body(request, str(exc)))


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # Same shape FastAPI used to produce, so existing clients keep working.
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_body(request, exc.detail),
        headers=getattr(exc, "headers", None),
    )


@app.middleware("http")
async def audit_and_metrics(request: Request, call_next):
    started = time.time()
    # One id that log lines, audit rows and the browser can share.
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers.setdefault("x-request-id", request_id)
    elapsed_ms = int((time.time() - started) * 1000)
    path = request.url.path
    if path.startswith("/api/") or path.startswith("/ws/"):
        klass = f"{response.status_code // 100}xx"
        metrics.inc("sandbox_manager_requests_total", f'method="{request.method}",status="{klass}"')
        metrics.observe(
            "sandbox_manager_request_seconds",
            time.time() - started,
            f'path="{path_family(request.url.path)}",method="{request.method}"',
        )
        if response.status_code in (401, 403, 429):
            metrics.inc("sandbox_manager_auth_failures_total")
        if config.AUDIT_ENABLED:
            who = getattr(request.state, "principal", None)
            row = {
                "ts": int(started),
                "actor": who.label if who else "anonymous",
                # Stable attribution for the per-key usage view; the label above
                # stays the human-readable one and is what the audit table shows.
                "key_id": who.key_id if who else None,
                "scope": who.scope if who else "",
                "ip": auth._client_ip(request),
                "req": request_id,
                "method": request.method,
                "path": path,
                "status": response.status_code,
                "ms": elapsed_ms,
            }
            try:
                manager.store.audit(row)
            except Exception:  # noqa: BLE001 - auditing must never break a request
                log.debug("audit insert failed", exc_info=True)
            try:
                notify.record_audit(row)
            except Exception:  # noqa: BLE001
                log.debug("audit side channel failed", exc_info=True)
    return response


UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


_HEX_ID = re.compile(r"^(?:[0-9a-f]{8,}|sbx_[0-9a-zA-Z]+|\d+)$")


def _etag(payload) -> str:
    """Strong validator over the JSON shape, stable across dict ordering.

    Hashing the serialised body would mean serialising twice; hashing the value
    with sorted keys gives the same answer for the same content and costs one
    dict walk.
    """
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return '"' + hashlib.sha256(raw.encode()).hexdigest()[:32] + '"'


def path_family(path: str) -> str:
    """Collapse ids out of a path so the histogram stays a fixed series set.

    Labelling by raw path would mint a new series per sandbox id and blow up
    Prometheus; labelling by the first segment alone loses the difference
    between a listing and an exec. Two levels with ids masked is the compromise
    that still answers "which endpoint is slow".
    """
    parts = [segment for segment in path.split("/") if segment]
    if not parts:
        return "/"
    if len(parts) > 1 and parts[0] == "api":
        head = parts[:2]
        tail = parts[2:]
    else:
        head = parts[:1]
        tail = parts[1:]
    masked = [":id" if _HEX_ID.match(segment) else segment for segment in tail]
    family = "/" + "/".join(head + masked)
    return family[:80]


@app.middleware("http")
async def csrf_guard(request: Request, call_next):
    """Cookie-authenticated writes must come from our own origin.

    SameSite=Lax already blocks cross-site POSTs, but explicit Origin / Fetch
    metadata checks close the remaining gaps (old browsers, odd proxies) without
    disturbing header-key clients or curl, which send neither header.
    """
    if (
        request.method in UNSAFE_METHODS
        and request.url.path.startswith(("/api/", "/p/"))
        and not request.headers.get("authorization")
        and not request.headers.get("x-api-key")
        and request.cookies.get(auth.SESSION_COOKIE)
    ):
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")
        host = request.headers.get("host", "")
        same = False
        if origin:
            same = urlsplit(origin).netloc == host
        elif site is None or site in ("same-origin", "none"):
            same = True
        if not same:
            return JSONResponse(
                status_code=403,
                content={"detail": "cross-origin request rejected (cookie session)"},
            )
    return await call_next(request)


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
    # Defence in depth for the console, which is same-origin only: no framing,
    # no referrer leakage, and no third-party script/style origins.
    response.headers.setdefault("x-frame-options", "DENY")
    response.headers.setdefault("referrer-policy", "no-referrer")
    response.headers.setdefault("x-content-type-options", "nosniff")
    response.headers.setdefault(
        "content-security-policy",
        "default-src 'self'; img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
        "connect-src 'self' ws: wss:; frame-ancestors 'none'; base-uri 'self'",
    )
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


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    """Liveness only: the process answers. Cheap enough for a 30s healthcheck."""
    return {"status": "ok"}


@app.get("/readyz", include_in_schema=False)
def readyz() -> Response:
    """Readiness: can we actually do our job right now?

    Docker unreachable, sqlite unreadable or the data volume nearly full all
    make the manager useless even though the process is alive.
    """
    problems: list[str] = []
    try:
        manager.client.ping()
    except Exception as exc:  # noqa: BLE001
        problems.append(f"docker: {type(exc).__name__}")
    try:
        manager.store.count()
    except Exception as exc:  # noqa: BLE001
        problems.append(f"sqlite: {type(exc).__name__}")
    try:
        report = manager.disk_report()
        if report.get("disk_pressure"):
            problems.append(f"disk: {report.get('data_used_percent')}% used")
    except Exception:  # noqa: BLE001 - a slow df must not fail readiness by itself
        log.debug("readyz: disk probe failed", exc_info=True)
    if problems:
        return JSONResponse({"status": "degraded", "problems": problems}, status_code=503)
    return JSONResponse({"status": "ready"})


@app.get("/api/openapi.json", dependencies=[Depends(require_admin)], include_in_schema=False)
def openapi_for_admins() -> JSONResponse:
    """The schema stays available, just not to the public internet."""
    return JSONResponse(app.openapi())


def drift_every() -> Optional[int]:
    """How often the GC loop re-measures drift, or None when it never does.

    `SANDBOX_DRIFT_CHECK=0` is a supported setting: the loop only runs the
    check while the interval is positive. Handing 0 to the console made it
    print "每 0 分钟自动扫一次", and made the staleness rule fall back to a
    5-minute yardstick -- so a reading nobody is refreshing got flagged
    "巡检可能卡住了" forever. Off is not "every zero seconds" (1.9.27).
    """
    return config.DRIFT_CHECK if config.DRIFT_CHECK > 0 else None


def drift_age(drift: Optional[dict]) -> Optional[int]:
    """Seconds since the drift summary was written, or None if there is none.

    One reader for the metric, the maintenance panel and the metric-history
    sampler: two call sites computing "now - checked_at" independently is how
    they end up disagreeing by a rounding rule.
    """
    if not drift:
        return None
    checked = drift.get("checked_at")
    if not isinstance(checked, (int, float)):
        return None
    return max(0, int(time.time() - checked))


@app.get("/metrics", include_in_schema=False)
def prometheus(request: Request) -> Response:
    if not config.METRICS_ENABLED:
        raise HTTPException(status_code=404, detail="metrics disabled")
    # Prometheus cannot send a bearer header by default, so accept ?key= too.
    token = (
        request.query_params.get("key")
        or request.headers.get("x-api-key")
        or (request.headers.get("authorization", "")[7:].strip()
            if request.headers.get("authorization", "")[:7].lower() == "bearer " else "")
    )
    who = None
    if token:
        who = auth.authenticate_token(token)
    if who is None:
        cookie = request.cookies.get(auth.SESSION_COOKIE)
        who = auth.read_session(cookie) if cookie else None
    if who is None:
        raise HTTPException(status_code=401, detail="metrics need a valid key (?key= or X-API-Key)")
    totals = {"total": 0, "running": 0}
    try:
        counts = manager.status_counts()
        totals["total"] = counts["total"]
        totals["running"] = counts["running"]
    except Exception:  # noqa: BLE001 - scrape must not fail because docker is slow
        log.debug("metrics: could not count sandboxes", exc_info=True)
    extra = {
        "sandbox_manager_sandboxes": totals["total"],
        "sandbox_manager_sandboxes_running": totals["running"],
        "sandbox_manager_sandboxes_paused": totals.get("paused", 0),
        "sandbox_manager_jobs_pending": jobs.pending(),
        "sandbox_manager_jobs_inflight": jobs.inflight(),
        "sandbox_manager_jobs_failed": jobs.failed(),
    }
    try:
        snaps = manager.store.snapshot_stats()
        extra["sandbox_manager_snapshots_stored"] = snaps["count"]
        extra["sandbox_manager_snapshots_bytes"] = snaps["bytes"]
        # Rows written before 1.6.6 have no digest; a non-zero value here is the
        # operator's cue to re-snapshot the ones that matter.
        extra["sandbox_manager_snapshots_without_digest"] = snaps["unsigned"]
    except Exception:  # noqa: BLE001
        log.debug("metrics: could not aggregate snapshots", exc_info=True)
    try:
        extra["sandbox_manager_backup_age_seconds"] = manager.backup_age()
    except Exception:  # noqa: BLE001
        pass
    # Drift is read from the last GC pass, never measured here: a scrape must not
    # walk every container and volume on the host.
    drift = manager.last_drift()
    if drift:
        extra["sandbox_manager_drift_missing"] = drift["missing"]
        extra["sandbox_manager_drift_orphan_containers"] = drift["orphan_containers"]
        extra["sandbox_manager_drift_orphan_volumes"] = drift["orphan_volumes"]
        # 1.9.26: counts say "clean", the age says whether anyone looked lately.
        # An alerting rule on the counts alone cannot tell a 5-minute-old reading
        # from a 6-hour-old one left behind by a stuck GC loop.
        age = drift_age(drift)
        if age is not None:
            extra["sandbox_manager_drift_age_seconds"] = age
        # 1.9.28: rows the daemon refused to describe. Kept out of the alerting
        # "is it clean" answer on purpose -- a scanner that cannot see one row
        # has not proven the host clean, and a counter that is absent when there
        # is no reading beats a zero nobody can interpret.
        unread = drift.get("unread")
        if isinstance(unread, int):
            extra["sandbox_manager_drift_unread"] = unread
    body = metrics.render(extra)
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4")


# Human descriptions for the routes below. Anything not listed here still shows
# up in /api/info with its FastAPI summary, so the table cannot silently drift
# when a route is added.
_ENDPOINT_HINTS = {
    "DELETE /api/sandboxes/{id}/files?path=": "delete a file or an empty directory",
    "POST /api/sandboxes/{id}/files/mkdir": "create a directory {path}",
    "POST /api/sandboxes/{id}/files/rename": "rename or move {path} to {to}",
    "GET /api/audit/verify": "recompute the audit hash chain and check the anchor",
    "GET /api/audit/anchor": "the durable audit head and whether it still holds (no chain walk)",
    "GET /api/usage": "calls, errors and latency per key (?since=&until=&key=&actor=)",
    "POST /api/sandboxes": "create a throw-away sandbox (returns ssh private key once)",
    "GET /api/templates": "image presets available to create",
    "GET /api/sandboxes": "list live sandboxes (?label=key=value, ?q=name/note)",
    "GET /api/sandboxes/{id}": "inspect one sandbox",
    "PATCH /api/sandboxes/{id}": "rename, note, labels (bookkeeping only)",
    "GET /api/sandboxes/{id}/stats": "live cpu / memory / pids / disk for one sandbox",
    "GET /api/host": "host capacity and totals",
    "POST /api/sandboxes/{id}/exec": "run a shell command inside the sandbox",
    "PUT /api/sandboxes/{id}/files?path=": "upload a file (raw body)",
    "GET /api/sandboxes/{id}/files?path=": "download a file / list a directory",
    "POST /api/sandboxes/{id}/renew": "extend the lifetime",
    "POST /api/sandboxes/{id}/share": "issue one more read/exec share link",
    "GET /api/sandboxes/{id}/shares": "links this sandbox issued (no tokens)",
    "DELETE /api/sandboxes/{id}/shares/{share}": "revoke one link",
    "DELETE /api/sandboxes/{id}/share": "revoke every link at once",
    "DELETE /api/sandboxes/{id}": "destroy the sandbox and its volumes",
    "GET /api/sandboxes/{id}/snapshots": "list snapshots of a sandbox",
    "POST /api/sandboxes/{id}/snapshots": "tar both volumes now",
    "POST /api/sandboxes/{id}/restore": "restore a snapshot into the sandbox",
    "POST /api/sandboxes/{id}/clone": "fork a new sandbox from one of its snapshots",
    "GET /api/snapshots/{id}/download": "download the archive",
    "DELETE /api/snapshots/{id}": "delete a snapshot",
    "PATCH /api/snapshots/{id}": "rename or annotate a snapshot (label + one-line note)",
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
    "GET /api/sandboxes/{id}/logs": "container stdout/stderr (?tail=200 or ?since=)",
    "POST /api/sandboxes/{id}/freeze": "docker pause: cpu off, memory kept, TTL frozen",
    "POST /api/sandboxes/{id}/thaw": "unpause and give the frozen time back",
    "GET /api/jobs": "background snapshot/restore jobs and their state",
    "GET /api/jobs/{id}": "one job: queued/running/done/failed (+ result)",
    "POST /api/jobs/{id}/cancel": "withdraw a job that has not started yet",
    "GET /api/metrics/history": "rolling gauges (counts, rss, cpu, disk) for the console sparklines",
    "GET /api/recordings": "asciinema .cast files written by the browser terminal",
    "GET /api/recordings/{name}": "download one cast file",
    "GET /api/maintenance": "disk pressure, idle policy, backups, side channels",
    "POST /api/maintenance/prune": "dangling images + stale runtime tags (dry_run supported)",
    "POST /api/maintenance/reconcile": "diff database vs docker engine (?repair=true fixes)",
    "GET /api/maintenance/drift": "last drift reading (counts; ?fresh=true measures now)",
    "GET /api/maintenance/snapshots": "snapshot retention plan: ttl, per-row expiry, what is already due",
    "GET /api/maintenance/docker": "self-built unix-socket client: ping, engine version, counts",
    "POST /api/maintenance/snapshots/repair": "pull missing local snapshot archives back from s3",
    "POST /api/maintenance/snapshots/digest": "backfill sha256 for snapshots that have none",
    "POST /api/maintenance/backup": "VACUUM INTO a sqlite copy, old ones rotated",
    "POST /api/maintenance/backup/daily": "one database copy per UTC day (second call is a no-op)",
    "GET /api/maintenance/backups": "list the sqlite copies and full bundles",
    "GET /api/maintenance/backups/latest": "download the newest archive",
    "GET /api/maintenance/export/{table}": "one table as csv (whitelist, secrets dropped)",
    "GET /api/maintenance/backups/{name}": "download an archive (X-SHA256 header)",
    "POST /api/maintenance/backups/{name}/verify": "re-hash an archive against its .sha256",
    "GET /api/audit/export": "audit trail as csv/json (?since=&until=&actor=)",
    "POST /api/session": "trade a key for a HttpOnly console cookie",
    "DELETE /api/session": "drop that cookie",
    "GET /api/oidc/login": "start the OIDC code flow (when configured)",
    "GET /api/oidc/callback": "provider redirect target; sets the session cookie",
    "GET /api/compose": "rendered compose file matching this build",
    "GET /api/snapshots/{id}/diff": "added/removed files vs live or another snapshot",
    "/p/{id}/{port}/": "http proxy to a service inside the sandbox",
    "/p/{id}/{port}/ (ws)": "websocket proxy to a service inside the sandbox",
}


def _route_sig(method: str, path: str) -> str:
    return method.upper() + " " + re.sub(r"\{[^}]+\}", "{}", path)


def _endpoints_doc() -> dict:
    curated = {}
    for key, text in _ENDPOINT_HINTS.items():
        method, _, path = key.partition(" ")
        if not path:
            path = method
            method = "GET"
        curated[_route_sig(method, path.split("?")[0])] = text
    out: dict[str, str] = {}
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path or path.startswith("/static") or path in ("/", "/index.html", "/favicon.ico"):
            continue
        methods = sorted(getattr(route, "methods", None) or [])
        if not methods:
            if route.__class__.__name__ != "WebSocketRoute":
                continue
            methods = ["WS"]
        for method in methods:
            if method in ("HEAD", "OPTIONS"):
                continue
            label = curated.get(_route_sig(method if method != "WS" else "GET", path))
            if not label:
                summary = getattr(route, "summary", None)
                if not summary:
                    doc = (getattr(route, "description", "") or "").strip()
                    summary = doc.splitlines()[0] if doc else ""
                if not summary:
                    summary = (getattr(route, "name", "") or "no description").replace("_", " ")
                label = summary.strip()
                if method == "WS":
                    label += " (websocket)"
            display = ("WS " if method == "WS" else method + " ") + path
            out[display] = label
    return out


@app.get("/api/info", dependencies=[Depends(require_read)])
def api_info(request: Request) -> dict:
    who = request.state.principal
    tel = None
    if config.TLS_ENABLED:
        tel = {"enabled": True, "redirect_port": config.PLAIN_PORT, "cert": tlsutil.certificate_info()}
    return {
        "name": "sandbox-manager",
        "version": "1.12.0",
        "node": config.NODE_NAME,
        "caller": {
            "label": who.label,
            "scope": who.scope,
            "max_sandboxes": who.max_sandboxes,
            "max_ttl": who.max_ttl,
            "rpm": who.rpm,
        },
        "endpoints": _endpoints_doc(),
        "workspace": "/workspace",
        "docker_client": config.DOCKER_CLIENT,
        "tls": tel,
    }


@app.get("/api/logs", dependencies=[Depends(require_read)])
def api_logs(lines: int = Query(default=300, ge=1, le=2000), grep: Optional[str] = None) -> dict:
    """Recent log lines, newest last. Handy for grabbing a traceback from the page.

    ``grep`` is a plain case-insensitive substring filter, applied after the tail
    so it never has to scan the whole ring, and it is the fastest way to pull the
    one traceback that mentions a sandbox id or a request id.
    """
    rows = logbuf.tail(lines)
    if grep:
        needle = grep.lower()
        rows = [row for row in rows if needle in row.lower()]
    return {"lines": rows, "text": "\n".join(rows), "count": len(rows), "grep": grep or None}


@app.get("/api/audit/verify", dependencies=[Depends(require_admin)])
def api_audit_verify(limit: Optional[int] = Query(default=None, ge=1, le=200000)) -> dict:
    """Recompute the audit hash chain, then compare the head with the anchor file.

    A break means the log was edited outside the manager. `anchor` says whether the
    newest row still has the hash the manager stamped to disk earlier, which is the
    one thing a full chain rebuild cannot fake.
    """
    return manager.store.audit_verify(limit=limit)


@app.get("/api/audit/anchor", dependencies=[Depends(require_admin)])
def api_audit_anchor() -> dict:
    """Where the audit head was last written down, and whether that promise holds.

    Cheap on purpose: the console asks this when the audit panel opens and after
    every manual verify, so it reads one small file and compares it with two
    indexed rows. `GET /api/audit/verify` stays the expensive one — it walks
    every retained row of the chain.
    """
    return manager.store.audit_anchor_state()


_AUDIT_SANDBOX = re.compile(r"^/api/sandboxes/([^/?#]+)")


def _sandbox_key(raw: str) -> str:
    """The id part of a path, normalised the way the console normalises it."""
    return re.sub(r"[^0-9a-zA-Z]", "", str(raw)).lower()


def _label_audit_sandboxes(rows: list) -> list:
    """Attach the sandbox an audit path names, or None when it is gone.

    Until 1.9.44 the console resolved `/api/sandboxes/<id>/...` against the list
    *it* had loaded. That list is a poll behind: a box created from the CLI a
    minute ago was not in it yet, so its own rows looked like orphans and offered
    no door; a box deleted a minute ago still was, so its rows offered a door
    onto nothing. The answer now comes from the database at read time, one extra
    query per page -- and `None` genuinely means the box is gone.
    """
    wanted = set()
    marked = []
    for row in rows:
        row["sandbox"] = None
        hit = _AUDIT_SANDBOX.match(str(row.get("path") or ""))
        key = _sandbox_key(unquote(hit.group(1))) if hit else ""
        marked.append((row, key))
        if key:
            wanted.add(key)
    if not wanted:
        return rows
    known = manager.store.sandbox_names()
    for row, key in marked:
        if key:
            row["sandbox"] = known.get(key)
    return rows


def _label_job_sandboxes(rows: list) -> list:
    """Attach the sandbox a job was about, or None when it is gone.

    1.9.40 taught a job row to name its sandbox, but the console resolved that
    name against the list *it* had polled -- the same one-beat-behind list that
    made audit rows lie until 1.9.44. A box created from the CLI a minute ago
    wore "（已删）" on its own snapshot job; a box deleted a minute ago still
    offered a door onto nothing. The answer now comes from the database, one
    extra query per listing, and `None` genuinely means the box is gone.
    """
    marked = []
    wanted = set()
    for row in rows:
        row["sandbox"] = None
        payload = row.get("payload")
        sid = payload.get("sid") if isinstance(payload, dict) else None
        key = _sandbox_key(str(sid)) if sid else ""
        marked.append((row, key))
        if key:
            wanted.add(key)
    if not wanted:
        return rows
    known = manager.store.sandbox_names()
    for row, key in marked:
        if key:
            row["sandbox"] = known.get(key)
    return rows


@app.get("/api/audit", dependencies=[Depends(require_admin)])
def api_audit(limit: int = Query(default=100, ge=1, le=500),
              offset: int = Query(default=0, ge=0, le=1_000_000), actor: Optional[str] = None,
              req: Optional[str] = None, since: Optional[int] = None,
              until: Optional[int] = None,
              status: Optional[str] = Query(default=None, description="404 or 4xx"),
              method: Optional[str] = Query(default=None, description="GET / PUT / POST"),
              key: Optional[str] = Query(default=None, max_length=64,
                                         description="api_keys.id, exact")) -> dict:
    """Recent API calls, newest first, one page at a time.

    The console's audit panel filters by actor, request id, time window and class
    of answer; all of it is server side so the browser never pulls 500 rows to
    throw 480 of them away. 1.9.35: `offset` walks older rows and `total` says how
    many the filter matches, so the panel can page instead of stopping at the
    newest hundred and calling that the trail.

    1.9.50: `key` narrows by `api_keys.id` instead of by label. Two keys may share
    a label (one revoked, one reissued), and 1.9.47's "记录" door sent the label --
    so clicking one key's trail showed the other key's calls too, and nothing on
    screen said so. `key` and `actor` are separate conditions and can be combined.
    """
    try:
        rows = manager.store.audit_tail(limit, actor, req, since=since, until=until,
                                        status=status, offset=offset, method=method, key=key)
        total = manager.store.audit_count(actor, req, since=since, until=until, status=status,
                                          method=method, key=key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _label_audit_sandboxes(rows)
    return {"items": rows, "count": len(rows), "total": total,
            "offset": offset, "limit": limit}


@app.get("/api/usage", dependencies=[Depends(require_admin)])
def api_usage(request: Request, response: Response, since: Optional[int] = None,
              until: Optional[int] = None, key: Optional[str] = None,
              actor: Optional[str] = None):
    """Per-key call counts, error counts and latency, straight off the audit table.

    `key_id` is what the numbers are grouped by, so revoking or renaming a key
    does not fracture its history. The window is optional: without it the answer
    covers whatever the audit retention still holds, which is also the only
    thing an operator can act on.
    """
    if since is not None and until is not None and since > until:
        raise HTTPException(status_code=400, detail="since must be <= until")
    payload = manager.store.usage_by_key(since=since, until=until, key=key, actor=actor)
    # Deliberately no ETag: this endpoint is audited like every other call, so
    # asking for it always appends a row and the numbers are never the same
    # twice. A validator here would cost a hash of the whole payload and never
    # hit 304 — `no-store` is the honest answer instead.
    response.headers["Cache-Control"] = "no-store"
    return payload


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
            "max_sandboxes": row.get("max_sandboxes"),
            "max_ttl": row.get("max_ttl"),
            "rpm": row.get("rpm"),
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
            "max_sandboxes": None,
            "max_ttl": None,
            "rpm": None,
            "bootstrap": True,
        },
    )
    return {"items": items, "count": len(items)}


@app.post("/api/keys", status_code=201, dependencies=[Depends(require_admin)])
def create_key(req: KeyCreateRequest) -> dict:
    raw, digest, prefix = auth.mint_key()
    key_id = secrets.token_hex(8)
    max_sandboxes = req.max_sandboxes if req.max_sandboxes is not None else config.KEY_MAX_SANDBOXES
    max_ttl = req.max_ttl if req.max_ttl is not None else config.KEY_MAX_TTL
    rpm = req.rpm if req.rpm is not None else config.KEY_RPM
    manager.store.insert_key(
        {
            "id": key_id,
            "label": req.label.strip(),
            "hash": digest,
            "prefix": prefix,
            "scope": req.scope,
            "created_at": int(time.time()),
            "max_sandboxes": max_sandboxes or None,
            "max_ttl": max_ttl or None,
            "rpm": rpm or None,
        }
    )
    log.info("issued API key '%s' (scope=%s)", req.label, req.scope)
    return {
        "id": key_id,
        "label": req.label,
        "scope": req.scope,
        "prefix": prefix,
        "max_sandboxes": max_sandboxes or None,
        "max_ttl": max_ttl or None,
        "rpm": rpm or None,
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
def list_sandboxes(
    request: Request,
    response: Response,
    label: Optional[str] = Query(None, description="only sandboxes carrying key=value"),
    q: Optional[str] = Query(None, description="substring of the name or the note"),
):
    items = manager.list()
    if label:
        key, _, want = label.partition("=")
        key = key.strip()
        if not key:
            raise HTTPException(status_code=400, detail="label filter needs key=value")
        if _:
            items = [i for i in items if i.labels.get(key) == want]
        else:
            items = [i for i in items if key in i.labels]
    if q:
        needle = q.strip().lower()
        items = [
            i for i in items
            if needle in i.name.lower() or needle in (i.note or "").lower()
        ]
    # Attach the remembered HEALTHCHECK verdict (app/health.py). The list is
    # polled every 15s, so it must not inspect anything: this is a dict lookup
    # against what the patrol already paid for. None means "nobody has looked
    # yet", which the console renders as nothing at all.
    for info in items:
        if info.health is None:
            info.health = health.lookup(info.id, info.status)
    payload = [_rehost(info, request).model_dump() for info in items]
    # The console polls this every 15s and seldom sees a change. A content hash
    # answers "nothing new" with 304 and an empty body, which matters most on the
    # reverse-proxied deployments where every poll crosses the WAN.
    tag = _etag(payload)
    response.headers["etag"] = tag
    response.headers["cache-control"] = "private, no-cache"
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers={"etag": tag, "cache-control": "private, no-cache"})
    return payload


@app.post("/api/sandboxes", status_code=201)
def create_sandbox(
    req: CreateSandboxRequest,
    request: Request,
    who: Principal = Depends(require_write),
) -> dict:
    info, private_key = manager.create(req, principal=who)
    metrics.inc("sandbox_manager_sandboxes_created_total")
    payload = _rehost(info, request).model_dump()
    if payload.get("ssh") and private_key:
        payload["ssh"]["private_key"] = private_key
    return payload


@app.get(
    "/api/sandboxes/{sid}", response_model=SandboxInfo, dependencies=[Depends(require_read)]
)
def get_sandbox(sid: str, request: Request) -> SandboxInfo:
    info = manager.get(sid)
    # The inspect just happened, so the list's cached verdict is now stale by
    # definition; hand it the fresh one instead of waiting up to a minute.
    health.note(info.id, info.status, info.health)
    return _rehost(info, request)


@app.patch(
    "/api/sandboxes/{sid}",
    response_model=SandboxInfo,
    dependencies=[Depends(require_write)],
)
def patch_sandbox(sid: str, req: SandboxPatch, request: Request) -> SandboxInfo:
    """Rename / annotate. Docker-side labels stay as created: GC reads them, and a
    container's labels cannot be changed in place anyway."""
    info = manager.patch(sid, name=req.name, note=req.note, labels=req.labels)
    return _rehost(info, request)


@app.delete("/api/sandboxes/{sid}", status_code=204, dependencies=[Depends(require_admin)])
def delete_sandbox(sid: str) -> Response:
    manager.delete(sid)
    health.forget(sid)  # a re-created id must not inherit the old verdict
    metrics.inc("sandbox_manager_sandboxes_deleted_total")
    return Response(status_code=204)


# ------------------------------------------------------------------ 回收站
# 1.11.0: deleting used to be the one action with no way back. The bin keeps the
# shape of what was deleted (and the pre-delete snapshot when the operator runs
# with SANDBOX_SNAPSHOT_ON_DELETE); restoring builds a *new* sandbox with the old
# files, because a container that was torn down cannot be resurrected.
@app.get("/api/trash", dependencies=[Depends(require_read)])
def list_trash() -> dict:
    items = manager.trash()
    return {
        "items": items,
        "count": len(items),
        # Say why 恢复 is grey instead of letting the operator discover it by
        # clicking and reading an error.
        "snapshot_on_delete": bool(config.SNAPSHOT_ON_DELETE),
        "keep": int(config.TRASH_MAX),
    }


@app.post("/api/trash/{tid}/restore", dependencies=[Depends(require_write)])
def restore_trash(tid: str, req: RestoreTrashRequest, request: Request) -> dict:
    who = getattr(request.state, "principal", None)
    info, private_key = manager.restore_deleted(
        tid, name=req.name, ttl_seconds=req.ttl_seconds, principal=who
    )
    metrics.inc("sandbox_manager_sandboxes_restored_total")
    payload = _rehost(info, request).model_dump()
    if payload.get("ssh") and private_key:
        payload["ssh"]["private_key"] = private_key
    return payload


@app.delete("/api/trash/{tid}", dependencies=[Depends(require_admin)])
def purge_trash(tid: str) -> dict:
    return manager.purge_trash(tid)


@app.post(
    "/api/sandboxes/{sid}/renew",
    response_model=SandboxInfo,
    dependencies=[Depends(require_write)],
)
def renew_sandbox(sid: str, req: RenewRequest, request: Request) -> SandboxInfo:
    return _rehost(manager.renew(sid, req.ttl_seconds), request)


@app.get("/api/sandboxes/{sid}/stats", dependencies=[Depends(require_read)])
def sandbox_stats(sid: str) -> dict:
    data = manager.stats(sid)
    # Every look at stats is also a sample for the sizing hint below. Cheap: the
    # peak table is one dict, and the caller already paid for the stats call.
    profile.observe(sid, data)
    return data


@app.get("/api/sandboxes/{sid}/profile", dependencies=[Depends(require_read)])
def sandbox_profile(sid: str) -> dict:
    """What this sandbox actually used, and what we would pick if rebuilt.

    Nothing here changes the running container: it answers "if I create this
    again today, what should I ask for". A cold manager (or a sandbox that was
    never polled) answers with the configured defaults and says so.
    """
    # `get()` (not `_must_get`): the same record read also inspects the container,
    # and this sheet is where "should I rebuild it" is decided — a sandbox whose
    # inner sshd died still says `running`, so `health` is the missing half of the
    # answer. One inspect, on a click, never on a poll.
    info = manager.get(sid)
    entry = profile.peaks(sid)
    suggestion = profile.recommend(
        entry,
        default_cpus=float(info.cpus),
        default_memory=str(info.memory),
        default_ttl=int(config.DEFAULT_TTL),
    )
    return {
        "sandbox": sid,
        "name": info.name,
        "status": info.status,
        "health": info.health,
        "ttl_remaining": info.ttl_remaining,
        "permanent": info.permanent,
        **suggestion,
    }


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


def _download_response(
    sid: str, request: Request, path: str, listing: bool = False
) -> Response:
    if listing:
        return JSONResponse(manager.list_dir(sid, path))

    range_header = request.headers.get("range", "")
    if range_header.startswith("bytes=") and "-" in range_header:
        spec = range_header[len("bytes="):].split(",")[0].strip()
        start_text, end_text = spec.split("-", 1)
        try:
            start = int(start_text or 0)
            end = int(end_text) if end_text else None
        except ValueError:
            raise HTTPException(status_code=416, detail="malformed Range header")
        chunk, total = manager.read_file_range(sid, path, start, end)
        last = (end if end is not None else total - 1)
        last = min(last, total - 1)
        headers = {
            "content-range": f"bytes {start}-{last}/{total}",
            "accept-ranges": "bytes",
            "content-length": str(len(chunk)),
        }
        return Response(
            content=chunk, status_code=206, media_type="application/octet-stream", headers=headers
        )

    data = manager.read_file(sid, path)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"accept-ranges": "bytes", "content-length": str(len(data))},
    )


@app.get("/api/sandboxes/{sid}/files", dependencies=[Depends(require_read)])
def download_file(
    sid: str,
    request: Request,
    path: str = Query(..., description="Absolute (/workspace/...) or workspace-relative path"),
    listing: bool = Query(default=False, alias="list", description="return a JSON directory listing"),
) -> Response:
    return _download_response(sid, request, path, listing)


@app.put("/api/sandboxes/{sid}/files", dependencies=[Depends(require_write)])
async def upload_file(
    sid: str,
    request: Request,
    path: str = Query(..., description="Absolute (/workspace/...) or workspace-relative path"),
    mode: Optional[int] = Query(default=None, ge=0o000, le=0o777),
) -> dict:
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > config.MAX_TRANSFER_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"payload larger than {config.MAX_TRANSFER_BYTES} bytes",
        )
    # Read in chunks into a spooled file: anything past a few MB lands on disk
    # instead of RAM, and the single read below avoids the "list + join" double
    # copy that used to peak at twice the payload size.
    total = 0
    spool = tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024)
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > config.MAX_TRANSFER_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"payload larger than {config.MAX_TRANSFER_BYTES} bytes",
                )
            spool.write(chunk)
        if not total:
            raise HTTPException(status_code=400, detail="empty body")
        spool.seek(0)
        body = spool.read()
    finally:
        spool.close()
    written = await asyncio.to_thread(
        manager.write_file, sid, path, body, mode if mode is not None else 0o644
    )
    return {"path": written, "bytes": len(body)}


@app.delete("/api/sandboxes/{sid}/files", dependencies=[Depends(require_write)])
def delete_file(sid: str, path: str = Query(..., description="file or directory to remove")) -> dict:
    """Remove a file or directory inside the sandbox; the workspace root is refused."""
    return manager.remove_path(sid, path)


@app.post("/api/sandboxes/{sid}/files/mkdir", dependencies=[Depends(require_write)])
def make_directory(sid: str, req: MkdirRequest) -> dict:
    return manager.make_dir(sid, req.path)


@app.post("/api/sandboxes/{sid}/files/rename", dependencies=[Depends(require_write)])
def rename_file(sid: str, req: RenameRequest) -> dict:
    return manager.rename_path(sid, req.path, req.to)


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
def create_share(
    sid: str,
    request: Request,
    ttl_seconds: int = Query(default=86400, ge=0, description="0 = no expiry"),
    scope: str = Query(default="exec", pattern="^(read|exec)$"),
    label: Optional[str] = Query(default=None, max_length=64, description="why this link exists"),
    who: Principal = Depends(require_write),
) -> dict:
    """Mint one more link. Issuing does not invalidate the links already out."""
    share = manager.rotate_share(sid, ttl_seconds, scope, label=label, actor=who.label)
    base = str(request.base_url).rstrip("/")
    share["path"] = f"/s/{share['token']}"
    share["url"] = f"{base}/s/{share['token']}"
    share["scope_note"] = (
        "exec + file read/write only; cannot delete or renew the sandbox"
        if scope == "exec"
        else "read-only: info and file download; no exec, no upload"
    )
    return share


@app.get("/api/sandboxes/{sid}/shares", dependencies=[Depends(require_read)])
def list_shares(sid: str) -> dict:
    """The links this sandbox has issued. Never contains a usable token."""
    items = manager.shares(sid)
    return {
        "items": items,
        "active": sum(1 for item in items if item["state"] == "active"),
        "note": "tokens are stored hashed: a link can be revoked but not re-printed",
    }


@app.delete(
    "/api/sandboxes/{sid}/shares/{share_id}", status_code=204,
    dependencies=[Depends(require_write)],
)
def revoke_share_link(sid: str, share_id: str) -> Response:
    if not manager.revoke_share_link(sid, share_id):
        raise HTTPException(status_code=404, detail="no such active share link")
    return Response(status_code=204)


@app.delete("/api/sandboxes/{sid}/share", status_code=204, dependencies=[Depends(require_write)])
def revoke_share(sid: str) -> Response:
    """Kill every link at once, including ones minted before 1.7.0."""
    manager.revoke_share(sid)
    return Response(status_code=204)


# --------------------------------------------------------------------- snapshots


@app.get("/api/sandboxes/{sid}/snapshots", dependencies=[Depends(require_read)])
def list_snapshots(sid: str) -> dict:
    rows = manager.snapshots(sid)
    return {"items": rows, "count": len(rows)}


@app.post("/api/sandboxes/{sid}/snapshots", dependencies=[Depends(require_write)])
def create_snapshot(
    sid: str, req: SnapshotRequest, background: bool = Query(default=False, alias="async")
) -> Response:
    """Tar both volumes. `?async=true` returns 202 + a job instead of hanging."""
    metrics.inc("sandbox_manager_snapshots_total")
    if background:
        try:
            job_id = jobs.submit("snapshot", payload={"sid": sid, "label": req.label})
        except jobs.QueueFull as exc:
            raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "60"}) from exc
        return JSONResponse({"job_id": job_id, "state": "queued"}, status_code=202)
    return JSONResponse(manager.snapshot_create(sid, req.label))


@app.post("/api/sandboxes/{sid}/restore", dependencies=[Depends(require_write)])
def restore_snapshot(
    sid: str, req: RestoreRequest, background: bool = Query(default=False, alias="async")
) -> Response:
    if background:
        try:
            job_id = jobs.submit("restore", payload={"sid": sid, "snap_id": req.snapshot_id})
        except jobs.QueueFull as exc:
            raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "60"}) from exc
        return JSONResponse({"job_id": job_id, "state": "queued"}, status_code=202)
    return JSONResponse(manager.snapshot_restore(sid, req.snapshot_id))


@app.post("/api/sandboxes/{sid}/clone", status_code=201)
def clone_sandbox(
    sid: str,
    req: CloneRequest,
    request: Request,
    who: Principal = Depends(require_write),
) -> dict:
    """Fork `sid` into a new sandbox seeded from one of its snapshots."""
    info, private_key = manager.clone(
        sid,
        req.snapshot_id,
        name=req.name,
        ttl_seconds=req.ttl_seconds,
        principal=who,
    )
    metrics.inc("sandbox_manager_sandboxes_created_total")
    payload = _rehost(info, request).model_dump()
    if payload.get("ssh") and private_key:
        payload["ssh"]["private_key"] = private_key
    return payload


@app.get("/api/jobs", dependencies=[Depends(require_read)])
def list_jobs(request: Request, response: Response, kind: Optional[str] = None,
              state: Optional[str] = None):
    rows = _label_job_sandboxes(jobs.listing(kind, state))
    # ``count`` keeps its old meaning (rows in this answer); ``summary`` is the
    # new, per-state view the console header reads.
    payload = {"items": rows, "count": len(rows), "summary": jobs.summary()}
    tag = _etag(payload)
    response.headers["etag"] = tag
    response.headers["cache-control"] = "private, no-cache"
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers={"etag": tag, "cache-control": "private, no-cache"})
    return payload


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_read)])
def get_job(job_id: str) -> dict:
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return _label_job_sandboxes([job])[0]


@app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(require_write)])
def cancel_job(job_id: str) -> dict:
    """Withdraw a queued job. Work that already started is left alone."""
    try:
        job = jobs.cancel(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="job not found") from exc
    except jobs.NotCancellable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return job


@app.post("/api/jobs/{job_id}/retry", status_code=202, dependencies=[Depends(require_write)])
def retry_job(job_id: str) -> dict:
    """Re-run a finished job from its saved payload, as a new job.

    A failed snapshot is usually a transient volume hiccup, not a bad request, so
    the caller should not have to remember which sandbox and label it used. Jobs
    submitted before the payload column existed have nothing to rebuild from and
    answer 409 with that reason.
    """
    try:
        job = jobs.retry(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="job not found") from exc
    except jobs.QueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "60"}) from exc
    except (jobs.NotCancellable, jobs.NotRetryable) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"job_id": job["id"], "state": job["state"], "kind": job["kind"]}


@app.get("/api/metrics/history", dependencies=[Depends(require_read)])
def metrics_history(request: Request, response: Response, points: int = Query(default=120, ge=1, le=720)):
    """The in-process ring buffer the console draws its sparklines from.

    The ring only moves once per sample interval, so the console polls it far
    more often than it changes; the validator makes the repeated polls free.
    """
    payload = history.series(points)
    tag = _etag(payload)
    response.headers["ETag"] = tag
    response.headers["Cache-Control"] = "private, no-cache"
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304)
    return payload


@app.get("/api/snapshots/{snap_id}/download", dependencies=[Depends(require_admin)])
def download_snapshot(snap_id: str) -> FileResponse:
    snap, path = manager.snapshot_path(snap_id)
    return FileResponse(path, media_type="application/gzip", filename=Path(path).name)


@app.delete("/api/snapshots/{snap_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_snapshot(snap_id: str) -> Response:
    manager.snapshot_delete(snap_id)
    return Response(status_code=204)

@app.patch("/api/snapshots/{snap_id}", dependencies=[Depends(require_write)])
def patch_snapshot(snap_id: str, req: SnapshotNoteRequest) -> dict:
    """只改标签和备注。大小 / 摘要 / 路径是磁盘上的事实，不从这里改。

    备注传空字符串表示擦掉；不传表示这条不要动——把「没提」和「要清空」分开，
    否则前端只改标签的时候会顺手把备注抹了。
    """
    row = manager.store.get_snapshot(snap_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"snapshot {snap_id} not found")
    label = row.get("label")
    if req.label is not None:
        label = req.label.strip() or None
    note = row.get("note")
    if req.note is not None:
        note = req.note.strip() or None
    if not manager.store.set_snapshot_note(snap_id, note, label):
        raise HTTPException(status_code=404, detail=f"snapshot {snap_id} not found")
    return {"id": snap_id, "label": label, "note": note}



@app.get("/api/snapshots/{snap_id}/diff", dependencies=[Depends(require_read)])
def snapshot_diff(snap_id: str, other: Optional[str] = None) -> dict:
    """Files added/removed since (or between) snapshots."""
    return manager.snapshot_diff(snap_id, other)


# --------------------------------------------------------------------- sandbox logs


@app.post("/api/sandboxes/{sid}/freeze", dependencies=[Depends(require_write)])
def freeze_sandbox(sid: str) -> dict:
    """`docker pause`: cpu stops, memory stays, TTL clock is frozen too."""
    return manager.freeze(sid)


@app.post("/api/sandboxes/{sid}/thaw", dependencies=[Depends(require_write)])
def thaw_sandbox(sid: str) -> dict:
    return manager.thaw(sid)


@app.get("/api/sandboxes/{sid}/logs", dependencies=[Depends(require_read)])
def sandbox_logs(
    sid: str,
    tail: int = Query(default=200, ge=1, le=5000),
    since: Optional[int] = Query(default=None, description="unix seconds; overrides tail"),
) -> dict:
    return manager.logs(sid, tail=tail, since=since)


# --------------------------------------------------------------------- maintenance


@app.get("/api/maintenance", dependencies=[Depends(require_read)])
def maintenance_report() -> dict:
    ring = history.series(1)
    return {
        "disk": manager.disk_report(),
        "idle_stop": {"enabled": config.IDLE_STOP, "seconds": config.IDLE_SECONDS},
        "snapshot_ttl": config.SNAPSHOT_TTL,
        "keep_images": config.KEEP_IMAGES,
        "backups": {
            "enabled": config.BACKUP_INTERVAL > 0,
            "interval_seconds": config.BACKUP_INTERVAL,
            "keep": config.BACKUP_KEEP,
            "dir": config.BACKUP_DIR,
            "items": manager.backups(),
        },
        "recordings": {
            "enabled": config.RECORD_ENABLED,
            "dir": config.RECORD_DIR,
            "count": len(manager.recordings()),
        },
        "snapshots": manager.store.snapshot_stats(),
        "drift": {
            "summary": manager.last_drift(),
            "check_seconds": drift_every(),
            "autorepair": config.DRIFT_AUTOREPAIR,
            # 1.9.26: the console shows "多久之前"; a stuck GC loop would
            # otherwise keep an old "一致" on screen looking freshly measured.
            "age_seconds": drift_age(manager.last_drift()),
        },
        "side_channels": notify.sink_state(),
        "metric_history": {
            "enabled": ring["enabled"],
            "running": ring["running"],
            "interval_seconds": ring["interval"],
            "points": ring["capacity"],
            "last_sample_at": (ring["items"] or [{}])[-1].get("t"),
        },
        "proxy": {
            "enabled": config.PORT_PROXY_ENABLED,
            "websocket": config.PORT_PROXY_WS,
            "rpm": config.PORT_PROXY_RPM,
        },
        "snapshot_remote": {
            "enabled": bool(config.S3_BUCKET),
            "bucket": config.S3_BUCKET or None,
            "prefix": config.S3_PREFIX,
            "restore_falls_back_to_s3": True,
        },
        "oidc": {
            "enabled": oidc.enabled(),
            "issuer": config.OIDC_ISSUER or None,
            "grant_scope": config.OIDC_GRANT_SCOPE,
        },
    }


@app.get("/api/maintenance/snapshots", dependencies=[Depends(require_read)])
def maintenance_snapshots() -> dict:
    """Retention plan, not a timeline: every snapshot with a hard expiry date."""
    return manager.snapshot_retention()


@app.get("/api/maintenance/docker", dependencies=[Depends(require_read)])
async def maintenance_docker() -> dict:
    """One round trip over the unix socket, without the docker SDK.

    This is the receipt for `app/dockerapi.py`: it proves the self-built
    transport can reach the same daemon the SDK talks to, and reports the counts
    that `docker system df` would. It is read-only and cheap enough to poll.
    """
    from .dockerapi import DockerAPI

    return await asyncio.to_thread(DockerAPI().probe)


def human_bytes(value) -> str:
    """Bytes as the console would say them (KB / MB / GB, one decimal).

    The front end has `fmtBytes`; this is the same rounding on the server so the
    self-check page and the cards never disagree about how big 1.5 GB is.
    """
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024 or unit == "TB":
            return ("%d %s" % (size, unit)) if unit == "B" else ("%.1f %s" % (size, unit))
        size /= 1024.0
    return "0 B"


@app.get("/api/selfcheck", dependencies=[Depends(require_admin)])
async def selfcheck() -> dict:
    """数据库 / 磁盘 / docker 三件事，一次查完，给一句人话结论。

    Every item on this page answers the same question -- "is this thing still
    able to do its job?" -- and each one is something that has actually gone
    wrong in the field: a corrupt sqlite page, a full data volume, a docker
    socket that stopped answering. It is read-only, so a caller can hammer it
    while troubleshooting; nothing here writes a row, touches a container, or
    creates a file.
    """
    from shutil import disk_usage

    from .dockerapi import DockerAPI

    items: list[dict] = []
    started = time.time()

    began = time.time()
    db = await asyncio.to_thread(manager.store.quick_check)
    counts = db.get("counts") or {}
    items.append({
        "key": "database",
        "label": "数据库",
        "ok": bool(db.get("ok")),
        "detail": "%s · %s · %s 台沙箱" % (
            db.get("detail"),
            human_bytes(db.get("size_bytes") or 0),
            counts.get("sandboxes", 0),
        ),
        "ms": int((time.time() - began) * 1000),
    })

    began = time.time()
    try:
        root = os.path.dirname(config.DB_PATH) or "/"
        usage = disk_usage(root)
        percent = 100.0 - (usage.free / usage.total * 100.0) if usage.total else 0.0
        items.append({
            "key": "disk",
            "label": "数据盘",
            "ok": percent < float(config.DISK_WARN_PERCENT),
            "detail": "%s 可用，已用 %.0f%%%s" % (
                human_bytes(usage.free),
                percent,
                "" if percent < float(config.DISK_WARN_PERCENT)
                else "（超过 %d%% 警戒线）" % config.DISK_WARN_PERCENT,
            ),
            "ms": int((time.time() - began) * 1000),
        })
    except OSError as exc:
        items.append({
            "key": "disk",
            "label": "数据盘",
            "ok": False,
            "detail": "读不到数据盘：%s" % exc,
            "ms": int((time.time() - began) * 1000),
        })

    began = time.time()
    try:
        probe = await asyncio.to_thread(DockerAPI().probe)
        reachable = bool(probe.get("ok"))
        items.append({
            "key": "docker",
            "label": "Docker",
            "ok": reachable,
            "detail": (
                "%s · %s 个容器 · %s 个镜像" % (
                    probe.get("version") or "已连通",
                    probe.get("containers", "?"),
                    probe.get("images", "?"),
                )
                if reachable else "连不上 docker：%s" % (probe.get("reason") or "没有原因")
            ),
            "ms": int((time.time() - began) * 1000),
        })
    except Exception as exc:  # noqa: BLE001 - the whole point is to report it
        items.append({
            "key": "docker",
            "label": "Docker",
            "ok": False,
            "detail": "连不上 docker：%s" % str(exc)[:160],
            "ms": int((time.time() - began) * 1000),
        })

    began = time.time()
    try:
        snap = manager.store.snapshot_stats()
        items.append({
            "key": "snapshots",
            "label": "快照",
            "ok": True,
            "detail": "%d 份 · %s%s" % (
                snap.get("count", 0),
                human_bytes(snap.get("bytes", 0)),
                "" if not snap.get("unsigned") else "（%d 份没有校验和）" % snap.get("unsigned"),
            ),
            "ms": int((time.time() - began) * 1000),
        })
    except Exception as exc:  # noqa: BLE001
        items.append({
            "key": "snapshots",
            "label": "快照",
            "ok": False,
            "detail": "统计失败：%s" % str(exc)[:160],
            "ms": int((time.time() - began) * 1000),
        })

    return {
        "ok": all(item["ok"] for item in items),
        "checked_at": int(time.time()),
        "ms": int((time.time() - started) * 1000),
        "items": items,
    }


@app.post("/api/maintenance/snapshots/repair", dependencies=[Depends(require_admin)])
async def maintenance_snapshots_repair(
    dry_run: bool = Query(default=False), snap_id: Optional[str] = Query(default=None, alias="id")
) -> dict:
    """Pull missing local archives back from S3, one row at a time.

    The plan endpoint can name a snapshot whose local file is gone; this is the
    matching action. It never touches a container and never rewrites a row, so it
    is safe to call while sandboxes are busy — and safe to call twice.
    """
    return await asyncio.to_thread(manager.snapshot_repair, dry_run, snap_id)


@app.post("/api/maintenance/snapshots/digest", dependencies=[Depends(require_admin)])
async def maintenance_snapshots_digest(
    dry_run: bool = Query(default=False), snap_id: Optional[str] = Query(default=None, alias="id")
) -> dict:
    """Backfill sha256 for snapshots recorded without one, so they can be verified.

    Reads each archive once (1 MiB chunks) and never overwrites a digest that is
    already there; a row whose local file is gone is reported, not pulled.
    """
    return await asyncio.to_thread(manager.snapshot_seal, dry_run, snap_id)


@app.post("/api/maintenance/backup", dependencies=[Depends(require_admin)])
async def maintenance_backup(full: bool = Query(default=False)) -> dict:
    """`?full=true` adds recordings, snapshots, audit and TLS to the archive."""
    if full:
        return await asyncio.to_thread(manager.backup_bundle)
    return await asyncio.to_thread(manager.backup_db)


@app.post("/api/maintenance/backups/{name}/verify", dependencies=[Depends(require_admin)])
def verify_backup(name: str) -> dict:
    """Re-hash the archive and compare it with its .sha256 sidecar."""
    return manager.verify_backup(name)


@app.post("/api/maintenance/backup/daily", dependencies=[Depends(require_admin)])
async def maintenance_backup_daily() -> dict:
    """每天最多一份库拷贝：重复点不算失败，只是把早上那份告诉你。"""
    return await asyncio.to_thread(manager.backup_daily)


@app.get("/api/maintenance/backups/latest", dependencies=[Depends(require_admin)])
def download_latest_backup() -> FileResponse:
    """下载最近一份。必须声明在 /backups/{name} 前面，否则 "latest" 会被当成文件名。"""
    return download_backup(manager.latest_backup()["name"])


@app.get("/api/maintenance/backups/{name}", dependencies=[Depends(require_admin)])
def download_backup(name: str) -> FileResponse:
    """Stream a backup archive with its .sha256 in X-SHA256 (disaster recovery)."""
    path = manager.backup_path(name)
    sidecar = path.with_name(path.name + ".sha256")
    headers = {"X-SHA256": sidecar.read_text(encoding="ascii").strip() if sidecar.is_file() else ""}
    return FileResponse(
        path,
        filename=path.name,
        media_type="application/octet-stream",
        headers=headers,
    )


@app.get("/api/maintenance/backups", dependencies=[Depends(require_admin)])
def maintenance_backups() -> dict:
    items = manager.backups()
    return {"items": items, "count": len(items), "dir": config.BACKUP_DIR}


@app.get("/api/maintenance/export/{table}", dependencies=[Depends(require_admin)])
def maintenance_export(
    table: str, limit: int = Query(default=20000, ge=1, le=200000)
) -> Response:
    """单表旁路导出成 CSV。白名单之外的表一律 404，不拼 SQL、不做猜测。"""
    if table not in EXPORT_TABLES:
        raise HTTPException(
            status_code=404,
            detail="not an exportable table; pick one of: " + ", ".join(EXPORT_TABLES),
        )
    columns, rows = manager.store.export_table(table, limit=limit)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows(rows)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{table}-{stamp}.csv"',
            "X-Rows": str(len(rows)),
        },
    )


@app.post("/api/maintenance/prune", dependencies=[Depends(require_admin)])
def maintenance_prune(req: PruneRequest) -> dict:
    return manager.prune(
        images=req.images, snapshots_too=req.snapshots, dry_run=req.dry_run
    )


@app.post("/api/maintenance/reconcile", dependencies=[Depends(require_admin)])
def maintenance_reconcile(repair: bool = Query(default=False)) -> dict:
    """Compare the database with the engine; `?repair=true` also fixes it.

    Without `repair` this is a pure read - it is what you call when a sandbox
    whose card is on screen answers 404 on every exec.
    """
    return manager.drift(repair=repair)


@app.get("/api/maintenance/drift", dependencies=[Depends(require_read)])
def maintenance_drift(fresh: bool = Query(default=False)) -> dict:
    """The GC loop's last drift reading, or a live one with `?fresh=true`."""
    if fresh:
        return manager.drift()
    last = manager.last_drift()
    return {
        "summary": last,
        "check_seconds": drift_every(),
        "age_seconds": drift_age(last),
    }


# --------------------------------------------------------------------- recordings


@app.get("/api/recordings", dependencies=[Depends(require_admin)])
def list_recordings(sid: Optional[str] = None) -> dict:
    items = manager.recordings(sid)
    return {
        "items": items,
        "count": len(items),
        "enabled": bool(config.RECORD_ENABLED),
        "dir": config.RECORD_DIR,
    }


@app.get("/api/recordings/{name}", dependencies=[Depends(require_admin)])
def download_recording(name: str) -> FileResponse:
    path = manager.recording_path(name)
    return FileResponse(path, media_type="application/x-asciicast", filename=path.name)


# --------------------------------------------------------------------- audit export


@app.get("/api/audit/export", dependencies=[Depends(require_admin)])
def audit_export(
    format: str = Query(default="csv", pattern="^(csv|json)$"),
    since: Optional[int] = None,
    until: Optional[int] = None,
    actor: Optional[str] = None,
    req: Optional[str] = None,
    status: Optional[str] = Query(default=None, description="404 or 4xx"),
    method: Optional[str] = Query(default=None, description="GET / PUT / POST"),
    key: Optional[str] = Query(default=None, max_length=64, description="api_keys.id, exact"),
    limit: int = Query(default=50000, ge=1, le=100000),
) -> Response:
    if status:
        # Validate before streaming: a bad filter must be a 400, not a traceback
        # halfway through the CSV body.
        try:
            status_bounds(status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 1.9.50: an export that stops at `limit` used to look exactly like a complete
    # one -- the file simply ended. Say how many rows the filter matches and what
    # the cap was, so the console can tell "10,000" from "10,000 of 84,120".
    matched = manager.store.audit_count(actor, req, since=since, until=until,
                                        status=status, method=method, key=key)
    if format == "json":
        rows = manager.store.audit_range(
            since=since, until=until, actor=actor, limit=limit, req=req, status=status,
            method=method, key=key,
        )
        return JSONResponse({"items": _label_audit_sandboxes(rows),
                             "count": len(rows), "total": matched, "limit": limit})
    fields = ["id", "ts", "actor", "scope", "ip", "req", "method", "path", "status", "ms"]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

    def _safe(row: dict) -> dict:
        """Neutralise spreadsheet formulas: a path may legitimately start with '='."""
        out = {}
        for key, value in row.items():
            if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
                value = "'" + value
            out[key] = value
        return out

    def _rows():
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        yield buffer.getvalue().encode()
        buffer.seek(0)
        buffer.truncate(0)
        emitted = 0
        for row in manager.store.audit_iter(since=since, until=until, actor=actor, status=status,
                                            req=req, method=method, key=key):
            writer.writerow(_safe(row))
            yield buffer.getvalue().encode()
            buffer.seek(0)
            buffer.truncate(0)
            emitted += 1
            if emitted >= limit:
                break

    return StreamingResponse(
        _rows(),
        media_type="text/csv",
        headers={
            "content-disposition": f'attachment; filename="audit-{stamp}.csv"',
            # The body is a stream, so the count cannot be added once it ends.
            # `matched` is the same WHERE the stream walks, and `limit` is where it
            # will stop: min(matched, limit) rows are exactly what lands in the file.
            "x-audit-total": str(matched),
            "x-audit-limit": str(limit),
        },
    )


# --------------------------------------------------------------------- OIDC


@app.get("/api/oidc/status", include_in_schema=False)
def oidc_status() -> dict:
    return {"enabled": oidc.enabled(), "login": "/api/oidc/login"}


@app.get("/api/oidc/login", include_in_schema=False)
def oidc_login(back: str = "/") -> Response:
    if not oidc.enabled():
        raise HTTPException(status_code=404, detail="OIDC is not configured")
    try:
        target = oidc.start(back)
    except Exception as exc:  # noqa: BLE001 - provider unreachable
        raise HTTPException(status_code=502, detail=f"OIDC discovery failed: {scrub(exc)}") from exc
    return RedirectResponse(target, status_code=302)


@app.get("/api/oidc/callback", include_in_schema=False)
def oidc_callback(
    code: str = Query(...), state: str = Query(...), error: Optional[str] = None
) -> Response:
    if not oidc.enabled():
        raise HTTPException(status_code=404, detail="OIDC is not configured")
    if error:
        raise HTTPException(status_code=401, detail=f"provider returned {error}")
    try:
        fields, back = oidc.finish(code, state)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"token exchange failed: {scrub(exc)}") from exc
    principal = Principal(label=fields["label"], scope=fields["scope"], source="oidc")
    token, ttl = auth.issue_session(principal)
    target = back if back.startswith("/") else "/"
    response = RedirectResponse(target, status_code=302)
    response.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=config.TLS_ENABLED,
        path="/",
    )
    log.info("oidc login: %s (%s)", fields["label"], fields.get("subject"))
    return response


# --------------------------------------------------------------------- console session


@app.post("/api/session")
def open_session(req: SessionRequest, response: Response) -> dict:
    """Trade an API key for a signed HttpOnly cookie (console never stores keys)."""
    who = authenticate_token(req.key)
    if who is None:
        raise HTTPException(status_code=401, detail="invalid API key")
    token, ttl = auth.issue_session(who)
    response.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=config.TLS_ENABLED,
        path="/",
    )
    return {"ok": True, "label": who.label, "scope": who.scope, "ttl": ttl}


@app.delete("/api/session", status_code=204)
def close_session(response: Response) -> Response:
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    response.status_code = 204
    return response


# --------------------------------------------------------------------- rendered compose


@app.get("/api/compose", dependencies=[Depends(require_admin)])
def render_compose() -> Response:
    """A compose file that matches the running build, for drift repair."""
    text = compose_text()
    path = Path(config.COMPOSE_PATH)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        log.debug("cannot write %s: %s", path, exc)
    return PlainTextResponse(text, media_type="application/x-yaml")


_ENV_TO_ATTR = {
    "SANDBOX_API_KEY": "API_KEY",
    "DOCKER_HOST": "DOCKER_HOST",
    "SANDBOX_DB_PATH": "DB_PATH",
    "SANDBOX_LOG_LEVEL": "LOG_LEVEL",
    "SANDBOX_IMAGE": "IMAGE",
    "SANDBOX_NAME_PREFIX": "NAME_PREFIX",
    "SANDBOX_NETWORK": "SHARED_NETWORK",
    "SANDBOX_ISOLATED_NETWORK": "ISOLATED_NETWORK",
    "SANDBOX_NETWORK_EXTERNAL": "NETWORK_EXTERNAL",
    "SANDBOX_DEFAULT_TTL": "DEFAULT_TTL",
    "SANDBOX_MAX_TTL": "MAX_TTL",
    "SANDBOX_GC_INTERVAL": "GC_INTERVAL",
    "SANDBOX_MAX_TOTAL": "MAX_TOTAL",
    "SANDBOX_DEFAULT_CPUS": "DEFAULT_CPUS",
    "SANDBOX_DEFAULT_MEMORY": "DEFAULT_MEMORY",
    "SANDBOX_DEFAULT_PIDS": "DEFAULT_PIDS",
    "SANDBOX_READ_ONLY": "READ_ONLY",
    "SANDBOX_HARDEN_EGRESS": "HARDEN_EGRESS",
    "SANDBOX_AUTO_UPDATE": "AUTO_UPDATE",
    "SANDBOX_AUTO_UPDATE_RESTART": "AUTO_UPDATE_RESTART",
    "SANDBOX_UPDATE_INTERVAL": "UPDATE_INTERVAL",
    "SANDBOX_MANAGER_IMAGE": "MANAGER_IMAGE",
    "SANDBOX_SELF_CONTAINER": "SELF_CONTAINER_ID",
    "SANDBOX_SSH_ENABLED": "SSH_ENABLED",
    "SANDBOX_SSH_PORT": "SSH_PORT",
    "SANDBOX_SSH_BIND": "SSH_BIND",
    "SANDBOX_SSH_HOST": "SSH_HOST",
    "SANDBOX_MAX_OUTPUT_BYTES": "MAX_OUTPUT_BYTES",
    "SANDBOX_MAX_TRANSFER_BYTES": "MAX_TRANSFER_BYTES",
    "SANDBOX_EXEC_DEFAULT_TIMEOUT": "EXEC_DEFAULT_TIMEOUT",
    "SANDBOX_EXEC_MAX_TIMEOUT": "EXEC_MAX_TIMEOUT",
    "SANDBOX_TERMINAL_ENABLED": "TERMINAL_ENABLED",
    "SANDBOX_TERMINAL_SHELL": "TERMINAL_SHELL",
    "SANDBOX_SNAPSHOT_DIR": "SNAPSHOT_DIR",
    "SANDBOX_SNAPSHOT_VOLUME": "SNAPSHOT_VOLUME",
    "SANDBOX_SNAPSHOT_TTL": "SNAPSHOT_TTL",
    "SANDBOX_SNAPSHOT_MAX_BYTES": "SNAPSHOT_MAX_BYTES",
    "SANDBOX_S3_BUCKET": "S3_BUCKET",
    "SANDBOX_S3_PREFIX": "S3_PREFIX",
    "SANDBOX_S3_REGION": "S3_REGION",
    "SANDBOX_S3_ENDPOINT": "S3_ENDPOINT",
    "SANDBOX_S3_ACCESS_KEY": "S3_ACCESS_KEY",
    "SANDBOX_S3_SECRET_KEY": "S3_SECRET_KEY",
    "SANDBOX_TLS": "TLS_ENABLED",
    "SANDBOX_TLS_CERT": "TLS_CERT",
    "SANDBOX_TLS_KEY": "TLS_KEY",
    "SANDBOX_TLS_SELF_SIGNED": "TLS_SELF_SIGNED",
    "SANDBOX_TLS_HOSTS": "TLS_HOSTS",
    "SANDBOX_PLAIN_PORT": "PLAIN_PORT",
    "SANDBOX_METRICS_ENABLED": "METRICS_ENABLED",
    "SANDBOX_AUDIT_ENABLED": "AUDIT_ENABLED",
    "SANDBOX_AUDIT_LIMIT": "AUDIT_LIMIT",
    "SANDBOX_KEY_MAX_SANDBOXES": "KEY_MAX_SANDBOXES",
    "SANDBOX_KEY_MAX_TTL": "KEY_MAX_TTL",
    "SANDBOX_KEY_RPM": "KEY_RPM",
    "SANDBOX_IDLE_STOP": "IDLE_STOP",
    "SANDBOX_IDLE_SECONDS": "IDLE_SECONDS",
    "SANDBOX_IDLE_CHECK": "IDLE_CHECK",
    "SANDBOX_KEEP_IMAGES": "KEEP_IMAGES",
    "SANDBOX_DISK_WARN_PERCENT": "DISK_WARN_PERCENT",
    "SANDBOX_DRIFT_CHECK": "DRIFT_CHECK",
    "SANDBOX_DRIFT_AUTOREPAIR": "DRIFT_AUTOREPAIR",
    "SANDBOX_COMPOSE_PATH": "COMPOSE_PATH",
    "SANDBOX_NODE": "NODE_NAME",
    "SANDBOX_PORT_PROXY": "PORT_PROXY_ENABLED",
    "SANDBOX_PORT_PROXY_TIMEOUT": "PORT_PROXY_TIMEOUT",
    "SANDBOX_SNAPSHOT_ON_DELETE": "SNAPSHOT_ON_DELETE",
    "SANDBOX_SESSION_SECRET_PATH": "SESSION_SECRET_PATH",
    "SANDBOX_AUDIT_JSONL": "AUDIT_JSONL_PATH",
    "SANDBOX_AUDIT_JSONL_MAX_BYTES": "AUDIT_JSONL_MAX_BYTES",
    "SANDBOX_AUDIT_SINK": "AUDIT_SINK",
    "SANDBOX_ALERT_WEBHOOK": "ALERT_WEBHOOK",
    "SANDBOX_WEBHOOK_TIMEOUT": "WEBHOOK_TIMEOUT",
    "SANDBOX_RECORD_TERMINAL": "RECORD_ENABLED",
    "SANDBOX_RECORD_DIR": "RECORD_DIR",
    "SANDBOX_RECORD_MAX_BYTES": "RECORD_MAX_BYTES",
    "SANDBOX_BACKUP_DIR": "BACKUP_DIR",
    "SANDBOX_BACKUP_KEEP": "BACKUP_KEEP",
    "SANDBOX_BACKUP_INTERVAL": "BACKUP_INTERVAL",
    "SANDBOX_PORT_PROXY_WS": "PORT_PROXY_WS",
    "SANDBOX_PORT_PROXY_RPM": "PORT_PROXY_RPM",
    "SANDBOX_OIDC_ENABLED": "OIDC_ENABLED",
    "SANDBOX_OIDC_ISSUER": "OIDC_ISSUER",
    "SANDBOX_OIDC_CLIENT_ID": "OIDC_CLIENT_ID",
    "SANDBOX_OIDC_CLIENT_SECRET": "OIDC_CLIENT_SECRET",
    "SANDBOX_OIDC_REDIRECT_URI": "OIDC_REDIRECT_URI",
    "SANDBOX_OIDC_SCOPE": "OIDC_SCOPE",
    "SANDBOX_OIDC_GRANT_SCOPE": "OIDC_GRANT_SCOPE",
    "SANDBOX_OIDC_ALLOWED_DOMAINS": "OIDC_ALLOWED_DOMAINS",
}


def _scalar(value) -> str:
    """Raw text for substitution: the template already carries the YAML quoting."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def compose_text() -> str:
    """Render the shipped docker-compose.yml with live values, so copying it undoes drift."""
    template = (Path(__file__).with_name("compose.template.yaml")).read_text(encoding="utf-8")

    def _sub(match: "re.Match") -> str:
        name, op, default = match.group(1), match.group(2), match.group(3)
        attr = _ENV_TO_ATTR.get(name)
        value = _scalar(getattr(config, attr)) if attr and hasattr(config, attr) else ""
        if value == "" and default is not None and op == "-":
            return default
        if value == "" and op == "?":
            return ""
        return value

    text = re.sub(r"\$\{([A-Z0-9_]+)(?::([-?])([^}]*))?\}", _sub, template)
    return (
        "# Rendered by GET /api/compose from the running configuration.\n"
        "# Copy this over your stack's compose.yaml to undo drift, then `docker compose up -d`.\n"
        + text
    )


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


# --------------------------------------------------------------------- port proxy

_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
}

# Credentials the proxy must never hand to code running inside a sandbox: the
# manager key would otherwise be readable by anything the sandbox hosts.
_PROXY_DROP_HEADERS = _HOP_HEADERS | {
    "authorization",
    "x-api-key",
    "proxy-authorization",
}


def _proxy_headers(request: Request) -> dict:
    """Forward the request headers minus hop-by-hop and manager credentials."""
    out: dict[str, str] = {}
    for key, value in request.headers.items():
        low = key.lower()
        if low in _PROXY_DROP_HEADERS:
            continue
        if low == "cookie":
            kept = [
                item.strip()
                for item in value.split(";")
                if item.strip() and not item.strip().startswith(auth.SESSION_COOKIE + "=")
            ]
            if kept:
                out["cookie"] = "; ".join(kept)
            continue
        out[key] = value
    return out

_PROXY_HITS: dict[str, list[float]] = {}
_PROXY_LOCK = threading.Lock()
_PROXY_HITS_MAX = 1024


def _trim_proxy_hits(now: float) -> None:
    """Keep `_PROXY_HITS` bounded. Call with `_PROXY_LOCK` held.

    The table is keyed by "<sid>:<port>" and nobody ever removes a key, so a
    manager that has proxied a thousand sandboxes keeps a thousand lists
    forever, each still holding last minute's timestamps. Deleting the sandbox
    does not help: this module never hears about it.

    First pass drops keys whose newest hit is already outside the one-minute
    window -- that is the normal way the table grows (people move on), so this
    pass alone usually empties the slack. If it is not enough (a thousand pairs
    really were hit inside one minute), the least recently used keys go, oldest
    first. Forgetting a budget key only means that pair gets a fresh allowance;
    the alternative is a table that never shrinks.

    The request that triggered a sweep adds its own key afterwards, so the
    steady-state ceiling is `_PROXY_HITS_MAX + 1`.
    """
    if len(_PROXY_HITS) <= _PROXY_HITS_MAX:
        return
    stale = [k for k, v in _PROXY_HITS.items() if not v or now - v[-1] >= 60.0]
    for key in stale:
        _PROXY_HITS.pop(key, None)
    over = len(_PROXY_HITS) - _PROXY_HITS_MAX
    if over <= 0:
        return
    oldest = sorted(_PROXY_HITS, key=lambda k: _PROXY_HITS[k][-1])[:over]
    for key in oldest:
        _PROXY_HITS.pop(key, None)


def _proxy_budget(sid: str, port: int) -> None:
    """Per sandbox+port request budget, off by default (SANDBOX_PORT_PROXY_RPM=0)."""
    if config.PORT_PROXY_RPM <= 0:
        return
    key = f"{sid}:{port}"
    now = time.time()
    with _PROXY_LOCK:
        _trim_proxy_hits(now)
        hits = [t for t in _PROXY_HITS.get(key, []) if now - t < 60.0]
        if len(hits) >= config.PORT_PROXY_RPM:
            _PROXY_HITS[key] = hits
            raise HTTPException(
                status_code=429,
                detail=f"port proxy budget reached ({config.PORT_PROXY_RPM}/min for {key})",
            )
        hits.append(now)
        _PROXY_HITS[key] = hits


@app.api_route(
    "/p/{sid}/{port}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    include_in_schema=False,
)
async def port_proxy(sid: str, port: str, path: str, request: Request) -> Response:
    """Forward http to a service listening inside the sandbox.

    A sandbox runs `python -m http.server 8080` and reach it at
    `/p/{id}/8080/...` — no host port is published, so nothing leaks outside the
    docker network and the same key rules apply.
    """
    if not config.PORT_PROXY_ENABLED:
        raise HTTPException(status_code=404, detail="port proxy disabled")
    who = await asyncio.to_thread(auth.principal, request)  # any valid key, incl. cookie
    request.state.principal = who
    if not scope_allows(who.scope, "read"):
        raise HTTPException(status_code=403, detail="needs 'read' scope")
    try:
        port_num = int(port)
    except ValueError:
        raise HTTPException(status_code=400, detail="port must be a number")
    if not 1 <= port_num <= 65535:
        raise HTTPException(status_code=400, detail="port out of range")

    container_ip = await asyncio.to_thread(manager.container_address, sid)
    _proxy_budget(sid, port_num)
    target = f"http://{container_ip}:{port_num}/{path}"
    if request.url.query:
        target += "?" + request.url.query

    headers = _proxy_headers(request)

    # Buffer the request body into a spooled file with a hard cap: chunked
    # uploads used to land in RAM unbounded, which a single read write key
    # could turn into an OOM against the manager's memory limit.
    limit = config.PORT_PROXY_MAX_BODY
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"proxied request body larger than {limit} bytes",
        )
    spool = tempfile.SpooledTemporaryFile(max_size=256 * 1024)
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                raise HTTPException(
                    status_code=413,
                    detail=f"proxied request body larger than {limit} bytes",
                )
            spool.write(chunk)
        spool.seek(0)
    except BaseException:
        spool.close()
        raise

    async def _body():
        while True:
            chunk = await asyncio.to_thread(spool.read, 64 * 1024)
            if not chunk:
                break
            yield chunk

    client = getattr(request.app.state, "http", None) or httpx.AsyncClient(
        timeout=config.PORT_PROXY_TIMEOUT
    )
    try:
        upstream_request = client.build_request(
            request.method, target, headers=headers, content=_body() if total else b""
        )
        upstream = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        spool.close()
        await client.aclose()
        raise SandboxError(f"cannot reach port {port_num} inside the sandbox: {exc}", 502) from exc

    out_headers = {
        k.lower(): v for k, v in upstream.headers.items() if k.lower() not in _HOP_HEADERS
    }
    out_headers["cache-control"] = "no-store"

    async def _close() -> None:
        await upstream.aclose()
        spool.close()

    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers=out_headers,
        background=BackgroundTask(_close),
    )


@app.websocket("/p/{sid}/{port}/{path:path}")
async def port_proxy_ws(websocket: WebSocket, sid: str, port: str, path: str) -> None:
    """Websocket passthrough, so Jupyter / code-server inside a sandbox work.

    The proxy speaks ws:// to the container and bridges frames both ways. Only
    one sandbox can be addressed at a time, and the same key rules apply.
    """
    if not (config.PORT_PROXY_ENABLED and config.PORT_PROXY_WS):
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR, reason="websocket proxy disabled")
        return
    who = authenticate_token(websocket.query_params.get("key", ""))
    if who is None:
        cookie = websocket.cookies.get(auth.SESSION_COOKIE)
        who = auth.read_session(cookie) if cookie else None
    if who is None or not scope_allows(who.scope, "read"):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="bad key")
        return
    try:
        port_num = int(port)
    except ValueError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="bad port")
        return
    if not 1 <= port_num <= 65535:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="bad port")
        return

    import websockets

    container_ip = await asyncio.to_thread(manager.container_address, sid)
    target = f"ws://{container_ip}:{port_num}/{path}"
    raw_query = websocket.url.query
    if raw_query:
        kept = "&".join(p for p in raw_query.split("&") if not p.startswith("key="))
        if kept:
            target += "?" + kept
    subprotocols = websocket.headers.get("sec-websocket-protocol")
    try:
        upstream = await websockets.connect(
            target,
            open_timeout=10,
            max_size=None,
            subprotocols=[s.strip() for s in subprotocols.split(",")] if subprotocols else None,
        )
    except Exception as exc:  # noqa: BLE001 - report it to the browser, then close
        await websocket.accept()
        await websocket.send_text(f"proxy: cannot reach port {port_num}: {scrub(exc)}")
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
        return

    await websocket.accept(subprotocol=upstream.subprotocol)

    async def browser_to_upstream() -> None:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            if message.get("bytes"):
                await upstream.send(message["bytes"])
            elif message.get("text") is not None:
                await upstream.send(message["text"])

    async def upstream_to_browser() -> None:
        async for frame in upstream:
            if isinstance(frame, bytes):
                await websocket.send_bytes(frame)
            else:
                await websocket.send_text(frame)

    tasks = [asyncio.create_task(browser_to_upstream()), asyncio.create_task(upstream_to_browser())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        try:
            await upstream.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass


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
    record = manager.find_by_share(token, need="exec")
    return ExecResult(**manager.exec_command(record["id"], req.command, req.timeout, req.workdir))


@app.get("/api/share/{token}/files")
def share_download(
    token: str,
    request: Request,
    path: str = Query(...),
    listing: bool = Query(default=False, alias="list"),
) -> Response:
    record = manager.find_by_share(token)
    return _download_response(record["id"], request, path, listing)


@app.put("/api/share/{token}/files")
async def share_upload(token: str, request: Request, path: str = Query(...)) -> dict:
    record = manager.find_by_share(token, need="exec")
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="empty body")
    written = await asyncio.to_thread(manager.write_file, record["id"], path, body, 0o644)
    return {"path": written, "bytes": len(body)}

