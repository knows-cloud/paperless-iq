"""Recurring payments whose counterparty has no contract document in Paperless.

Needs the contracts module as well; read-only towards Firefly III and Paperless.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from backend.contracts.router import with_paperless
from backend.firefly import planning as pl
from backend.firefly.client import FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext, bad_gateway
from backend.name_matching import resolve_to_existing
from backend.paperless_client import PaperlessNGXClient


class Gap(BaseModel):
    name: str
    frequency: str
    amount: str  # median of the payments
    last: date


class ContractGaps(BaseModel):
    currency: str
    no_document: list[Gap]
    no_correspondent: list[Gap]  # may only be spelled differently in Paperless


def _active(stream: pl.Stream, today: date) -> bool:
    return (today - stream.events[-1].day).days <= 1.5 * pl.FREQUENCIES[stream.frequency][0]


def _gap(stream: pl.Stream) -> Gap:
    amount = statistics.median(stream.amounts).quantize(pl.CENT, ROUND_HALF_UP)
    return Gap(name=stream.counterparty, frequency=stream.frequency, amount=str(amount), last=stream.events[-1].day)


async def _split(
    paperless: PaperlessNGXClient, streams: list[pl.Stream], document_types: str,
) -> tuple[list[Gap], list[Gap]]:
    """``(no_document, no_correspondent)``; streams with a contract document are dropped."""
    names, id_to_name = await paperless.list_entities_with_map("correspondents")
    ids: dict[str, list[int]] = defaultdict(list)  # two owners may use the same name
    for correspondent_id, name in id_to_name.items():
        ids[name].append(correspondent_id)

    has_document: dict[str, bool] = {}
    no_document: list[Gap] = []
    no_correspondent: list[Gap] = []
    for stream in streams:
        match = resolve_to_existing(stream.counterparty, names, short_forms=True)
        if match is None:
            no_correspondent.append(_gap(stream))
            continue
        if match not in has_document:
            has_document[match] = await paperless.count_documents({
                "correspondent__id__in": ",".join(map(str, ids[match])),
                "document_type__id__in": document_types,
            }) > 0
        if not has_document[match]:
            no_document.append(_gap(stream))
    return no_document, no_correspondent


def register(router: APIRouter, ctx: FireflyContext) -> None:
    def require_contracts() -> None:
        if not ctx.get_config().contracts_enabled:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contracts module is disabled.")

    @router.get("/contract-gaps", dependencies=[*ctx.module_deps, Depends(require_contracts)])
    async def contract_gaps(request: Request) -> ContractGaps:
        config = ctx.get_config()
        # An empty filter would match every document and hide all gaps.
        if not config.contract_document_type_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="No contract document types selected."
            )
        client = context.client_from_config(config)
        try:
            data = await ctx.planning_data(client)
        except FireflyError as exc:
            raise bad_gateway(exc) from exc
        finally:
            await client.aclose()
        today = data["today"]
        streams = sorted(
            (s for s in data["streams"] if _active(s, today)), key=lambda s: s.counterparty.casefold()
        )
        types = ",".join(map(str, config.contract_document_type_ids))
        no_document, no_correspondent = await with_paperless(request, lambda p: _split(p, streams, types))
        return ContractGaps(currency=data["currency"], no_document=no_document, no_correspondent=no_correspondent)
