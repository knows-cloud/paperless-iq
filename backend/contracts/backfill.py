"""One-off scan that reads the existing contract documents into ``contract_documents``
and then proposes their values per contract (``proposals``).

Paperless is only read. What a run has read is committed per document, so the next run
continues where one stopped; only the run's state and counts live in memory.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Collection, Mapping
from datetime import date
from functools import partial
from http import HTTPStatus
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from backend.app_state import AppState
from backend.background import spawn
from backend.contracts import proposals, store
from backend.contracts.enrich import content_hash, read_document
from backend.models import PaperlessIQConfig
from backend.paperless_client import PaperlessNGXClient
from backend.provider_registry import (
    _llm_provider,  # pyright: ignore[reportPrivateUsage]  # the chat role, as the scheduler gets it
)

logger = logging.getLogger(__name__)

# This many in a row means the provider or Paperless is down.
_MAX_FAILURES_IN_A_ROW = 5

State = Literal["idle", "running", "done", "failed", "cancelled"]


class BackfillStatus(BaseModel):
    state: State = "idle"
    total: int = 0
    done: int = 0
    failed: int = 0
    pending: int = 0  # documents that still need an LLM call
    without_term: int = 0  # contracts whose documents state no term: no proposal


async def _listed(paperless: PaperlessNGXClient, types: Collection[int]) -> dict[int, str]:
    """``id → content hash`` of every contract-like document."""
    if not types:
        return {}  # an empty filter would list every document
    listed: dict[int, str] = {}
    params = {"document_type__id__in": ",".join(map(str, types)), "page_size": 100}
    async for page in paperless.document_pages(params):
        # Checked again: a Paperless that does not know the filter returns everything.
        listed |= {
            d["id"]: content_hash(d.get("content") or "") for d in page if d.get("document_type") in types
        }
    return listed


async def pending_count(paperless: PaperlessNGXClient, config: PaperlessIQConfig) -> int:
    """How many LLM calls a run started now would make."""
    listed = await _listed(paperless, config.contract_document_type_ids)
    known = await store.content_hashes()
    return sum(known.get(document_id) != digest for document_id, digest in listed.items())


async def _contract_document(
    paperless: PaperlessNGXClient, document_id: int, types: Collection[int]
) -> dict[str, Any] | None:
    """The document as it is now; None if it was deleted or is no longer contract-like."""
    try:
        document = await paperless.get_document(document_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == HTTPStatus.NOT_FOUND:
            return None
        raise
    return document if document.get("document_type") in types else None


class Backfill:
    """The one job slot of the scan."""

    def __init__(self, get_config: Callable[[], PaperlessIQConfig], deciding: asyncio.Lock) -> None:
        self._get_config = get_config
        self._deciding = deciding  # held by accept and reject; see proposals.generate
        self._task: asyncio.Task[None] | None = None
        self._cancel = False
        self.status = BackfillStatus()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, app: AppState, paperless: PaperlessNGXClient) -> None:
        """The caller checks ``running`` first."""
        self._cancel = False
        self.status = BackfillStatus(state="running")
        # Fixed for the run: a selection cleared meanwhile would make every stored result obsolete.
        types = frozenset(self._get_config().contract_document_type_ids)
        self._task = spawn(self._run(app, paperless, types))

    def cancel(self) -> None:
        """Stop after the current document."""
        self._cancel = True

    async def _run(self, app: AppState, paperless: PaperlessNGXClient, types: Collection[int]) -> None:
        try:
            self.status.state = await self._scan(app, paperless, types)
        except Exception as exc:
            store.log_failure(logger, "Contract backfill stopped", exc)
            self.status.state = "failed"

    async def _scan(self, app: AppState, paperless: PaperlessNGXClient, types: Collection[int]) -> State:
        listed = await _listed(paperless, types)
        known = await store.content_hashes()
        gone = known.keys() - listed.keys()
        needs_call = {document_id for document_id, digest in listed.items() if known.get(document_id) != digest}
        self.status.total, self.status.pending = len(listed), len(needs_call)
        definitions = {d["name"].casefold(): d for d in await paperless.list_custom_field_definitions()}

        failures = 0
        for document_id in [*sorted(gone), *sorted(listed)]:
            if self._stopped():
                return "cancelled"
            try:
                if document_id not in gone:
                    await self._read(app, paperless, document_id, types, definitions)
                # Asked again: an analysis may have saved a new document since the list was read.
                elif await _contract_document(paperless, document_id, types) is None:
                    await store.delete(document_id)
            except Exception as exc:
                store.log_failure(logger, f"Contract backfill failed for document {document_id}", exc)
                self.status.total += document_id in gone  # an old row counts only when it fails
                self.status.failed += 1
                failures += 1
                if failures == _MAX_FAILURES_IN_A_ROW:
                    return "failed"
            else:
                self.status.done += document_id not in gone
                failures = 0
            if document_id in needs_call:
                self.status.pending -= 1

        fetch = partial(_contract_document, paperless, types=types)
        outcome = await proposals.generate(
            definitions, fetch, today=date.today(), stopped=self._stopped, deciding=self._deciding
        )
        if outcome is None:
            return "cancelled"
        self.status.without_term, broken = outcome
        return "failed" if broken else "done"

    def _stopped(self) -> bool:
        # Switched off: the cancel route answers 404 then, so the run has to end by itself.
        return self._cancel or not self._get_config().contracts_enabled

    async def _read(
        self,
        app: AppState,
        paperless: PaperlessNGXClient,
        document_id: int,
        types: Collection[int],
        definitions: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Bring the row of one document up to date."""
        config = self._get_config()
        document = await _contract_document(paperless, document_id, types)
        if document is None:
            await store.delete(document_id)
            return
        digest = content_hash(document.get("content") or "")
        unchanged = await store.stored(document_id, text_hash=digest) is not None
        provider = _llm_provider(app.providers, config)
        read = partial(read_document, document, definitions, provider, config, date.today())  # pyright: ignore[reportArgumentType]  # start requires providers
        if unchanged:
            # Correspondent, date and number can change without a new text.
            await store.save(await read(), text_hash=digest)
        elif app.ollama_queue is None:
            await read()
        else:
            # One entry per document, so that new documents are analyzed in between.
            await app.ollama_queue.submit_background(read, label=f"Reading contract terms of doc {document_id}")
