"""Amazon Bedrock Knowledge Base vector store."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from backend.models import SearchResult
from backend.vectors.base import _deeplink  # pyright: ignore[reportPrivateUsage]  # package-internal

logger = logging.getLogger(__name__)


class BedrockKnowledgeBaseStore:
    """Amazon Bedrock Knowledge Base vector store.

    Delegates embedding storage and retrieval to a managed Bedrock
    Knowledge Base. Uses boto3 for API calls.
    """

    def __init__(self, knowledge_base_id: str, region_name: str = "us-east-1") -> None:
        import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no stubs
        self._kb_id = knowledge_base_id
        self._region = region_name
        self._client: Any = boto3.client("bedrock-agent-runtime", region_name=region_name)  # pyright: ignore[reportUnknownMemberType]  # no stubs
        self._agent_client: Any = boto3.client("bedrock-agent", region_name=region_name)  # pyright: ignore[reportUnknownMemberType]  # no stubs

    async def upsert(self, doc_id: int, text: str, metadata: dict[str, Any]) -> None:
        logger.warning("BedrockKnowledgeBaseStore.upsert() is a no-op; use data source sync for document %d.", doc_id)

    async def delete(self, doc_id: int) -> None:
        logger.warning("BedrockKnowledgeBaseStore.delete() is a no-op; use data source sync for document %d.", doc_id)

    async def query(self, text: str, top_n: int) -> list[SearchResult]:
        loop = asyncio.get_running_loop()
        def _retrieve() -> dict[str, Any]:
            return self._client.retrieve(
                knowledgeBaseId=self._kb_id,
                retrievalQuery={"text": text},
                retrievalConfiguration={"vectorSearchConfiguration": {"numberOfResults": top_n}},
            )
        try:
            response = await loop.run_in_executor(None, _retrieve)
        except Exception as exc:
            logger.error("Bedrock KB query failed: %s", exc)
            raise
        results: list[SearchResult] = []
        for item in response.get("retrievalResults", []):
            content = item.get("content", {}).get("text", "")
            score = item.get("score", 0.0)
            metadata_attrs = item.get("metadata", {})
            doc_id = int(metadata_attrs.get("document_id", 0))
            location = item.get("location", {})
            uri = location.get("s3Location", {}).get("uri", "")
            results.append(SearchResult(
                document_id=doc_id, document_title=metadata_attrs.get("title", ""),
                passage=content, score=score,
                deeplink_url=_deeplink(doc_id) if doc_id else uri,
            ))
        return results[:top_n]

    async def reindex_all(self, documents: list[dict[str, Any]]) -> None:
        loop = asyncio.get_running_loop()
        def _start_sync() -> None:
            ds_response = self._agent_client.list_data_sources(knowledgeBaseId=self._kb_id)
            for ds in ds_response.get("dataSourceSummaries", []):
                ds_id = ds["dataSourceId"]
                self._agent_client.start_ingestion_job(knowledgeBaseId=self._kb_id, dataSourceId=ds_id)
                logger.info("Started Bedrock KB ingestion job for data source %s.", ds_id)
        try:
            await loop.run_in_executor(None, _start_sync)
        except Exception as exc:
            logger.error("Bedrock KB reindex failed: %s", exc)
            raise
