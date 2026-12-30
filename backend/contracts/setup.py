"""Check which custom fields and tag the contracts module needs, and create the missing ones."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from backend.contracts import fields
from backend.name_matching import same_ignoring_case
from backend.paperless_client import PaperlessNGXClient

logger = logging.getLogger(__name__)

FieldState = Literal["ok", "missing", "wrong_type", "missing_options"]


@dataclass(frozen=True)
class _FieldSpec:
    name: str
    types: tuple[str, ...]  # accepted Paperless data types; the first one is created
    options: tuple[str, ...] = ()  # labels needed if the field is a select


_SPECS = (
    _FieldSpec(fields.CONTRACT_END, ("date",)),
    _FieldSpec(
        fields.NOTICE_PERIOD,
        ("select",),
        (
            fields.NOTICE_12_MONTHS,
            fields.NOTICE_6_MONTHS,
            fields.NOTICE_3_MONTHS,
            fields.NOTICE_1_MONTH,
            fields.NOTICE_14_DAYS,
            fields.NOTICE_1_DAY,
        ),
    ),
    _FieldSpec(
        fields.RENEWAL,
        ("string", "select"),
        (
            fields.RENEWAL_12_MONTHS,
            fields.RENEWAL_24_MONTHS,
            fields.RENEWAL_MONTHLY,
            fields.RENEWAL_ENDS,
            fields.RENEWAL_OPEN_ENDED,
        ),
    ),
    _FieldSpec(fields.CONTRACT_NUMBER, ("string",)),
    _FieldSpec(fields.STATUS, ("select",), (fields.STATUS_ACTIVE, fields.STATUS_INACTIVE)),
)


class FieldSetup(BaseModel):
    name: str
    state: FieldState
    expected_types: list[str]
    missing_options: list[str] = []


class SetupStatus(BaseModel):
    fields: list[FieldSetup]
    tag_name: str
    tag_exists: bool


def _field_setup(spec: _FieldSpec, definitions: dict[str, dict[str, Any]]) -> FieldSetup:
    expected = list(spec.types)
    found = same_ignoring_case(spec.name, list(definitions))
    if found is None:
        return FieldSetup(name=spec.name, state="missing", expected_types=expected)
    definition = definitions[found]
    if definition["data_type"] not in spec.types:
        return FieldSetup(name=spec.name, state="wrong_type", expected_types=expected)
    if definition["data_type"] == "select":
        # Paperless API 7+: a select option is {"id": ..., "label": ...}.
        options: list[dict[str, Any]] = definition["extra_data"].get("select_options") or []
        labels = [str(option.get("label", "")) for option in options]
        if missing := [o for o in spec.options if same_ignoring_case(o, labels) is None]:
            return FieldSetup(
                name=spec.name,
                state="missing_options",
                expected_types=expected,
                missing_options=missing,
            )
    return FieldSetup(name=spec.name, state="ok", expected_types=expected)


async def check_setup(paperless: PaperlessNGXClient) -> SetupStatus:
    """Compare the Paperless custom fields and tags with what the module needs."""
    definitions = {d["name"]: d for d in await paperless.list_custom_field_definitions()}
    tags = [tag["name"] for tag in await paperless.list_all("tags")]
    return SetupStatus(
        fields=[_field_setup(spec, definitions) for spec in _SPECS],
        tag_name=fields.REVIEW_TAG,
        tag_exists=same_ignoring_case(fields.REVIEW_TAG, tags) is not None,
    )


async def create_missing(paperless: PaperlessNGXClient) -> SetupStatus:
    """Create the missing fields and tag. Existing ones are never changed."""
    status = await check_setup(paperless)
    for spec, field in zip(_SPECS, status.fields, strict=True):
        if field.state != "missing":
            continue
        payload: dict[str, Any] = {"name": spec.name, "data_type": spec.types[0]}
        if spec.types[0] == "select":
            payload["extra_data"] = {"select_options": [{"label": o} for o in spec.options]}
        await paperless.create_entity("custom_fields", payload)
        logger.info("Contracts setup: created custom field %r", spec.name)
    if not status.tag_exists:
        await paperless.create_entity("tags", {"name": fields.REVIEW_TAG})
        logger.info("Contracts setup: created tag %r", fields.REVIEW_TAG)
    return await check_setup(paperless)
