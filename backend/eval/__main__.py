"""CLI of the evaluation harness. It uses the settings, providers and index of the installation."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx

from backend.eval import contracts, suggestions
from backend.eval.cases import CASES_FILE, load_cases
from backend.eval.retrieval import format_table, run_cases, summarize
from backend.keystore import get_machine_key
from backend.protocols import LLMProvider, VectorStore
from backend.provider_registry import (
    _resolve_embed_provider,  # pyright: ignore[reportPrivateUsage]  # same as the app's startup
    build_providers,
)
from backend.settings_service import _settings_svc  # pyright: ignore[reportPrivateUsage]  # same as the app's startup
from backend.vector_factory import make_vector_store

# Settings that change the numbers; stored with each result. No URLs or credentials.
_RECORDED_SETTINGS = {
    "llm_provider",
    "llm_model",
    "utility_model",
    "embed_provider",
    "embedding_model",
    "vector_store_backend",
    "qdrant_hybrid_search",
    "qdrant_sparse_language",
    "chunk_strategy",
    "chunk_size",
    "chunk_overlap",
    "search_min_score",
    "search_overfetch_multiplier",
    "rerank_enabled",
    "rerank_method",
    "rerank_model",
    "rerank_top_k",
    "discovery_context_tokens",
    "discovery_question_analysis",
    "target_language",
    "discovery_system_prompt",
}
_SUGGESTION_SETTINGS = {
    "llm_provider",
    "llm_model",
    "embed_provider",
    "embedding_model",
    "vector_store_backend",
    "qdrant_hybrid_search",
    "qdrant_sparse_language",
    "chunk_strategy",
    "chunk_size",
    "chunk_overlap",
    "search_overfetch_multiplier",
    "grooming_enabled",
    "smart_entity_selection",
    "similar_docs_count",
    "similar_docs_min_score",
    "frequency_fallback_count",
    "context_window_chars",
    "target_language",
    "global_prompt_template",
    "field_descriptions",
    "tag_creation_policy",
    "correspondent_creation_policy",
    "doctype_creation_policy",
    "storage_path_creation_policy",
}
_CONTRACT_SETTINGS = {"llm_provider", "llm_model", "context_window_chars"}


async def build_stack() -> tuple[VectorStore, LLMProvider, LLMProvider]:
    """Vector store, chat and utility provider as configured in the settings database."""
    await _settings_svc.load_from_db()
    config = _settings_svc.config
    providers = build_providers(config, get_machine_key())
    embed_provider = _resolve_embed_provider(config, providers)
    if embed_provider is None:
        raise ValueError("No embedding provider is configured.")
    vector_store = make_vector_store(config, embed_provider, config.embed_concurrency, providers)
    if vector_store is None:
        raise ValueError("No vector store is configured.")
    return vector_store, providers.for_llm(), providers.for_utility()


async def run_retrieval(
    cases_path: Path, out_dir: Path, top_n: int | None, question_analysis: bool | None = None
) -> int:
    """Print the table, write the JSON result. Returns 1 if any case failed."""
    cases = load_cases(cases_path)
    vector_store, provider, utility = await build_stack()
    top_n = top_n or _settings_svc.config.discovery_top_n  # loaded by build_stack
    if question_analysis is not None:  # for this run only, never persisted
        _settings_svc.config.discovery_question_analysis = question_analysis
    try:
        client = paperless_client()  # names the entity filters of the cases
    except ValueError as exc:
        print(f"warning: {exc} Discovery runs without entity filters.", file=sys.stderr)
        client = None
    try:
        results = await run_cases(cases, vector_store, provider, utility, top_n, paperless=client)
    finally:
        if client:
            await client.aclose()

    now = datetime.now(UTC)
    report = {
        "created_at": now.isoformat(),
        "top_n": top_n,
        "settings": _settings_svc.config.model_dump(mode="json", include=_RECORDED_SETTINGS),
        "metrics": summarize(results, top_n),
        "cases": [result.model_dump() for result in results],
    }
    _write_report(out_dir, "retrieval", now, report, format_table(results, top_n))
    return 1 if any(result.error for result in results) else 0


def _write_report(out_dir: Path, name: str, now: datetime, report: Mapping[str, object], table: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"{name}-{now:%Y%m%dT%H%M%SZ}.json"
    out_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(table)
    print(f"\nwritten: {out_file}")


def paperless_client() -> suggestions.EvalPaperlessClient:
    url, token = os.environ.get("PAPERLESS_URL", ""), os.environ.get("PAPERLESS_TOKEN", "")
    if not url or not token:
        raise ValueError("PAPERLESS_URL and PAPERLESS_TOKEN must be set.")
    return suggestions.EvalPaperlessClient(url, token)


async def run_suggestions(count: int, out_dir: Path) -> int:
    """Print the table, write the JSON result. Returns 1 if an analysis or a similarity search failed."""
    client = paperless_client()
    try:
        vector_store, provider, _ = await build_stack()
        config = _settings_svc.config
        if config.inbox_tag_id is None:
            print("warning: no inbox tag is configured, so every document counts as curated", file=sys.stderr)
        documents = await suggestions.sample_documents(client, config.inbox_tag_id, count)
        if not documents:
            raise ValueError("Paperless has no document without the inbox tag.")
        results = await suggestions.run_documents(documents, client, config, provider, vector_store)
    finally:
        await client.aclose()

    now = datetime.now(UTC)
    report = {
        "created_at": now.isoformat(),
        "settings": config.model_dump(mode="json", include=_SUGGESTION_SETTINGS),
        "metrics": {
            name: {"value": score.value, "hits": score.hits, "total": score.total}
            for name, score in suggestions.summarize(results).items()
        },
        "confidence": {
            level: {name: {"value": tally.value, **tally._asdict()} for name, tally in names.items()}
            for level, names in suggestions.by_confidence(results).items()
        },
        "confident_gate": suggestions.gate_counts(results),
        "cases": [result.model_dump() for result in results],
    }
    _write_report(out_dir, "suggestions", now, report, suggestions.format_table(results))
    return 1 if any(r.error or r.similar_search == "failed" for r in results) else 0


async def run_contracts(cases_path: Path, out_dir: Path) -> int:
    """Print the table, write the JSON result. Returns 1 if any case failed."""
    cases = contracts.load_contract_cases(cases_path)
    await _settings_svc.load_from_db()
    config = _settings_svc.config
    provider = build_providers(config, get_machine_key()).for_llm()
    results = await contracts.run_cases(cases, provider, config.context_window_chars)

    now = datetime.now(UTC)
    report = {
        "created_at": now.isoformat(),
        "settings": config.model_dump(mode="json", include=_CONTRACT_SETTINGS),
        "metrics": {
            name: {"value": score.value, "hits": score.hits, "total": score.total}
            for name, score in contracts.summarize(results).items()
        },
        "cases": [result.model_dump() for result in results],
    }
    _write_report(out_dir, "contracts", now, report, contracts.format_table(results))
    return 1 if any(result.error for result in results) else 0


def _positive(text: str) -> int:
    if (number := int(text)) < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.eval", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    retrieval = commands.add_parser("retrieval", help="evaluate Discovery retrieval")
    retrieval.add_argument("--cases", type=Path, default=CASES_FILE)
    retrieval.add_argument("--out", type=Path, default=Path("data/eval/results"))
    retrieval.add_argument(
        "--top-n", type=int, choices=range(1, 51), metavar="1..50", help="default: the discovery_top_n setting"
    )
    retrieval.add_argument(
        "--question-analysis", choices=("on", "off"), help="default: the discovery_question_analysis setting"
    )
    suggest = commands.add_parser("suggestions", help="evaluate analysis suggestions")
    suggest.add_argument("--n", type=_positive, default=50, help="number of curated documents")
    suggest.add_argument("--out", type=Path, default=Path("data/eval/results"))
    contract = commands.add_parser("contracts", help="evaluate contract term extraction")
    contract.add_argument("--cases", type=Path, default=contracts.CASES_FILE)
    contract.add_argument("--out", type=Path, default=Path("data/eval/results"))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING)
    try:
        if args.command == "suggestions":
            return asyncio.run(run_suggestions(args.n, args.out))
        if args.command == "contracts":
            return asyncio.run(run_contracts(args.cases, args.out))
        analysis = None if args.question_analysis is None else args.question_analysis == "on"
        return asyncio.run(run_retrieval(args.cases, args.out, args.top_n, analysis))
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
