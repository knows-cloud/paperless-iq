"""Canonical counterparties: create, rename, spellings and card prefixes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import aliases as al
from backend.firefly import counterparties as cp
from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import actor as _actor
from backend.firefly.routes.context import bad_gateway as _bad_gateway
from backend.firefly.routes.context import bad_request as _bad_request


class CounterpartyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    type: str = Field(pattern="^(expense|revenue)$")


class CounterpartyRename(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class SpellingsUpdate(BaseModel):
    aliases: list[str] = Field(default_factory=list, max_length=500)
    patterns: list[str] = Field(default_factory=list, max_length=50)
    excludes: list[str] = Field(default_factory=list, max_length=50)


class PrefixesUpdate(BaseModel):
    prefixes: list[str] = Field(default_factory=list, max_length=10)


def register(router: APIRouter, ctx: FireflyContext) -> None:
    get_config, module_deps = ctx.get_config, ctx.module_deps
    _accounts, _invalidate_accounts = ctx.accounts, ctx.invalidate_accounts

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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
        try:
            await client.set_preference(al.PREFIX_PREFERENCE, prefixes)
        except FireflyError as exc:
            raise _bad_gateway(exc) from exc
        finally:
            await client.aclose()
        cp.audit(session, _actor(request), 0, "(prefixes)", f"Card prefixes: {prefixes}")
        await session.commit()
        return {"prefixes": prefixes}
