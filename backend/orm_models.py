"""SQLAlchemy ORM models for Paperless IQ."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.database import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class SuggestionORM(Base):
    """Persisted MetadataSuggestion record."""

    __tablename__ = "suggestions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    document_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    # Suggested values
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    correspondent: Mapped[str | None] = mapped_column(Text, nullable=True)
    document_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    storage_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_fields: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created: Mapped[str | None] = mapped_column(String(10), nullable=True)  # document date

    # Provenance
    llm_provider: Mapped[str] = mapped_column(String(50), nullable=False)
    llm_model: Mapped[str] = mapped_column(String(100), nullable=False)
    analysis_mode: Mapped[str] = mapped_column(String(20), nullable=False)
    prompt_used: Mapped[str] = mapped_column(Text, nullable=False, default="")
    raw_llm_response: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # Suggested document content from vision/full-document analysis (nullable —
    # only present when the LLM transcribed the document). original_ocr_content is
    # the document's OCR text at analysis time, kept for the side-by-side diff.
    extracted_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_ocr_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    # JSON {field: "high"|"medium"|"low"} as judged by the model (D-53).
    confidence_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # JSON. Analysis: {field: quote} (D-53). Grooming: per-action records.
    evidence_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class SuggestionFeedbackORM(Base):
    """One field of a suggestion the user approved or rejected (D-50).

    ``changed`` and ``applied`` are NULL for rejections. No foreign key: the row
    outlives its suggestion.
    """

    __tablename__ = "suggestion_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    suggestion_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    document_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    field: Mapped[str] = mapped_column(String(30), nullable=False)
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)  # approved | rejected
    suggested: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=True)
    applied: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=True)
    changed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class AuditLogORM(Base):
    """Persisted AuditLogEntry record."""

    __tablename__ = "audit_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    document_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    document_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    field_name: Mapped[str] = mapped_column(String(100), nullable=False)
    previous_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    # change_source holds the actor string: "user:<name>", "automation", "webhook", "system", etc.
    change_source: Mapped[str] = mapped_column(String(200), nullable=False)
    action_type: Mapped[str] = mapped_column(String(50), nullable=False, default="field_change")
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    suggestion_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class DocumentTrackingORM(Base):
    """Tracks documents seen by the inbox monitor."""

    __tablename__ = "document_tracking"

    document_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_analyzed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    embedding_stored: Mapped[bool] = mapped_column(default=False)
    # Outcome of the automated analysis; values and transitions: analysis_state.py.
    analysis_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    analysis_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    next_analysis_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Start of the last attempt; NULL for rows tracked before it was recorded.
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_analysis_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Set when a re-embed is deferred (embed_refresh_mode != "immediate").
    # Cleared on successful re-embed. NULL = not dirty / immediate mode.
    reembed_dirty_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Stamped every time the document's vector is (re)written — a true
    # "vector last refreshed at", independent of refresh mode. Drives the
    # weekly content-drift reindex (re-embed when Paperless `modified` is newer)
    # and lets scheduled grooming scans reconsider entities whose docs changed.
    last_embedded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # JSON list of tag IDs the document carried at its last successful embed.
    # Tag removals (bulk-edit remove_tag/modify_tags, or deleting a tag outright)
    # fire neither the document_updated webhook trigger nor bump `modified`, so
    # neither the webhook nor the content-drift reindex notices them. Comparing
    # a document's *current* tags against this snapshot is what does. NULL means
    # no snapshot yet (pre-migration embeds) — the tag-drift scan skips those
    # rather than treating "unknown" as "changed".
    last_tag_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class SettingsORM(Base):
    """Single-row table that persists PaperlessIQConfig as JSON."""

    __tablename__ = "settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    config_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class ConversationSessionORM(Base):
    """A Discovery chat session with sliding-window conversation history.

    ``turns`` holds the most recent verbatim Q&A pairs (capped at
    VERBATIM_WINDOW entries).  When the window fills, older turns are folded
    into ``summary`` via an LLM summarisation call so the model always has
    full context without unbounded token growth.

    Sessions expire automatically after 24 hours of inactivity.
    """

    __tablename__ = "conversation_sessions"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    # Verbatim recent turns: [{role: "user"|"assistant", content: str}, ...]
    turns: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    # Rolling prose summary of turns that were compressed away
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserMemoryORM(Base):
    """A single long-term memory fact extracted from a Discovery conversation.

    Each row is one concrete fact (e.g. "Telekom contract ends 2025-08, €30/mo").
    Facts are embedded into a dedicated ChromaDB collection for semantic retrieval
    and injected into new Discovery conversations as prior context.
    """

    __tablename__ = "user_memories"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    # Which conversation session this fact was extracted from (for traceability)
    source_session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Whether this fact has been embedded into ChromaDB
    embedding_stored: Mapped[bool] = mapped_column(default=False)


class UserPermissionsORM(Base):
    """Per-user access-control record for Paperless IQ.

    Created or updated at every login. ``ng_admin`` caches the Paperless NGX
    superuser/staff status checked at login time.  When ``sync_ng_admins`` is
    enabled in settings, ``ng_admin=True`` bypasses individual permission flags.
    """

    __tablename__ = "user_permissions"

    username: Mapped[str] = mapped_column(String(150), primary_key=True)
    ng_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_access: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_view_queue: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_approve: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_analyze: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_discover: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_settings: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_groom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_firefly: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class EntityDescriptionORM(Base):
    """One description + embedding per Paperless NGX entity (tag / correspondent / document_type).

    Rows are synced lazily from Paperless on page load.  The composite primary
    key is (entity_type, entity_id).  Vectors are stored as a JSON float list
    so no per-backend vector collection is needed (entity count is bounded, all-
    pairs similarity is computed app-side).
    """

    __tablename__ = "entity_descriptions"

    entity_type: Mapped[str] = mapped_column(String(50), primary_key=True)   # "tag" | "correspondent" | "document_type"
    entity_id: Mapped[int] = mapped_column(Integer, primary_key=True)        # Paperless NGX id
    name_snapshot: Mapped[str] = mapped_column(Text, nullable=False, default="")
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    description_source: Mapped[str] = mapped_column(String(20), nullable=False, default="user")  # "user" | "llm"
    excluded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    embedding_json: Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON float list
    embedding_stored: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    embed_model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    embed_dim: Mapped[int | None] = mapped_column(Integer, nullable=True)
    description_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class GroomingDismissalORM(Base):
    """Records a user rejection so the grooming system never re-surfaces the same suggestion.

    ``document_id = 0`` is used for dedup-pair dismissals (no specific document).
    """

    __tablename__ = "grooming_dismissals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    entity_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    document_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    action: Mapped[str] = mapped_column(String(20), nullable=False)   # "add" | "remove" | "dedup"
    other_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # dedup: the paired entity
    dismissed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


# ── Contracts module (D-28) ──────────────────────────────────────────────────


class ContractDocumentORM(Base):
    """What was read from one contract-like document (D-68)."""

    __tablename__ = "contract_documents"

    document_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    correspondent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    contract_number: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)  # normalised
    document_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    extraction_json: Mapped[str] = mapped_column(Text, nullable=False)
    cancellation: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    text_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    extraction_version: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class ContractFieldWriteORM(Base):
    """The value PIQ last wrote to one contract field of a document (D-69)."""

    __tablename__ = "contract_field_writes"

    document_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    field_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)  # a select field: the label, not the option ID
    source: Mapped[str] = mapped_column(String(200), nullable=False)  # as audit_log.change_source
    written_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class ContractProposalORM(Base):
    """The proposed contract values of one contract, waiting for review (D-70)."""

    __tablename__ = "contract_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    contract_key: Mapped[str] = mapped_column(String(280), nullable=False, unique=True)
    document_id: Mapped[int] = mapped_column(Integer, nullable=False)  # where the values go
    proposed_json: Mapped[str] = mapped_column(Text, nullable=False)
    current_json: Mapped[str] = mapped_column(Text, nullable=False)  # in Paperless when proposed
    flags_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    # pending | accepted | rejected | failed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # backfill | cancellation
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(150), nullable=True)


# ── Firefly III module (D-28) ────────────────────────────────────────────────


class FireflyShopProfileORM(Base):
    """One shop account whose exports are uploaded (e.g. "Amazon – Account 1").

    Several shop accounts can pay from the same bank account, so every upload
    is attributed to a profile.
    """

    __tablename__ = "firefly_shop_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    shop: Mapped[str] = mapped_column(String(30), nullable=False, default="amazon")
    parser: Mapped[str] = mapped_column(String(40), nullable=False, default="azad_items_csv")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class FireflyUploadORM(Base):
    """One uploaded export file. Re-uploading identical bytes (same sha256) is a no-op."""

    __tablename__ = "firefly_uploads"
    __table_args__ = (UniqueConstraint("profile_id", "sha256", name="uq_firefly_upload_sha"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("firefly_shop_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    rows_parsed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_new: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_duplicate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    date_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    date_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    created_by: Mapped[str] = mapped_column(String(150), nullable=False, default="")


class FireflyOrderItemORM(Base):
    """One line item of a shop order. Amounts are Decimal strings (never float)."""

    __tablename__ = "firefly_order_items"
    __table_args__ = (
        UniqueConstraint("profile_id", "order_id", "item_key", name="uq_firefly_order_item"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("firefly_shop_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    upload_id: Mapped[int] = mapped_column(ForeignKey("firefly_uploads.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    order_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    # Dedup key within an order: asin|title|unit_price|occurrence (an order can
    # legitimately list the same product twice as separate lines).
    item_key: Mapped[str] = mapped_column(String(64), nullable=False)
    asin: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    title: Mapped[str] = mapped_column(Text, nullable=False)
    shop_category: Mapped[str] = mapped_column(Text, nullable=False, default="")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    unit_price: Mapped[str] = mapped_column(String(20), nullable=False)


class FireflyProposalORM(Base):
    """A proposed category/split change for one Firefly transaction group.

    One proposal per Firefly group. ``splits_json`` holds the proposed splits
    (Decimal strings); ``original_json`` is filled with the Firefly snapshot
    right before the change is applied (Step 6), so it can be reverted.
    """

    __tablename__ = "firefly_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tx_group_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    journal_id: Mapped[int] = mapped_column(Integer, nullable=False)
    tx_type: Mapped[str] = mapped_column(String(20), nullable=False)
    tx_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    amount: Mapped[str] = mapped_column(String(20), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    counterparty: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # pending | approved | rejected | applied | reverted | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", index=True)
    confidence: Mapped[str] = mapped_column(String(10), nullable=False, default="low", index=True)
    reasons: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    order_ids: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    splits_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    original_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class FireflyCategoryRuleORM(Base):
    """Maps a shop item to a Firefly category.

    ``kind``: ``asin`` (exact product), ``shop_category_prefix`` (longest prefix
    of the shop's category path wins) or ``keyword`` (case-insensitive substring
    of the item title). ``source``: ``manual``, ``learned`` or ``llm`` — LLM rules
    are suggestions and keep a proposal at medium confidence until confirmed.
    """

    __tablename__ = "firefly_category_rules"
    __table_args__ = (UniqueConstraint("kind", "pattern", name="uq_firefly_category_rule"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    pattern: Mapped[str] = mapped_column(Text, nullable=False)
    firefly_category: Mapped[str] = mapped_column(String(255), nullable=False)
    tags: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class FireflyCounterpartyIgnoreORM(Base):
    """A Firefly expense/revenue account that deliberately gets no category rule
    (mixed accounts such as a payment provider). Keeps it off the "new
    counterparties" review list; the rules themselves live in Firefly."""

    __tablename__ = "firefly_counterparty_ignores"

    account_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    account_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class FireflyAutomationRuleORM(Base):
    """Post-import rule: ``description`` (clean up booking texts) or ``split``
    (split a booking by amounts in its text). ``config`` is validated JSON."""

    __tablename__ = "firefly_automation_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    config: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class FireflyAutomationLogORM(Base):
    """One change an automation rule made in Firefly, with the group before it (for undo)."""

    __tablename__ = "firefly_automation_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    tx_group_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    original_json: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="applied")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
