"""The "Current metadata already on this document" prompt section."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from backend.models import PaperlessIQConfig


def current_metadata_section(
    doc_meta: Mapping[str, Any],
    config: PaperlessIQConfig,
    id_maps: Mapping[str, Mapping[int, str]],
    custom_field_defs: Sequence[Mapping[str, Any]],
) -> str:
    """What is assigned already, so the model can output the complete desired tag set."""
    tags_id_map, corrs_id_map, doctypes_id_map = (id_maps[k] for k in ("tag", "correspondent", "document_type"))
    current_tag_ids: list[int] = doc_meta.get("tags") or []
    inbox_tag_id = config.inbox_tag_id
    current_tag_names = [
        tags_id_map[tid]
        for tid in current_tag_ids
        if tid in tags_id_map and tid != inbox_tag_id
    ]
    current_corr_id: int | None = doc_meta.get("correspondent")
    current_corr = corrs_id_map.get(current_corr_id) if current_corr_id else None
    current_dt_id: int | None = doc_meta.get("document_type")
    current_dt = doctypes_id_map.get(current_dt_id) if current_dt_id else None

    current_lines = [
        f"  Tags: {', '.join(current_tag_names) if current_tag_names else 'none'}",
        f"  Correspondent: {current_corr or 'none'}",
        f"  Document type: {current_dt or 'none'}",
    ]

    cf_id_to_name = {cf["id"]: cf["name"] for cf in custom_field_defs}
    for cf_entry in (doc_meta.get("custom_fields") or []):
        field_id = cf_entry.get("field")
        value = cf_entry.get("value")
        name = cf_id_to_name.get(field_id)
        if name and value is not None and str(value).strip():
            current_lines.append(f"  {name}: {value}")

    allow_new_tags = (
        config.tag_creation_policy == "allow_new"
    )
    tag_policy_clause = (
        "Prefer tags from the provided lists above; only propose a brand-new tag "
        "(not in those lists) if they genuinely miss an important aspect of the "
        "document."
        if allow_new_tags else
        "Use ONLY tags from the provided lists above — do not invent new tags."
    )
    return (
        "Current metadata already on this document:\n"
        + "\n".join(current_lines)
        + "\n\n"
        "Output the COMPLETE desired 'tags' set: keep the current tags above that "
        "still apply and add any missing tags that are clearly relevant. "
        + tag_policy_clause
        + " Tags you omit will be removed."
    )
