"""Approval queue service for Paperless IQ.

Manages the lifecycle of MetadataSuggestion records:
  - enqueue()       — add to queue with status "pending"
  - approve()       — apply metadata to Paperless NGX, write audit log, set "approved"
  - reject()        — set "rejected", no Paperless NGX write
  - bulk_approve()  — call approve() for each id in sequence
  - bulk_reject()   — call reject() for each id in sequence
  - list()          — paginated, optionally filtered by status
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.auto_apply import MustWaitError
from backend.custom_field_values import CACHE_TTL, entity_cache, merge_with_document_fields
from backend.models import MetadataSuggestion, PaperlessIQConfig, iso_date
from backend.orm_models import AuditLogORM, SuggestionORM
from backend.paperless_client import PaperlessNGXClient
from backend.suggestion_feedback import SUGGESTION_FIELDS, record_approval, record_rejection
from backend.suggestion_rows import orm_to_pydantic, pydantic_to_orm

logger = logging.getLogger(__name__)

# Which Paperless entity types are gated by a creation policy. Keys are the
# Paperless API endpoint names used by _resolve_or_create_entity_ids.
CreateMissing = bool | Mapping[str, bool]


def creation_policy_map(config: PaperlessIQConfig) -> dict[str, bool]:
    """Per-entity-type "may create" flags derived from the configured policies.

    Each entity type honours its *own* policy — an ``allow_new`` on tags must
    not leak permission to create correspondents, document types or storage
    paths. Custom fields have no policy of their own and are never created
    from an unattended run.
    """
    return {
        "tags": config.tag_creation_policy == "allow_new",
        "correspondents": config.correspondent_creation_policy == "allow_new",
        "document_types": config.doctype_creation_policy == "allow_new",
        "storage_paths": config.storage_path_creation_policy == "allow_new",
        "custom_fields": False,
    }


def _may_create(create_missing: CreateMissing, entity_type: str) -> bool:
    """Resolve the create-permission for one entity type.

    A plain ``bool`` applies to every type (used by the human-approve routes,
    where an explicit edit is authority enough). A mapping is consulted
    per-type and defaults to False for anything absent.
    """
    if isinstance(create_missing, bool):
        return create_missing
    return bool(create_missing.get(entity_type, False))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _value_to_str(value: Any) -> str | None:
    """Serialize a field value to a string for audit log storage."""
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    return str(value)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class ApprovalQueueService:
    """
    Manages the approval queue lifecycle for MetadataSuggestion records.

    All methods require an AsyncSession to be injected. The session is NOT
    committed inside the service — callers are responsible for committing.
    For convenience, the public methods commit after each operation.
    """

    def __init__(
        self, session: AsyncSession, paperless_client: PaperlessNGXClient | None
    ) -> None:
        self._session = session
        self._paperless = paperless_client

    # ------------------------------------------------------------------
    # enqueue
    # ------------------------------------------------------------------

    async def enqueue(self, suggestion: MetadataSuggestion) -> MetadataSuggestion:
        """
        Add a suggestion to the queue with status "pending".

        Idempotent: if a suggestion with the same UUID already exists in the
        database (e.g. because the backend auto-enqueued it inside the
        /api/analyze endpoint before returning), the existing record is
        returned without attempting a second INSERT.
        """
        # Guard against double-enqueue: the /api/analyze endpoint already
        # inserts the suggestion before returning it to the caller.  If the
        # frontend (or any other code path) calls enqueue() a second time with
        # the same object, we return the already-persisted row instead of
        # raising IntegrityError on the UNIQUE constraint.
        existing = await self._session.get(SuggestionORM, str(suggestion.id))
        if existing is not None:
            logger.debug(
                "Suggestion %s already exists (status=%s); skipping duplicate enqueue.",
                existing.id, existing.status,
            )
            return orm_to_pydantic(existing)

        pending = suggestion.model_copy(update={"status": "pending"})
        row = pydantic_to_orm(pending)
        self._session.add(row)
        await self._session.commit()
        await self._session.refresh(row)
        logger.info("Enqueued suggestion %s for document %d.", row.id, row.document_id)
        return orm_to_pydantic(row)

    # ------------------------------------------------------------------
    # approve
    # ------------------------------------------------------------------

    async def approve(
        self,
        suggestion_id: UUID,
        edits: dict[str, Any] | None = None,
        change_source: str = "human",
        merge_tags: bool = False,
        create_missing: CreateMissing = False,
        document_title: str | None = None,
        session_id: str | None = None,
        apply_content: bool = False,
        supersede_siblings: bool = True,
    ) -> MetadataSuggestion:
        """
        Approve a suggestion, optionally applying field edits.

        Steps:
          1. Load the suggestion from DB (must be "pending")
          2. Apply edits to the suggestion fields
          3. Write metadata to Paperless NGX via HTTP PATCH
          4. Write one AuditLogEntry per changed field + one "approved" event
          5. Transition status to "approved"

        Raises ValueError if the suggestion is not in "pending" status.
        """
        row = await self._session.get(SuggestionORM, str(suggestion_id))
        if row is None:
            raise ValueError(f"Suggestion {suggestion_id} not found.")
        if row.status != "pending":
            raise ValueError(
                f"Suggestion {suggestion_id} is already '{row.status}'; cannot approve."
            )

        doc_title = document_title or row.title

        # An emptied date field means "leave the date alone"; anything else must be a date.
        if edits and "created" in edits:
            day = iso_date(edits["created"])
            if day is None and edits["created"] not in (None, ""):
                raise ValueError("The document date must have the form YYYY-MM-DD.")
            edits = {**edits, "created": day}

        # Apply edits
        original: dict[str, Any] = {f: getattr(row, f) for f in SUGGESTION_FIELDS}

        if edits:
            for field, value in edits.items():
                if field in SUGGESTION_FIELDS:
                    setattr(row, field, value)

        # Build the Paperless NGX PATCH payload
        patch_payload: dict[str, Any] = {}
        for field in SUGGESTION_FIELDS:
            patch_payload[field] = getattr(row, field)

        # Content write-back (opt-in) — only when the suggestion carries transcribed
        # content from full-document analysis and the approver kept it enabled.
        content_applied = bool(apply_content and row.extracted_content)
        if content_applied:
            patch_payload["content"] = row.extracted_content

        # Write to Paperless NGX
        sent = await self._patch_paperless(
            row.document_id, patch_payload, merge_tags=merge_tags, create_missing=create_missing,
            never_empty_tags=change_source == "automation",
        )

        # Write audit log entries — one per changed field
        now = datetime.now(UTC)
        for field in SUGGESTION_FIELDS:
            old_val = original[field]
            new_val = getattr(row, field)
            if old_val != new_val:
                audit = AuditLogORM(
                    id=str(uuid4()),
                    document_id=row.document_id,
                    document_title=doc_title,
                    field_name=field,
                    previous_value=_value_to_str(old_val),
                    new_value=_value_to_str(new_val),
                    change_source=change_source,
                    action_type="field_change",
                    session_id=session_id,
                    changed_at=now,
                    suggestion_id=row.id,
                )
                self._session.add(audit)

        # Audit the content write-back separately (content isn't an editable field).
        # Values are truncated — the full document text would bloat the audit log.
        if content_applied:
            self._session.add(AuditLogORM(
                id=str(uuid4()),
                document_id=row.document_id,
                document_title=doc_title,
                field_name="content",
                previous_value=((row.original_ocr_content or "")[:500] or None),
                new_value=(row.extracted_content or "")[:500],
                change_source=change_source,
                action_type="field_change",
                session_id=session_id,
                changed_at=now,
                suggestion_id=row.id,
            ))

        # Always write an "approved" event even when no fields changed
        approval_event = AuditLogORM(
            id=str(uuid4()),
            document_id=row.document_id,
            document_title=doc_title,
            field_name="_event",
            previous_value=None,
            new_value=f"suggestion:{row.id}",
            change_source=change_source,
            action_type="approved",
            session_id=session_id,
            changed_at=now,
            suggestion_id=row.id,
        )
        self._session.add(approval_event)

        row.status = "approved"
        await record_approval(self._session, row, original, change_source, sent)

        # Supersede the other pending suggestions for this document: approving one
        # resolves the document, so the rest are rejected (one card → one decision).
        if supersede_siblings:
            siblings = await self._session.execute(
                select(SuggestionORM).where(
                    SuggestionORM.document_id == row.document_id,
                    SuggestionORM.status == "pending",
                    SuggestionORM.id != row.id,
                )
            )
            for sib in siblings.scalars():
                sib.status = "rejected"
                self._session.add(AuditLogORM(
                    id=str(uuid4()),
                    document_id=sib.document_id,
                    document_title=doc_title,
                    field_name="_event",
                    previous_value=None,
                    new_value=f"superseded_by:{row.id}",
                    change_source=change_source,
                    action_type="rejected",
                    session_id=session_id,
                    changed_at=now,
                    suggestion_id=sib.id,
                ))

        await self._session.commit()
        await self._session.refresh(row)
        logger.info("Approved suggestion %s for document %d.", row.id, row.document_id)
        return orm_to_pydantic(row)

    # ------------------------------------------------------------------
    # reject
    # ------------------------------------------------------------------

    async def reject(
        self,
        suggestion_id: UUID,
        change_source: str = "human",
        document_title: str | None = None,
        session_id: str | None = None,
        record_judgment: bool = True,
    ) -> MetadataSuggestion:
        """
        Reject a suggestion — no Paperless NGX write.

        Idempotent: rejecting an already-rejected suggestion is a no-op.

        A deliberate rejection is kept as suggestion feedback (D-50). For
        grooming suggestions it is instead a permanent answer: one
        GroomingDismissalORM row is written per action in evidence_json so
        the scan never re-suggests it (unless grooming_resuggest_after_days
        elapses). ``record_judgment=False`` skips both — used by Empty Queue
        and re-analyze swaps, which say nothing about the suggestion.
        """
        row = await self._session.get(SuggestionORM, str(suggestion_id))
        if row is None:
            raise ValueError(f"Suggestion {suggestion_id} not found.")
        if row.status == "rejected":
            # Already rejected — no-op
            return orm_to_pydantic(row)
        if row.status == "approved":
            raise ValueError(
                f"Suggestion {suggestion_id} is already 'approved'; cannot reject."
            )
        row.status = "rejected"

        if record_judgment:
            record_rejection(self._session, row)

        rejection_event = AuditLogORM(
            id=str(uuid4()),
            document_id=row.document_id,
            document_title=document_title or row.title,
            field_name="_event",
            previous_value=None,
            new_value=f"suggestion:{row.id}",
            change_source=change_source,
            action_type="rejected",
            session_id=session_id,
            changed_at=datetime.now(UTC),
            suggestion_id=row.id,
        )
        self._session.add(rejection_event)

        await self._session.commit()
        await self._session.refresh(row)
        logger.info("Rejected suggestion %s for document %d.", row.id, row.document_id)
        return orm_to_pydantic(row)

    # ------------------------------------------------------------------
    # bulk operations
    # ------------------------------------------------------------------

    async def bulk_approve(
        self,
        suggestion_ids: list[UUID],
        change_source: str = "human",
        create_missing: CreateMissing = False,
    ) -> list[MetadataSuggestion]:
        """
        Approve multiple suggestions in sequence.
        """
        # Bulk approve is an explicit multi-approve — don't supersede siblings, or
        # approving one would reject the others in the same batch.
        results: list[MetadataSuggestion] = []
        for sid in suggestion_ids:
            result = await self.approve(
                sid,
                change_source=change_source,
                create_missing=create_missing,
                supersede_siblings=False,
            )
            results.append(result)
        return results

    async def bulk_reject(self, suggestion_ids: list[UUID]) -> list[MetadataSuggestion]:
        """
        Reject multiple suggestions in sequence.
        """
        results: list[MetadataSuggestion] = []
        for sid in suggestion_ids:
            result = await self.reject(sid)
            results.append(result)
        return results

    # ------------------------------------------------------------------
    # list
    # ------------------------------------------------------------------

    async def list(
        self,
        status: str | None,
        page: int,
        page_size: int,
    ) -> tuple[list[MetadataSuggestion], int]:
        """
        Return paginated suggestions, optionally filtered by status.

        Returns (items, total_count).
        """
        query = select(SuggestionORM)
        count_query = select(func.count()).select_from(SuggestionORM)

        if status is not None:
            query = query.where(SuggestionORM.status == status)
            count_query = count_query.where(SuggestionORM.status == status)

        offset = (page - 1) * page_size
        query = query.offset(offset).limit(page_size).order_by(SuggestionORM.created_at.desc())

        result = await self._session.execute(query)
        rows = result.scalars().all()

        count_result = await self._session.execute(count_query)
        total = count_result.scalar_one()

        return [orm_to_pydantic(r) for r in rows], total

    # ------------------------------------------------------------------
    # Internal: Paperless NGX write
    # ------------------------------------------------------------------

    async def _patch_paperless(
        self,
        document_id: int,
        payload: dict[str, Any],
        merge_tags: bool = False,
        create_missing: CreateMissing = False,
        never_empty_tags: bool = False,
    ) -> dict[str, Any]:
        """
        PATCH document metadata to Paperless NGX; returns the custom field values sent.

        Resolves entity names to IDs. When merge_tags is True, fetches the
        document's existing tags and merges them with the suggested ones.

        ``create_missing`` decides whether entities absent from Paperless are
        created. Pass a mapping (see ``creation_policy_map``) to gate each
        entity type on its own policy, or a bool to apply one answer to all.

        ``never_empty_tags`` raises MustWaitError, before the PATCH, instead of
        writing an empty tag list (D-73).
        """
        pc = self._paperless
        sent: dict[str, Any] = {}
        if pc is None:
            logger.warning(
                "PAPERLESS_URL or PAPERLESS_TOKEN not set; skipping Paperless NGX write for doc %d.",
                document_id,
            )
            return sent

        patch: dict[str, Any] = {}

        if payload.get("title"):
            patch["title"] = payload["title"]

        # First, so that a failed document read stops the approval before anything is created.
        if payload.get("custom_fields"):
            may_create = _may_create(create_missing, "custom_fields")
            if cf := await merge_with_document_fields(pc, document_id, payload["custom_fields"], may_create, sent):
                patch["custom_fields"] = cf

        # Tags — resolve names to IDs, optionally merge with existing.
        # Use `is not None` (not truthiness) so an empty list still sets tags=[],
        # which removes all tags from the document as intended.
        if payload.get("tags") is not None:
            tag_ids = await self._resolve_or_create_entity_ids(
                pc, "tags", payload["tags"],
                _may_create(create_missing, "tags"),
            )
            if merge_tags:
                existing = await self._get_document_tag_ids(pc, document_id)
                merged = list(dict.fromkeys(existing + tag_ids))  # preserve order, dedupe
                tag_ids = merged
            if never_empty_tags and not tag_ids:
                raise MustWaitError("none of its tags exists in Paperless")
            patch["tags"] = tag_ids  # always set — empty list = remove all tags

        # Correspondent
        if payload.get("correspondent"):
            corr_ids = await self._resolve_or_create_entity_ids(
                pc, "correspondents", [payload["correspondent"]],
                _may_create(create_missing, "correspondents"),
            )
            if corr_ids:
                patch["correspondent"] = corr_ids[0]

        # Document type
        if payload.get("document_type"):
            dt_ids = await self._resolve_or_create_entity_ids(
                pc, "document_types", [payload["document_type"]],
                _may_create(create_missing, "document_types"),
            )
            if dt_ids:
                patch["document_type"] = dt_ids[0]

        if payload.get("storage_path"):
            sp_ids = await self._resolve_or_create_entity_ids(
                pc, "storage_paths", [payload["storage_path"]],
                _may_create(create_missing, "storage_paths"),
            )
            if sp_ids:
                patch["storage_path"] = sp_ids[0]

        if payload.get("created"):
            patch["created"] = payload["created"]

        # Document content (OCR text) — written back from full-document analysis
        # when the approver opted in. Empty/None is ignored (never wipes content).
        if payload.get("content"):
            patch["content"] = payload["content"]

        if not patch:
            logger.info("No fields to patch for document %d.", document_id)
            return sent

        try:
            await pc.patch_document(document_id, patch)
            logger.info("Patched Paperless NGX document %d.", document_id)
        except httpx.HTTPStatusError as exc:
            detail = ""
            try:
                detail = exc.response.text
            except Exception:
                pass
            logger.error(
                "Failed to patch Paperless NGX document %d: %s\nPayload: %s\nResponse: %s",
                document_id, exc, json.dumps(patch, default=str), detail,
            )
            raise ValueError(
                f"Paperless NGX rejected the update for document {document_id}: {detail or exc}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.error("Failed to patch Paperless NGX document %d: %s", document_id, exc)
            raise
        return sent

    async def _get_document_tag_ids(
        self, pc: PaperlessNGXClient, document_id: int
    ) -> list[int]:
        """Fetch the current tag IDs for a document from Paperless NGX."""
        try:
            return (await pc.get_document(document_id)).get("tags", [])
        except Exception:
            logger.warning("Could not fetch existing tags for document %d", document_id)
            return []

    async def _resolve_or_create_entity_ids(
        self,
        pc: PaperlessNGXClient,
        entity_type: str,
        names: list[str],
        create_missing: bool = False,
    ) -> list[int]:
        """Resolve entity names to IDs. Optionally create missing entities.
        Uses a TTL cache to avoid re-fetching entity lists on every approval.
        """
        cache_key = f"{pc.base_url}:{entity_type}"
        now = time.monotonic()
        cached = entity_cache.get(cache_key)
        if cached and (now - cached[0]) < CACHE_TTL:
            name_to_id = cached[1]
        else:
            name_to_id = {}
            try:
                async for page in pc.entity_pages(entity_type):
                    for item in page:
                        name_to_id[item.get("name", "").lower()] = item["id"]
            except httpx.HTTPStatusError as exc:
                logger.warning(
                    "Paperless returned %d for the %s list.",
                    exc.response.status_code, entity_type,
                )
            entity_cache[cache_key] = (now, name_to_id)

        ids: list[int] = []
        for name in names:
            eid = name_to_id.get(name.lower())
            if eid is not None:
                ids.append(eid)
            elif create_missing:
                try:
                    new_id = (await pc.create_entity(entity_type, {"name": name})).get("id")
                    if new_id:
                        ids.append(new_id)
                        logger.info("Created %s %r with ID %d", entity_type, name, new_id)
                        # Invalidate cache so next resolve picks up the new entity
                        entity_cache.pop(cache_key, None)
                except Exception:
                    logger.warning("Failed to create %s %r", entity_type, name, exc_info=True)
            else:
                logger.warning("Could not resolve %s name %r to an ID; skipping.", entity_type, name)
        return ids
