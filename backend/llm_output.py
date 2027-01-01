"""The shape of the LLM's answer: what is asked for and how it becomes a suggestion."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from backend.models import MetadataSuggestion, iso_date

logger = logging.getLogger(__name__)

# Part of every analysis prompt: Ollama does not show the schema to the model.
NOTES_INSTRUCTION = """
Also return "field_notes": one entry for every field you filled, as
{"field": "<key>", "confidence": "high" | "medium" | "low", "evidence": "<quote>"}.
Keys are title, tags, correspondent, document_type, storage_path, created and cf:<custom field name>.
"tags" gets one entry for the whole list, rated by its least certain tag.
Use "high" only if the document states the value plainly and "low" if you are guessing.
The evidence is a few words copied exactly from the document content, never translated or
rephrased; use "" if no passage supports the value.
"""

_NOTED_FIELDS = ("title", "tags", "correspondent", "document_type", "storage_path", "created")
_CONFIDENCE_LEVELS = ("high", "medium", "low")
MAX_QUOTE_CHARS = 200


class AnalysisError(Exception):
    """An analysis that must not become a suggestion.

    The message is shown to users: it never contains the LLM reply or document text.
    """


def select_option_labels(definition: Mapping[str, Any]) -> list[str]:
    """The option labels of a select field definition, in the order of Paperless."""
    options: list[dict[str, Any]] = (definition.get("extra_data") or {}).get("select_options", [])
    return [option["label"] for option in options if option.get("label")]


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
                option_labels = select_option_labels(cf)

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

    # One list instead of an object per field: Anthropic caps optional parameters per schema.
    # Last and optional, so it is written after the values it judges (D-53).
    noted = [*_NOTED_FIELDS, *(f"cf:{name}" for name in cf_properties)]
    properties["field_notes"] = {
        "type": "array",
        "description": "Confidence and supporting quote for every field you filled",
        "items": {
            "type": "object",
            "properties": {
                "field": {"type": "string", "enum": noted},
                "confidence": {"type": "string", "enum": list(_CONFIDENCE_LEVELS)},
                "evidence": {
                    "type": "string",
                    "description": "Short verbatim quote from the document content, or empty",
                },
            },
            "required": ["field", "confidence", "evidence"],
            "additionalProperties": False,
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


def parse_llm_response(raw: str, *, structured_output_attempted: bool = False) -> dict[str, Any]:
    """Extract a JSON object from the LLM response.

    When ``structured_output_attempted`` is True and strict json.loads fails,
    logs a warning — structured output should have guaranteed valid JSON.
    Falls back to regex extraction in all cases.
    """
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    if structured_output_attempted:
        logger.warning(
            "Structured output was requested but LLM response is not valid JSON — "
            "falling back to regex extraction. Response: %.200s", raw,
        )

    # Try to extract a JSON object from within markdown code fences or prose
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass

    logger.warning("Could not parse LLM response as JSON; returning empty suggestion.")
    return {}


_DATE_FIELD_NAMES = ("created", "date / created")


def keep_existing_custom_fields(parsed: object, definitions: list[dict[str, Any]]) -> Any:
    """Drop the custom fields Paperless does not have and spell the others as it does.

    A dropped "created" or "Date / Created" with a valid date becomes the document date,
    unrated, unless the reply already has a valid one. A reply or ``custom_fields`` of the
    wrong type passes through for D-73 to judge.
    """
    if not isinstance(parsed, dict) or not isinstance(custom := parsed.get("custom_fields"), dict):
        return parsed
    names = {cf["name"] for cf in definitions}
    folded = {name.strip().casefold(): name for name in names}

    def spelling(name: str) -> str | None:
        return name if name in names else folded.get(name.strip().casefold())

    kept: dict[str, Any] = {}
    date = None
    for name, value in custom.items():
        if (existing := spelling(name)) is not None:
            # Of two spellings of one field, an empty value must not clear the other one.
            if value not in (None, "") or existing not in kept:
                kept[existing] = value
            continue
        if name.strip().casefold() in _DATE_FIELD_NAMES:
            date = iso_date(value) or date
        logger.warning("Dropping custom field %r: Paperless has no field of that name.", name)

    rescued = date if not iso_date(parsed.get("created")) else None
    cleaned = parsed | {"custom_fields": kept}
    if rescued:
        cleaned["created"] = rescued
    if isinstance(notes := parsed.get("field_notes"), list):
        renamed: list[object] = []
        for note in notes:
            field = note.get("field") if isinstance(note, dict) else None
            if rescued and field == "created":
                continue  # it rated the value that was replaced
            if isinstance(field, str) and field.startswith("cf:") and (existing := spelling(field[3:])):
                note = note | {"field": f"cf:{existing}"}  # noqa: PLW2901 - the note as stored
            renamed.append(note)
        cleaned["field_notes"] = renamed
    return cleaned


def require_usable_reply(parsed: object) -> None:
    """Raise AnalysisError unless the parsed reply is an object with a value for some field.

    An empty tag list next to another value is fine; auto-apply decides about it (D-73).
    """
    if not isinstance(parsed, dict) or not parsed:
        raise AnalysisError("The model's reply is not a usable JSON object.")
    custom = parsed.get("custom_fields")
    has_custom = isinstance(custom, dict) and any(value not in (None, "") for value in custom.values())
    if not has_custom and not any(parsed.get(name) for name in _NOTED_FIELDS):
        raise AnalysisError("The model's reply has no value for any field.")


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
    try:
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
    except ValidationError:
        # The validation error quotes the reply, so it is not chained.
        raise AnalysisError("The model's reply has a field of the wrong type.") from None


def comparable(text: str) -> str:
    """The form in which a quote is looked up: NFKC, case folded, single spaces."""
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


def add_field_notes(suggestion: MetadataSuggestion, parsed: dict[str, Any], content: str) -> MetadataSuggestion:
    """Attach confidence and evidence to the fields that still have a value (D-53).

    A quote is kept only if it occurs in ``content``, ignoring whitespace, case and Unicode
    compatibility variants (NFKC). Of several notes for one field, the lowest confidence and
    the first such quote count.
    """
    notes = parsed.get("field_notes")
    if not isinstance(notes, list):
        return suggestion
    values: dict[str, Any] = {name: getattr(suggestion, name) for name in _NOTED_FIELDS}
    values |= {f"cf:{name}": value for name, value in suggestion.custom_fields.items()}
    text = comparable(content)
    confidence: dict[str, str] = {}
    evidence: dict[str, str] = {}
    for note in notes:
        if not isinstance(note, dict):
            continue
        field = note.get("field")
        if not isinstance(field, str) or values.get(field) in (None, "", []):
            continue
        level = str(note.get("confidence")).strip().lower()
        if level in _CONFIDENCE_LEVELS:
            # A field can be noted twice (one note per tag): the least certain one counts.
            confidence[field] = max(confidence.get(field, level), level, key=_CONFIDENCE_LEVELS.index)
        quote = note.get("evidence")
        if isinstance(quote, str) and (needle := comparable(quote)) and needle in text:
            evidence.setdefault(field, " ".join(quote.split())[:MAX_QUOTE_CHARS])
    return suggestion.model_copy(update={
        "confidence_json": json.dumps(confidence, ensure_ascii=False) if confidence else None,
        "evidence_json": json.dumps(evidence, ensure_ascii=False) if evidence else None,
    })
