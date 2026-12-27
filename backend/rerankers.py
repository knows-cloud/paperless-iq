"""Rerankers for the shared vector-search query path.

A reranker re-scores ``(query, passage)`` pairs after the vector store returns
its first-pass candidates — the largest single quality lever for retrieval.
Ships disabled (``config.rerank_enabled=False``). When enabled,
``config.rerank_method`` selects the implementation:

- ``"llm"``   — listwise prompt to the already-configured chat provider.
                Reuses the LLM credentials; no new deps.
- ``"local"`` — in-process cross-encoder via ``sentence-transformers``. This is
                an **optional** dependency (``paperless-iq[rerank-local]``) and is
                imported lazily on first use; the first run downloads the model
                weights (progress logged by ``huggingface_hub``).
- ``"api"``   — AWS Bedrock Rerank using the configured Bedrock credentials.
- ``"cohere_api"`` — any HTTP endpoint speaking the Cohere rerank format:
                Cohere itself, Jina, vLLM and Infinity all share it.
- ``"tei"``   — Hugging Face Text Embeddings Inference, which speaks a
                *different* shape and so needs its own adapter.

The two HTTP methods take their endpoint and key from ``rerank_base_url`` /
``rerank_api_key``, falling back to the LLM section when empty (D-27).

All implementations return scores normalised to ``[0, 1]`` in input order and
degrade gracefully: on any failure they return neutral scores (preserving the
vector-search order) rather than raising into the request path. The one
exception is the local method's missing-dependency error, which surfaces a
clear, actionable message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
from typing import Any

from backend.models import PaperlessIQConfig
from backend.protocols import LLMProvider, Reranker

logger = logging.getLogger(__name__)


def _sigmoid(x: float) -> float:
    """Map a cross-encoder logit to (0, 1)."""
    try:
        return 1.0 / (1.0 + math.exp(-x))
    except OverflowError:
        return 0.0 if x < 0 else 1.0


class LLMReranker:
    """Listwise reranking via the configured chat provider (reuses LLM creds)."""

    # Cap passage length sent to the LLM to bound token cost; fits a default-size chunk plus its header.
    _MAX_PASSAGE_CHARS = 1500

    def __init__(self, provider: LLMProvider) -> None:
        self._provider = provider

    async def rerank(self, query: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        numbered = "\n".join(
            f"[{i}] {p[: self._MAX_PASSAGE_CHARS]}" for i, p in enumerate(passages)
        )
        prompt = (
            "Rate how well each passage answers the query, from 0 (irrelevant) to "
            "10 (directly answers it). Respond with JSON only: "
            '{"scores": [<one integer per passage, in the same order>]}.\n\n'
            f"Query: {query}\n\nPassages:\n{numbered}"
        )
        schema = {
            "type": "object",
            "properties": {"scores": {"type": "array", "items": {"type": "number"}}},
            "required": ["scores"],
        }
        try:
            raw = await self._provider.complete(prompt, max_tokens=512, output_schema=schema)
            data = json.loads(raw)
            scores = [float(s) for s in data.get("scores", [])]
        except Exception:
            logger.warning("LLM reranker failed; preserving vector order.", exc_info=True)
            return [0.5] * len(passages)
        # Align length defensively, then squash 0..10 into [0, 1].
        if len(scores) != len(passages):
            scores = (scores + [0.0] * len(passages))[: len(passages)]
        return [max(0.0, min(1.0, s / 10.0)) for s in scores]


class LocalCrossEncoderReranker:
    """In-process cross-encoder via sentence-transformers (optional dependency).

    The heavy import (``sentence_transformers`` → ``torch``) and the model load
    happen lazily on first ``rerank`` call, so merely selecting — but not
    enabling — this method costs nothing.

    A single instance is shared by every caller (discovery + the automation
    suggestion loop). Two locks keep that safe and fast on CPU:

    - ``_load_lock`` ensures the ~GB model is built exactly once. Without it,
      concurrent first-calls each construct their own ``CrossEncoder`` (each
      re-downloading the weights), multiplying memory and CPU.
    - ``_predict_lock`` serialises inference. The model saturates every core on
      its own; running predicts in parallel oversubscribes the CPU and makes
      each one crawl, so callers queue rather than thrash.
    """

    def __init__(self, model_name: str) -> None:
        self._model_name = model_name
        self._model: Any = None
        self._load_lock = threading.Lock()
        self._predict_lock = threading.Lock()

    def _ensure_model(self) -> None:
        if self._model is not None:
            return
        with self._load_lock:
            if self._model is not None:  # another thread loaded it while we waited
                return
            try:
                from sentence_transformers import CrossEncoder  # pyright: ignore[reportMissingImports]  # optional extra rerank-local
            except ImportError as exc:  # pragma: no cover - exercised via build_reranker
                raise RuntimeError(
                    "The 'local' reranker needs optional dependencies. Install them with "
                    "`pip install 'paperless-iq[rerank-local]'` (adds sentence-transformers "
                    "and torch), or choose the 'llm' / 'api' rerank method instead."
                ) from exc
            logger.info(
                "Loading local reranker '%s' — first run downloads the model weights "
                "(progress is logged by huggingface_hub).",
                self._model_name,
            )
            self._model = CrossEncoder(self._model_name)
            logger.info("Local reranker '%s' ready.", self._model_name)

    async def rerank(self, query: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        loop = asyncio.get_running_loop()

        def _predict() -> list[float]:
            self._ensure_model()
            pairs = [[query, p] for p in passages]
            # Serialise inference: one predict already uses every core, so
            # concurrent calls would only thrash the CPU and starve each other.
            with self._predict_lock:
                scores = self._model.predict(pairs, show_progress_bar=False)
            return [float(s) for s in scores]

        try:
            raw = await loop.run_in_executor(None, _predict)
        except RuntimeError:
            raise  # missing-dependency message must surface
        except Exception:
            logger.warning("Local reranker failed; preserving vector order.", exc_info=True)
            return [0.5] * len(passages)
        return [_sigmoid(s) for s in raw]


class BedrockReranker:
    """AWS Bedrock Rerank using the configured Bedrock provider's credentials."""

    def __init__(self, provider: Any, model: str) -> None:
        self._provider = provider  # BedrockProvider — supplies client + region
        self._model = model

    def _model_arn(self) -> str:
        if self._model.startswith("arn:"):
            return self._model
        region = self._provider.region
        return f"arn:aws:bedrock:{region}::foundation-model/{self._model}"

    async def rerank(self, query: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        loop = asyncio.get_running_loop()

        def _call() -> dict:
            client = self._provider.rerank_client()
            return client.rerank(
                queries=[{"type": "TEXT", "textQuery": {"text": query}}],
                sources=[
                    {
                        "type": "INLINE",
                        "inlineDocumentSource": {
                            "type": "TEXT",
                            "textDocument": {"text": p},
                        },
                    }
                    for p in passages
                ],
                rerankingConfiguration={
                    "type": "BEDROCK_RERANKING_MODEL",
                    "bedrockRerankingConfiguration": {
                        "numberOfResults": len(passages),
                        "modelConfiguration": {"modelArn": self._model_arn()},
                    },
                },
            )

        try:
            resp = await loop.run_in_executor(None, _call)
        except Exception:
            logger.warning("Bedrock reranker failed; preserving vector order.", exc_info=True)
            return [0.5] * len(passages)

        # Bedrock returns {index, relevanceScore} (0..1) per input document.
        scores = [0.0] * len(passages)
        for item in resp.get("results", []):
            idx = item.get("index")
            if isinstance(idx, int) and 0 <= idx < len(passages):
                scores[idx] = float(item.get("relevanceScore", 0.0))
        return scores


class _BaseHTTPReranker:
    """Shared plumbing for the two HTTP rerank wire formats.

    Subclasses supply the request body and pull scores out of the response;
    everything else — timeouts, auth, index mapping, clamping and the neutral
    fallback — lives here.
    """

    _TIMEOUT_SECONDS = 30.0
    # Passages per request; None sends all at once.
    _BATCH_SIZE: int | None = None

    def __init__(self, base_url: str, model: str, api_key: str = "") -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key

    # --- subclass hooks -------------------------------------------------
    def _endpoint(self) -> str:
        raise NotImplementedError

    def _payload(self, query: str, passages: list[str]) -> dict[str, Any]:
        raise NotImplementedError

    def _extract(self, data: Any) -> list[tuple[int, float]]:
        """Return (index, score) pairs from a decoded response body."""
        raise NotImplementedError

    # --- shared ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def health_check(self) -> bool:
        """Probe the endpoint with a one-passage rerank.

        Uses the real request path rather than a bare GET, so a reachable host
        serving a different API still reports as down — which is the failure
        users actually hit when pointing at the wrong rerank flavour.
        """
        try:
            import httpx

            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"{self._base_url}{self._endpoint()}",
                    json=self._payload("ping", ["ping"]),
                    headers=self._headers(),
                )
            return resp.is_success
        except Exception:
            return False

    async def rerank(self, query: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        try:
            import httpx

            size = self._BATCH_SIZE or len(passages)
            pairs: list[tuple[int, float]] = []
            async with httpx.AsyncClient(timeout=self._TIMEOUT_SECONDS) as client:
                for start in range(0, len(passages), size):
                    resp = await client.post(
                        f"{self._base_url}{self._endpoint()}",
                        json=self._payload(query, passages[start : start + size]),
                        headers=self._headers(),
                    )
                    resp.raise_for_status()
                    pairs += [(start + idx, score) for idx, score in self._extract(resp.json())]
        except Exception:
            logger.warning(
                "%s failed; preserving vector order.", type(self).__name__, exc_info=True
            )
            return [0.5] * len(passages)

        # Responses come back sorted by relevance, but the Reranker protocol
        # requires scores in *input* order — map back through the index.
        scores = [0.0] * len(passages)
        for idx, score in pairs:
            if 0 <= idx < len(passages):
                scores[idx] = max(0.0, min(1.0, score))
        return scores


class HTTPReranker(_BaseHTTPReranker):
    """Cohere-style rerank API — also spoken by Jina, vLLM and Infinity.

    ``POST {base_url}/v1/rerank`` with ``{model, query, documents, top_n}``,
    answering ``{"results": [{"index": int, "relevance_score": float}]}``.
    """

    def __init__(
        self, base_url: str, model: str, api_key: str = "", path: str = "/v1/rerank"
    ) -> None:
        super().__init__(base_url, model, api_key)
        self._path = path

    def _endpoint(self) -> str:
        return self._path

    def _payload(self, query: str, passages: list[str]) -> dict[str, Any]:
        return {
            "model": self._model,
            "query": query,
            "documents": passages,
            # Ask for every passage back: a truncated response would leave the
            # missing ones scored 0.0 and sink them below genuinely bad hits.
            "top_n": len(passages),
            "return_documents": False,
        }

    def _extract(self, data: Any) -> list[tuple[int, float]]:
        out: list[tuple[int, float]] = []
        for item in data.get("results", []):
            idx = item.get("index")
            if isinstance(idx, int):
                score = item.get("relevance_score", item.get("score", 0.0))
                out.append((idx, float(score)))
        return out


class TEIReranker(_BaseHTTPReranker):
    """Hugging Face Text Embeddings Inference rerank API.

    TEI is *not* Cohere-compatible despite often being described as such:
    ``POST {base_url}/rerank`` takes ``{query, texts, raw_scores}`` and answers
    with a bare array of ``{index, score}`` — no model field, no wrapper object.
    ``raw_scores`` stays false so scores arrive already in [0, 1].
    """

    _BATCH_SIZE = 32  # TEI's default ``--max-client-batch-size``; more is rejected


    def _endpoint(self) -> str:
        return "/rerank"

    def _payload(self, query: str, passages: list[str]) -> dict[str, Any]:
        return {"query": query, "texts": passages, "raw_scores": False}

    def _extract(self, data: Any) -> list[tuple[int, float]]:
        out: list[tuple[int, float]] = []
        for item in data if isinstance(data, list) else []:
            idx = item.get("index")
            if isinstance(idx, int):
                out.append((idx, float(item.get("score", 0.0))))
        return out


def _rerank_base_url(config: PaperlessIQConfig) -> str:
    """The rerank endpoint, inheriting the OpenAI base URL when empty (D-27)."""
    own = (config.rerank_base_url or "").strip()
    if own:
        return own
    if config.llm_provider == "openai":
        return (config.openai_base_url or "").strip()
    return ""


def _rerank_api_key(config: PaperlessIQConfig) -> str:
    """The rerank API key, inheriting the chat key when empty (D-27).

    Inheritance is deliberately narrow: it applies only when the rerank role
    has *not* named an endpoint of its own, so the key can only ever travel to
    the same host the chat provider already talks to. A rerank URL pointing
    somewhere else must bring its own key — silently forwarding the user's
    OpenAI key to an arbitrary third-party endpoint would be a credential leak.

    An empty key is valid: self-hosted vLLM and TEI usually need no auth.
    """
    raw = config.rerank_api_key
    if raw:
        return raw.decode("latin-1") if isinstance(raw, bytes) else str(raw)
    own_url = (config.rerank_base_url or "").strip()
    if not own_url and config.llm_provider == "openai":
        creds = config.llm_credentials
        if creds:
            return creds.decode("latin-1") if isinstance(creds, bytes) else str(creds)
    return ""


def _rerank_provider(providers: Any, config: PaperlessIQConfig) -> Any | None:
    """Resolve the provider backing the rerank role.

    Accepts a ``ProviderRegistry`` (role accessor) or a bare name-keyed dict.
    """
    if not providers:
        return None
    for_rerank = getattr(providers, "for_rerank", None)
    if for_rerank is not None:
        return for_rerank()
    return providers.get(config.llm_provider)


def build_reranker(config: PaperlessIQConfig, providers: Any) -> Reranker | None:
    """Construct the configured reranker, or None when reranking is disabled
    or cannot be satisfied. Never raises — a failure disables reranking."""
    if not config.rerank_enabled:
        return None

    method = config.rerank_method
    try:
        if method == "llm":
            provider = _rerank_provider(providers, config)
            if provider is None:
                logger.warning(
                    "Rerank method 'llm' selected but provider '%s' is unavailable; "
                    "reranking disabled.", config.llm_provider,
                )
                return None
            return LLMReranker(provider)

        if method == "local":
            # Construction is cheap (torch is imported lazily on first rerank).
            return LocalCrossEncoderReranker(config.rerank_model)

        if method == "api":
            provider = providers.get("bedrock") if providers else None
            if config.llm_provider == "bedrock" and provider is not None:
                return BedrockReranker(provider, config.rerank_model)
            logger.warning(
                "Rerank method 'api' currently requires Bedrock as the LLM provider; "
                "reranking disabled."
            )
            return None

        if method in ("cohere_api", "tei"):
            base_url = _rerank_base_url(config)
            if not base_url:
                logger.warning(
                    "Rerank method '%s' needs a rerank endpoint. Set one under "
                    "Settings → AI Provider, or configure an OpenAI-compatible base "
                    "URL to inherit. Reranking disabled.", method,
                )
                return None
            api_key = _rerank_api_key(config)
            cls = HTTPReranker if method == "cohere_api" else TEIReranker
            return cls(base_url, config.rerank_model, api_key)
    except Exception:
        logger.warning("Failed to build reranker (method=%s); reranking disabled.", method, exc_info=True)
        return None

    logger.warning("Unknown rerank_method '%s'; reranking disabled.", method)
    return None
