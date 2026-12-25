"""Firefly category names and the category rules used by matching."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import proposals
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import bad_request as _bad_request


class RuleCreate(BaseModel):
    kind: str = Field(pattern="^(asin|shop_category_prefix|keyword)$")
    pattern: str = Field(min_length=1, max_length=500)
    category: str = Field(min_length=1, max_length=255)


class RuleConfirm(BaseModel):
    ids: list[int] = Field(max_length=5000)


class RuleUpdate(BaseModel):
    category: str = Field(min_length=1, max_length=255)


def register(router: APIRouter, ctx: FireflyContext) -> None:
    module_deps = ctx.module_deps
    firefly_categories, require_category = ctx.firefly_categories, ctx.require_category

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
