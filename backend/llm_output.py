"""The shape of the LLM's answer: what is asked for and how it becomes a suggestion."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from backend.models import MetadataSuggestion, iso_date

# Fallback suffix used when native structured output is unavailable (e.g. old Ollama, custom models).
# When output_schema is passed to the provider, this suffix is omitted.
SYSTEM_SUFFIX = """
Return ONLY a JSON object with these keys (omit keys you cannot determine):
{
  "title": "<string>",
  "tags": ["<string>", ...],
  "correspondent": "<string or null>",
  "document_type": "<string or null>",
  "storage_path": "<string or null>",
  "created": "<date of the document as YYYY-MM-DD, or null>",
  "custom_fields": {"<field_name>": "<value>", ...}
}
The "tags" list must be the COMPLETE desired set — include every tag you want on the document,
both existing ones to keep and new ones to add. Current tags you omit will be removed.
Do not include any explanation or markdown — only the raw JSON object.
"""

def build_output_schema(
    include_content: bool = False,
    custom_field_defs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a JSON Schema for the LLM output, used with native structured output APIs.

    Nullable string fields use anyOf so providers that support it (Anthropic, OpenAI,
    Ollama) return proper null values.  Custom fields are enumerated from
    ``custom_field_defs`` so the schema stays Bedrock-compatible
    (``additionalProperties: false`` required on all objects).
    """
    cf_properties: dict[str, Any] = {}
    if custom_field_defs:
        for cf in custom_field_defs:
            field_name = cf["name"]
            data_type = cf.get("data_type", "")

            if data_type == "select":
                options = (cf.get("extra_data") or {}).get("select_options", [])

                option_labels = [
                    option["label"]
                    for option in options
                    if option.get("label")
                ]

                cf_properties[field_name] = {
                    "type": ["string", "null"],
                    "description": (
                        "Select field. The value MUST be one of the registered "
                        "option labels, or null when no value is selected."
                    ),
                }

                if option_labels:
                    cf_properties[field_name]["enum"] = [*option_labels, None]
            else:
                cf_properties[field_name] = {
                    "type": ["string", "null"],
                    "description": data_type,
                }

    properties: dict[str, Any] = {
        "title": {"type": "string", "description": "Descriptive document title"},
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Complete desired tag set — include every tag to keep plus new ones",
        },
        "correspondent": {"type": "string", "description": "Correspondent name, or omit if unknown"},
        "document_type": {"type": "string", "description": "Document type name, or omit if unknown"},
        "storage_path": {"type": "string", "description": "Storage path, or omit if unknown"},
        "created": {
            "type": "string",
            "description": "Date the document was issued, as YYYY-MM-DD, or omit if unknown",
        },
        "custom_fields": {
            "type": "object",
            "properties": cf_properties,
            "additionalProperties": False,
            "description": "Custom field values keyed by field name",
        },
    }

    if include_content:
        properties["content"] = {
            "type": "string",
            "description": "Full text extracted from the document images",
        }

    return {
        "type": "object",
        "properties": properties,
        "required": ["title", "tags"],
        "additionalProperties": False,
    }


def build_suggestion(  # noqa: PLR0913, PLR0917 - one argument per provenance column
    document_id: int,
    parsed: dict[str, Any],
    llm_provider: str,
    llm_model: str,
    analysis_mode: str,
    prompt_used: str,
    raw_llm_response: str,
) -> MetadataSuggestion:
    """Construct a MetadataSuggestion from parsed LLM output."""
    return MetadataSuggestion(
        id=uuid4(),
        document_id=document_id,
        status="pending",
        created_at=datetime.now(UTC),
        title=parsed.get("title") or None,
        tags=parsed.get("tags") or [],
        correspondent=parsed.get("correspondent") or None,
        document_type=parsed.get("document_type") or None,
        storage_path=parsed.get("storage_path") or None,
        custom_fields=parsed.get("custom_fields") or {},
        created=iso_date(parsed.get("created")),
        llm_provider=llm_provider,
        llm_model=llm_model,
        analysis_mode=analysis_mode,  # type: ignore[arg-type]
        prompt_used=prompt_used,
        raw_llm_response=raw_llm_response,
    )
