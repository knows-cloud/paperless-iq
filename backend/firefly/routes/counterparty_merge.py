"""Canonical counterparties: duplicates, merge and auto-merge."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.firefly import aliases as al
from backend.firefly import counterparties as cp
from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import actor as _actor
from backend.firefly.routes.context import bad_gateway as _bad_gateway
from backend.firefly.routes.context import busy as _busy

logger = logging.getLogger(__name__)


class MergeRequest(BaseModel):
    pairs: list[tuple[int, int]] = Field(min_length=1, max_length=200)  # (source, target)
    names: dict[int, str] = Field(default_factory=dict, max_length=200)  # target → new canonical name


ApplyMatches = Callable[[AsyncSession, FireflyClient, list[al.Match], str], Awaitable[dict[str, Any]]]


def register(router: APIRouter, ctx: FireflyContext) -> ApplyMatches:
    """Add the routes; returns ``_apply_matches``, which the automation run reuses."""
    get_config, module_deps, runner, cp_lock = ctx.get_config, ctx.module_deps, ctx.runner, ctx.cp_lock
    _accounts, _invalidate_accounts = ctx.accounts, ctx.invalidate_accounts

    @router.get("/counterparties/duplicates", dependencies=module_deps)
    async def counterparty_duplicates() -> dict[str, Any]:
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
            client = context.client_from_config(get_config())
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

    return _apply_matches
