"""Record what a user's approve or reject teaches (D-50, D-23).

Per-field suggestion feedback and grooming dismissals; on approval also which contract
values PIQ wrote (D-69).
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import ownership
from backend.orm_models import GroomingDismissalORM, SuggestionFeedbackORM, SuggestionORM

SUGGESTION_FIELDS = (
    "title", "tags", "correspondent", "document_type", "storage_path", "custom_fields", "created",
)


def _canonical(value: Any) -> Any:
    """Comparable form of a field value: lists are sets, every kind of "empty" is None."""
    if isinstance(value, dict):
        value = {k: v for k, v in value.items() if v not in (None, "")}
    elif isinstance(value, list):
        # The queue UI de-duplicates tags; str() so an unvalidated edit cannot raise here.
        value = sorted({str(v) for v in value})
    return None if value in ("", [], {}) else value


async def record_approval(
    session: AsyncSession,
    row: SuggestionORM,
    suggested: dict[str, Any],
    change_source: str,
    sent: dict[str, Any],
) -> None:
    """Store suggested vs. applied values; ``row`` already carries the applied ones (no commit).

    Call once Paperless took them; ``sent`` is the custom field values it was actually given.
    Auto-apply has no user behind it, so it says nothing about suggestion quality, but what it
    wrote is still PIQ's.
    """
    await ownership.record_approved(
        session, row, suggested=suggested["custom_fields"], sent=sent, source=change_source
    )
    if change_source != "automation":
        _record_fields(session, row, suggested, {f: getattr(row, f) for f in SUGGESTION_FIELDS})


def record_rejection(session: AsyncSession, row: SuggestionORM) -> None:
    """Store a deliberate rejection (no commit).

    A rejected grooming suggestion is instead a permanent answer for the scan.
    """
    if row.analysis_mode == "grooming":
        _record_grooming_dismissals(session, row)
    else:
        _record_fields(session, row, {f: getattr(row, f) for f in SUGGESTION_FIELDS}, None)


def _record_fields(
    session: AsyncSession,
    row: SuggestionORM,
    suggested: dict[str, Any],
    applied: dict[str, Any] | None,
) -> None:
    """One row per field with a suggested or applied value; ``applied=None``: rejected.

    Grooming suggestions are not analysis output, so they are left out.
    """
    if row.analysis_mode == "grooming":
        return
    for field in SUGGESTION_FIELDS:
        before = suggested[field]
        after = None if applied is None else applied[field]
        if _canonical(before) is None and _canonical(after) is None:
            continue
        session.add(SuggestionFeedbackORM(
            suggestion_id=row.id,
            document_id=row.document_id,
            field=field,
            outcome="rejected" if applied is None else "approved",
            suggested=before,
            applied=after,
            changed=None if applied is None else _canonical(before) != _canonical(after),
        ))


def _record_grooming_dismissals(session: AsyncSession, row: SuggestionORM) -> None:
    """Add one GroomingDismissalORM per evidence action."""
    try:
        evidence = json.loads(row.evidence_json or "{}")
    except (json.JSONDecodeError, TypeError):
        return
    for action in evidence.get("actions", []):
        entity_id = action.get("entity_id")
        if entity_id is None:
            continue
        session.add(GroomingDismissalORM(
            entity_type=action.get("entity_type", ""),
            entity_id=int(entity_id),
            document_id=row.document_id,
            action=action.get("action", ""),
            other_entity_id=action.get("replacement_entity_id"),
        ))


async def field_acceptance(session: AsyncSession) -> dict[str, dict[str, float]]:
    """Per field: how many approved values were reviewed and how many kept as suggested."""
    fb = SuggestionFeedbackORM
    result = await session.execute(
        select(fb.field, func.count(), func.count().filter(fb.changed.is_(False)))
        .where(fb.outcome == "approved")
        .group_by(fb.field)
    )
    return {
        field: {"reviewed": reviewed, "unchanged": unchanged, "rate": unchanged / reviewed}
        for field, reviewed, unchanged in result
    }
