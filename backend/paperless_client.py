"""The one client for the Paperless NGX REST API."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urljoin

import httpx

ENTITY_CACHE_TTL_SECONDS = 60.0
_MAPPED_ENTITIES = ("tags", "correspondents", "document_types", "storage_paths")


def next_page_url(current_url: str, data: Any) -> str | None:
    """Return the absolute URL of the next page, or ``None`` on the last page.

    Paperless-ngx returns an absolute ``next`` URL, but other implementations of
    its API (e.g. SeedDMS) return only a path or query string. Relative values
    are resolved against the URL of the page just fetched; absolute ones are
    returned unchanged.
    """
    nxt = data.get("next") if isinstance(data, dict) else None
    if not nxt or not isinstance(nxt, str):
        return None
    return urljoin(current_url, nxt)


class PaperlessNGXClient:
    """Async client for the Paperless NGX REST API.

    Holds one connection pool for its whole life: create it once and ``aclose()``
    it on shutdown. Non-2xx responses raise ``httpx.HTTPStatusError``.
    """

    def __init__(
        self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Token {token}"}
        self._http = httpx.AsyncClient(headers=self._headers, timeout=30, transport=transport)
        self._entity_cache: tuple[float, dict[str, dict[int, str]]] | None = None
        self._writes = 0

    @property
    def base_url(self) -> str:
        """The Paperless URL without a trailing slash."""
        return self._base_url

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_document(self, document_id: int) -> dict[str, Any]:
        """Fetch a document's metadata, including its OCR text in ``content``."""
        resp = await self._http.get(f"{self._base_url}/api/documents/{document_id}/")
        resp.raise_for_status()
        return resp.json()

    async def get_document_ocr_text(self, document_id: int) -> str:
        """Fetch the OCR-extracted text for a document."""
        return (await self.get_document(document_id)).get("content", "") or ""

    async def get_document_bytes(self, document_id: int) -> bytes:
        """Download the original document file bytes."""
        resp = await self._http.get(
            f"{self._base_url}/api/documents/{document_id}/download/", timeout=60
        )
        resp.raise_for_status()
        return resp.content

    async def patch_document(
        self, document_id: int, patch: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Write document fields and return the updated document."""
        try:
            resp = await self._http.patch(
                f"{self._base_url}/api/documents/{document_id}/", json=dict(patch)
            )
        finally:
            # Also on a timeout: Paperless may have applied the write.
            self._writes += 1
            self._entity_cache = None
        resp.raise_for_status()
        return resp.json()

    async def list_all(self, entity: str, fields: Sequence[str] = ()) -> list[dict[str, Any]]:
        """Fetch every item of ``/api/<entity>/`` across all pages.

        Each item carries ``id``, ``name`` and the requested extra ``fields``
        (empty string where Paperless omits one). ``entity`` goes into the URL
        path, so it must never come from user input.
        """
        items: list[dict[str, Any]] = []
        url: str | None = f"{self._base_url}/api/{entity}/?page_size=100"
        while url:
            resp = await self._http.get(url)
            resp.raise_for_status()
            data = resp.json()
            for item in data.get("results", []):
                entry = {"id": item["id"], "name": item.get("name", "")}
                for field in fields:
                    entry[field] = item.get(field, "")
                items.append(entry)
            url = next_page_url(url, data)
        return items

    async def entity_maps(self) -> Mapping[str, Mapping[int, str]]:
        """``id → name`` for tags, correspondents, document types and storage paths.

        Cached for ``ENTITY_CACHE_TTL_SECONDS`` and dropped on writes through this
        client. Writes made elsewhere show up only after the TTL.
        """
        now = time.monotonic()
        if self._entity_cache and now < self._entity_cache[0]:
            return self._entity_cache[1]
        writes = self._writes
        results = await asyncio.gather(
            *(self.list_entities_with_map(entity) for entity in _MAPPED_ENTITIES)
        )
        maps = {entity: id_map for entity, (_, id_map) in zip(_MAPPED_ENTITIES, results, strict=True)}
        if writes == self._writes:  # a write during the read makes it stale
            self._entity_cache = (now + ENTITY_CACHE_TTL_SECONDS, maps)
        return maps

    async def list_entities(self, entity_type: str) -> list[str]:
        """
        Fetch all existing entity names from Paperless NGX (uncached).

        entity_type must be one of: "tags", "correspondents", "document_types",
        "storage_paths".

        Validates: Requirements 2.6, 2.8
        """
        names, _ = await self.list_entities_with_map(entity_type)
        return names

    async def list_entities_with_map(
        self, entity_type: str
    ) -> tuple[list[str], dict[int, str]]:
        """
        Like ``list_entities``, but returns ``(names, id_to_name)`` so callers can
        resolve integer IDs from document metadata without a second round-trip.

        Validates: Requirements 2.6, 2.8
        """
        id_to_name = {
            item["id"]: item["name"]
            for item in await self.list_all(entity_type)
            if item["name"]
        }
        return list(id_to_name.values()), id_to_name

    async def list_custom_field_definitions(self) -> list[dict[str, Any]]:
        """
        Fetch all custom field definitions from Paperless NGX.

        Returns a list of dicts with ``id``, ``name``, ``data_type`` and
        ``extra_data`` per field.

        Validates: Requirements 12.4
        """
        fields = await self.list_all("custom_fields", ("data_type", "extra_data"))
        for field in fields:
            field["extra_data"] = field["extra_data"] or {}
        return fields
