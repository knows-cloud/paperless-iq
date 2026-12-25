"""Matching runs, proposals, apply/revert and the scheduled re-match."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import proposals, review
from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import actor as _actor
from backend.firefly.routes.context import bad_request as _bad_request
from backend.firefly.routes.context import busy as _busy

logger = logging.getLogger(__name__)


class SplitEdit(BaseModel):
    category: str = Field(min_length=1, max_length=255)


class StatusChange(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=5000)
    action: str = Field(pattern="^(approve|reject|reset)$")


class SampleRequest(BaseModel):
    confidence: str = Field(default="high", pattern="^(high|medium|low)$")


class JobRequest(BaseModel):
    ids: list[int] | None = Field(default=None, max_length=5000)


def register(router: APIRouter, ctx: FireflyContext) -> Callable[[], Awaitable[None]]:
    """Add the routes; returns the ``scheduled_match`` cron entry point."""
    get_config, get_llm, module_deps = ctx.get_config, ctx.get_llm, ctx.module_deps
    runner, samples = ctx.runner, ctx.samples
    firefly_categories, require_category = ctx.firefly_categories, ctx.require_category
    _budget_rules_after = ctx.budget_rules_after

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

    async def scheduled_match() -> None:
        """Cron entry point: re-run matching unless the module is off or a job runs."""
        config = get_config()
        if not config.firefly_enabled or runner.running:
            return
        try:
            context.client_from_config(config)  # incomplete settings → skip quietly
        except FireflyError:
            return
        runner.start("match", config, lambda s, c: proposals.run_matching(s, c, config, None))
        await runner.wait()

    return scheduled_match
