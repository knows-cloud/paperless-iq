# ruff: noqa
"""Names vulture reports although they have to stay (D-39). Never imported.

Entries match by name anywhere in backend/, so keep the list short. Route handlers,
validators and Alembic are covered by ``[tool.vulture]`` in pyproject.toml.
"""

# --- False positives -----------------------------------------------------------------

# AppState tasks: the shutdown loop in main.py reads them with getattr() by name.
_.scheduler_task
_.grooming_scan_task
_.firefly_rematch_task
_.firefly_merge_task
_.session_expiry_task
_.audit_cleanup_task
_.embed_health_monitor_task
_.daily_reembed_task
_.content_drift_task

# ORM columns.
_.embed_dim
_.first_seen_at
_.account_name
_.written_at  # contract_field_writes: kept for tracing a write
_.last_analyzed_at  # document_tracking: read by migration 016 and for tracing
_.last_analysis_error  # document_tracking: kept for diagnosing a failed analysis

# ResolvedFilters: kept for the Discovery list mode; until then only tests read them.
_.unmatched
_.entities_unavailable

# Dataclass field filled from the vector payload; tests read it.
_.tag_ids_json

# backend/amounts: built for the Discovery sums (D-77); until then only tests call them.
_.document_amount
_.sum_by_currency

# Setting that only the frontend reads.
_.vision_max_pages_warning
# Fields of the GET /api/contracts/setup reply that only the frontend reads.
_.expected_types
_.missing_options
_.tag_name
# Likewise of the backfill and proposals replies.
_.without_term
_.correspondent_name
_.document_titles

# --- Not called by backend/ ------------------------------------------------------------
# Real findings, kept until someone decides to wire them up or remove them.

# Only tests call these.
_.record_changes  # AuditLogService
_.normkey  # firefly/aliases.py
_.line_total  # firefly OrderItem
_.reindex_all  # VectorStore protocol and its three stores
_.update_config  # RateLimiter

# translation.py as a whole: only tests use TranslationService.
_.TranslationService
_.load_cache
_.retranslate
_.get_string
_.get_prompt
_.strings

# Look like missing calls rather than leftovers.
_.submit_background  # nothing queues background work, so OllamaQueue never pauses any
_.resume_background
