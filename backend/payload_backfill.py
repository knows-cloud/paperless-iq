"""One-off job: add ``storage_path`` / ``created`` to chunks indexed without them."""

from __future__ import annotations

import logging

from backend.document_meta import document_meta
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import VectorStore
from backend.vectors.base import location_date_meta

logger = logging.getLogger(__name__)


async def backfill_payload(pc: PaperlessNGXClient, vs: VectorStore) -> None:
    """Write the current Paperless values into every indexed document, without
    re-embedding. Safe to run again."""
    counts, _ = await vs.get_indexed_chunk_counts()
    if not counts:  # Qdrant reports an unreachable server as empty
        logger.warning("Payload backfill: nothing indexed or vector store unreachable; nothing done.")
        return
    maps = await pc.entity_maps(refresh=True)
    updated = failed = 0
    logger.info("Payload backfill: %d indexed document(s).", len(counts))
    async for docs in pc.document_pages({"page_size": 100}, timeout=60):
        for doc in docs:
            doc_id: int = doc["id"]
            if doc_id not in counts:
                continue
            fields = location_date_meta(document_meta(doc, maps))
            if doc.get("storage_path") and not fields["storage_path"]:
                del fields["storage_path"]  # name unknown: keep what is stored
            try:
                await vs.set_document_payload(doc_id, fields)
                updated += 1
            except Exception:
                failed += 1
                logger.warning("Payload backfill failed for document %d.", doc_id, exc_info=True)
        logger.info("Payload backfill: %d/%d document(s) updated.", updated, len(counts))
    logger.info(
        "Payload backfill complete: %d updated, %d failed, %d not found in Paperless.",
        updated, failed, len(counts) - updated - failed,
    )
