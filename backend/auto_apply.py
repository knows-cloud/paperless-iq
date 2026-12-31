"""When auto-apply must leave a suggestion in the queue (D-73)."""

from __future__ import annotations

from backend.contracts.fields import REVIEW_TAG
from backend.models import MetadataSuggestion


class MustWaitError(ValueError):
    """An automated approval that stopped before writing; the suggestion stays pending."""


def reason_to_wait(suggestion: MetadataSuggestion) -> str | None:
    """Why a person has to decide this suggestion, or None if it may be applied."""
    # The contracts module adds REVIEW_TAG itself: alone, it would replace every tag of the document.
    if all(tag.casefold() == REVIEW_TAG.casefold() for tag in suggestion.tags):
        return "it has no tags of its own"
    return None
