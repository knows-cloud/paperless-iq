"""When auto-apply must leave a suggestion in the queue (D-73, D-76)."""

from __future__ import annotations

import json
from typing import Literal

from backend.contracts.fields import REVIEW_TAG
from backend.llm_output import NOTED_FIELDS
from backend.models import MetadataSuggestion

_EMPTY: tuple[object, ...] = (None, "", [])


class MustWaitError(ValueError):
    """An automated approval that stopped before writing; the suggestion stays pending."""


def _not_rated_high(suggestion: MetadataSuggestion) -> list[str]:
    """The fields with a value whose rating is missing or below ``high``."""
    ratings: dict[str, str] = json.loads(suggestion.confidence_json or "{}")
    values = {name: getattr(suggestion, name) for name in NOTED_FIELDS}
    values |= {f"cf:{name}": value for name, value in suggestion.custom_fields.items()}
    return [name for name, value in values.items() if value not in _EMPTY and ratings.get(name) != "high"]


def reason_to_wait(suggestion: MetadataSuggestion, scope: Literal["confident", "all"]) -> str | None:
    """Why a person has to decide this suggestion, or None if it may be applied.

    The reason is logged, so it names fields and never their values.
    """
    # The contracts module adds REVIEW_TAG itself: alone, it would replace every tag of the document.
    if all(tag.casefold() == REVIEW_TAG.casefold() for tag in suggestion.tags):
        return "it has no tags of its own"
    if suggestion.extracted_content:
        return "it carries transcribed document text"
    if scope == "confident" and (doubtful := _not_rated_high(suggestion)):
        return f"not rated high: {', '.join(doubtful)}"
    return None


def without_empty_custom_fields(suggestion: MetadataSuggestion) -> MetadataSuggestion:
    """The suggestion without the custom fields that have no value."""
    filled = {name: value for name, value in suggestion.custom_fields.items() if value not in _EMPTY}
    return suggestion.model_copy(update={"custom_fields": filled})
