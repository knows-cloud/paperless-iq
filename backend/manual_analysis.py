"""Manual analysis service for Paperless IQ.

Provides single-document analysis with optional provider/model/mode overrides,
and document listing with tag filter support.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from backend.analyzer import DocumentAnalyzer
from backend.models import MetadataSuggestion, PaperlessIQConfig, VisionAnalysisResult
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import LLMProvider

logger = logging.getLogger(__name__)

# Takes the suggestion and the analyzed text (None: the document's text in Paperless).
Enricher = Callable[[MetadataSuggestion, str | None], Awaitable[MetadataSuggestion]]


class ManualAnalysisService:
    """Handles manual (on-demand) document analysis with optional overrides.

    Overrides apply to a single run only and do not modify the global config.
    """

    def __init__(
        self,
        config: PaperlessIQConfig,
        providers: dict[str, LLMProvider],
        paperless_client: PaperlessNGXClient,
        vector_store: Any | None = None,
        enricher: Enricher | None = None,
    ) -> None:
        self._config = config
        self._providers = providers
        self._paperless = paperless_client
        self._vector_store = vector_store
        self._enricher = enricher

    async def analyze(
        self,
        document_id: int,
        provider_override: str | None = None,
        model_override: str | None = None,
    ) -> MetadataSuggestion:
        """Run analysis for a single document with optional overrides.

        Overrides are used for this run only. The global config is not modified.
        """
        # Build a temporary config with overrides applied
        overrides: dict[str, Any] = {}
        if provider_override is not None:
            overrides["llm_provider"] = provider_override
        if model_override is not None:
            overrides["llm_model"] = model_override

        run_config = self._config.model_copy(update=overrides) if overrides else self._config

        # Resolve the provider for this run
        provider_name = run_config.llm_provider
        provider = self._providers.get(provider_name)
        if provider is None:
            raise ValueError(f"Provider '{provider_name}' is not configured.")

        analyzer = DocumentAnalyzer(
            provider=provider,
            paperless_client=self._paperless,
            config=run_config,
            provider_name=provider_name,
            context_window_chars=run_config.context_window_chars,
            vector_store=self._vector_store,
        )

        suggestion = await analyzer.analyze(document_id)
        if self._enricher is not None:
            suggestion = await self._enricher(suggestion, None)

        return suggestion

    async def analyze_vision(
        self,
        document_id: int,
        include_content: bool = False,
        max_pages: int | None = None,
    ) -> VisionAnalysisResult:
        """Run vision-based analysis for a single document.

        Downloads and renders the document pages as images and sends them to the LLM.
        """
        provider_name = self._config.llm_provider
        provider = self._providers.get(provider_name)
        if provider is None:
            raise ValueError(f"Provider '{provider_name}' is not configured.")

        analyzer = DocumentAnalyzer(
            provider=provider,
            paperless_client=self._paperless,
            config=self._config,
            provider_name=provider_name,
            context_window_chars=self._config.context_window_chars,
            vector_store=self._vector_store,
        )

        if self._enricher is None:
            return await analyzer.analyze_vision(
                document_id=document_id, include_content=include_content, max_pages=max_pages
            )

        # The enricher reads the transcript, so ask for it even if the caller does not want it.
        result = await analyzer.analyze_vision(
            document_id=document_id, include_content=True, max_pages=max_pages
        )
        suggestion = await self._enricher(result.suggestion, result.extracted_content or "")
        dropped: dict[str, Any] = (
            {} if include_content else {"extracted_content": None, "original_ocr_content": None}
        )
        suggestion = suggestion.model_copy(update=dropped)
        return result.model_copy(update={"suggestion": suggestion, **dropped})


