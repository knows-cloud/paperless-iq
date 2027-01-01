"""Inbox monitor and automation scheduler for Paperless IQ.

InboxMonitor polls Paperless NGX for documents bearing the configured
Inbox_Tag and submits the documents that are due for analysis.

Scheduler runs batch analysis at a configured cron interval.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Coroutine
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.analysis_state import Submit, analyze_document, due_documents

logger = logging.getLogger(__name__)


class _InboxConsumer:
    """Dependencies shared by the poller and the batch scheduler."""

    def __init__(
        self,
        session: AsyncSession,
        fetch_inbox_docs: Callable[[], Coroutine[Any, Any, list[int]]],
        submit_for_analysis: Submit,
    ) -> None:
        self._session = session
        self._fetch_inbox_docs = fetch_inbox_docs
        self._submit = submit_for_analysis


class InboxMonitor(_InboxConsumer):
    """Polls Paperless NGX for inbox-tagged documents.

    ``analysis_state`` decides which of them are due and records the outcome.
    """

    async def poll(self) -> list[int]:
        """Poll for inbox documents and submit the new ones and the due retries.

        Returns:
            List of document IDs that were submitted.
        """
        inbox_doc_ids = await self._fetch_inbox_docs()
        if not inbox_doc_ids:
            return []

        submitted: list[int] = []
        for doc_id in await due_documents(self._session, inbox_doc_ids, include_seen=False):
            if await analyze_document(self._session, doc_id, self._submit, include_seen=False):
                submitted.append(doc_id)
        return submitted


class Scheduler(_InboxConsumer):
    """Batch analysis scheduler.

    Submits all due inbox documents in batches of the configured batch_size.
    """

    def __init__(
        self,
        session: AsyncSession,
        fetch_inbox_docs: Callable[[], Coroutine[Any, Any, list[int]]],
        submit_for_analysis: Submit,
        batch_size: int = 10,
    ) -> None:
        super().__init__(session, fetch_inbox_docs, submit_for_analysis)
        self._batch_size = batch_size

    async def run_batch(self) -> list[list[int]]:
        """Run a scheduled batch analysis.

        Returns:
            List of batches, where each batch is a list of document IDs processed.
        """
        inbox_doc_ids = await self._fetch_inbox_docs()
        if not inbox_doc_ids:
            return []

        due = await due_documents(self._session, inbox_doc_ids, include_seen=True)
        if not due:
            logger.info("Scheduled run: no documents to analyze.")
            return []

        batches: list[list[int]] = []
        num_batches = math.ceil(len(due) / self._batch_size)

        for i in range(num_batches):
            batch = [
                doc_id
                for doc_id in due[i * self._batch_size : (i + 1) * self._batch_size]
                if await analyze_document(self._session, doc_id, self._submit, include_seen=True)
            ]
            batches.append(batch)
            logger.info(
                "Scheduled batch %d/%d: processed %d documents.",
                i + 1, num_batches, len(batch),
            )

        logger.info(
            "Scheduled run complete: %d documents in %d batches.",
            sum(len(batch) for batch in batches), num_batches,
        )
        return batches
