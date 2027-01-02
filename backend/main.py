"""FastAPI application entry point for Paperless IQ."""

from __future__ import annotations

import asyncio
import logging
import os

# Configure application logging so INFO messages from all backend modules appear
# in the container log alongside uvicorn's own access log.
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(name)s: %(message)s",
    force=True,  # override any handler uvicorn may have added first
)
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.amounts.router import make_router as _make_amounts_router
from backend.app_state import get_app_state
from backend.auth import _is_auth_required, require_auth
from backend.background import spawn
from backend.contracts.enrich import ContractEnricher
from backend.contracts.router import make_router as _make_contracts_router
from backend.discovery.router import make_router as _make_discovery_router
from backend.firefly.router import make_router as _make_firefly_router
from backend.frontend_static import mount_frontend
from backend.indexing import _background_index, _heal_dim_mismatch
from backend.keystore import get_machine_key
from backend.manual_analysis import ManualAnalysisService
from backend.memory_store import make_memory_store
from backend.ollama_queue import OllamaQueue
from backend.paperless_client import PaperlessNGXClient
from backend.permissions import _check_can_access, require_perm
from backend.provider_registry import (
    _llm_provider,
    _resolve_embed_provider,
    build_providers,
)
from backend.rate_limiter import RateLimiter
from backend.routers.audit import make_router as _make_audit_router
from backend.routers.documents import make_router as _make_documents_router
from backend.routers.grooming import make_router as _make_grooming_router
from backend.routers.maintenance import make_router as _make_maintenance_router
from backend.routers.queue import make_router as _make_queue_router
from backend.routers.settings import make_router as _make_settings_router
from backend.routers.system import make_router as _make_system_router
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
from backend.version import _get_app_version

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
            ep_name = config.embed_provider
            vector_store = make_vector_store(
                config, embed_provider, config.embed_concurrency, providers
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
                config, providers, paperless_client, vector_store=vector_store,
                enricher=ContractEnricher(lambda: _settings_svc.config, providers, paperless_client),
            )
            logger.info("ManualAnalysisService initialized.")
        except Exception:
            logger.warning("Could not create ManualAnalysisService.", exc_info=True)

        # Start background indexing of existing processed documents
        if vector_store and paperless_client:
            await _heal_dim_mismatch(vector_store, embed_provider)
            spawn(_background_index(paperless_client, vector_store, config, ollama_queue))
            get_app_state(app).embed_health_monitor_task = asyncio.create_task(
                _embed_health_monitor(app, ollama_queue)
            )

        # Initialise long-term memory store (matches the configured vector backend)
        try:
            get_app_state(app).memory_store = make_memory_store(config, embed_provider)  # pyright: ignore[reportArgumentType]  # known gap: may be None, see D-37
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
            lambda: _firefly_router.scheduled_match(),  # pyright: ignore[reportAttributeAccessIssue]  # set by make_router
            get_tz=lambda: _settings_svc.config.firefly_timezone,
        )
    )

    # Firefly post-import automation — cron loop honouring firefly_automation_cron.
    get_app_state(app).firefly_merge_task = asyncio.create_task(
        _cron_loop(
            "Firefly automation",
            lambda: _settings_svc.config.firefly_automation_cron if _settings_svc.config.firefly_enabled else None,
            lambda: _firefly_router.scheduled_automation(),  # pyright: ignore[reportAttributeAccessIssue]  # set by make_router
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
app.include_router(_make_contracts_router(lambda: _settings_svc.config, require_perm))
app.include_router(_make_discovery_router(require_perm))
app.include_router(_make_amounts_router(lambda: _settings_svc.config, require_perm))
app.include_router(_make_queue_router(require_perm))
app.include_router(_make_grooming_router(require_perm))
app.include_router(_make_documents_router(require_perm, app))
app.include_router(_make_settings_router(require_perm))
app.include_router(_make_users_router(require_perm))
app.include_router(_make_audit_router(require_perm))
app.include_router(_make_system_router(require_perm))
app.include_router(_make_maintenance_router(require_perm))
mount_frontend(app)
