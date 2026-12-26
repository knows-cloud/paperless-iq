"""CLI of the evaluation harness. It uses the settings, providers and index of the installation."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from backend.eval.retrieval import format_table, load_cases, run_cases, summarize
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
    "embed_provider",
    "embedding_model",
    "vector_store_backend",
    "qdrant_hybrid_search",
    "chunk_strategy",
    "chunk_size",
    "chunk_overlap",
    "search_min_score",
    "search_overfetch_multiplier",
    "rerank_enabled",
    "rerank_method",
    "rerank_model",
    "rerank_top_k",
    "target_language",
    "discovery_system_prompt",
}


async def build_stack() -> tuple[VectorStore, LLMProvider]:
    """Vector store and chat provider as configured in the settings database."""
    await _settings_svc.load_from_db()
    config = _settings_svc.config
    providers = build_providers(config, get_machine_key())
    embed_provider = _resolve_embed_provider(config, providers)
    if embed_provider is None:
        raise ValueError("No embedding provider is configured.")
    vector_store = make_vector_store(config, embed_provider, config.embed_concurrency, providers)
    if vector_store is None:
        raise ValueError("No vector store is configured.")
    return vector_store, providers.for_llm()


async def run_retrieval(cases_path: Path, out_dir: Path, top_n: int) -> int:
    """Print the table, write the JSON result. Returns 1 if any case failed."""
    cases = load_cases(cases_path)
    vector_store, provider = await build_stack()
    results = await run_cases(cases, vector_store, provider, top_n)

    now = datetime.now(UTC)
    report = {
        "created_at": now.isoformat(),
        "top_n": top_n,
        "settings": _settings_svc.config.model_dump(mode="json", include=_RECORDED_SETTINGS),
        "metrics": summarize(results, top_n),
        "cases": [result.model_dump() for result in results],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"retrieval-{now:%Y%m%dT%H%M%SZ}.json"
    out_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(format_table(results, top_n))
    print(f"\nwritten: {out_file}")
    return 1 if any(result.error for result in results) else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.eval", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    retrieval = commands.add_parser("retrieval", help="evaluate Discovery retrieval")
    retrieval.add_argument("--cases", type=Path, default=Path("data/eval/discovery_cases.jsonl"))
    retrieval.add_argument("--out", type=Path, default=Path("data/eval/results"))
    retrieval.add_argument("--top-n", type=int, default=5, choices=range(1, 51), metavar="1..50")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING)
    try:
        return asyncio.run(run_retrieval(args.cases, args.out, args.top_n))
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
