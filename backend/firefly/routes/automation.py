"""Post-import automation: pipeline, rules, change log and undo."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import aliases as al
from backend.firefly import automation as am
from backend.firefly import counterparties as cp
from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import actor as _actor
from backend.firefly.routes.context import bad_gateway as _bad_gateway
from backend.firefly.routes.context import bad_request as _bad_request
from backend.firefly.routes.context import busy as _busy
from backend.firefly.routes.counterparty_merge import ApplyMatches
from backend.orm_models import FireflyAutomationLogORM, FireflyAutomationRuleORM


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


def register(
    router: APIRouter, ctx: FireflyContext, _apply_matches: ApplyMatches,
) -> Callable[[], Awaitable[None]]:
    """Add the routes; returns the ``scheduled_automation`` cron entry point."""
    get_config, module_deps, runner = ctx.get_config, ctx.module_deps, ctx.runner
    require_category, _today, _apply_budget_rules = ctx.require_category, ctx.today, ctx.apply_budget_rules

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
            context.client_from_config(config)
        except FireflyError:
            return
        days = config.firefly_automation_days
        runner.start("automation", config, lambda s, c: _automation(s, c, False, days, ""))
        await runner.wait()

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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
        try:
            return [str((g.get("attributes") or {}).get("title") or "") for g in await client.list_rule_groups()]
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()

    return scheduled_automation
