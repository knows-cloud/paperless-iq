"""FastAPI application entry point for Paperless IQ."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json as _json
import logging
import os
import re as _re
import time

# Configure application logging so INFO messages from all backend modules appear
# in the container log alongside uvicorn's own access log.
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(name)s: %(message)s",
    force=True,  # override any handler uvicorn may have added first
)
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


def _get_app_version() -> str:
    """Read the package version from installed metadata or pyproject.toml fallback."""
    try:
        return importlib.metadata.version("paperless-iq")
    except importlib.metadata.PackageNotFoundError:
        import tomllib
        pyproject = Path(__file__).parent.parent / "pyproject.toml"
        with open(pyproject, "rb") as f:
            return tomllib.load(f)["project"]["version"]
from backend.app_state import get_app_state
from backend.audit_log import AuditLogService, rows_to_csv
from backend.auth import (
    _is_auth_required,
    check_webhook_secret,
    get_session_user,
    require_auth,
)
from backend.database import AsyncSessionLocal, get_session
from backend.discovery.router import make_router as _make_discovery_router
from backend.firefly.router import make_router as _make_firefly_router
from backend.indexing import (
    _background_index,
    _flush_dirty_reembeds,
    _heal_dim_mismatch,
    _reindex_document,
)
from backend.keystore import get_machine_key
from backend.manual_analysis import ManualAnalysisService
from backend.memory_store import make_memory_store
from backend.ollama_queue import OllamaQueue
from backend.orm_models import (
    DocumentTrackingORM,
    SuggestionORM,
    UserPermissionsORM,
)
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import VectorStore
from backend.provider_registry import (
    _llm_provider,
    _resolve_embed_provider,
    build_providers,
)
from backend.rate_limiter import RateLimiter
from backend.routers.documents import make_router as _make_documents_router
from backend.routers.grooming import make_router as _make_grooming_router
from backend.routers.queue import make_router as _make_queue_router
from backend.routers.settings import make_router as _make_settings_router
from backend.routers.users import make_router as _make_users_router
from backend.scheduler import (
    _audit_cleanup_loop,
    _automation_loop,
    _content_drift_loop,
    _cron_loop,
    _daily_reembed_loop,
    _embed_health_monitor,
    _run_scheduled_grooming_scan,
    _run_scheduler_batch,
    _session_expiry_loop,
)
from backend.settings_service import _settings_svc
from backend.vector_factory import make_vector_store
from backend.vector_migrate import migrate_embeddings, migrate_memories

logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan: startup and shutdown hooks."""
    logger.info("Paperless IQ starting up")

    # Fail closed: authentication is enforced only when PAPERLESS_URL is set
    # (login validates credentials against Paperless). Without it the app would
    # serve every page with no login at all. Refuse to start rather than run
    # open — a misconfiguration must never silently disable auth.
    if not os.environ.get("PAPERLESS_URL", "").strip():
        logger.critical(
            "PAPERLESS_URL is not set. Paperless IQ will not start without it: "
            "authentication depends on Paperless, and starting anyway would leave "
            "every page reachable with no login. Set PAPERLESS_URL (and "
            "PAPERLESS_TOKEN) and restart."
        )
        raise RuntimeError(
            "PAPERLESS_URL is required — refusing to start without authentication configured."
        )

    # Bring the database schema to head via Alembic. Existing pre-Alembic and
    # stale-revision databases are auto-adopted (stamped at the matching
    # baseline) on first run — see backend/db_migrate.py.
    from backend.db_migrate import run_migrations
    await run_migrations()

    # Load persisted settings from DB (seeds from env vars on first run)
    await _settings_svc.load_from_db()

    # Auto-generate webhook secret on first run so the callback URL is always authenticated.
    if not _settings_svc.config.webhook_secret:
        import secrets as _secrets
        await _settings_svc.update_and_persist({"webhook_secret": _secrets.token_urlsafe(24)})
        logger.info("Generated webhook secret (embedded in callback URL when webhook is registered).")

    # Initialize all app.state attributes to safe defaults
    get_app_state(app).providers = None
    get_app_state(app).paperless_client = None
    get_app_state(app).manual_analysis_svc = None
    get_app_state(app).rate_limiter = RateLimiter()
    get_app_state(app).inbox_task = None
    get_app_state(app).scheduler_task = None
    get_app_state(app).grooming_scan_task = None
    get_app_state(app).firefly_rematch_task = None
    get_app_state(app).firefly_merge_task = None
    get_app_state(app).session_expiry_task = None
    get_app_state(app).vector_store = None
    get_app_state(app).ollama_queue = None
    get_app_state(app).memory_store = None

    config = _settings_svc.config
    secret_key = get_machine_key()

    # Build LLM providers (graceful degradation if credentials missing)
    providers: dict[str, Any] | None = None
    try:
        providers = build_providers(config, secret_key)
        get_app_state(app).providers = providers
        logger.info("LLM providers initialized: %s", list(providers.keys()))
    except Exception:
        logger.warning("Could not initialize LLM providers — analysis will be unavailable.", exc_info=True)

    # Create Paperless NGX client (graceful degradation if env vars missing)
    paperless_url = os.environ.get("PAPERLESS_URL", "")
    paperless_token = os.environ.get("PAPERLESS_TOKEN", "")
    paperless_client: PaperlessNGXClient | None = None
    try:
        if paperless_url and paperless_token:
            paperless_client = PaperlessNGXClient(paperless_url, paperless_token)
            get_app_state(app).paperless_client = paperless_client
            logger.info("Paperless NGX client initialized for %s", paperless_url)
        else:
            # Name exactly which variable is missing — the two have different
            # consequences and the generic "URL or TOKEN" message hides which.
            missing = [
                name for name, val in
                (("PAPERLESS_URL", paperless_url), ("PAPERLESS_TOKEN", paperless_token))
                if not val
            ]
            logger.warning(
                "Paperless NGX integration disabled — missing env var(s): %s.",
                ", ".join(missing),
            )
    except Exception:
        logger.warning("Could not create Paperless NGX client.", exc_info=True)

    # PAPERLESS_URL is guaranteed set (startup guard above). A missing token
    # still leaves auth enforced but breaks every Paperless operation, so warn
    # loudly rather than fail — the deployment is secure but non-functional.
    if not paperless_token:
        logger.warning(
            "PAPERLESS_TOKEN is not set — login is enforced, but Paperless "
            "operations (search, metadata writes, indexing) will fail until it "
            "is configured."
        )

    # Create ManualAnalysisService if both providers and client are available
    if providers and paperless_client:
        # Initialize vector store for smart entity selection
        try:
            embed_provider = _resolve_embed_provider(config, providers)
            if embed_provider is None:
                raise ValueError(
                    f"Provider '{config.llm_provider}' does not support embeddings; "
                    "smart entity selection disabled."
                )
            ep_name = getattr(config, "embed_provider", "ollama")
            vector_store = make_vector_store(
                config, embed_provider, getattr(config, "embed_concurrency", 1), providers
            )
            get_app_state(app).vector_store = vector_store
            if vector_store is not None:
                logger.info(
                    "Vector store initialized (backend: %s, embed_provider: %s).",
                    config.vector_store_backend, ep_name,
                )
            else:
                logger.warning(
                    "Vector store not initialized for backend '%s'.", config.vector_store_backend
                )
        except Exception:
            logger.warning("Could not initialize vector store — smart entity selection disabled.", exc_info=True)
            vector_store = None

        # Initialize the Ollama request queue
        ollama_queue = OllamaQueue(max_concurrency=1)
        ollama_queue.start()
        get_app_state(app).ollama_queue = ollama_queue

        try:
            get_app_state(app).manual_analysis_svc = ManualAnalysisService(
                config, providers, paperless_client, vector_store=vector_store
            )
            logger.info("ManualAnalysisService initialized.")
        except Exception:
            logger.warning("Could not create ManualAnalysisService.", exc_info=True)

        # Start background indexing of existing processed documents
        if vector_store and paperless_client:
            await _heal_dim_mismatch(vector_store, embed_provider)
            asyncio.create_task(_background_index(paperless_client, vector_store, config, ollama_queue))
            get_app_state(app).embed_health_monitor_task = asyncio.create_task(
                _embed_health_monitor(app, ollama_queue)
            )

        # Initialise long-term memory store (matches the configured vector backend)
        try:
            get_app_state(app).memory_store = make_memory_store(config, embed_provider)
            logger.info(
                "Memory store initialised (backend: %s, embed_provider: %s).",
                config.vector_store_backend, ep_name,
            )
        except Exception:
            logger.warning("Could not initialise memory store.", exc_info=True)

    # Inbox poller — continuous; started only when automation is enabled and
    # toggled with it (see the settings-update handler).
    if config.automation_enabled:
        logger.info("Automation enabled — starting inbox monitor.")
        get_app_state(app).inbox_task = asyncio.create_task(
            _automation_loop(app, config.poll_interval_seconds)
        )

    # Scheduled batch analysis — cron loop honouring schedule_cron. Always
    # running; self-gates on automation_enabled + a valid cron, and re-reads
    # config each tick so settings changes apply without a restart.
    get_app_state(app).scheduler_task = asyncio.create_task(
        _cron_loop(
            "Scheduler",
            lambda: _settings_svc.config.schedule_cron if _settings_svc.config.automation_enabled else None,
            lambda: _run_scheduler_batch(app),
        )
    )

    # Scheduled grooming scan — cron loop honouring grooming_scan_cron. Always
    # running; self-gates on grooming_enabled + a valid cron.
    get_app_state(app).grooming_scan_task = asyncio.create_task(
        _cron_loop(
            "Grooming scan",
            lambda: _settings_svc.config.grooming_scan_cron if _settings_svc.config.grooming_enabled else None,
            lambda: _run_scheduled_grooming_scan(app),
        )
    )

    # Firefly re-match — cron loop honouring firefly_rematch_cron (bank bookings
    # often arrive days after the order upload). Self-gates on firefly_enabled.
    get_app_state(app).firefly_rematch_task = asyncio.create_task(
        _cron_loop(
            "Firefly re-match",
            lambda: _settings_svc.config.firefly_rematch_cron if _settings_svc.config.firefly_enabled else None,
            lambda: _firefly_router.scheduled_match(),
            get_tz=lambda: _settings_svc.config.firefly_timezone,
        )
    )

    # Firefly post-import automation — cron loop honouring firefly_automation_cron.
    get_app_state(app).firefly_merge_task = asyncio.create_task(
        _cron_loop(
            "Firefly automation",
            lambda: _settings_svc.config.firefly_automation_cron if _settings_svc.config.firefly_enabled else None,
            lambda: _firefly_router.scheduled_automation(),
            get_tz=lambda: _settings_svc.config.firefly_timezone,
        )
    )

    # Always run the session expiry loop — extracts memories then deletes expired sessions
    get_app_state(app).session_expiry_task = asyncio.create_task(_session_expiry_loop(app))

    # Audit log cleanup loop — runs daily, honours audit_retention_days setting
    get_app_state(app).audit_cleanup_task = asyncio.create_task(_audit_cleanup_loop())

    # Daily re-embed flush loop (no-op when embed_refresh_mode != "daily")
    get_app_state(app).daily_reembed_task = asyncio.create_task(_daily_reembed_loop(app))

    # Weekly content-drift reindex (no-op when content_drift_reindex_days <= 0)
    get_app_state(app).content_drift_task = asyncio.create_task(_content_drift_loop(app))

    yield

    # Shutdown: cancel automation tasks
    for task_name in ("inbox_task", "scheduler_task", "grooming_scan_task", "firefly_rematch_task", "firefly_merge_task", "session_expiry_task", "audit_cleanup_task", "embed_health_monitor_task", "daily_reembed_task", "content_drift_task"):
        task: asyncio.Task[Any] | None = getattr(get_app_state(app), task_name, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            logger.info("Cancelled %s.", task_name)

    # Stop the Ollama queue
    oq = get_app_state(app).ollama_queue
    if oq:
        oq.stop()

    pc: PaperlessNGXClient | None = get_app_state(app).paperless_client
    if pc is not None:
        await pc.aclose()

    logger.info("Paperless IQ shutting down")


app = FastAPI(
    title="Paperless IQ",
    description="AI-powered metadata suggestions for Paperless NGX",
    version=_get_app_version(),
    lifespan=lifespan,
)

# CORS — restrict to configured origins in production.
# Set CORS_ALLOWED_ORIGINS to a comma-separated list of origins
# (e.g. "https://piq.example.com") for production deployments.
# Defaults to "*" for local dev / first-run convenience.
_cors_origins_raw = os.environ.get("CORS_ALLOWED_ORIGINS", "*")
_cors_origins = [o.strip() for o in _cors_origins_raw.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_origins != ["*"],  # credentials + wildcard is invalid
    allow_methods=["*"],
    allow_headers=["*"],
)


_AUTH_EXEMPT_PATHS = {"/api/auth/login", "/api/auth/me", "/api/webhook/paperless"}


async def _check_can_access(username: str) -> bool:
    """Return True if *username* has at least can_access permission.

    NG admins bypass individual flags when sync_ng_admins is enabled.
    Called from middleware — uses a fresh session, not Depends.
    """
    config = _settings_svc.config
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(UserPermissionsORM).where(UserPermissionsORM.username == username)
        )
        perms = result.scalar_one_or_none()
        if perms is None:
            return False
        if perms.ng_admin and config.sync_ng_admins:
            return True
        return bool(perms.can_access)


# Permissions that belong to an optional module are only effective while the
# module is enabled: perm → (config flag, message when disabled).
_MODULE_PERMS: dict[str, tuple[str, str]] = {
    "can_groom": ("grooming_enabled", "Grooming is not enabled. Enable it in Settings → AI Provider."),
    "can_firefly": ("firefly_enabled", "The Firefly III module is not enabled. Enable it in Settings → Firefly III."),
}


def _module_disabled_detail(perm: str, config: Any) -> str:
    """Return the 403 message if *perm* belongs to a disabled module, else ''."""
    gate = _MODULE_PERMS.get(perm)
    if gate and not getattr(config, gate[0], False):
        return gate[1]
    return ""


def require_perm(*perms: str):
    """Return a FastAPI dependency that checks one or more permission flags.

    The user is granted access if ANY of the listed permissions is True,
    or if they are an NG admin with sync_ng_admins enabled.
    """
    async def _dep(
        request: Request,
        session: AsyncSession = Depends(get_session),
    ) -> None:
        if not _is_auth_required():
            return
        username = getattr(request.state, "user", None)
        if not username:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authenticated")
        result = await session.execute(
            select(UserPermissionsORM).where(UserPermissionsORM.username == username)
        )
        perms_row = result.scalar_one_or_none()
        config = _settings_svc.config
        if perms_row and perms_row.ng_admin and config.sync_ng_admins:
            # ng_admin bypass, but module permissions stay gated on their module switch
            if len(perms) == 1 and _module_disabled_detail(perms[0], config):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=_module_disabled_detail(perms[0], config),
                )
            return
        if perms_row and any(getattr(perms_row, p, False) for p in perms):
            for p in perms:
                if detail := _module_disabled_detail(p, config):
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires permission: {' or '.join(perms)}",
        )
    return _dep


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Authenticate and check base access for all /api/* routes."""
    path = request.url.path
    if path.startswith("/api/") and path not in _AUTH_EXEMPT_PATHS:
        try:
            await require_auth(request)
        except Exception:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Authentication required"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        # After valid token: check can_access (only when auth is enforced)
        if _is_auth_required():
            username = getattr(request.state, "user", None)
            if username and not await _check_can_access(username):
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "Access to Paperless IQ has not been granted for your account. Contact an administrator."},
                )
    return await call_next(request)


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """Rate-limit requests to Paperless NGX proxy and document endpoints."""
    path = request.url.path
    if path.startswith("/api/paperless/") or path == "/api/documents":
        rate_limiter: RateLimiter | None = get_app_state(request.app).rate_limiter
        if rate_limiter is not None:
            client_ip = request.client.host if request.client else "unknown"
            allowed, retry_after = rate_limiter.check(client_ip)
            if not allowed:
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={"detail": "Rate limit exceeded"},
                    headers={"Retry-After": str(retry_after)},
                )
    return await call_next(request)


# Optional feature modules (D-28): each ships an APIRouter package; main.py only includes it.
_firefly_router = _make_firefly_router(
    lambda: _settings_svc.config,
    require_perm,
    get_llm=lambda: _llm_provider(get_app_state(app).providers, _settings_svc.config),
)
app.include_router(_firefly_router)
app.include_router(_make_discovery_router(require_perm))
app.include_router(_make_queue_router(require_perm))
app.include_router(_make_grooming_router(require_perm))
app.include_router(_make_documents_router(require_perm, app))
app.include_router(_make_settings_router(require_perm))
app.include_router(_make_users_router(require_perm))


@app.get("/health", tags=["system"])
async def health_check() -> dict:
    """Basic health check endpoint."""
    return {"status": "ok", "service": "paperless-iq"}


# ---------------------------------------------------------------------------
# Audit Log endpoints
# ---------------------------------------------------------------------------


def _audit_service(session: Annotated[AsyncSession, Depends(get_session)]) -> AuditLogService:
    return AuditLogService(session)


@app.get("/api/audit", tags=["audit"])
async def query_audit_log(
    svc: Annotated[AuditLogService, Depends(_audit_service)],
    document_id: int | None = Query(default=None),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    change_source: str | None = Query(default=None),
    action_type: str | None = Query(default=None),
    field_name: str | None = Query(default=None),
    document_title: str | None = Query(default=None, description="Substring match on document title"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> dict:
    """Query audit log entries with optional filters."""
    items, total = await svc.query(
        document_id=document_id,
        date_from=date_from,
        date_to=date_to,
        change_source=change_source,
        action_type=action_type,
        field_name=field_name,
        document_title_pattern=document_title,
        page=page,
        page_size=page_size,
    )
    return {
        "items": [e.model_dump(mode="json") for e in items],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@app.get("/api/audit/export", tags=["audit"],
         dependencies=[Depends(require_perm("can_settings"))])
async def export_audit_log(
    svc: Annotated[AuditLogService, Depends(_audit_service)],
    document_id: int | None = Query(default=None),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    change_source: str | None = Query(default=None),
    action_type: str | None = Query(default=None),
    field_name: str | None = Query(default=None),
    document_title: str | None = Query(default=None),
    fmt: str = Query(default="csv", pattern="^(csv|json)$"),
) -> Response:
    """Export filtered audit log entries as CSV or JSON."""
    rows = await svc.export_rows(
        document_id=document_id,
        date_from=date_from,
        date_to=date_to,
        change_source=change_source,
        action_type=action_type,
        field_name=field_name,
        document_title_pattern=document_title,
    )
    if fmt == "csv":
        content = rows_to_csv(rows)
        return Response(
            content=content,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=audit_log.csv"},
        )
    import json as _json_mod
    content_json = _json_mod.dumps([e.model_dump(mode="json") for e in rows], indent=2, default=str)
    return Response(
        content=content_json,
        media_type="application/json",
        headers={"Content-Disposition": "attachment; filename=audit_log.json"},
    )


# ---------------------------------------------------------------------------
# Version endpoint
# ---------------------------------------------------------------------------

_GITHUB_RELEASES_URL = "https://api.github.com/repos/knows-cloud/paperless-iq/releases/latest"
_GITHUB_RELEASES_PAGE = "https://github.com/knows-cloud/paperless-iq/releases"
_version_cache: dict[str, Any] = {}  # keys: latest_version, fetched_at


async def _fetch_latest_release() -> str | None:
    """Return the latest GitHub release tag, cached for 1 hour. None on any error."""
    now = time.monotonic()
    if _version_cache.get("latest_version") and now - _version_cache.get("fetched_at", 0) < 3600:
        return _version_cache["latest_version"]
    try:
        # GitHub release check, not a Paperless call.
        async with httpx.AsyncClient(timeout=5, headers={"User-Agent": "paperless-iq"}) as client:  # noqa: TID251
            resp = await client.get(_GITHUB_RELEASES_URL)
        if resp.status_code == 200:
            tag = resp.json().get("tag_name", "")
            latest = tag.lstrip("v")
            _version_cache["latest_version"] = latest
            _version_cache["fetched_at"] = now
            return latest
    except Exception:
        pass
    return None


@app.get("/api/version", tags=["system"])
async def get_version() -> dict:
    """Return the running app version and whether a newer release is available."""
    current = _get_app_version()
    latest = await _fetch_latest_release()
    update_available = bool(latest and latest != current)
    result: dict[str, Any] = {"version": current, "update_available": update_available}
    if update_available:
        result["latest_version"] = latest
        result["releases_url"] = _GITHUB_RELEASES_PAGE
    return result


# Status & Reindex endpoints
# ---------------------------------------------------------------------------


@app.get("/api/status", tags=["system"])
async def get_status(request: Request) -> dict:
    """Return system status indicators for the sidebar dashboard."""
    config = _settings_svc.config
    queue: OllamaQueue | None = get_app_state(request.app).ollama_queue

    # /api/status is a public path so require_auth never sets request.state.user.
    # Detect authentication by reading the token directly from the header.
    is_authed = not _is_auth_required()
    if not is_authed:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            is_authed = bool(get_session_user(auth_header[7:]))

    # Use cached health if queue is busy or cache is fresh (< 30s)
    llm_online = False
    embed_online = False
    # None = no rerank endpoint to probe (off, or 'local'/'llm' which the other
    # indicators already cover). The UI shows no dot in that case.
    rerank_online: bool | None = None

    if queue and queue.health_cache_age < 60.0 and queue.cached_health:
        # Cache is fresh (< 60 s) — avoid a live check on every poll
        llm_online = queue.cached_health.get("llm", False)
        embed_online = queue.cached_health.get("embed", False)
        rerank_online = queue.cached_health.get("rerank")
    else:
        # Cache is stale — do a real health check and refresh it
        providers = get_app_state(request.app).providers
        if providers:
            provider = _llm_provider(providers, config)
            if provider:
                try:
                    llm_online = await asyncio.wait_for(provider.health_check(), timeout=3.0)
                except Exception:
                    pass
        if queue:
            queue.update_health_cache("llm", llm_online)

        vs = get_app_state(request.app).vector_store
        if vs is not None:
            try:
                embed_online = await asyncio.wait_for(vs.embed_health_check(), timeout=3.0)
            except Exception:
                pass
        if queue:
            queue.update_health_cache("embed", embed_online)

        rerank_probe = getattr(vs, "rerank_health_check", None) if vs is not None else None
        if rerank_probe is not None:
            try:
                rerank_online = await asyncio.wait_for(rerank_probe(), timeout=3.0)
            except Exception:
                rerank_online = False
        if queue:
            queue.update_health_cache("rerank", rerank_online)

    # 3 & 4. Queue counts
    pending_count = 0
    processing_count = 0
    try:
        async with AsyncSessionLocal() as session:
            r = await session.execute(
                select(func.count()).select_from(SuggestionORM).where(SuggestionORM.status == "pending")
            )
            pending_count = r.scalar_one()
    except Exception:
        pass

    # 5. Embedding progress
    embedded_count = 0
    total_eligible = 0
    vs_store = get_app_state(request.app).vector_store
    if vs_store:
        try:
            embedded_count = await vs_store.count()
        except Exception:
            pass
    # Count indexable documents in Paperless NGX — excluding inbox-tagged docs,
    # which are never embedded (see _automation_loop), so the indexed/total ratio
    # reflects only curated documents eligible for smart search.
    pc = get_app_state(request.app).paperless_client
    if pc:
        try:
            params: dict[str, Any] = {}
            if _settings_svc.config.inbox_tag_id:
                params["tags__id__none"] = _settings_svc.config.inbox_tag_id
            total_eligible = await pc.count_documents(params, timeout=10)
        except Exception:
            pass

    base: dict[str, Any] = {
        "llm_online": llm_online,
        "embed_online": embed_online,
        "rerank_online": rerank_online,
    }

    if is_authed:
        base.update({
            "queue_pending": pending_count,
            "queue_processing": processing_count,
            "embedded_chunks": embedded_count,
            "total_documents": total_eligible,
            "processing": queue.processing_status if queue else {},
            "paperless_url": os.getenv("PAPERLESS_URL", ""),
            "paperless_public_url": _settings_svc.config.paperless_public_url or os.getenv("PAPERLESS_URL", ""),
        })

    return base


@app.post("/api/reindex", tags=["system"],
          dependencies=[Depends(require_perm("can_settings"))])
async def trigger_reindex(
    request: Request,
    svc: Annotated[AuditLogService, Depends(_audit_service)],
) -> dict:
    """Wipe the vector store and re-embed all documents from scratch.

    Always resets the collection first — this is required when the embedding
    model (or its output dimension) has changed since the last index run.
    """
    vs: VectorStore | None = get_app_state(request.app).vector_store
    pc = get_app_state(request.app).paperless_client
    if not vs or not pc:
        raise HTTPException(status_code=503, detail="Vector store or Paperless client not available.")

    actor = getattr(request.state, "user", None)
    change_source = f"user:{actor}" if actor else "system"
    await svc.record_event(
        action_type="reindex",
        change_source=change_source,
        new_value="full reindex started",
    )

    # Reset the collection so the new embedding model can set a fresh dimension
    await vs.reset()

    config = _settings_svc.config
    oq = get_app_state(request.app).ollama_queue
    asyncio.create_task(_background_index(pc, vs, config, oq))
    return {"detail": "Vector store cleared. Full reindex started in the background."}


@app.post("/api/vector/migrate", tags=["system"],
          dependencies=[Depends(require_perm("can_settings"))])
async def migrate_vector_store(
    request: Request,
    svc: Annotated[AuditLogService, Depends(_audit_service)],
) -> dict:
    """Copy existing embeddings from the legacy local Chroma store into the
    currently-configured backend — without re-embedding. Use after switching to
    Qdrant to carry the index over, or to retry a migration that didn't complete
    automatically on save.
    """
    from backend.memory_store import ChromaMemoryStore
    from backend.vector_store import ChromaVectorStore

    config = _settings_svc.config
    dst = get_app_state(request.app).vector_store
    if dst is None:
        raise HTTPException(status_code=503, detail="Vector store not available.")
    if config.vector_store_backend == "local":
        return {
            "migrated": 0, "memories_migrated": 0, "needs_reindex": False,
            "detail": "The local Chroma store is already the source; nothing to migrate.",
        }

    providers = get_app_state(request.app).providers
    embed_provider = _resolve_embed_provider(config, providers)
    if embed_provider is None:
        raise HTTPException(status_code=503, detail="No embedding provider available.")

    # Legacy source = the local Chroma store on disk.
    src = ChromaVectorStore(embed_provider, persist_directory="/data/chroma")
    src_mem = ChromaMemoryStore(embed_provider, persist_directory="/data/chroma")
    dst_mem = get_app_state(request.app).memory_store

    result = await migrate_embeddings(src, dst)
    mem_result = await migrate_memories(src_mem, dst_mem)

    actor = getattr(request.state, "user", None)
    await svc.record_event(
        action_type="vector_migrate",
        change_source=f"user:{actor}" if actor else "system",
        new_value=(
            f"migrated {result.migrated} vectors, {mem_result.migrated} memories "
            f"(needs_reindex={result.needs_reindex})"
        ),
    )
    return {
        "migrated": result.migrated,
        "memories_migrated": mem_result.migrated,
        "needs_reindex": result.needs_reindex,
        "detail": result.reason or "Migration complete.",
    }


class ReindexSinceRequest(BaseModel):
    modified_after: str  # ISO date string, e.g. "2025-01-15"


@app.post("/api/reindex/since", tags=["system"],
          dependencies=[Depends(require_perm("can_settings"))])
async def trigger_reindex_since(
    request: Request,
    body: ReindexSinceRequest,
    svc: Annotated[AuditLogService, Depends(_audit_service)],
) -> dict:
    """Re-embed only documents modified on or after the given date.

    Useful for catching up after a period without live webhook re-indexing.
    Does NOT wipe the existing vector store — only updates changed docs.
    """
    vs: VectorStore | None = get_app_state(request.app).vector_store
    pc: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
    if not vs or not pc:
        raise HTTPException(status_code=503, detail="Vector store or Paperless client not available.")

    modified_after = body.modified_after
    # Collect matching document IDs from Paperless NGX
    params = {"page_size": 100, "ordering": "-modified", "modified__date__gte": modified_after}
    try:
        doc_ids = [d["id"] async for page in pc.document_pages(params) for d in page]
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Paperless NGX returned {exc.response.status_code} when listing documents.",
        ) from exc

    if not doc_ids:
        return {"detail": f"No documents modified on or after {modified_after}.", "count": 0}

    actor = getattr(request.state, "user", None)
    change_source = f"user:{actor}" if actor else "system"
    await svc.record_event(
        action_type="reindex",
        change_source=change_source,
        new_value=f"reindex-since {modified_after} ({len(doc_ids)} docs)",
    )

    oq: OllamaQueue | None = get_app_state(request.app).ollama_queue

    async def _reindex_batch() -> None:
        total = len(doc_ids)
        if oq:
            oq.set_embedding_progress(total, 0)
        for i, doc_id in enumerate(doc_ids, 1):
            await _reindex_document(doc_id, vs, pc, oq)
            if oq:
                oq.set_embedding_progress(total, i)
        if oq:
            oq.set_embedding_progress(total, total)
        logger.info("Reindex-since %s complete: %d documents re-indexed.", modified_after, total)

    asyncio.create_task(_reindex_batch())
    return {
        "detail": f"Re-indexing {len(doc_ids)} documents modified since {modified_after} in the background.",
        "count": len(doc_ids),
    }


# ---------------------------------------------------------------------------
# Webhook: Paperless NGX live re-index on document update
# ---------------------------------------------------------------------------

_PAPERLESS_IQ_WORKFLOW_NAME = "Paperless IQ — Live Reindex"


@app.post("/api/webhook/register", tags=["system"],
          dependencies=[Depends(require_perm("can_settings"))])
async def register_webhook(request: Request) -> dict:
    """Create or update the 'Paperless IQ — Live Reindex' workflow in Paperless NGX.

    Idempotent: if a workflow with that exact name already exists it is updated
    with the current callback URL; otherwise a new one is created.
    """
    pc: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
    if not pc:
        raise HTTPException(status_code=503, detail="Paperless NGX client not available.")

    config = _settings_svc.config
    base_url = (
        config.paperless_iq_internal_url.rstrip("/")
        if config.paperless_iq_internal_url
        else str(request.base_url).rstrip("/")
    )
    secret = _settings_svc.config.webhook_secret
    callback_url = f"{base_url}/api/webhook/paperless?key={secret}" if secret else f"{base_url}/api/webhook/paperless"

    # Fetch existing workflows to check for duplicates
    try:
        existing = await pc.list_workflows()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not list Paperless NGX workflows: HTTP {exc.response.status_code}",
        ) from exc
    existing_wf: dict | None = next(
        (w for w in existing if w.get("name") == _PAPERLESS_IQ_WORKFLOW_NAME),
        None,
    )
    existing_id: int | None = existing_wf["id"] if existing_wf else None

    # When updating, preserve existing trigger/action IDs so Paperless NGX
    # patches in place rather than deleting and recreating them.
    triggers: list[dict] = [
        {"type": 2, "sources": [1, 2, 3]},  # document_added
        {"type": 3, "sources": [1, 2, 3]},  # document_updated
    ]
    actions: list[dict] = [
        {
            "type": 4,
            "webhook": {
                "url": callback_url,
                "include_document": False,
                "use_params": False,
                "as_json": True,
                "body": '{"doc_url": "{{doc_url}}"}',
            },
        }
    ]
    if existing_wf:
        # Thread existing IDs back in so Paperless updates rather than recreates
        for i, t in enumerate(existing_wf.get("triggers", [])):
            if i < len(triggers) and t.get("id"):
                triggers[i]["id"] = t["id"]
        for i, a in enumerate(existing_wf.get("actions", [])):
            if i < len(actions) and a.get("id"):
                actions[i]["id"] = a["id"]
                # Also preserve the existing webhook sub-object ID
                existing_webhook = a.get("webhook") or {}
                if existing_webhook.get("id"):
                    actions[i]["webhook"]["id"] = existing_webhook["id"]

    payload = {
        "name": _PAPERLESS_IQ_WORKFLOW_NAME,
        "order": 100,
        "enabled": True,
        "triggers": triggers,
        "actions": actions,
    }

    logger.info(
        "Webhook register — name=%r triggers=%d actions=%d existing_id=%s",
        _PAPERLESS_IQ_WORKFLOW_NAME, len(triggers), len(actions), existing_id,
    )

    verb = "updated" if existing_id is not None else "created"
    try:
        stored = await pc.save_workflow(payload, existing_id)
    except httpx.HTTPStatusError as exc:
        code, text = exc.response.status_code, exc.response.text
        logger.error("Webhook register — Paperless NGX responded HTTP %d: %s", code, text[:2000])
        raise HTTPException(
            status_code=502,
            detail=f"Paperless NGX workflow {verb} failed: HTTP {code} — {text[:300]}",
        ) from exc

    for action in stored.get("actions", []):
        logger.info(
            "Webhook register — stored action id=%s type=%s",
            action.get("id"), action.get("type"),
        )

    logger.info("Webhook workflow %s.", verb)
    return {
        "detail": f"Workflow '{_PAPERLESS_IQ_WORKFLOW_NAME}' {verb}.",
        "callback_url": callback_url,
        "stored_workflow": stored,
    }


@app.post("/api/webhook/paperless", tags=["system"])
async def paperless_webhook(request: Request) -> dict:
    """Receive a Paperless NGX webhook and re-index the affected document.

    This endpoint is intentionally unauthenticated so Paperless NGX can call it
    without a Paperless IQ session token. Configure a webhook secret in
    Settings → Automation → Webhook Security to restrict access.
    """
    logger.info("Webhook received from %s", request.client)

    expected = _settings_svc.config.webhook_secret or os.environ.get("WEBHOOK_SECRET", "")
    if not check_webhook_secret(request, expected):
        logger.warning(
            "Webhook rejected — key mismatch. URL key=%r, expected length=%d",
            request.query_params.get("key", "")[:8] + "…",
            len(expected),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing webhook secret.",
        )

    vs: VectorStore | None = get_app_state(request.app).vector_store
    pc: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
    if not vs or not pc:
        logger.warning("Webhook received but vector store or paperless client not available; skipped.")
        return {"detail": "Vector store not available; skipped."}

    content_type = request.headers.get("content-type", "")
    doc_id: int | None = None

    if "multipart/form-data" in content_type:
        # Paperless NGX sends multipart when include_document=True.
        # Parse all form fields and log them; look for a document ID in any field.
        try:
            form = await request.form()
            fields: dict[str, str] = {}
            for key, val in form.multi_items():
                if hasattr(val, "read"):
                    fields[key] = f"<file: {getattr(val, 'filename', '?')}>"
                else:
                    fields[key] = str(val)[:500]
            logger.info("Webhook multipart fields: %s", fields)

            for key in ("document_id", "id", "pk"):
                if key in form and not hasattr(form[key], "read"):
                    doc_id = int(form[key])
                    break
            if doc_id is None:
                doc_json_str = form.get("document")
                if doc_json_str and not hasattr(doc_json_str, "read"):
                    try:
                        doc_data = _json.loads(doc_json_str)
                        doc_id = doc_data.get("id") or doc_data.get("document_id")
                    except Exception:
                        pass
        except Exception:
            logger.warning("Webhook: failed to parse multipart form.", exc_info=True)
    else:
        raw = await request.body()
        logger.info(
            "Webhook raw body (%d bytes) Content-Type=%r: %r",
            len(raw), content_type, raw[:500],
        )
        try:
            body = _json.loads(raw) if raw else {}
            # Paperless NGX double-encodes the body template as a JSON string.
            if isinstance(body, str):
                body = _json.loads(body)
        except Exception:
            logger.warning("Webhook received but body is not valid JSON.")
            return {"detail": "Invalid JSON; skipped."}
        if not isinstance(body, dict):
            logger.warning("Webhook body parsed to unexpected type %s: %r", type(body), body)
            return {"detail": "Unexpected payload type; skipped."}
        logger.info("Webhook payload: %s", body)
        raw_id = body.get("document_id") or body.get("id")
        if raw_id:
            doc_id = int(raw_id)
        elif body.get("doc_url"):
            m = _re.search(r"/documents/(\d+)", body["doc_url"])
            doc_id = int(m.group(1)) if m else None
            logger.info("Webhook extracted doc_id=%s from doc_url=%r", doc_id, body["doc_url"])

    if not doc_id:
        logger.warning("Webhook received but could not extract document_id.")
        return {"detail": "No document_id; skipped."}

    logger.info("Webhook queuing reindex of document %s.", doc_id)
    _oq: OllamaQueue | None = get_app_state(request.app).ollama_queue
    asyncio.create_task(_reindex_document(doc_id, vs, pc, _oq))

    # Fire-and-forget audit event — uses its own session to avoid coupling with request lifecycle.
    async def _audit_webhook() -> None:
        try:
            doc_title: str | None = None
            try:
                doc_meta = await pc.get_document(doc_id)
                doc_title = doc_meta.get("title") or None
            except Exception:
                pass
            async with AsyncSessionLocal() as _db:
                await AuditLogService(_db).record_event(
                    action_type="webhook_received",
                    change_source="webhook",
                    document_id=doc_id,
                    document_title=doc_title,
                    new_value="reindex queued",
                )
        except Exception:
            logger.debug("Webhook audit log failed", exc_info=True)
    asyncio.create_task(_audit_webhook())

    return {"detail": f"Reindex of document {doc_id} queued."}


# ---------------------------------------------------------------------------
# Embeddings — deferred re-embed management (Step 0)
# ---------------------------------------------------------------------------

@app.get("/api/embeddings/pending", tags=["embeddings"],
         dependencies=[Depends(require_perm("can_settings"))])
async def get_pending_reembeds(session: AsyncSession = Depends(get_session)) -> dict:
    """Return count and oldest dirty timestamp for deferred re-embeds."""
    result = await session.execute(
        select(DocumentTrackingORM).where(DocumentTrackingORM.reembed_dirty_since.isnot(None))
    )
    rows = result.scalars().all()
    oldest = min((r.reembed_dirty_since for r in rows if r.reembed_dirty_since), default=None)
    return {
        "count": len(rows),
        "oldest_dirty_since": oldest.isoformat() if oldest else None,
    }


_embed_flush_lock = asyncio.Lock()


@app.post("/api/embeddings/refresh", tags=["embeddings"],
          dependencies=[Depends(require_perm("can_settings"))])
async def trigger_embed_refresh(request: Request) -> dict:
    """Flush all deferred re-embeds now (409 if a flush is already running)."""
    if _embed_flush_lock.locked():
        raise HTTPException(status_code=409, detail="Re-embed flush already running.")
    vs = get_app_state(request.app).vector_store
    pc = get_app_state(request.app).paperless_client
    if not vs or not pc:
        raise HTTPException(status_code=503, detail="Vector store or Paperless client unavailable.")

    async def _flush_bg() -> None:
        async with _embed_flush_lock:
            await _flush_dirty_reembeds(vs, pc)

    asyncio.create_task(_flush_bg())
    return {"detail": "Re-embed flush started."}


# ---------------------------------------------------------------------------
# Static frontend serving (single-container deployment)
# ---------------------------------------------------------------------------

_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend" / "dist"

if _FRONTEND_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=_FRONTEND_DIR / "assets"), name="static")

    # Pre-scan dist at startup so the catch-all handler never constructs a path
    # from user input — the dict maps request path → trusted resolved Path object,
    # breaking any taint chain between the URL and the FileResponse sink.
    _STATIC_FILES: dict[str, Path] = {
        p.relative_to(_FRONTEND_DIR).as_posix(): p
        for p in _FRONTEND_DIR.rglob("*")
        if p.is_file() and p.relative_to(_FRONTEND_DIR).as_posix() != "index.html"
    }

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> HTMLResponse:
        """Serve the SPA index.html for any non-API route.

        index.html is served with Cache-Control: no-store so browsers (Safari,
        Chrome, Firefox) always fetch the latest version after a container rebuild.
        JS/CSS assets use content-hash filenames and are served by the /assets
        StaticFiles mount — those can be cached indefinitely.
        """
        safe_path = _STATIC_FILES.get(full_path)
        if safe_path is not None:
            return FileResponse(safe_path)
        html = (_FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})
