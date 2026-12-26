"""Similar documents as ranked examples and vote counts in the analysis prompt (D-47)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from backend.vectors import SimilarDocument

# Titles and long-text custom fields of other documents must not flood the prompt.
# Never applied to entity names: the model could propose a cut name as a new one.
_MAX_VALUE_CHARS = 120


def _one_line(value: object) -> str:
    return " ".join(str(value).split())


def _ranked(values: Iterable[str]) -> list[tuple[str, int]]:
    """``(value, votes)``, most votes first; ties keep the order of the best document."""
    return Counter(v for v in values if v).most_common()


def _votes(documents: Sequence[SimilarDocument]) -> dict[str, list[tuple[str, int]]]:
    return {
        "Correspondent": _ranked(d.correspondent for d in documents),
        "Document type": _ranked(d.document_type for d in documents),
        # One vote per document; not a set, whose order changes between runs.
        "Tag": _ranked(tag for d in documents for tag in dict.fromkeys(d.tags)),
        "Storage path": _ranked(d.storage_path for d in documents),
    }


def entity_shortlists(
    documents: Sequence[SimilarDocument],
    fallback_tags: Sequence[str],
    fallback_correspondents: Sequence[str],
    fallback_document_types: Sequence[str],
) -> tuple[list[str], list[str], list[str]]:
    """Tags, correspondents and document types of ``documents`` by votes, then the fallbacks."""
    votes = _votes(documents)
    tags, correspondents, document_types = (
        list(dict.fromkeys([*(name for name, _ in votes[kind]), *fallback]))
        for kind, fallback in (
            ("Tag", fallback_tags),
            ("Correspondent", fallback_correspondents),
            ("Document type", fallback_document_types),
        )
    )
    return tags, correspondents, document_types


def _custom_values(fields: Mapping[str, Any], definitions: Mapping[str, Mapping[str, Any]]) -> list[str]:
    parts: list[str] = []
    for name, stored in fields.items():
        value = stored
        definition = definitions.get(name)
        # Document links are IDs, which say nothing to the model.
        if definition is None or definition["data_type"] == "documentlink":
            continue
        if definition["data_type"] == "select":
            # Paperless stores the option ID; the model has to answer with the label.
            options: list[dict[str, Any]] = (definition.get("extra_data") or {}).get("select_options", [])
            # No dict lookup: a stale index entry can hold a list, which is unhashable.
            value = next((o.get("label") for o in options if o.get("id") == stored), stored)
        if value is not None and str(value).strip():
            parts.append(f"{name}: {_one_line(value)[:_MAX_VALUE_CHARS]}")
    return parts


def similar_examples_block(
    documents: Sequence[SimilarDocument], custom_field_defs: Sequence[Mapping[str, Any]]
) -> str:
    """The prompt section for ``documents`` (best first, not empty)."""
    definitions = {d["name"]: d for d in custom_field_defs}
    heading = (
        "Most similar curated documents (most similar first). Follow their title style and "
        "filing where this document matches:"
    )
    lines = [heading]
    for number, doc in enumerate(documents, start=1):
        labelled = (
            ("title", doc.title[:_MAX_VALUE_CHARS]),
            ("correspondent", doc.correspondent),
            ("document type", doc.document_type),
            ("tags", ", ".join(doc.tags)),
            ("storage path", doc.storage_path),
            ("date", doc.created),
        )
        parts = [f"{label}: {_one_line(value)}" for label, value in labelled if value]
        lines.append(f"{number}. " + " | ".join(parts + _custom_values(doc.custom_fields, definitions)))
    lines.append("Votes among these documents:")
    lines += [
        f"  {kind} {_one_line(name)}: {count} of {len(documents)}"
        for kind, ranked in _votes(documents).items()
        for name, count in ranked
    ]
    return "\n".join(lines)
