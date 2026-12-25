"""Counterparty → category rules: list, edit, backfill, CSV import, preview and apply."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import aliases as al
from backend.firefly import counterparties as cp
from backend.firefly import uncategorised
from backend.firefly.client import FireflyError
from backend.firefly.orders import MAX_FILE_BYTES
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import actor as _actor
from backend.firefly.routes.context import bad_gateway as _bad_gateway
from backend.firefly.routes.context import bad_request as _bad_request

logger = logging.getLogger(__name__)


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


class RuleApply(BaseModel):
    days: int = Field(default=365, ge=1, le=3650)


def register(router: APIRouter, ctx: FireflyContext) -> None:
    get_config, module_deps, cp_lock = ctx.get_config, ctx.module_deps, ctx.cp_lock
    firefly_categories, require_category = ctx.firefly_categories, ctx.require_category
    _accounts, _rewrite, _budget_rules_after = ctx.accounts, ctx.rewrite, ctx.budget_rules_after

    @router.get("/counterparties", dependencies=module_deps)
    async def list_counterparties(
        refresh: bool = Query(default=False), session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        group = get_config().firefly_counterparty_group
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
