"""The one client for the Paperless NGX REST API."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, cast
from urllib.parse import urljoin

import httpx

logger = logging.getLogger(__name__)

ENTITY_CACHE_TTL_SECONDS = 60.0
_MAPPED_ENTITIES = (
    "tags", "correspondents", "document_types", "storage_paths", "custom_fields",
)


def next_page_url(current_url: str, data: Any) -> str | None:
    """Return the absolute URL of the next page, or ``None`` on the last page.

    Paperless-ngx returns an absolute ``next`` URL, but other implementations of
    its API (e.g. SeedDMS) return only a path or query string. Relative values
    are resolved against the URL of the page just fetched; absolute ones are
    returned unchanged.
    """
    nxt: Any = cast(dict[str, Any], data).get("next") if isinstance(data, dict) else None
    if not nxt or not isinstance(nxt, str):
        return None
    return urljoin(current_url, nxt)


async def request_token(base_url: str, username: str, password: str) -> httpx.Response:
    """POST a user's credentials to ``/api/token/``. The caller judges the status."""
    async with httpx.AsyncClient(timeout=10) as client:
        return await client.post(
            f"{base_url.rstrip('/')}/api/token/",
            json={"username": username, "password": password},
        )


async def find_users_as(base_url: str, user_token: str, username: str) -> httpx.Response:
    """GET ``/api/users/`` with a user's own token, never the service token.

    Paperless answers 403 to non-admins. The caller judges the status.
    """
    async with httpx.AsyncClient(timeout=5) as client:
        return await client.get(
            f"{base_url.rstrip('/')}/api/users/",
            params={"username": username},
            headers={"Authorization": f"Token {user_token}"},
        )


class PaperlessNGXClient:
    """Async client for the Paperless NGX REST API, using the service token.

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

    async def get_document_preview(self, document_id: int) -> tuple[bytes, str]:
        """Return a document's preview file and its content type."""
        resp = await self._http.get(
            f"{self._base_url}/api/documents/{document_id}/preview/", timeout=60
        )
        resp.raise_for_status()
        return resp.content, resp.headers.get("content-type", "application/octet-stream")

    async def get_documents_page(
        self, params: Mapping[str, Any], *, timeout: float = 30
    ) -> dict[str, Any]:
        """Return one raw page of ``/api/documents/``; ``params`` are its filters."""
        resp = await self._http.get(
            f"{self._base_url}/api/documents/", params=dict(params), timeout=timeout
        )
        resp.raise_for_status()
        return resp.json()

    async def count_documents(
        self, params: Mapping[str, Any] | None = None, *, timeout: float = 30
    ) -> int:
        """Return how many documents match ``params``."""
        page = await self.get_documents_page({"page_size": 1, **(params or {})}, timeout=timeout)
        return page.get("count", 0)

    def document_pages(
        self, params: Mapping[str, Any], *, timeout: float = 30
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Yield the documents matching ``params``, one page at a time."""
        return self._pages("documents", params, timeout)

    def user_pages(self) -> AsyncIterator[list[dict[str, Any]]]:
        """Yield the Paperless users, one page at a time."""
        return self._pages("users", {"page_size": 200}, 10)

    def entity_pages(self, entity: str) -> AsyncIterator[list[dict[str, Any]]]:
        """Yield the raw items of ``/api/<entity>/``, one page at a time.

        For callers that keep the pages already read when a later one fails;
        others use ``list_all``. ``entity`` must never come from user input.
        """
        return self._pages(entity, {"page_size": 100}, 30)

    async def _pages(
        self, entity: str, params: Mapping[str, Any], timeout: float
    ) -> AsyncIterator[list[dict[str, Any]]]:
        url: str | None = f"{self._base_url}/api/{entity}/"
        query: dict[str, Any] | None = dict(params)
        while url:
            resp = await self._http.get(url, params=query, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            yield data.get("results", [])
            url = next_page_url(url, data)
            query = None  # the next URL already carries the filters

    async def ping(self) -> httpx.Response:
        """GET the API root, following redirects. The caller judges the status."""
        return await self._http.get(
            f"{self._base_url}/api/", timeout=15, follow_redirects=True
        )

    async def list_workflows(self) -> list[dict[str, Any]]:
        """Return the first 100 workflows."""
        resp = await self._http.get(
            f"{self._base_url}/api/workflows/?page_size=100", timeout=15
        )
        resp.raise_for_status()
        return resp.json().get("results", [])

    async def save_workflow(
        self, workflow: Mapping[str, Any], workflow_id: int | None = None
    ) -> dict[str, Any]:
        """Create a workflow, or replace the one with ``workflow_id``."""
        url = f"{self._base_url}/api/workflows/"
        if workflow_id is None:
            resp = await self._http.post(url, json=dict(workflow), timeout=15)
        else:
            resp = await self._http.put(
                f"{url}{workflow_id}/", json=dict(workflow), timeout=15
            )
        resp.raise_for_status()
        return resp.json()

    async def patch_document(
        self, document_id: int, patch: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Write document fields and return the updated document."""
        try:
            resp = await self._http.patch(
                f"{self._base_url}/api/documents/{document_id}/", json=dict(patch)
            )
        finally:
            self._drop_entity_cache()
        resp.raise_for_status()
        return resp.json()

    async def bulk_edit_documents(
        self, document_ids: Sequence[int], method: str, parameters: Mapping[str, Any]
    ) -> None:
        """Apply one ``/api/documents/bulk_edit/`` method to many documents."""
        try:
            resp = await self._http.post(
                f"{self._base_url}/api/documents/bulk_edit/",
                json={
                    "documents": list(document_ids),
                    "method": method,
                    "parameters": dict(parameters),
                },
                timeout=60,
            )
        finally:
            self._drop_entity_cache()
        resp.raise_for_status()

    async def create_entity(self, entity: str, data: Mapping[str, Any]) -> dict[str, Any]:
        """Create an item of ``/api/<entity>/``. ``entity`` must never come from user input."""
        try:
            resp = await self._http.post(f"{self._base_url}/api/{entity}/", json=dict(data))
        finally:
            self._drop_entity_cache()
        resp.raise_for_status()
        return resp.json()

    async def delete_entity(self, entity: str, entity_id: int) -> None:
        """Delete an item of ``/api/<entity>/``. ``entity`` must never come from user input."""
        try:
            resp = await self._http.delete(f"{self._base_url}/api/{entity}/{entity_id}/")
        finally:
            self._drop_entity_cache()
        resp.raise_for_status()

    def _drop_entity_cache(self) -> None:
        # Callers run this in ``finally``: after a timeout Paperless may still have written.
        self._writes += 1
        self._entity_cache = None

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

    async def entity_maps(self, *, refresh: bool = False) -> Mapping[str, Mapping[int, str]]:
        """``id → name`` for tags, correspondents, document types, storage paths
        and custom fields.

        Cached for ``ENTITY_CACHE_TTL_SECONDS`` and dropped on writes through this
        client; ``refresh`` skips the cache. Writes made elsewhere show up only
        after the TTL. A list that Paperless refuses is returned empty.
        """
        now = time.monotonic()
        if not refresh and self._entity_cache and now < self._entity_cache[0]:
            return self._entity_cache[1]
        writes = self._writes
        results = await asyncio.gather(*(self._id_map(entity) for entity in _MAPPED_ENTITIES))
        maps = {entity: ids for entity, (ids, _) in zip(_MAPPED_ENTITIES, results, strict=True)}
        # A write during the read makes it stale.
        if writes == self._writes and all(cacheable for _, cacheable in results):
            self._entity_cache = (now + ENTITY_CACHE_TTL_SECONDS, maps)
        return maps

    async def entity_maps_for(
        self, document: Mapping[str, Any]
    ) -> Mapping[str, Mapping[int, str]]:
        """``entity_maps()``, reloaded if ``document`` uses an ID they do not know.

        Covers entities created since the maps were cached.
        """
        maps = await self.entity_maps()
        custom: list[dict[str, Any]] = document.get("custom_fields") or []
        used: dict[str, list[Any]] = {
            "tags": document.get("tags") or [],
            "correspondents": [document.get("correspondent")],
            "document_types": [document.get("document_type")],
            "storage_paths": [document.get("storage_path")],
            "custom_fields": [f.get("field") for f in custom],
        }
        if any(i is not None and i not in maps[kind] for kind, ids in used.items() for i in ids):
            return await self.entity_maps(refresh=True)
        return maps

    async def _id_map(self, entity: str) -> tuple[dict[int, str], bool]:
        """One entity's ``id → name`` map, and whether it may be cached."""
        try:
            _, id_to_name = await self.list_entities_with_map(entity)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            logger.warning("Paperless returned %d for the %s list.", code, entity)
            return {}, code < 500  # 4xx (no permission) stays; 5xx is transient
        return id_to_name, True

    async def list_entities(self, entity_type: str) -> list[str]:
        """
        Fetch all existing entity names from Paperless NGX (uncached).

        entity_type must be one of: "tags", "correspondents", "document_types",
        "storage_paths".
        """
        names, _ = await self.list_entities_with_map(entity_type)
        return names

    async def list_entities_with_map(
        self, entity_type: str
    ) -> tuple[list[str], dict[int, str]]:
        """
        Like ``list_entities``, but returns ``(names, id_to_name)`` so callers can
        resolve integer IDs from document metadata without a second round-trip.

        Both are ordered by ``document_count``, most used first; ties keep the
        order Paperless returned.
        """
        items = await self.list_all(entity_type, ("document_count",))
        items.sort(key=lambda item: item["document_count"] or 0, reverse=True)
        id_to_name = {item["id"]: item["name"] for item in items if item["name"]}
        return list(id_to_name.values()), id_to_name

    async def list_custom_field_definitions(self) -> list[dict[str, Any]]:
        """
        Fetch all custom field definitions from Paperless NGX.

        Returns a list of dicts with ``id``, ``name``, ``data_type`` and
        ``extra_data`` per field.
        """
        fields = await self.list_all("custom_fields", ("data_type", "extra_data"))
        for field in fields:
            field["extra_data"] = field["extra_data"] or {}
        return fields
