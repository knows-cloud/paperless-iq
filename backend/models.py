"""Pydantic v2 data models for Paperless IQ."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.default_prompt import DEFAULT_PROMPT_TEMPLATE, OLD_DEFAULT_PROMPT_TEMPLATES

# Type alias for encrypted credential blobs
EncryptedBlob = bytes
# "auto" or a Snowball language fastembed's BM25 encoder supports
SparseLanguage = Literal[
    "auto", "arabic", "danish", "dutch", "english", "finnish", "french", "german", "greek",
    "hungarian", "italian", "norwegian", "portuguese", "romanian", "russian", "spanish",
    "swedish", "tamil", "turkish",
]


def iso_date(value: object) -> str | None:
    """``value`` as ``YYYY-MM-DD``, or None if it is not exactly such a calendar date."""
    text = value.strip() if isinstance(value, str) else ""
    # fromisoformat also takes "20300131" and week dates; Paperless does not.
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


class MetadataSuggestion(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    document_id: int
    status: Literal["pending", "approved", "rejected"]
    created_at: datetime

    # Suggested values
    title: str | None = None
    tags: list[str] = []
    correspondent: str | None = None
    document_type: str | None = None
    storage_path: str | None = None
    custom_fields: dict[str, Any] = {}
    created: str | None = None  # document date, YYYY-MM-DD (D-52)

    @field_validator("created")
    @classmethod
    def _check_created(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (day := iso_date(value)) is None:
            raise ValueError("created must be a date in the form YYYY-MM-DD")
        return day

    # Provenance
    llm_provider: str
    llm_model: str
    analysis_mode: Literal["ocr", "full_document", "grooming"]
    prompt_used: str
    raw_llm_response: str

    # Suggested content from full-document analysis (None unless transcribed).
    # original_ocr_content is the document's OCR text at analysis time, for the diff.
    extracted_content: str | None = None
    original_ocr_content: str | None = None

    # JSON-encoded {field: "high"|"medium"|"low"} as judged by the model (D-53).
    confidence_json: str | None = None

    # JSON-encoded. Analysis: {field: verbatim quote from the document} (D-53).
    # Grooming: {actions: [{action, entity_type, entity_name, score, ...}], base_tags, scanned_at}.
    evidence_json: str | None = None


class VisionAnalysisResult(BaseModel):
    """Result of a vision-based full-document analysis."""
    suggestion: MetadataSuggestion
    extracted_content: str | None = None   # only present when include_content=True
    original_ocr_content: str | None = None  # current Paperless OCR text, for diff modal
    page_count: int


class AuditLogEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    document_id: int
    document_title: str | None = None
    field_name: str
    previous_value: str | None = None
    new_value: str | None = None
    change_source: str  # actor: "user:<name>", "automation", "webhook", "system", legacy "ai"/"human"
    action_type: str = "field_change"
    session_id: str | None = None
    changed_at: datetime  # UTC
    suggestion_id: UUID | None = None


class SearchResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    document_id: int
    document_title: str
    passage: str          # verbatim quoted passage
    score: float
    deeplink_url: str     # URL to document in Paperless NGX


class PaperlessIQConfig(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # LLM
    llm_provider: Literal["bedrock", "anthropic", "ollama", "openai"]
    llm_model: str
    llm_credentials: EncryptedBlob = b""  # never returned to UI
    ollama_url: str = "http://localhost:11434"  # Ollama server URL (only used when provider is ollama)
    openai_base_url: str | None = None  # custom base URL for OpenAI-compatible APIs (open-webui, LM Studio, etc.)
    llm_timeout_seconds: int = 120  # max seconds to wait for LLM response (0 = no limit)
    utility_model: str = ""  # model for short helper calls (D-56); empty = llm_model

    # Vector store
    vector_store_backend: Literal["local", "bedrock_kb", "qdrant"] = "local"
    bedrock_kb_id: str | None = None

    # Qdrant backend
    qdrant_mode: Literal["local", "cloud"] = "local"
    qdrant_url: str = "http://qdrant:6333"  # default = compose service DNS
    qdrant_api_key: EncryptedBlob = b""  # Fernet-encrypted; never returned to UI
    qdrant_collection: str = "paperless_iq_chunks"
    qdrant_memory_collection: str = "piq_memories"

    # --- Search tuning: COMMON (apply to every backend) ---
    search_overfetch_multiplier: int = 5  # candidates fetched = top_n * this
    search_min_score: float = 0.0  # drop results below this normalized score (0 = off)
    discovery_top_n: int = Field(8, ge=1, le=50)  # Discovery retrieves 4 × this many chunks
    discovery_context_tokens: int = Field(8000, ge=1000, le=100_000)  # budget for the passages (D-61)
    discovery_question_analysis: bool = True  # utility call reads filters from a first question (D-56)
    # Custom fields that hold a document's amount, in order of priority. Empty = detect (D-77).
    discovery_amount_fields: list[int] = []
    chunk_size: int = 1000  # chars per chunk
    chunk_overlap: int = 200  # overlap between chunks
    chunk_strategy: Literal["char", "sentence"] = "sentence"
    rerank_enabled: bool = False  # master switch (ships OFF)
    # "llm"/"local"/"api" predate per-role routing and keep their meaning.
    # "cohere_api" covers Cohere, Jina, vLLM and Infinity (one wire format);
    # "tei" is Hugging Face Text Embeddings Inference, which differs.
    rerank_method: Literal["llm", "local", "api", "cohere_api", "tei"] = "llm"
    rerank_top_k: int = 20  # minimum number of candidates to rerank
    rerank_model: str = "BAAI/bge-reranker-v2-m3"  # default local cross-encoder (multilingual)
    # Per-role endpoint/credential for HTTP reranking. Empty = inherit from the
    # LLM section (D-27). rerank_api_key is Fernet-encrypted; never returned to UI.
    rerank_base_url: str = ""
    rerank_api_key: EncryptedBlob = b""

    # --- Search tuning: CHROMA-specific ---
    chroma_hnsw_search_ef: int = 100  # recall vs latency at query time
    chroma_hnsw_m: int = 16  # graph connectivity (index build)
    chroma_hnsw_construction_ef: int = 100  # index build quality

    # --- Search tuning: QDRANT-specific ---
    qdrant_hnsw_ef: int = 128
    qdrant_hnsw_m: int = 16
    qdrant_quantization: Literal["none", "scalar", "binary"] = "none"
    qdrant_hybrid_search: bool = False  # dense + sparse (named vectors)
    qdrant_sparse_language: SparseLanguage = "auto"  # auto: from target_language

    # Analysis defaults
    # Standard analysis is always OCR-text based; full-document (vision) analysis is
    # on-demand only (via the vision flow / /api/analyze/vision), never the default.
    context_window_chars: int = 128_000  # max chars sent to LLM (truncates if exceeded)

    # Smart entity selection (hybrid: vector similarity + frequency fallback)
    smart_entity_selection: bool = True
    similar_docs_count: int = 10  # how many similar docs to use for entity suggestions
    similar_docs_min_score: float = Field(0.0, ge=0.0, le=1.0)  # dense score; 0 = off
    frequency_fallback_count: int = 20  # top-N most frequent entities as fallback
    embed_provider: Literal["ollama", "bedrock", "openai"] = "ollama"  # provider used for embeddings
    embedding_model: str = "nomic-embed-text"  # embedding model name (used when embed_provider=ollama)
    # Per-role endpoint/credential for embeddings. Empty = inherit from the LLM
    # section (D-27), which is what every pre-existing install has, so behaviour
    # is unchanged until a value is set. embed_credentials is Fernet-encrypted.
    embed_base_url: str = ""
    embed_credentials: EncryptedBlob = b""
    embed_concurrency: int = 1  # parallel embed calls; 1 is safe for local Ollama, raise for remote/GPU
    # Deferred re-embedding — controls when metadata-change re-embeds are flushed.
    # "immediate" = current behaviour (re-embed on every change, zero latency).
    # "daily"     = batch all dirty documents once per day at embed_refresh_hour.
    # "manual"    = queue changes; user flushes via Re-embed now button.
    embed_refresh_mode: Literal["immediate", "daily", "manual"] = "immediate"
    embed_refresh_hour: int = 3  # UTC hour for the daily flush (0–23)
    # Content-drift safety net: periodically re-embed documents whose Paperless
    # `modified` is newer than our last embed (catches content/OCR edits that
    # didn't fire the webhook). 0 = disabled; the webhook remains the primary,
    # real-time path. Long interval by design (weekly default).
    content_drift_reindex_days: int = 7
    # Texts per embedding API call. Only Cohere-on-Bedrock supports true multi-text
    # batching (up to 96 per call); for every other model the store falls back to
    # one text per call regardless of this value, so it's a no-op there.
    embed_batch_size: int = 32

    # Prompt templates
    global_prompt_template: str = DEFAULT_PROMPT_TEMPLATE
    per_field_prompt_templates: dict[str, str] = {}
    per_doctype_prompt_templates: dict[int, str] = {}
    discovery_system_prompt: str | None = None  # configurable body for the discovery RAG prompt

    # Per-field descriptions: instructions for the LLM on how to populate each metadata field
    field_descriptions: dict[str, str] = {}

    # Creation policies
    tag_creation_policy: Literal["existing_only", "allow_new"] = "existing_only"
    correspondent_creation_policy: Literal["existing_only", "allow_new"] = "existing_only"
    doctype_creation_policy: Literal["existing_only", "allow_new"] = "existing_only"
    storage_path_creation_policy: Literal["existing_only", "allow_new"] = "existing_only"

    # Automation
    inbox_tag_id: int | None = None
    auto_apply: bool = False
    # "confident": only suggestions rated "high" in every field are applied (D-76).
    auto_apply_scope: Literal["confident", "all"] = "confident"
    poll_interval_seconds: int = 10
    batch_size: int = 10
    schedule_cron: str | None = None
    automation_enabled: bool = False

    # Access control
    sync_ng_admins: bool = True  # Paperless NGX superusers/staff auto-get full PIQ access

    # Webhook security
    webhook_secret: str = ""  # stored encrypted; empty = no auth required

    # Long-term memory
    memory_enabled: bool = True

    # Audit
    audit_retention_days: int = 180  # minimum 30

    # Localization
    target_language: str | None = None

    # Vision analysis
    vision_max_pages_warning: int = 5  # warn user (Keep/Limit/Cancel) when page count exceeds this
    vision_render_dpi: int = 150  # DPI for rendering pages to images (higher = sharper text, larger images)
    vision_pages_per_call: int = 10  # pages per transcription LLM call (respects per-call image limits)

    # Paperless NGX public URL for browser-facing links (may differ from PAPERLESS_URL which
    # uses the internal Docker hostname/network address)
    paperless_public_url: str = ""

    # Internal URL of Paperless IQ as reachable from Paperless NGX (used for webhook registration).
    # Leave empty to derive it from the incoming request's base URL.
    paperless_iq_internal_url: str = ""

    # Theme
    theme_primary_color: str = "#1a7288"
    theme_sidebar_from: str = "#0a3344"
    theme_sidebar_to: str = "#0e4458"
    theme_font: str = "Roboto"
    theme_font_size: str = "14px"
    theme_text_color: str = "#2d3239"
    theme_bg_color: str = "#f8f9fb"
    theme_card_color: str = "#ffffff"
    theme_card_alt_hex: str = "#1a7288"
    theme_card_alt_opacity: int = 12
    theme_chip_color: str = ""  # empty = derive from primary_color
    mantine_color: str = "teal"
    color_scheme: str = "dark"  # "light" | "dark" | "auto"
    theme_nav_icons: dict[str, str] = {}

    # ── Library Grooming ──────────────────────────────────────────────────────
    grooming_enabled: bool = False
    grooming_entity_types: list[str] = ["tag", "correspondent", "document_type"]
    grooming_dedup_name_threshold: float = 0.85
    grooming_dedup_embed_threshold: float = 0.90
    grooming_desc_sample_docs: int = 5
    grooming_desc_snippet_chars: int = 300
    grooming_add_threshold: float = 0.80
    grooming_remove_threshold: float = 0.35
    grooming_remove_percentile: int = 10
    grooming_min_supporting_chunks: int = 2
    grooming_scan_top_k: int = 100
    grooming_max_suggestions_per_scan: int = 50
    grooming_scan_cron: str | None = None
    grooming_resuggest_after_days: int = 0

    # ── Contracts module (optional, off by default) ───────────────────────────
    contracts_enabled: bool = False
    # Document types that count as contracts; IDs survive a rename. Empty = none.
    contract_document_type_ids: list[int] = []

    # ── Firefly III module (optional, off by default) ─────────────────────────
    # Talks only to the Firefly III REST API. firefly_token is a Personal Access
    # Token (Fernet-encrypted at rest; never returned to the UI). Firefly tokens
    # are always read-write, so every write goes through approval + audit log.
    firefly_enabled: bool = False
    firefly_url: str = ""  # base URL, e.g. http://firefly:8080 (no /api/v1)
    firefly_token: EncryptedBlob = b""
    firefly_timezone: str = "Europe/Berlin"  # local date for matching bank bookings
    # Shop order numbers in bank text; separators vary ("-" or ".") between banks/importers.
    firefly_order_regex: str = r"\b(\d{3}|D01)[-.](\d{7})[-.](\d{7})\b"
    firefly_tag_prefix: str = "piq"  # tags written by PIQ: <prefix>:split, <prefix>:<shop>
    # Ask the configured LLM for a category when no rule matches. Off by default:
    # with a cloud provider, item titles and shop categories leave the server.
    firefly_llm_fallback: bool = False
    firefly_rematch_cron: str | None = None  # re-match orders whose bank booking arrived later
    # Post-import automation (description rules → re-run rule groups → split rules →
    # merge/rename by spelling or pattern), best shortly after the daily bank import. Empty = manual only.
    firefly_automation_cron: str | None = None
    firefly_automation_days: int = 14            # look-back window for every step
    # After description rules changed bookings, Firefly's rules run again on them:
    # "auto" = every active group whose actions can safely run twice, "selected" =
    # only firefly_rerun_groups, "off" = never.
    firefly_rerun_mode: str = "auto"
    firefly_rerun_groups: list[str] = []          # used with firefly_rerun_mode "selected"
    firefly_auto_merge: bool = False              # merge/rename spelling and pattern matches in the run
    # Firefly rule group holding one "counterparty → category" rule per category.
    # PIQ owns this group: it reads and rewrites its rules, nothing else.
    firefly_counterparty_group: str = "PIQ – counterparty categories"
    # Optional read-only JSON with the bank importer's status (last sync, consent
    # expiry), published by the ops side. PIQ only GETs and displays it.
    firefly_status_url: str = ""
    # "json": the URL serves the status document. "prometheus": the URL is a
    # Prometheus base URL; PIQ queries the <prefix>* metrics a textfile
    # collector exports (see docs/SETTINGS.md).
    firefly_status_source: str = "json"
    firefly_status_metric_prefix: str = "firefly_import_"

    @field_validator("discovery_amount_fields", mode="before")
    @classmethod
    def split_amount_fields(cls, v: object) -> object:
        """The settings form sends a multi select as one comma-separated string."""
        return [part for part in v.split(",") if part] if isinstance(v, str) else v

    @field_validator("discovery_amount_fields")
    @classmethod
    def drop_repeated_amount_fields(cls, v: list[int]) -> list[int]:
        return list(dict.fromkeys(v))

    @field_validator("audit_retention_days")
    @classmethod
    def validate_retention(cls, v: int) -> int:
        if v < 30:
            raise ValueError("audit_retention_days must be at least 30")
        return v

    @field_validator("poll_interval_seconds")
    @classmethod
    def validate_poll_interval(cls, v: int) -> int:
        if v < 1:
            raise ValueError("poll_interval_seconds must be at least 1")
        return v

    @field_validator("batch_size")
    @classmethod
    def validate_batch_size(cls, v: int) -> int:
        if v < 1:
            raise ValueError("batch_size must be at least 1")
        return v

    @field_validator("global_prompt_template")
    @classmethod
    def replace_old_default_prompt(cls, v: str) -> str:
        """An untouched default of an earlier release is stored with the settings; use today's (D-55)."""
        return DEFAULT_PROMPT_TEMPLATE if v in OLD_DEFAULT_PROMPT_TEMPLATES else v

    @field_validator("paperless_public_url", mode="before")
    @classmethod
    def coerce_public_url(cls, v: object) -> object:
        """Older UI builds send null for an empty field; treat it as unset."""
        return "" if v is None else v

    @field_validator("schedule_cron", "grooming_scan_cron", "firefly_rematch_cron", "firefly_automation_cron")
    @classmethod
    def validate_cron(cls, v: str | None) -> str | None:
        """Reject malformed cron expressions at save time. Empty/None disables
        the schedule (manual-only)."""
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        from croniter import croniter
        if not croniter.is_valid(v):
            raise ValueError(f"Invalid cron expression: {v!r}")
        return v

    @field_validator("firefly_url")
    @classmethod
    def validate_firefly_url(cls, v: str) -> str:
        v = (v or "").strip().rstrip("/")
        v = v.removesuffix("/api/v1")
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("firefly_url must start with http:// or https://")
        return v

    @field_validator("firefly_status_url")
    @classmethod
    def validate_firefly_status_url(cls, v: str | None) -> str:
        v = (v or "").strip()
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("firefly_status_url must start with http:// or https://")
        return v

    @field_validator("firefly_status_source")
    @classmethod
    def validate_firefly_status_source(cls, v: str | None) -> str:
        v = (v or "json").strip()
        if v not in ("json", "prometheus"):
            raise ValueError("firefly_status_source must be json or prometheus")
        return v

    @field_validator("firefly_status_metric_prefix")
    @classmethod
    def validate_firefly_status_metric_prefix(cls, v: str | None) -> str:
        v = (v or "").strip()
        if not re.fullmatch(r"[a-zA-Z_:][a-zA-Z0-9_:]{0,40}", v):
            raise ValueError("firefly_status_metric_prefix: a Prometheus metric name prefix (letters, digits, _ and :)")
        return v

    @field_validator("firefly_automation_days")
    @classmethod
    def validate_firefly_automation_days(cls, v: int) -> int:
        if not 1 <= v <= 400:
            raise ValueError("firefly_automation_days must be between 1 and 400")
        return v

    @field_validator("firefly_rerun_mode")
    @classmethod
    def validate_firefly_rerun_mode(cls, v: str | None) -> str:
        v = (v or "auto").strip()
        if v not in ("auto", "selected", "off"):
            raise ValueError("firefly_rerun_mode must be auto, selected or off")
        return v

    @field_validator("firefly_rerun_groups")
    @classmethod
    def validate_firefly_rerun_groups(cls, v: list[str] | None) -> list[str]:
        out = [" ".join(str(x).split()) for x in v or []]
        return [x for x in dict.fromkeys(out) if x][:20]

    @field_validator("firefly_counterparty_group")
    @classmethod
    def validate_firefly_counterparty_group(cls, v: str | None) -> str:
        v = (v or "").strip()
        if not 1 <= len(v) <= 100:
            raise ValueError("firefly_counterparty_group: 1–100 characters")
        return v

    @field_validator("firefly_timezone")
    @classmethod
    def validate_firefly_timezone(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        v = (v or "").strip() or "UTC"
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown time zone: {v!r}") from exc
        return v

    @field_validator("firefly_order_regex")
    @classmethod
    def validate_firefly_order_regex(cls, v: str) -> str:
        import re
        try:
            re.compile(v)
        except re.error as exc:
            raise ValueError(f"Invalid regular expression: {exc}") from exc
        return v

    @field_validator("firefly_tag_prefix")
    @classmethod
    def validate_firefly_tag_prefix(cls, v: str) -> str:
        import re
        v = (v or "").strip()
        if not re.fullmatch(r"[a-z0-9_-]{1,20}", v):
            raise ValueError("firefly_tag_prefix: 1–20 chars of a-z, 0-9, _ or -")
        return v

    @model_validator(mode="after")
    def validate_grooming_thresholds(self) -> PaperlessIQConfig:
        if self.grooming_add_threshold <= self.grooming_remove_threshold:
            raise ValueError(
                "grooming_add_threshold must be greater than grooming_remove_threshold "
                f"(got {self.grooming_add_threshold} ≤ {self.grooming_remove_threshold})"
            )
        return self

    @model_validator(mode="after")
    def validate_search_ef(self) -> PaperlessIQConfig:
        """The active backend's HNSW query candidate list (search_ef) must be
        large enough to serve the requested + overfetched results, or recall
        silently caps. Only the active backend's ef field is enforced."""
        needed = self.similar_docs_count * self.search_overfetch_multiplier
        if self.vector_store_backend == "local":
            ef, field = self.chroma_hnsw_search_ef, "chroma_hnsw_search_ef"
        elif self.vector_store_backend == "qdrant":
            ef, field = self.qdrant_hnsw_ef, "qdrant_hnsw_ef"
        else:
            return self  # bedrock_kb manages its own retrieval
        if ef < needed:
            raise ValueError(
                f"{field} ({ef}) must be ≥ similar_docs_count × overfetch "
                f"({self.similar_docs_count} × {self.search_overfetch_multiplier} = {needed})"
            )
        return self
