"""Review lists: uncategorised bookings and new counterparties."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import counterparties as cp
from backend.firefly import uncategorised
from backend.firefly.client import FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import actor as _actor
from backend.firefly.routes.context import bad_gateway as _bad_gateway
from backend.firefly.routes.context import bad_request as _bad_request

logger = logging.getLogger(__name__)


class CategoriseItem(BaseModel):
    group_id: int
    journal_id: int
    category: str = Field(min_length=1, max_length=255)
    account_id: int | None = None


class CategoriseRequest(BaseModel):
    items: list[CategoriseItem] = Field(min_length=1, max_length=1000)
    remember: bool = False  # also add a counterparty rule for each account


def register(router: APIRouter, ctx: FireflyContext) -> None:
    get_config, get_llm, module_deps = ctx.get_config, ctx.get_llm, ctx.module_deps
    firefly_categories = ctx.firefly_categories
    _accounts, _rewrite, _budget_rules_after = ctx.accounts, ctx.rewrite, ctx.budget_rules_after

    @router.get("/review/uncategorised", dependencies=module_deps)
    async def review_uncategorised(
        days: int = Query(default=30, ge=1, le=uncategorised.MAX_DAYS),
        llm: bool = Query(default=False),
    ) -> dict[str, Any]:
        config = get_config()
        client = context.client_from_config(config)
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(config)
        try:
            accounts = await _accounts(client, force=True)
            state = await cp.safe_read_state(client, config.firefly_counterparty_group)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        return uncategorised.new_counterparties(accounts, state.mapping, await cp.ignored_ids(session), days)
