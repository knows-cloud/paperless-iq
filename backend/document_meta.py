"""The metadata a Paperless document brings into the vector store."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def document_meta(
    doc: Mapping[str, Any], maps: Mapping[str, Mapping[int, str]]
) -> dict[str, Any]:
    """``upsert()`` metadata for a Paperless document, IDs resolved to names.

    ``maps`` is ``PaperlessNGXClient.entity_maps()``. Unknown IDs are dropped.
    """
    tag_ids: list[int] = doc.get("tags") or []
    custom_fields: dict[str, Any] = {}
    for entry in doc.get("custom_fields") or []:
        field_id = entry.get("field")
        value = entry.get("value")
        name = maps["custom_fields"].get(field_id, "") if field_id is not None else ""
        if name and value is not None:
            custom_fields[name] = value
    tags = maps["tags"]
    return {
        "title": doc.get("title", ""),
        "tags": [tags[tid] for tid in tag_ids if tags.get(tid)],
        "tag_ids": tag_ids,
        "correspondent": maps["correspondents"].get(doc.get("correspondent") or 0, ""),
        "document_type": maps["document_types"].get(doc.get("document_type") or 0, ""),
        "custom_fields": custom_fields,
        "storage_path": maps["storage_paths"].get(doc.get("storage_path") or 0, ""),
        "created": doc.get("created"),
    }
