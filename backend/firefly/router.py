"""HTTP routes of the Firefly III module (D-28).

``main.py`` includes the router returned by :func:`make_router`; nothing else
in ``main.py`` knows about Firefly. Dependencies that live in ``main.py``
(config access, permission checks) are injected to avoid an import cycle.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend import database
from backend.database import get_session
from backend.firefly import aliases as al
from backend.firefly import automation as am
from backend.firefly import counterparties as cp
from backend.firefly import importer_status, proposals, review, service, uncategorised
from backend.firefly import planning as pl
from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.orders import MAX_FILE_BYTES, PARSERS
from backend.models import PaperlessIQConfig
from backend.orm_models import (
    AuditLogORM,
    FireflyAutomationLogORM,
    FireflyAutomationRuleORM,
)
from backend.settings_service import REDACTED_PLACEHOLDER

logger = logging.getLogger(__name__)

_KEEP = {"", REDACTED_PLACEHOLDER, "__KEEP__"}
_CATEGORY_TTL = 60.0
_PLANNING_TTL = 1800.0  # bookings change once a day; own writes update the cache in place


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
    # field → column header, for files whose columns are not detected automatically
    column_map: dict[str, str] = Field(default_factory=dict, max_length=20)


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


class CounterpartyUpdate(BaseModel):
    category: str = Field(default="", max_length=255)  # "" = no rule
    tags: list[str] = Field(default_factory=list, max_length=20)
    ignored: bool = False


class CounterpartyBackfill(BaseModel):
    category: str = Field(max_length=255)  # the category the user confirmed
    journal_ids: list[int] | None = Field(default=None, max_length=10_000)  # None = all uncategorised


class CounterpartyImport(BaseModel):
    content: str = Field(max_length=MAX_FILE_BYTES)
    dry_run: bool = True


class CounterpartyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    type: str = Field(pattern="^(expense|revenue)$")


class CounterpartyRename(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class SpellingsUpdate(BaseModel):
    aliases: list[str] = Field(default_factory=list, max_length=500)
    patterns: list[str] = Field(default_factory=list, max_length=50)
    excludes: list[str] = Field(default_factory=list, max_length=50)


class AutomationRuleBody(BaseModel):
    kind: str = Field(pattern="^(description|split)$")
    name: str = Field(min_length=1, max_length=100)
    active: bool = True
    config: dict[str, Any] = Field(default_factory=dict)


class AutomationTry(BaseModel):
    kind: str = Field(pattern="^(description|split)$")
    config: dict[str, Any] = Field(default_factory=dict)
    text: str = Field(max_length=4000)
    amount: Decimal = Field(default=Decimal(0), ge=0, le=Decimal("1e12"))


class AutomationRun(BaseModel):
    dry_run: bool = True
    days: int | None = Field(default=None, ge=1, le=400)


class PrefixesUpdate(BaseModel):
    prefixes: list[str] = Field(default_factory=list, max_length=10)


class MergeRequest(BaseModel):
    pairs: list[tuple[int, int]] = Field(min_length=1, max_length=200)  # (source, target)
    names: dict[int, str] = Field(default_factory=dict, max_length=200)  # target → new canonical name


class RuleApply(BaseModel):
    days: int = Field(default=365, ge=1, le=3650)


class CategoriseItem(BaseModel):
    group_id: int
    journal_id: int
    category: str = Field(min_length=1, max_length=255)
    account_id: int | None = None


class CategoriseRequest(BaseModel):
    items: list[CategoriseItem] = Field(min_length=1, max_length=1000)
    remember: bool = False  # also add a counterparty rule for each account


class PlanningPreview(BaseModel):
    categories: list[str] = Field(min_length=1, max_length=30)
    months: int = Field(default=12, ge=3, le=24)
    period: str = Field(default="monthly", pattern="^(monthly|yearly)$")


class BudgetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    categories: list[str] = Field(min_length=1, max_length=30)
    amount: Decimal = Field(gt=0, le=Decimal("1e9"))
    period: str = Field(default="monthly", pattern="^(monthly|yearly)$")
    auto_type: str = Field(default="reset", pattern="^(reset|rollover)$")
    apply_current: bool = True


class BudgetAmount(BaseModel):
    amount: Decimal = Field(gt=0, le=Decimal("1e9"))


class SubscriptionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    account_id: int
    amount_min: Decimal = Field(gt=0, le=Decimal("1e9"))
    amount_max: Decimal = Field(gt=0, le=Decimal("1e9"))
    frequency: str = Field(pattern="^(weekly|monthly|quarterly|half-year|yearly)$")
    anchor: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    link_from: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class SubscriptionUpdate(BaseModel):
    active: bool | None = None
    amount_min: Decimal | None = Field(default=None, gt=0, le=Decimal("1e9"))
    amount_max: Decimal | None = Field(default=None, gt=0, le=Decimal("1e9"))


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
    planning_cache: dict[str, Any] = {"at": 0.0, "data": None}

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
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail()) from exc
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
                username=str(getattr(request.state, "user", "") or ""), column_map=body.column_map,
            )
        except service.OrderImportError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail()) from exc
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
        async def job(s: AsyncSession, c: FireflyClient) -> dict[str, Any]:
            stats = await review.apply_proposals(s, c, config, body.ids, actor, runner.progress)
            if stats.get("dates"):
                stats["budgets"] = await _budget_rules_after(c, stats["dates"])
            return stats

        runner.start("apply", config, job)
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

    # ── Counterparty → category rules (Step 8) ───────────────────────────────

    cp_lock = asyncio.Lock()  # one rule-group rewrite at a time
    accounts_cache: dict[str, Any] = {"at": 0.0, "rows": []}

    def _bad_gateway(exc: FireflyError) -> HTTPException:
        if exc.remote:
            logger.warning("Firefly call failed: %s (%s)", exc.generic, exc.remote)
        return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.generic)

    async def _accounts(client: FireflyClient, force: bool = False) -> list[dict[str, Any]]:
        if not force and accounts_cache["rows"] and time.monotonic() - accounts_cache["at"] < _CATEGORY_TTL:
            return accounts_cache["rows"]
        rows = await cp.list_counterparty_accounts(client)
        accounts_cache.update(at=time.monotonic(), rows=rows)
        return rows

    async def _rewrite(client: FireflyClient, change: Callable[[dict[int, cp.Assignment]], None]) -> dict[str, int]:
        """Read the group fresh, apply ``change`` to the mapping, write the difference."""
        group = get_config().firefly_counterparty_group
        async with cp_lock:
            state = await cp.safe_read_state(client, group)
            new = dict(state.mapping)
            change(new)
            return await cp.write_mapping(client, group, new, state)

    @router.get("/counterparties", dependencies=module_deps)
    async def list_counterparties(
        refresh: bool = Query(default=False), session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        group = get_config().firefly_counterparty_group
        client = client_from_config(get_config())
        try:
            accounts = await _accounts(client, force=refresh)
            state = await cp.safe_read_state(client, group)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        ignored = await cp.ignored_ids(session)
        rows = []
        for a in accounts:
            asg = state.mapping.get(a["id"])
            rows.append({**a, "category": asg.category if asg else "", "tags": list(asg.tags) if asg else [],
                         "ignored": a["id"] in ignored})
        known = {a["id"] for a in accounts}
        client = client_from_config(get_config())
        try:
            prefixes = al.normalise_prefixes(await client.get_preference(al.PREFIX_PREFERENCE))
        except FireflyError:
            prefixes = []
        finally:
            await client.aclose()
        return {
            "prefixes": prefixes,
            "group": group, "group_exists": state.group_id is not None, "foreign_rules": state.foreign,
            "orphans": sorted(aid for aid in state.mapping if aid not in known),
            "accounts": rows,
        }

    @router.put("/counterparties/{account_id}", dependencies=module_deps)
    async def update_counterparty(
        account_id: int, body: CounterpartyUpdate, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        category = body.category.strip()
        if category:
            await require_category(category)
        tags = cp.norm_tags(body.tags)
        if any(len(t) > 100 for t in tags):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tags may be at most 100 characters.")
        client = client_from_config(get_config())
        try:
            account = next((a for a in await _accounts(client) if a["id"] == account_id and not a["own"]), None)
            if account is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not an expense or revenue account.")

            def change(m: dict[int, cp.Assignment]) -> None:
                if category:
                    m[account_id] = cp.Assignment(category, tags)
                else:
                    m.pop(account_id, None)

            stats = await _rewrite(client, change)
            # The rule only fires for new bookings; the UI offers to backfill these.
            open_count = 0
            if category:
                try:
                    open_count = len(await uncategorised.account_uncategorised(client, account_id))
                except FireflyError as exc:  # the rule is saved — a failed count must not fail the request
                    logger.warning("Firefly count for backfill failed: %s", exc.generic)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        await cp.set_ignored(session, account_id, account["name"], body.ignored and not category)
        cp.audit(session, _actor(request), account_id, account["name"],
                 f"Counterparty rule: {category or '(none)'}{' [' + ' '.join(tags) + ']' if tags else ''}")
        await session.commit()
        return {"account_id": account_id, "category": category, "tags": list(tags),
                "ignored": body.ignored and not category, "rules": stats, "uncategorised": open_count}

    @router.post("/counterparties/{account_id}/backfill", dependencies=module_deps)
    async def backfill_counterparty(
        account_id: int, body: CounterpartyBackfill, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """Apply the account's rule to its existing uncategorised bookings."""
        known = set(await firefly_categories(force=True))
        client = client_from_config(get_config())
        try:
            state = await cp.safe_read_state(client, get_config().firefly_counterparty_group)
            rule = state.mapping.get(account_id)
            if rule is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This account has no category rule.")
            if rule.category != body.category:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                    detail="The category rule has changed in the meantime. Nothing was written.")
            try:
                result = await uncategorised.backfill_account(
                    session, client, account_id, rule, known, _actor(request), body.journal_ids,
                )
            except uncategorised.CategoriseError as exc:
                raise _bad_request(exc) from exc
            if result["dates"]:
                result["budgets"] = await _budget_rules_after(client, result["dates"])
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        return result

    @router.post("/counterparties/import", dependencies=module_deps)
    async def import_counterparties(
        body: CounterpartyImport, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """One-time import of ``account_id;…;category;tags``. Replaces the whole mapping."""
        try:
            rows = cp.parse_csv(body.content)
        except cp.CounterpartyError as exc:
            raise _bad_request(exc) from exc
        known_cats = set(await firefly_categories(force=True))
        client = client_from_config(get_config())
        try:
            accounts = {a["id"]: a for a in await _accounts(client, force=True) if not a["own"]}
            errors = cp.validate_rows(rows, accounts, known_cats)
            new = {r["account_id"]: cp.Assignment(r["category"], r["tags"]) for r in rows if r["category"]}
            plan = cp.plan_rules(new)
            result: dict[str, Any] = {
                "rows": len(rows), "mapped": len(new), "without_rule": len(rows) - len(new),
                "rules": len(plan), "errors": errors[:50], "error_count": len(errors),
            }
            if body.dry_run or errors:
                return {**result, "applied": False}
            group = get_config().firefly_counterparty_group
            async with cp_lock:
                state = await cp.safe_read_state(client, group)
                stats = await cp.write_mapping(client, group, new, state)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        for r in rows:
            if not r["category"]:
                await cp.set_ignored(session, r["account_id"], accounts[r["account_id"]]["name"], True)
        cp.audit(session, _actor(request), 0, "(import)",
                 f"Counterparty rules imported: {len(new)} accounts, {stats}")
        await session.commit()
        return {**result, "applied": True, "stats": stats}

    def _window(days: int) -> tuple[str, str]:
        end = datetime.now(UTC).date()
        return (end - timedelta(days=days)).isoformat(), end.isoformat()

    @router.get("/counterparties/preview", dependencies=module_deps)
    async def preview_counterparty_rules(days: int = Query(default=365, ge=1, le=3650)) -> dict[str, Any]:
        """Dry run: how many existing transactions the rules would categorise now."""
        group = get_config().firefly_counterparty_group
        client = client_from_config(get_config())
        try:
            gid = await cp.find_group(client, group)
            if gid is None:
                return {"matches": 0, "days": days}
            start, end = _window(days)
            hits = await client.test_rule_group(gid, start, end)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        return {"matches": len(hits), "days": days}

    @router.post("/counterparties/apply", dependencies=module_deps)
    async def apply_counterparty_rules(
        body: RuleApply, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """Run the rule group over existing transactions (only uncategorised ones change)."""
        group = get_config().firefly_counterparty_group
        client = client_from_config(get_config())
        try:
            gid = await cp.find_group(client, group)
            if gid is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The rule group does not exist yet.")
            start, end = _window(body.days)
            await client.trigger_rule_group(gid, start, end)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        cp.audit(session, _actor(request), 0, "(rules)", f"Counterparty rules applied to the last {body.days} days")
        await session.commit()
        return {"triggered": True, "days": body.days}

    # ── Canonical counterparties: spellings, rename, merge (Step 11) ─────────

    def _invalidate_accounts() -> None:
        accounts_cache.update(at=0.0, rows=[])

    async def _account(client: FireflyClient, account_id: int) -> dict[str, Any]:
        acc = next((a for a in await _accounts(client) if a["id"] == account_id), None)
        if acc is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not an expense or revenue account.")
        return acc

    @router.post("/counterparties", dependencies=module_deps)
    async def create_counterparty(
        body: CounterpartyCreate, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        name = al.clean(body.name)
        client = client_from_config(get_config())
        try:
            for a in await _accounts(client, force=True):
                if a["type"] == body.type and name.casefold() in {a["name"].casefold(), *(x.casefold() for x in a["aliases"])}:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                        detail=f"{name!r} is already used by account {a['id']} ({a['name']}).")
            created = await client.create_account(name, body.type)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        _invalidate_accounts()
        cp.audit(session, _actor(request), int(created["id"]), name, f"Counterparty created ({body.type})")
        await session.commit()
        return {"id": int(created["id"]), "name": name, "type": body.type}

    @router.put("/counterparties/{account_id}/name", dependencies=module_deps)
    async def rename_counterparty(
        account_id: int, body: CounterpartyRename, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        client = client_from_config(get_config())
        try:
            acc = await _account(client, account_id)
            new = al.clean(body.name)
            clash = al.alias_conflicts(await _accounts(client), account_id, acc["type"], [new])
            if clash:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Name already in use: {clash[0]}")
            old, sp = await al.rename(client, account_id, new)
        except al.AliasError as exc:
            raise _bad_request(exc) from exc
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        _invalidate_accounts()
        cp.audit(session, _actor(request), account_id, new, f"Renamed from {old!r}; old name kept as spelling")
        await session.commit()
        return {"id": account_id, "name": new, **sp.as_dict()}

    @router.put("/counterparties/{account_id}/spellings", dependencies=module_deps)
    async def update_spellings(
        account_id: int, body: SpellingsUpdate, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        sp = al.Spellings(
            [v for v in dict.fromkeys(al.clean(x) for x in body.aliases) if v],
            [v for v in dict.fromkeys(al.clean(x) for x in body.patterns) if v],
            [v for v in dict.fromkeys(al.clean(x) for x in body.excludes) if v],
        )
        client = client_from_config(get_config())
        try:
            acc = await _account(client, account_id)
            if acc["own"] and (sp.pattern or sp.exclude):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="Your own accounts take exact spellings only (no patterns).")
            sp.alias = [v for v in sp.alias if v.casefold() != acc["name"].casefold()]
            clash = al.alias_conflicts(await _accounts(client), account_id, acc["type"], sp.alias)
            if clash:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                    detail="Already used by another account: " + "; ".join(clash[:5]))
            await al.write_spellings(client, account_id, sp)
        except al.AliasError as exc:
            raise _bad_request(exc) from exc
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        _invalidate_accounts()
        cp.audit(session, _actor(request), account_id, acc["name"],
                 f"Spellings: {len(sp.alias)} aliases, {len(sp.pattern)} patterns, {len(sp.exclude)} excludes")
        await session.commit()
        return {"id": account_id, **sp.as_dict()}

    @router.put("/counterparty-prefixes", dependencies=module_deps)
    async def update_prefixes(
        body: PrefixesUpdate, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """Card prefixes (e.g. ``VISA``) the bank puts before merchant names; stored as a
        Firefly preference so import tooling derives the same implied spellings."""
        prefixes = al.normalise_prefixes(body.prefixes)
        client = client_from_config(get_config())
        try:
            await client.set_preference(al.PREFIX_PREFERENCE, prefixes)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        cp.audit(session, _actor(request), 0, "(prefixes)", f"Card prefixes: {prefixes}")
        await session.commit()
        return {"prefixes": prefixes}

    @router.get("/counterparties/duplicates", dependencies=module_deps)
    async def counterparty_duplicates() -> dict[str, Any]:
        client = client_from_config(get_config())
        try:
            accounts = await _accounts(client, force=True)
            matches = await al.read_matches(client, accounts)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        slim = lambda a: {k: a[k] for k in ("id", "name", "type", "last_activity", "aliases", "patterns")}
        return {
            "groups": [[slim(a) for a in g] for g in al.duplicate_groups(accounts)],
            "pattern_matches": [{
                "owner": slim(m.owner), "account": slim(m.account),
                "action": "rename" if m.target_id is None else "merge", "target_name": m.name,
            } for m in matches],
        }

    @router.get("/counterparties/{account_id}/count", dependencies=module_deps)
    async def counterparty_count(account_id: int) -> dict[str, int]:
        client = client_from_config(get_config())
        try:
            return {"id": account_id, "transactions": await client.count_account_transactions(account_id)}
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()

    async def _merge_pairs(
        session: AsyncSession, client: FireflyClient, pairs: list[tuple[int, int]], actor: str,
        names: dict[int, str] | None = None,
    ) -> dict[str, Any]:
        group = get_config().firefly_counterparty_group
        done, errors = [], []
        merged_ids: set[int] = set()
        moved_open: dict[int, list[int]] = {}  # per target: moved bookings without category
        for n, (src, dst) in enumerate(pairs, 1):
            runner.progress(n - 1, len(pairs))
            try:
                # merge fills the list as it goes, so bookings moved before a failure are offered too.
                result = await al.merge(client, src, dst, moved_open=moved_open.setdefault(dst, []))
            except (al.AliasError, FireflyError) as exc:
                errors.append({"source": src, "target": dst, "error": getattr(exc, "generic", str(exc))})
                continue

            def change(m: dict[int, cp.Assignment], s: int = src, d: int = dst) -> None:
                if s in m:
                    if d not in m:
                        m[d] = m[s]
                    m.pop(s)
            async with cp_lock:
                state = await cp.safe_read_state(client, group)
                if src in state.mapping:
                    new = dict(state.mapping)
                    change(new)
                    await cp.write_mapping(client, group, new, state)
            await cp.set_ignored(session, src, "", False)
            cp.audit(session, actor, dst, result["target"],
                     f"Merged {result['source']!r} (#{src}) into #{dst}: {result['moved']} bookings moved,"
                     f" {'deleted' if result['deleted'] else 'NOT deleted, ' + str(result['remaining']) + ' bookings left'}")
            await session.commit()
            done.append({"source": src, "target": dst, **result})  # result's names replace the ids
            merged_ids.add(dst)
        renamed = []
        for target, name in (names or {}).items():
            if target not in merged_ids:
                continue  # only name a target whose merge went through
            try:
                old, _sp = await al.rename(client, target, name)
            except (al.AliasError, FireflyError) as exc:
                errors.append({"source": target, "target": target, "error": getattr(exc, "generic", str(exc))})
                continue
            if old != al.clean(name):
                cp.audit(session, actor, target, al.clean(name), f"Renamed from {old!r} after merge")
                renamed.append({"id": target, "name": al.clean(name)})
        await session.commit()
        runner.progress(len(pairs), len(pairs))
        _invalidate_accounts()
        backfill: list[dict[str, Any]] = []
        if any(moved_open.values()):
            try:
                mapped = (await cp.safe_read_state(client, group)).mapping
                account_names = {a["id"]: a["name"] for a in await _accounts(client)}
                backfill = [
                    {"account_id": d, "name": account_names[d], "category": rule.category, "journal_ids": ids}
                    for d, ids in moved_open.items() if ids and (rule := mapped.get(d))
                ]
            except FireflyError as exc:  # the merge is done — a failed offer must not fail the job
                logger.warning("Firefly read for the merge backfill offer failed: %s", exc.generic)
        return {"merged": len(done), "results": done, "errors": errors, "renamed": renamed, "backfill": backfill}

    @router.post("/counterparties/merge", dependencies=module_deps)
    async def merge_counterparties(body: MergeRequest, request: Request) -> dict[str, Any]:
        """Background job: merge each (source, target) pair."""
        if runner.running:
            raise _busy()
        pairs = [(int(s), int(t)) for s, t in body.pairs]
        if any(s == t for s, t in pairs) or len({s for s, _ in pairs}) != len(pairs) \
                or {s for s, _ in pairs} & {t for _, t in pairs}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Each account may be merged once and must not be a target at the same time.")
        targets = {t for _, t in pairs}
        names = {int(k): al.clean(v) for k, v in body.names.items() if al.clean(v)}
        if set(names) - targets or any(len(v) > al.MAX_SPELLING for v in names.values()):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Names may only be given for merge targets.")
        if names:
            client = client_from_config(get_config())
            try:
                accounts = await _accounts(client, force=True)
            except FireflyError as exc:
                raise _bad_gateway(exc) from exc
            finally:
                await client.aclose()
            sources = {s for s, _ in pairs}
            types = {a["id"]: a["type"] for a in accounts if not a["own"]}  # expense/revenue counterparties only
            if set(names) - set(types):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="Names can only be set for expense or revenue accounts.")
            for target, name in names.items():
                others = [a for a in accounts if a["id"] not in sources]
                clash = al.alias_conflicts(others, target, types.get(target, ""), [name])
                if clash:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                        detail=f"Name already in use: {clash[0]} — merge into that account instead.")
        actor = _actor(request)
        runner.start("merge", get_config(), lambda s, c: _merge_pairs(s, c, pairs, actor, names))
        return runner.state

    async def _apply_matches(
        session: AsyncSession, client: FireflyClient, matches: list[al.Match], actor: str,
    ) -> dict[str, Any]:
        """Renames first, then merges (some target a renamed account)."""
        renamed: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        failed: set[int] = set()
        for m in (m for m in matches if m.target_id is None):
            src = m.account["id"]
            try:
                old, _sp = await al.rename(client, src, m.name)
            except (al.AliasError, FireflyError) as exc:
                errors.append({"source": src, "target": src, "error": getattr(exc, "generic", str(exc))})
                failed.add(src)
                continue
            cp.audit(session, actor, src, m.name, f"Renamed from {old!r}; old name kept as spelling")
            await session.commit()
            renamed.append({"id": src, "name": m.name})
        pairs = [(m.account["id"], m.target_id) for m in matches
                 if m.target_id is not None and m.target_id not in failed]
        result = await _merge_pairs(session, client, pairs, actor)
        return {**result, "renamed": renamed, "errors": errors + result["errors"]}

    async def _auto_merge(session: AsyncSession, client: FireflyClient, actor: str) -> dict[str, Any]:
        matches = await al.read_matches(client, await cp.list_counterparty_accounts(client))
        return await _apply_matches(session, client, matches, actor)

    @router.post("/counterparties/auto-merge", dependencies=module_deps)
    async def auto_merge(request: Request) -> dict[str, Any]:
        """Background job: merge or rename accounts matching another account's spellings or patterns."""
        if runner.running:
            raise _busy()
        actor = _actor(request)
        runner.start("merge", get_config(), lambda s, c: _auto_merge(s, c, actor))
        return runner.state

    # ── Post-import automation (Step 12) ────────────────────────────────────

    async def _rerun_groups(
        client: FireflyClient, config: Any, changes: list[dict[str, Any]], dry_run: bool,
    ) -> list[dict[str, Any]]:
        """Run Firefly rule groups again over the days whose bookings got a new description.

        Firefly applies its rules when a booking is created — before PIQ cleaned the
        text — so rules matching the clean description only fire on a re-run.
        """
        dates = sorted(c["date"] for c in changes if c.get("date"))
        if config.firefly_rerun_mode == "off" or not dates:
            return []
        out: list[dict[str, Any]] = []
        groups = await client.list_rule_groups()
        by_title = {str((g.get("attributes") or {}).get("title") or ""): g for g in groups}
        if config.firefly_rerun_mode == "selected":
            chosen = []
            for name in config.firefly_rerun_groups:
                if name in by_title:
                    chosen.append(by_title[name])
                else:
                    out.append({"group": name, "status": "missing"})
        else:
            chosen = []
            for g in groups:
                a = g.get("attributes") or {}
                if a.get("active", True) is False:
                    continue
                unsafe = am.non_repeatable(await client.list_group_rules(g["id"]))
                if unsafe:
                    out.append({"group": str(a.get("title") or ""), "status": "not_repeatable", "rules": unsafe})
                else:
                    chosen.append(g)
        for g in chosen:
            name = str((g.get("attributes") or {}).get("title") or "")
            if dry_run:
                out.append({"group": name, "status": "would_run"})
            else:
                await client.trigger_rule_group(g["id"], dates[0], dates[-1])
                out.append({"group": name, "status": "ran"})
        return out

    async def _budget_rules_after(client: FireflyClient, dates: list[str]) -> dict[str, Any]:
        """Budget rules after PIQ set categories; a failure here never fails the write itself."""
        try:
            return await _apply_budget_rules(client, min(dates), max(dates))
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly budget rules failed: %s (%s)", exc.generic, exc.remote)
            return {"status": "failed", "error": exc.generic}

    async def _apply_budget_rules(
        client: FireflyClient, start: date | str, end: date | str, dry_run: bool = False,
    ) -> dict[str, Any]:
        """Run the "PIQ – budgets" rules over [start, end].

        Firefly only runs rules when a booking is created. A category set later
        (review, PIQ splits, by hand) therefore never got its budget. The rules
        only touch bookings without a budget, so running them again is harmless.
        """
        start, end = str(start)[:10], str(end)[:10]
        group = next((g for g in await client.list_rule_groups()
                      if str((g.get("attributes") or {}).get("title") or "") == pl.BUDGET_GROUP), None)
        if group is None:
            return {"status": "no_group"}
        if not (group.get("attributes") or {}).get("active", True):
            return {"status": "inactive"}
        if dry_run:
            return {"status": "would_run", "start": start, "end": end}
        await client.trigger_rule_group(group["id"], start, end)
        data = planning_cache["data"]
        if data is not None:
            data["bookings"] = _assign_by_rules(data, date.fromisoformat(start), date.fromisoformat(end))
        return {"status": "ran", "start": start, "end": end}

    def _assign_by_rules(data: dict[str, Any], start: date, end: date) -> list[pl.Booking]:
        """Update cached bookings the way the budget rules just did."""
        ids = {str((b.get("attributes") or {}).get("name") or ""): int(b["id"]) for b in data["budgets"]}
        per_budget: dict[int, set[str]] = {}
        for cat, budget in data["rule_categories"].items():
            if budget in ids:
                per_budget.setdefault(ids[budget], set()).add(cat)
        bookings = data["bookings"]
        for bid, cats in per_budget.items():
            bookings = pl.assign_budget(bookings, bid, cats, start, end)
        return bookings

    async def _automation(
        session: AsyncSession, client: FireflyClient, dry_run: bool, days: int, actor: str,
    ) -> dict[str, Any]:
        """Description rules → re-run rule groups → split rules → spelling matches → budget rules."""
        config = get_config()
        prefix = config.firefly_tag_prefix
        out: dict[str, Any] = {"dry_run": dry_run, "days": days}
        runner.progress(0, 5)
        out["description"] = await am.run_rules(session, client, "description", days, dry_run, prefix)
        runner.progress(1, 5)
        out["rerun"] = rerun = await _rerun_groups(client, config, out["description"]["changes"], dry_run)
        runner.progress(2, 5)
        out["split"] = await am.run_rules(session, client, "split", days, dry_run, prefix)
        runner.progress(3, 5)
        if config.firefly_auto_merge:
            matches = await al.read_matches(client, await cp.list_counterparty_accounts(client))
            if dry_run:
                steps: dict[str, list[dict[str, str]]] = {"would_merge": [], "would_rename": []}
                for m in matches:
                    steps["would_rename" if m.target_id is None else "would_merge"].append(
                        {"source": m.account["name"], "target": m.name})
                out["merge"] = {"merged": 0, **steps}
            else:
                out["merge"] = await _apply_matches(session, client, matches, actor) if matches else {"merged": 0}
        runner.progress(4, 5)
        today = _today()
        out["budgets"] = await _apply_budget_rules(client, today - timedelta(days=days), today, dry_run)
        runner.progress(5, 5)
        if not dry_run:
            n = len(out["description"]["changes"]) + len(out["split"]["changes"])
            cp.audit(session, actor, 0, "(automation)", f"Automation run: {n} changes, {len(rerun)} rule groups")
            await session.commit()
        return out

    async def scheduled_automation() -> None:
        config = get_config()
        if not config.firefly_enabled or runner.running:
            return
        try:
            client_from_config(config)
        except FireflyError:
            return
        days = config.firefly_automation_days
        runner.start("automation", config, lambda s, c: _automation(s, c, False, days, ""))
        await runner.wait()

    router.scheduled_automation = scheduled_automation  # type: ignore[attr-defined]

    @router.post("/automation/run", dependencies=module_deps)
    async def run_automation(body: AutomationRun, request: Request) -> dict[str, Any]:
        """Background job: preview (``dry_run``) or apply the whole post-import pipeline."""
        if runner.running:
            raise _busy()
        config, actor = get_config(), _actor(request)
        days = body.days or config.firefly_automation_days
        runner.start("automation", config, lambda s, c: _automation(s, c, body.dry_run, days, actor))
        return runner.state

    @router.get("/automation/rules", dependencies=module_deps)
    async def list_automation_rules(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
        rows = (await session.execute(select(FireflyAutomationRuleORM).order_by(
            FireflyAutomationRuleORM.kind, FireflyAutomationRuleORM.name))).scalars().all()
        return [am.rule_dict(r) for r in rows]

    async def _check_rule(body: AutomationRuleBody) -> dict[str, Any]:
        try:
            cfg = am.validate_config(body.kind, body.config)
        except am.AutomationError as exc:
            raise _bad_request(exc) from exc
        for p in cfg.get("parts") or []:
            if p["category"]:
                await require_category(p["category"])
        return cfg

    @router.post("/automation/rules", dependencies=module_deps)
    async def create_automation_rule(body: AutomationRuleBody, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        cfg = await _check_rule(body)
        r = FireflyAutomationRuleORM(kind=body.kind, name=body.name.strip(), active=body.active, config=json.dumps(cfg))
        session.add(r)
        await session.commit()
        return am.rule_dict(r)

    @router.put("/automation/rules/{rule_id}", dependencies=module_deps)
    async def update_automation_rule(
        rule_id: int, body: AutomationRuleBody, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        r = await session.get(FireflyAutomationRuleORM, rule_id)
        if r is None or r.kind != body.kind:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown rule.")
        cfg = await _check_rule(body)
        r.name, r.active, r.config = body.name.strip(), body.active, json.dumps(cfg)
        await session.commit()
        return am.rule_dict(r)

    @router.delete("/automation/rules/{rule_id}", dependencies=module_deps)
    async def delete_automation_rule(rule_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, str]:
        r = await session.get(FireflyAutomationRuleORM, rule_id)
        if r is not None:
            await session.delete(r)
            await session.commit()
        return {"detail": "deleted"}

    @router.post("/automation/rules/{rule_id}/test", dependencies=module_deps)
    async def test_automation_rule(
        rule_id: int, days: int = Query(default=90, ge=1, le=400), session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """Preview one rule (also an inactive one) without writing."""
        r = await session.get(FireflyAutomationRuleORM, rule_id)
        if r is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown rule.")
        client = client_from_config(get_config())
        try:
            return await am.run_rules(session, client, r.kind, days, True, get_config().firefly_tag_prefix, rule_id=r.id)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()

    @router.post("/automation/try", dependencies=module_deps)
    async def try_automation_rule(body: AutomationTry) -> dict[str, Any]:
        """Apply an (unsaved) rule to a sample booking text; reads and writes nothing."""
        try:
            cfg = am.validate_config(body.kind, body.config)
        except am.AutomationError as exc:
            raise _bad_request(exc) from exc
        if body.kind == "description":
            new = am.describe({**cfg, "account_id": None}, {"description": body.text})
            return {"matched": new is not None, "description": new}
        plan = am.split_text(cfg, am.template_regex(cfg["template"]), body.text, body.amount)
        if plan is None or isinstance(plan, str):
            return {"matched": plan is not None, "reason": plan}
        return {"matched": True, "parts": [
            {"amount": str(v), "destination_id": p["destination_id"], "category": p["category"], "tags": p["tags"]}
            for p, v in plan.parts]}

    @router.get("/automation/log", dependencies=module_deps)
    async def automation_log(
        limit: int = Query(default=100, ge=1, le=500), session: AsyncSession = Depends(get_session),
    ) -> list[dict[str, Any]]:
        rows = (await session.execute(select(FireflyAutomationLogORM).order_by(
            FireflyAutomationLogORM.id.desc()).limit(limit))).scalars().all()
        return [am.log_dict(e) for e in rows]

    @router.post("/automation/log/{log_id}/revert", dependencies=module_deps)
    async def revert_automation(log_id: int, request: Request, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        if runner.running:
            raise _busy()
        client = client_from_config(get_config())
        try:
            entry = await am.revert(session, client, log_id)
        except am.AutomationError as exc:
            raise _bad_request(exc) from exc
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        cp.audit(session, _actor(request), 0, "(automation)", f"Undid {entry.kind} change on #{entry.tx_group_id}")
        await session.commit()
        return am.log_dict(entry)

    @router.get("/automation/rule-groups", dependencies=module_deps)
    async def firefly_rule_groups() -> list[str]:
        client = client_from_config(get_config())
        try:
            return [str((g.get("attributes") or {}).get("title") or "") for g in await client.list_rule_groups()]
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()

    def reset_caches() -> None:
        """Forget cached Firefly data (settings change, tests)."""
        _invalidate_accounts()
        category_cache.update(at=0.0, names=[])
        planning_cache.update(at=0.0, data=None)

    router.reset_caches = reset_caches  # type: ignore[attr-defined]

    @router.post("/counterparties/spellings/import", dependencies=module_deps)
    async def import_spellings(
        body: CounterpartyImport, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """Add spellings from ``kind;value;account_id`` (existing ones are kept)."""
        try:
            rows = al.parse_spellings_csv(body.content)
        except al.AliasError as exc:
            raise _bad_request(exc) from exc
        client = client_from_config(get_config())
        try:
            accounts = {a["id"]: a for a in await _accounts(client, force=True)}
            new, errors, merges = al.plan_import(rows, accounts)
            changed = {aid: sp for aid, sp in new.items()
                       if sp.as_dict() != {k: accounts[aid][k] for k in ("aliases", "patterns", "excludes")}}
            result: dict[str, Any] = {
                "rows": len(rows), "accounts": len(changed), "errors": errors[:50], "error_count": len(errors),
                "aliases": sum(len(sp.alias) - len(accounts[aid]["aliases"]) for aid, sp in changed.items()),
                "patterns": sum(len(sp.pattern) - len(accounts[aid]["patterns"]) for aid, sp in changed.items()),
                "merge_first": [{"source_id": s, "source_name": accounts[s]["name"],
                                 "target_id": t, "target_name": accounts[t]["name"]} for s, t in merges.items()],
            }
            if body.dry_run or errors or merges:
                return {**result, "applied": False}
            for aid, sp in changed.items():
                await al.write_spellings(client, aid, sp)
        except al.AliasError as exc:
            raise _bad_request(exc) from exc
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        _invalidate_accounts()
        cp.audit(session, _actor(request), 0, "(import)", f"Spellings imported for {len(changed)} accounts")
        await session.commit()
        return {**result, "applied": True}

    # ── CSV export (Settings → Firefly III → data exchange) ──────────────────

    def _csv(rows: list[list[Any]], filename: str) -> Response:
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";", lineterminator="\n")
        w.writerows([[al.csv_escape(c) for c in row] for row in rows])
        return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @router.get("/counterparties/export", dependencies=module_deps)
    async def export_counterparty_rules(session: AsyncSession = Depends(get_session)) -> Response:
        """Counterparty → category rules, re-importable (empty category = deliberately no rule)."""
        group = get_config().firefly_counterparty_group
        client = client_from_config(get_config())
        try:
            accounts = await _accounts(client, force=True)
            state = await cp.safe_read_state(client, group)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        ignored = await cp.ignored_ids(session)
        rows: list[list[Any]] = [["account_id", "type", "name", "category", "tags"]]
        for a in sorted(accounts, key=lambda x: (x["type"], x["name"].casefold())):
            asg = state.mapping.get(a["id"])
            if asg or a["id"] in ignored:
                rows.append([a["id"], a["type"], a["name"], asg.category if asg else "", " ".join(asg.tags) if asg else ""])
        return _csv(rows, "firefly-counterparty-rules.csv")

    @router.get("/counterparties/spellings/export", dependencies=module_deps)
    async def export_spellings() -> Response:
        """All spellings, patterns and exceptions, re-importable (account_name is informational)."""
        client = client_from_config(get_config())
        try:
            accounts = await _accounts(client, force=True)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        rows: list[list[Any]] = [["kind", "value", "account_id", "account_name"]]
        for a in sorted(accounts, key=lambda x: (x["type"], x["name"].casefold())):
            for kind, key in (("alias", "aliases"), ("pattern", "patterns"), ("exclude", "excludes")):
                rows += [[kind, v, a["id"], a["name"]] for v in a[key]]
        return _csv(rows, "firefly-counterparty-spellings.csv")

    # ── Review lists (Step 9) ────────────────────────────────────────────────

    @router.get("/review/uncategorised", dependencies=module_deps)
    async def review_uncategorised(
        days: int = Query(default=30, ge=1, le=uncategorised.MAX_DAYS),
        llm: bool = Query(default=False),
    ) -> dict[str, Any]:
        config = get_config()
        client = client_from_config(config)
        try:
            rows = await uncategorised.list_uncategorised(client, days)
            state = await cp.safe_read_state(client, config.firefly_counterparty_group)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        uncategorised.suggest_from_rules(rows, state.mapping)
        llm_used = False
        if llm and config.firefly_llm_fallback and get_llm is not None and any(not r["suggestion"] for r in rows):
            provider = None
            try:
                provider = get_llm()
            except Exception:
                logger.warning("Firefly review: LLM provider unavailable")
            if provider is not None:
                await uncategorised.suggest_with_llm(provider, await firefly_categories(), rows)
                llm_used = True
        return {"days": days, "rows": rows, "llm_available": bool(config.firefly_llm_fallback), "llm_used": llm_used}

    @router.post("/review/categorise", dependencies=module_deps)
    async def review_categorise(
        body: CategoriseRequest, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        known = set(await firefly_categories(force=True))
        actor = _actor(request)
        client = client_from_config(get_config())
        try:
            try:
                result = await uncategorised.apply_categories(
                    session, client, [i.model_dump() for i in body.items], known, actor,
                )
            except uncategorised.CategoriseError as exc:
                raise _bad_request(exc) from exc
            if result.get("dates"):
                result["budgets"] = await _budget_rules_after(client, result["dates"])
            remembered = 0
            if body.remember:
                # Same gate as PUT /counterparties/{id}: only existing expense/revenue
                # counterparties, never own accounts or arbitrary ids.
                allowed = {a["id"] for a in await _accounts(client, force=True)
                           if not a["own"] and a["type"] in ("expense", "revenue")}
                wanted = {i.account_id: i.category for i in body.items
                          if i.account_id is not None and i.account_id in allowed}
                if wanted:
                    def change(m: dict[int, cp.Assignment]) -> None:
                        for aid, cat in wanted.items():
                            if aid not in m:
                                m[aid] = cp.Assignment(cat)
                    stats = await _rewrite(client, change)
                    remembered = stats["created"] + stats["updated"]
                    cp.audit(session, actor, 0, "(review)", f"Counterparty rules from review: {len(wanted)} accounts")
                    await session.commit()
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        return {**result, "rules_written": remembered}

    @router.get("/review/new-counterparties", dependencies=module_deps)
    async def review_new_counterparties(
        days: int = Query(default=7, ge=1, le=365), session: AsyncSession = Depends(get_session),
    ) -> list[dict[str, Any]]:
        config = get_config()
        client = client_from_config(config)
        try:
            accounts = await _accounts(client, force=True)
            state = await cp.safe_read_state(client, config.firefly_counterparty_group)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        return uncategorised.new_counterparties(accounts, state.mapping, await cp.ignored_ids(session), days)

    # ── Planning: subscriptions and budgets (v1.4) ──────────────────────────

    def _today() -> date:
        try:
            return datetime.now(ZoneInfo(get_config().firefly_timezone)).date()
        except (ZoneInfoNotFoundError, ValueError):
            return datetime.now(UTC).date()

    async def _planning_data(client: FireflyClient, refresh: bool = False) -> dict[str, Any]:
        """Withdrawals of the last 25 months plus subscriptions, budgets and rules (cached 30 minutes)."""
        today = _today()
        cached = planning_cache["data"]
        if (not refresh and cached is not None and cached["today"] == today
                and time.monotonic() - planning_cache["at"] < _PLANNING_TTL):
            return cached
        start = pl.window_start(today, pl.LOOKBACK_MONTHS)
        groups = await client.list_transactions(start.isoformat(), today.isoformat(), "withdrawal")
        bookings = pl.bookings_from_groups(groups)
        data = {"today": today, "start": start, "bookings": bookings, "currency": pl.main_currency(bookings)}
        await _refresh_lists(client, data)
        planning_cache.update(at=time.monotonic(), data=data)
        return data

    async def _refresh_lists(client: FireflyClient, data: dict[str, Any]) -> None:
        """Reload subscriptions, budgets and rules (fast) and recompute the streams."""
        rules: list[dict[str, Any]] = []
        for g in await client.list_rule_groups():
            if (g.get("attributes") or {}).get("active", True):
                rules += await client.list_group_rules(g["id"])
        budget_start = pl.window_start(data["today"], pl.MAX_MONTHS)
        data.update(
            subscriptions=await client.list_subscriptions(),
            budgets=await client.list_budgets(),
            limits=await client.list_budget_limits(budget_start.isoformat(), data["today"].isoformat()),
            rule_categories=pl.budget_rule_categories(rules),
            streams=pl.detect_streams(data["bookings"]),
        )

    async def _fresh_lists(client: FireflyClient) -> dict[str, Any]:
        """Cached bookings with freshly loaded lists — for checks right before a write."""
        data = await _planning_data(client)
        await _refresh_lists(client, data)
        return data

    def _fixed_journals(data: dict[str, Any]) -> set[int]:
        return {j for s in data["streams"] for j in s.journals}

    async def _ensure_group(client: FireflyClient, title: str) -> int:
        gid = await cp.find_group(client, title)
        if gid is None:
            gid = int((await client.create_rule_group(title, pl.GROUP_DESCRIPTION))["id"])
        return gid

    def _planning_audit(session: AsyncSession, actor: str, title: str, text: str) -> None:
        session.add(AuditLogORM(
            id=str(uuid4()), document_id=0, document_title=title[:500], field_name="_event",
            previous_value=None, new_value=text[:2000], change_source=f"user:{actor}" if actor else "system",
            action_type="firefly_planning", changed_at=datetime.now(UTC),
        ))

    @router.get("/planning", dependencies=module_deps)
    async def planning_overview(
        months: int = Query(default=12, ge=3, le=pl.MAX_MONTHS), refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        client = client_from_config(get_config())
        try:
            data = await _planning_data(client, refresh)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        today, bookings = data["today"], data["bookings"]
        return {
            "today": today.isoformat(), "currency": data["currency"], "months": months,
            "lookback_start": data["start"].isoformat(),
            "subscriptions": {
                **pl.subscription_suggestions(data["streams"], data["subscriptions"], today),
                "existing": pl.subscription_check(data["subscriptions"], bookings, today, data["start"]),
            },
            "budgets": {
                **pl.budget_suggestions(bookings, _fixed_journals(data), data["budgets"],
                                        data["rule_categories"], today, months),
                "existing": pl.budget_check(data["budgets"], data["limits"], bookings, today, months),
                "names": sorted(str((b.get("attributes") or {}).get("name") or "") for b in data["budgets"]),
            },
        }

    @router.post("/planning/budgets/preview", dependencies=module_deps)
    async def planning_budget_preview(body: PlanningPreview) -> dict[str, Any]:
        client = client_from_config(get_config())
        try:
            data = await _planning_data(client)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        return pl.combined_levels(data["bookings"], _fixed_journals(data), body.categories,
                                  data["today"], body.months, body.period)

    @router.post("/planning/budgets", dependencies=module_deps)
    async def planning_create_budget(
        body: BudgetCreate, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        name = body.name.strip()
        cats = sorted({c.strip() for c in body.categories if c.strip()}, key=str.casefold)
        if not name or not cats:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Name and categories are required.")
        for c in cats:
            await require_category(c)
        client = client_from_config(get_config())
        try:
            data = await _fresh_lists(client)
            if name.casefold() in {str((b.get("attributes") or {}).get("name") or "").casefold() for b in data["budgets"]}:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"A budget named {name} already exists.")
            taken = {c: data["rule_categories"][c] for c in cats if c in data["rule_categories"]}
            if taken:
                detail = ", ".join(f"{c} → {b}" for c, b in taken.items())
                raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                    detail=f"These categories already have a budget rule: {detail}")
            payload: dict[str, Any] = {
                "name": name, "active": True, "auto_budget_type": body.auto_type,
                "auto_budget_amount": str(body.amount.quantize(pl.CENT)), "auto_budget_period": body.period,
            }
            if data["currency"]:
                payload["auto_budget_currency_code"] = data["currency"]
            created = await client.create_budget(payload)
            bid = int(created["id"])
            try:
                gid = await _ensure_group(client, pl.BUDGET_GROUP)
                for c in cats:
                    await client.create_rule(pl.budget_rule(gid, name, c))
            except FireflyError:
                await client.delete_budget(bid)  # no half-made budget without its rules
                raise
            applied = False
            if body.apply_current:
                today = data["today"]
                start = today.replace(day=1) if body.period == "monthly" else today.replace(month=1, day=1)
                await client.trigger_rule_group(gid, start.isoformat(), today.isoformat())
                data["bookings"] = pl.assign_budget(data["bookings"], bid, set(cats), start)
                applied = True
            await _refresh_lists(client, data)
        except FireflyError as exc:
            planning_cache.update(at=0.0, data=None)
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        _planning_audit(session, _actor(request), f"Firefly budget {name}",
                        f"Budget {name!r} created ({body.period} {body.amount}, {body.auto_type}) for: {', '.join(cats)}")
        await session.commit()
        return {"id": bid, "name": name, "rules": len(cats), "applied": applied}

    @router.put("/planning/budgets/{budget_id}", dependencies=module_deps)
    async def planning_update_budget(
        budget_id: int, body: BudgetAmount, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        client = client_from_config(get_config())
        try:
            data = await _fresh_lists(client)
            bud = next((b for b in data["budgets"] if int(b["id"]) == budget_id), None)
            if bud is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown budget.")
            a = bud.get("attributes") or {}
            if str(a.get("auto_budget_type") or "none") not in ("reset", "rollover", "adjusted"):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="This budget has no automatic amount; change its limits in Firefly.")
            old = str(a.get("auto_budget_amount") or "")
            await client.update_budget(budget_id, {
                "name": a.get("name"), "auto_budget_type": a.get("auto_budget_type"),
                "auto_budget_period": a.get("auto_budget_period"),
                "auto_budget_amount": str(body.amount.quantize(pl.CENT)),
            })
            await _refresh_lists(client, data)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        _planning_audit(session, _actor(request), f"Firefly budget {a.get('name')}",
                        f"Budget amount changed from {old} to {body.amount.quantize(pl.CENT)}")
        await session.commit()
        return {"id": budget_id, "amount": str(body.amount.quantize(pl.CENT))}

    @router.post("/planning/budgets/apply", dependencies=module_deps)
    async def planning_apply_budgets() -> dict[str, Any]:
        """Run the budget rules over the current month (e.g. after categorising)."""
        client = client_from_config(get_config())
        try:
            today = _today()
            res = await _apply_budget_rules(client, today.replace(day=1), today)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        return {"applied": res["status"] == "ran"}

    @router.post("/planning/subscriptions", dependencies=module_deps)
    async def planning_create_subscription(
        body: SubscriptionCreate, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Name is required.")
        if body.amount_min > body.amount_max:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Minimum is above maximum.")
        client = client_from_config(get_config())
        try:
            allowed = {a["id"] for a in await _accounts(client, force=True) if not a["own"] and a["type"] == "expense"}
            if body.account_id not in allowed:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown expense account.")
            data = await _fresh_lists(client)
            if name.casefold() in {str((s.get("attributes") or {}).get("name") or "").casefold() for s in data["subscriptions"]}:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"A subscription named {name} already exists.")
            payload: dict[str, Any] = {
                "name": name, "amount_min": str(body.amount_min.quantize(pl.CENT)),
                "amount_max": str(body.amount_max.quantize(pl.CENT)), "date": body.anchor,
                "repeat_freq": body.frequency, "skip": 0, "active": True,
            }
            if data["currency"]:
                payload["currency_code"] = data["currency"]
            created = await client.create_subscription(payload)
            sid = int(created["id"])
            try:
                gid = await _ensure_group(client, pl.SUBSCRIPTION_GROUP)
                rule = await client.create_rule(pl.subscription_rule(gid, name, body.account_id, body.amount_min, body.amount_max))
            except FireflyError:
                await client.delete_subscription(sid)
                raise
            linked = False
            if body.link_from:
                await client.trigger_rule(rule["id"], body.link_from, data["today"].isoformat())
                data["bookings"] = pl.link_subscription(
                    data["bookings"], sid, body.account_id, body.amount_min, body.amount_max,
                    date.fromisoformat(body.link_from),
                )
                linked = True
            await _refresh_lists(client, data)
        except FireflyError as exc:
            planning_cache.update(at=0.0, data=None)
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        _planning_audit(session, _actor(request), f"Firefly subscription {name}",
                        f"Subscription {name!r} created ({body.frequency}, {body.amount_min}–{body.amount_max}) "
                        f"for account #{body.account_id}")
        await session.commit()
        return {"id": sid, "name": name, "linked": linked}

    @router.put("/planning/subscriptions/{sub_id}", dependencies=module_deps)
    async def planning_update_subscription(
        sub_id: int, body: SubscriptionUpdate, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        client = client_from_config(get_config())
        try:
            data = await _fresh_lists(client)
            sub = next((s for s in data["subscriptions"] if int(s["id"]) == sub_id), None)
            if sub is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown subscription.")
            a = sub.get("attributes") or {}
            change: dict[str, Any] = {"name": a.get("name")}
            if body.active is not None:
                change["active"] = body.active
            lo = body.amount_min if body.amount_min is not None else Decimal(str(a.get("amount_min") or 0))
            hi = body.amount_max if body.amount_max is not None else Decimal(str(a.get("amount_max") or 0))
            if body.amount_min is not None or body.amount_max is not None:
                if lo > hi:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Minimum is above maximum.")
                change.update(amount_min=str(lo.quantize(pl.CENT)), amount_max=str(hi.quantize(pl.CENT)))
            await client.update_subscription(sub_id, change)
            await _refresh_lists(client, data)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        _planning_audit(session, _actor(request), f"Firefly subscription {a.get('name')}",
                        "Subscription changed: " + ", ".join(f"{k}={v}" for k, v in change.items() if k != "name"))
        await session.commit()
        return {"id": sub_id, **{k: v for k, v in change.items() if k != "name"}}

    # ── Importer status (Step 10) ────────────────────────────────────────────

    @router.get("/importer-status", dependencies=module_deps)
    async def importer_state() -> dict[str, Any]:
        config = get_config()
        url = config.firefly_status_url
        if not url:
            return {"configured": False}
        try:
            if config.firefly_status_source == "prometheus":
                return {"configured": True, **await importer_status.fetch_prometheus(url, config.firefly_status_metric_prefix)}
            return {"configured": True, **await importer_status.fetch_status(url)}
        except importer_status.StatusError as exc:
            return {"configured": True, "error": str(exc)}

    # ── Scheduled re-match (Step 7) ──────────────────────────────────────────

    async def scheduled_match() -> None:
        """Cron entry point: re-run matching unless the module is off or a job runs."""
        config = get_config()
        if not config.firefly_enabled or runner.running:
            return
        try:
            client_from_config(config)  # incomplete settings → skip quietly
        except FireflyError:
            return
        runner.start("match", config, lambda s, c: proposals.run_matching(s, c, config, None))
        await runner.wait()

    router.scheduled_match = scheduled_match  # type: ignore[attr-defined]

    return router
