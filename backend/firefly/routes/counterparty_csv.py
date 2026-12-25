"""Spelling CSV import and the counterparty CSV exports."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import aliases as al
from backend.firefly import counterparties as cp
from backend.firefly.client import FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext
from backend.firefly.routes.context import actor as _actor
from backend.firefly.routes.context import bad_gateway as _bad_gateway
from backend.firefly.routes.context import bad_request as _bad_request
from backend.firefly.routes.counterparty_rules import CounterpartyImport


def register(router: APIRouter, ctx: FireflyContext) -> None:
    get_config, module_deps = ctx.get_config, ctx.module_deps
    _accounts, _invalidate_accounts = ctx.accounts, ctx.invalidate_accounts

    @router.post("/counterparties/spellings/import", dependencies=module_deps)
    async def import_spellings(
        body: CounterpartyImport, request: Request, session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """Add spellings from ``kind;value;account_id`` (existing ones are kept)."""
        try:
            rows = al.parse_spellings_csv(body.content)
        except al.AliasError as exc:
            raise _bad_request(exc) from exc
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
        client = context.client_from_config(get_config())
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
