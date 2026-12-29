"""The admin's debug view of one Discovery search (D-65)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from backend.vectors import Candidate, SearchTrace

_DATE_KEYS = {"created_ts_gte": "created_from", "created_ts_lte": "created_to"}


def debug_info(search_question: str, trace: SearchTrace) -> dict[str, Any]:
    """``trace``: see ``query_chunks``.

    A chunk fetched by the filtered and the unfiltered pass is listed once.
    """
    candidates: dict[tuple[int, int], Candidate] = {}
    for c in trace.candidates:
        candidates.setdefault((c.document_id, c.chunk_index), c)
    shown: dict[str, Any] = {}
    for key, value in trace.filters.items():
        if key in _DATE_KEYS:
            shown[_DATE_KEYS[key]] = datetime.fromtimestamp(value, UTC).date().isoformat()
        else:
            shown[key] = value
    return {
        "search_question": search_question,
        "filters": shown,
        "candidates": [
            {
                "document_id": c.document_id,
                "chunk_index": c.chunk_index,
                "title": c.title,
                "dense_score": c.dense_score,
                "sparse_score": c.sparse_score,
                "rerank_score": c.rerank_score,
                "matches_filter": c.matches_filter,
            }
            for c in candidates.values()
        ],
    }
