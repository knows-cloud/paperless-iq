"""HTTP route of the amount fields. ``main.py`` includes what :func:`make_router` returns."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from backend.amounts.fields import TYPES, State, select_fields
from backend.contracts.router import with_paperless
from backend.models import PaperlessIQConfig


class FieldInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    data_type: str


class AmountFieldsResponse(BaseModel):
    state: State
    fields: list[FieldInfo]  # in use, in order of priority
    missing_ids: list[int]  # chosen, but no longer in Paperless
    available: list[FieldInfo]  # all fields that can be chosen


def make_router(get_config: Callable[[], PaperlessIQConfig], require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter(
        prefix="/api/amounts", tags=["amounts"], dependencies=[Depends(require_perm("can_settings"))]
    )

    @router.get("/fields")
    async def amount_fields(request: Request) -> AmountFieldsResponse:
        """The custom fields that hold amounts, chosen or detected (D-77)."""
        definitions = await with_paperless(request, lambda p: p.list_custom_field_definitions())
        selection = select_fields(definitions, get_config().discovery_amount_fields)
        return AmountFieldsResponse(
            state=selection.state,
            fields=[FieldInfo.model_validate(f) for f in selection.fields],
            missing_ids=list(selection.missing_ids),
            available=[FieldInfo.model_validate(d) for d in definitions if d["data_type"] in TYPES],
        )

    return router
