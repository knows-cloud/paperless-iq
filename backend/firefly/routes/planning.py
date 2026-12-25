"""Planning: subscription and budget suggestions, checks and writes."""

from __future__ import annotations

import time
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import counterparties as cp
from backend.firefly import planning as pl
from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import actor as _actor
from backend.firefly.routes.context import bad_gateway as _bad_gateway
from backend.orm_models import AuditLogORM

_PLANNING_TTL = 1800.0  # bookings change once a day; own writes update the cache in place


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


def register(router: APIRouter, ctx: FireflyContext) -> None:
    get_config, module_deps, planning_cache = ctx.get_config, ctx.module_deps, ctx.planning_cache
    require_category, _accounts = ctx.require_category, ctx.accounts
    _today, _apply_budget_rules = ctx.today, ctx.apply_budget_rules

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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
