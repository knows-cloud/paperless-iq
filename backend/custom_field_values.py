"""Convert custom field names and values into the Paperless NGX patch format.

Also owns the entity name → ID cache, which the approval queue shares.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from backend.paperless_client import PaperlessNGXClient

logger = logging.getLogger(__name__)

# Simple TTL cache for entity name→ID lookups (avoids re-fetching on every approve)
entity_cache: dict[str, tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 60.0  # seconds


# A new custom field of such a name would take the value meant for the built-in field.
_BUILT_IN_NAMES = frozenset({
    "title", "tags", "correspondent", "document type", "storage path", "created", "date / created", "content",
})


def _definitions_key(pc: PaperlessNGXClient) -> str:
    return f"{pc.base_url}:custom_fields_defs"


def forget_definitions(pc: PaperlessNGXClient) -> None:
    """Make the next resolve read the field definitions from Paperless again."""
    entity_cache.pop(_definitions_key(pc), None)


def _format_custom_field_value(value: Any, data_type: str) -> Any:  # noqa: PLR0911 - moved unchanged
    """Format a custom field value to match Paperless NGX expectations.

    - monetary: must be a string like "EUR123.45" or "123.45" (2 decimal places)
    - integer: must be an int
    - float: must be a float
    - boolean: must be a bool
    - date: must be a string in YYYY-MM-DD format
    - string/url: passed as-is
    """
    if value is None:
        return value

    if data_type == "monetary":
        try:
            num = float(str(value).replace(",", ".").strip())
            return f"{num:.2f}"
        except (ValueError, TypeError):
            return str(value)

    if data_type == "integer":
        try:
            return int(float(str(value)))
        except (ValueError, TypeError):
            return value

    if data_type == "float":
        try:
            return float(str(value))
        except (ValueError, TypeError):
            return value

    if data_type == "boolean":
        if isinstance(value, bool):
            return value
        return str(value).lower() in ("true", "1", "yes", "on")

    return value


async def merge_with_document_fields(
    pc: PaperlessNGXClient,
    document_id: int,
    custom_fields: dict[str, Any],
    create_missing: bool = False,
    sent: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """``custom_fields`` ({name: value}) laid over the document's custom fields, by field ID.

    Paperless treats ``custom_fields`` in a PATCH as the complete list and deletes the
    others, so every write has to send this. Empty if no name resolves to a field.

    The document is read first: if that fails, ``ValueError`` is raised before any missing
    field definition is created.
    """
    try:
        document = await pc.get_document(document_id)
        current = {entry["field"]: entry["value"] for entry in document["custom_fields"]}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.error("Could not read the custom fields of document %d: %r", document_id, exc)
        raise ValueError(
            f"Could not read document {document_id} from Paperless NGX; it was not updated."
        ) from exc
    updates = await resolve_custom_fields(pc, custom_fields, create_missing, sent)
    if not updates:
        return []
    values = current | {entry["field"]: entry["value"] for entry in updates}
    return [{"field": field, "value": value} for field, value in values.items()]


async def resolve_custom_fields(  # noqa: C901, PLR0912 - moved unchanged from approval_queue
    pc: PaperlessNGXClient,
    custom_fields: dict[str, Any],
    create_missing: bool = False,
    sent: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Convert a {name: value} dict to Paperless NGX [{field: id, value: val}] format.

    When create_missing is True, creates custom field definitions that don't exist yet.
    New fields are created as 'string' type by default, never with the name of a built-in field.

    ``sent`` receives ``{name: value}`` for every name in the result (``None``: sent as
    null); a skipped name is not in it.
    """
    cache_key = _definitions_key(pc)
    now = time.monotonic()
    cached = entity_cache.get(cache_key)
    if cached and (now - cached[0]) < CACHE_TTL:
        name_to_info = cached[1]
    else:
        name_to_info: dict[str, dict[str, Any]] = {}
        try:
            async for page in pc.entity_pages("custom_fields"):
                for item in page:
                    name_to_info[item.get("name", "").lower()] = {
                        "id": item["id"],
                        "data_type": item.get("data_type", "string"),
                        "extra_data": item.get("extra_data") or {},
                    }
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Paperless returned %d for the custom field list.",
                exc.response.status_code,
            )
        entity_cache[cache_key] = (now, name_to_info)

    result: list[dict[str, Any]] = []
    for name, value in custom_fields.items():
        info = name_to_info.get(name.lower())
        if info is not None:
            data_type = info["data_type"]

            # Empty value is treated as null.
            if value is None or (
                isinstance(value, str) and not value.strip()
            ):
                value = None  # noqa: PLW2901 - moved unchanged

            # Select fields use the human-readable option label.
            # Convert the label to the corresponding Paperless NGX option ID.
            elif data_type == "select":
                options = (
                    (info.get("extra_data") or {})
                    .get("select_options", [])
                )

                selected_id: str | None = None
                normalized_value = str(value).strip()

                # First, resolve an explicit option ID.
                for option in options:
                    option_id = option.get("id")
                    if (
                        option_id is not None
                        and str(option_id) == normalized_value
                    ):
                        selected_id = str(option_id)
                        break

                # If no ID matched, resolve by option label.
                if selected_id is None:
                    normalized_label = normalized_value.lower()
                    for option in options:
                        option_id = option.get("id")
                        option_label = option.get("label")

                        if (
                            option_id is not None
                            and option_label is not None
                            and str(option_label).strip().lower()
                            == normalized_label
                        ):
                            selected_id = str(option_id)
                            break

                if selected_id is None:  # noqa: SIM108 - moved unchanged
                    value = None  # noqa: PLW2901 - moved unchanged
                else:
                    value = selected_id  # noqa: PLW2901 - moved unchanged
            else:
                value = _format_custom_field_value(value, data_type)  # noqa: PLW2901 - moved unchanged

            result.append({
                "field": info["id"],
                "value": value,
            })
            if sent is not None:
                sent[name] = value

        elif create_missing and name.strip().casefold().replace("_", " ") not in _BUILT_IN_NAMES:
            try:
                created = await pc.create_entity(
                    "custom_fields", {"name": name, "data_type": "string"}
                )
                new_id = created.get("id")
                if new_id:
                    result.append({
                        "field": new_id,
                        "value": value,
                    })
                    if sent is not None:
                        sent[name] = value
                    logger.info(
                        "Created custom field %r with ID %d",
                        name,
                        new_id,
                    )
            except Exception:
                logger.warning(
                    "Failed to create custom field %r",
                    name,
                    exc_info=True,
                )
        else:
            logger.warning(
                "Could not resolve custom field %r to an ID; skipping.",
                name,
            )
    return result
