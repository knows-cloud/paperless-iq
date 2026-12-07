"""HTTP routes of the Firefly III module (D-28).

``main.py`` includes the router returned by :func:`make_router`; nothing else
in ``main.py`` knows about Firefly. Dependencies that live in ``main.py``
(config access, permission checks) are injected to avoid an import cycle.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend import database
from backend.database import get_session
from backend.firefly import proposals, review, service
from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.orders import MAX_FILE_BYTES, PARSERS
from backend.models import PaperlessIQConfig
from backend.settings_service import REDACTED_PLACEHOLDER

logger = logging.getLogger(__name__)

_KEEP = {"", REDACTED_PLACEHOLDER, "__KEEP__"}
_CATEGORY_TTL = 60.0


def stored_token(config: PaperlessIQConfig) -> str:
    raw = config.firefly_token
    return raw.decode("latin-1") if isinstance(raw, bytes) else str(raw or "")


def client_from_config(config: PaperlessIQConfig) -> FireflyClient:
    """Build a client from saved settings (raises FireflyError if incomplete)."""
    return FireflyClient(config.firefly_url, stored_token(config))


class ProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    parser: str = "azad_items_csv"


class UploadBody(BaseModel):
    profile_id: int
    filename: str = Field(default="", max_length=255)
    # File text read in the browser. JSON instead of multipart keeps the app
    # free of an extra form-parsing dependency; size is capped below.
    content: str = Field(max_length=MAX_FILE_BYTES)


JobFn = Callable[[AsyncSession, FireflyClient], Awaitable[dict[str, Any]]]


class JobRunner:
    """One background Firefly job at a time (match, apply or revert).

    Matching pages through months of bookings and may call the LLM; apply and
    revert write group by group. A single slot keeps them from overlapping.
    Uses its own DB session (D-05); state is kept in memory.
    """

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self.state: dict[str, Any] = {
            "job": None, "running": False, "started_at": None, "finished_at": None, "stats": None, "error": None,
            "progress": None,
        }

    def progress(self, done: int, total: int) -> None:
        self.state["progress"] = {"done": done, "total": total}

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, job: str, config: PaperlessIQConfig, fn: JobFn) -> None:
        self.state = {
            "job": job, "running": True, "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None, "stats": None, "error": None, "progress": None,
        }
        self._task = asyncio.create_task(self._run(config, fn))

    async def wait(self) -> None:
        if self._task is not None:
            await self._task

    async def _run(self, config: PaperlessIQConfig, fn: JobFn) -> None:
        try:
            client = client_from_config(config)
            try:
                async with database.AsyncSessionLocal() as session:
                    stats = await fn(session, client)
                    await session.commit()
            finally:
                await client.aclose()
            self.state["stats"] = stats
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly %s failed: %s (%s)", self.state["job"], exc.generic, exc.remote)
            self.state["error"] = exc.generic
        except Exception:
            logger.exception("Firefly %s failed unexpectedly", self.state["job"])
            self.state["error"] = "An unexpected error occurred. Check server logs."
        finally:
            self.state["running"] = False
            self.state["finished_at"] = datetime.now(UTC).isoformat()


class SplitEdit(BaseModel):
    category: str = Field(min_length=1, max_length=255)


class StatusChange(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=5000)
    action: str = Field(pattern="^(approve|reject|reset)$")


class SampleRequest(BaseModel):
    confidence: str = Field(default="high", pattern="^(high|medium|low)$")


class JobRequest(BaseModel):
    ids: list[int] | None = Field(default=None, max_length=5000)


class RuleCreate(BaseModel):
    kind: str = Field(pattern="^(asin|shop_category_prefix|keyword)$")
    pattern: str = Field(min_length=1, max_length=500)
    category: str = Field(min_length=1, max_length=255)


class RuleConfirm(BaseModel):
    ids: list[int] = Field(max_length=5000)


class RuleUpdate(BaseModel):
    category: str = Field(min_length=1, max_length=255)


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def make_router(
    get_config: Callable[[], PaperlessIQConfig],
    require_perm: Callable[..., Any],
    get_llm: Callable[[], Any | None] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/firefly", tags=["firefly"])
    runner = JobRunner()
    # Sample draws for bulk approval: token → ids. In memory on purpose — a
    # restart only means drawing a new sample.
    samples: dict[str, dict[str, Any]] = {}
    category_cache: dict[str, Any] = {"at": 0.0, "names": []}

    async def firefly_categories(force: bool = False) -> list[str]:
        """Firefly category names, cached for a minute (502 if Firefly is unreachable)."""
        if not force and category_cache["names"] and time.monotonic() - category_cache["at"] < _CATEGORY_TTL:
            return category_cache["names"]
        client = client_from_config(get_config())
        try:
            rows = await client.list_categories()
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly categories failed: %s (%s)", exc.generic, exc.remote)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.generic) from exc
        finally:
            await client.aclose()
        names = sorted({str((c.get("attributes") or {}).get("name") or "") for c in rows} - {""}, key=str.casefold)
        category_cache.update(at=time.monotonic(), names=names)
        return names

    async def require_category(name: str) -> None:
        """Refuse names Firefly does not know — it would silently create them."""
        if name.strip() in await firefly_categories():
            return
        if name.strip() in await firefly_categories(force=True):  # created in Firefly a moment ago
            return
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Category does not exist in Firefly: {name.strip()}. Create it in Firefly first.",
        )

    def require_enabled() -> None:
        """404 for every module route while the module is off (also in no-auth dev mode)."""
        if not get_config().firefly_enabled:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Firefly III module is disabled.")

    module_deps = [Depends(require_enabled), Depends(require_perm("can_firefly"))]

    @router.get("/info", dependencies=module_deps)
    async def info() -> dict[str, Any]:
        """Connection state for the module page header (never includes the token)."""
        config = get_config()
        try:
            client = client_from_config(config)
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly /info failed: %s (%s)", exc.generic, exc.remote)
            return {"connected": False, "detail": exc.generic, "url": config.firefly_url}
        try:
            about = await client.about()
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly /info failed: %s (%s)", exc.generic, exc.remote)
            return {"connected": False, "detail": exc.generic, "url": config.firefly_url}
        finally:
            await client.aclose()
        return {"connected": True, "version": str(about.get("version") or ""), "url": config.firefly_url}

    @router.post("/test", dependencies=[Depends(require_perm("can_settings"))])
    async def test_connection(body: dict[str, Any] = Body(default_factory=dict)) -> JSONResponse:
        """Test a Firefly III connection.

        Accepts the (possibly unsaved) URL and token from the settings form. The
        *stored* token is only used together with the *stored* URL — otherwise a
        settings user could make PIQ send the saved token to an arbitrary host.
        Works while the module is disabled so it can be set up before enabling.
        """
        config = get_config()
        url = str(body.get("url") or config.firefly_url or "").strip().rstrip("/")
        url = url.removesuffix("/api/v1")
        token = str(body.get("token") or "").strip()
        if token in _KEEP:
            if url != config.firefly_url:
                return JSONResponse(content={
                    "status": "error",
                    "detail": "Enter the token again to test a different URL.",
                })
            token = stored_token(config)
        if not url.startswith(("http://", "https://")) or not token:
            return JSONResponse(content={"status": "error", "detail": "URL and token are required."})

        client = FireflyClient(url, token)
        try:
            about = await client.about()
        except FireflyError as exc:
            # generic: never relay the remote body — the URL here is user-supplied.
            return JSONResponse(content={"status": "error", "detail": exc.generic})
        except Exception:
            logger.exception("Firefly connection test failed unexpectedly")
            return JSONResponse(content={"status": "error", "detail": "An unexpected error occurred. Check server logs."})
        finally:
            await client.aclose()
        return JSONResponse(content={
            "status": "ok",
            "version": str(about.get("version") or ""),
            "api_version": str(about.get("api_version") or ""),
        })

    # ── Shop order import (Step 3) ───────────────────────────────────────────

    @router.get("/parsers", dependencies=module_deps)
    async def parsers() -> list[dict[str, str]]:
        return [{"key": k, "shop": v[0], "label": v[1]} for k, v in PARSERS.items()]

    @router.get("/profiles", dependencies=module_deps)
    async def list_profiles(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
        return await service.list_profiles(session)

    @router.post("/profiles", dependencies=module_deps)
    async def create_profile(body: ProfileCreate, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        try:
            p = await service.create_profile(session, body.name, body.parser)
        except service.OrderImportError as exc:
            raise _bad_request(exc) from exc
        await session.commit()
        return {"id": p.id, "name": p.name, "shop": p.shop, "parser": p.parser, "items": 0, "orders": 0}

    @router.delete("/profiles/{profile_id}", dependencies=module_deps)
    async def delete_profile(profile_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, str]:
        await service.delete_profile(session, profile_id)
        await session.commit()
        return {"detail": "deleted"}

    @router.post("/uploads", dependencies=module_deps)
    async def upload(body: UploadBody, request: Request, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        try:
            result = await service.import_file(
                session, body.profile_id, body.filename, body.content,
                username=str(getattr(request.state, "user", "") or ""),
            )
        except service.OrderImportError as exc:
            raise _bad_request(exc) from exc
        await session.commit()
        return result

    @router.get("/uploads", dependencies=module_deps)
    async def list_uploads(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
        return await service.list_uploads(session)

    @router.delete("/uploads/{upload_id}", dependencies=module_deps)
    async def delete_upload(upload_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, str]:
        await service.delete_upload(session, upload_id)
        await session.commit()
        return {"detail": "deleted"}

    @router.get("/orders/summary", dependencies=module_deps)
    async def summary(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        return await service.order_summary(session)

    # ── Matching + proposals (Step 4) ────────────────────────────────────────

    def _actor(request: Request) -> str:
        return str(getattr(request.state, "user", "") or "")

    def _busy() -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Another Firefly job is still running.")

    @router.post("/match", dependencies=module_deps)
    async def start_match() -> dict[str, Any]:
        """Start a background matching run (read-only towards Firefly)."""
        if runner.running:
            raise _busy()
        config = get_config()
        llm = None
        if config.firefly_llm_fallback and get_llm is not None:
            try:
                llm = get_llm()
            except Exception:
                logger.warning("Firefly matching: LLM provider unavailable, continuing with rules only")
        runner.start("match", config, lambda s, c: proposals.run_matching(s, c, config, llm))
        return runner.state

    @router.post("/apply", dependencies=module_deps)
    async def start_apply(body: JobRequest, request: Request) -> dict[str, Any]:
        """Write approved proposals to Firefly (all approved, or the given ids)."""
        if runner.running:
            raise _busy()
        config, actor = get_config(), _actor(request)
        runner.start("apply", config, lambda s, c: review.apply_proposals(s, c, config, body.ids, actor, runner.progress))
        return runner.state

    @router.post("/revert", dependencies=module_deps)
    async def start_revert(body: JobRequest, request: Request) -> dict[str, Any]:
        """Restore applied proposals from their snapshot (all applied, or the given ids)."""
        if runner.running:
            raise _busy()
        config, actor = get_config(), _actor(request)
        runner.start("revert", config, lambda s, c: review.revert_proposals(s, c, config, body.ids, actor, runner.progress))
        return runner.state

    @router.get("/job", dependencies=module_deps)
    async def job_state() -> dict[str, Any]:
        return runner.state

    @router.get("/match", dependencies=module_deps)
    async def match_state() -> dict[str, Any]:
        return runner.state

    @router.put("/proposals/{proposal_id}/splits/{index}", dependencies=module_deps)
    async def edit_split(
        proposal_id: int, index: int, body: SplitEdit, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        await require_category(body.category)
        try:
            p = await review.edit_split(session, proposal_id, index, body.category)
        except review.ReviewError as exc:
            raise _bad_request(exc) from exc
        await session.commit()
        return proposals.proposal_dict(p)

    @router.post("/proposals/status", dependencies=module_deps)
    async def change_status(body: StatusChange, request: Request, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        if runner.running and runner.state["job"] in ("apply", "revert"):
            raise _busy()
        known = set(await firefly_categories(force=True)) if body.action == "approve" else None
        result = await review.change_status(session, body.ids, body.action, _actor(request), known)
        await session.commit()
        return result

    @router.post("/proposals/sample", dependencies=module_deps)
    async def draw_sample(body: SampleRequest, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        """Draw a random sample for bulk approval of one confidence level."""
        drawn = await review.draw_sample(session, body.confidence)
        token = secrets.token_urlsafe(12)
        samples.clear()  # one open sample at a time
        samples[token] = drawn
        rows = await proposals.proposals_by_ids(session, drawn["sample"])
        return {"token": token, "population": len(drawn["population"]), "sample": rows}

    @router.post("/proposals/sample/{token}/commit", dependencies=module_deps)
    async def commit_sample(token: str, request: Request, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        """Approve the whole population if the sample needed at most one correction."""
        drawn = samples.get(token)
        if drawn is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sample expired — draw a new one.")
        corrections = await review.sample_corrections(session, drawn["sample"])
        corrected = len({pid for c in corrections for pid in c["proposals"]})
        if corrected > review.MAX_CORRECTIONS:
            return {"approved": False, "corrected": corrected, "corrections": corrections}
        known = set(await firefly_categories(force=True))
        result = await review.change_status(session, drawn["population"], "approve", _actor(request), known)
        await session.commit()
        samples.pop(token, None)
        return {"approved": True, "corrected": corrected, "corrections": corrections, **result}

    @router.get("/proposals", dependencies=module_deps)
    async def list_proposals(
        status_: str | None = Query(default=None, alias="status", pattern="^(pending|approved|rejected|applied|reverted|failed)$"),
        confidence: str | None = Query(default=None, pattern="^(high|medium|low)$"),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        return await proposals.list_proposals(session, status_, confidence, limit, offset)

    # ── Category rules ───────────────────────────────────────────────────────

    @router.get("/categories", dependencies=module_deps)
    async def categories() -> list[str]:
        """Firefly category names (for rule and split editing)."""
        return await firefly_categories(force=True)

    @router.get("/rules", dependencies=module_deps)
    async def list_rules(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
        return await proposals.list_rules(session)

    @router.post("/rules", dependencies=module_deps)
    async def create_rule(body: RuleCreate, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        await require_category(body.category)
        try:
            r = await proposals.create_rule(session, body.kind, body.pattern, body.category)
        except proposals.RuleError as exc:
            raise _bad_request(exc) from exc
        await session.commit()
        return proposals.rule_dict(r)

    @router.post("/rules/confirm", dependencies=module_deps)
    async def confirm_rules(body: RuleConfirm, session: AsyncSession = Depends(get_session)) -> dict[str, int]:
        """Bulk-confirm LLM rules (they become ``manual``)."""
        n = await proposals.confirm_rules(session, body.ids)
        await session.commit()
        return {"confirmed": n}

    @router.put("/rules/{rule_id}", dependencies=module_deps)
    async def update_rule(rule_id: int, body: RuleUpdate, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        await require_category(body.category)
        try:
            r = await proposals.update_rule(session, rule_id, body.category)
        except proposals.RuleError as exc:
            raise _bad_request(exc) from exc
        await session.commit()
        return proposals.rule_dict(r)

    @router.delete("/rules/{rule_id}", dependencies=module_deps)
    async def delete_rule(rule_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, str]:
        await proposals.delete_rule(session, rule_id)
        await session.commit()
        return {"detail": "deleted"}

    return router
