"""The few-shot block and entity shortlists built from similar documents (D-47)."""

from __future__ import annotations

from typing import Any

from backend.similar_examples import entity_shortlists, similar_examples_block
from backend.vectors import SimilarDocument


def _doc(correspondent: str = "", tags: list[str] | None = None, **fields: Any) -> SimilarDocument:
    values: dict[str, Any] = {
        "title": "", "document_type": "", "custom_fields": {}, "storage_path": "", "created": "", "score": 0.5,
    }
    return SimilarDocument(correspondent=correspondent, tags=tags or [], **{**values, **fields})


_DEFINITIONS = [
    {"name": "Interval", "data_type": "select", "extra_data": {"select_options": [{"id": "a1", "label": "Yearly"}]}},
    {"name": "Related", "data_type": "documentlink"},
    {"name": "Note", "data_type": "longtext", "extra_data": None},
]


def test_block_lists_documents_in_rank_order_with_votes() -> None:
    documents = [
        _doc("Example Club", ["Club"], title="Example\nfee", document_type="Invoice",
             storage_path="Home", created="2000-01-01",
             custom_fields={"Interval": "a1", "Related": [5], "Note": "x" * 500, "Removed": "old"}),
        _doc("Example Insurance", ["Home", "Home"]),
        _doc("Example Insurance", ["Home"]),
    ]

    block = similar_examples_block(documents, _DEFINITIONS)
    lines = block.split("\n")

    assert lines[1] == (
        "1. title: Example fee | correspondent: Example Club | document type: Invoice | tags: Club"
        " | storage path: Home | date: 2000-01-01 | Interval: Yearly | Note: " + "x" * 120
    )
    assert lines[2] == "2. correspondent: Example Insurance | tags: Home, Home"
    assert lines[4:] == [
        "Votes among these documents:",
        "  Correspondent Example Insurance: 2 of 3",
        "  Correspondent Example Club: 1 of 3",
        "  Document type Invoice: 1 of 3",
        "  Tag Home: 2 of 3",
        "  Tag Club: 1 of 3",
        "  Storage path Home: 1 of 3",
    ]


def test_shortlists_rank_by_votes_then_add_the_fallbacks() -> None:
    documents = [_doc("B", ["y"]), _doc("A", ["x"]), _doc("A", ["x"], document_type="T")]

    assert entity_shortlists(documents, ["y", "z"], ["A"], []) == (["x", "y", "z"], ["A", "B"], ["T"])
    assert entity_shortlists([], ["z"], [], ["T"]) == (["z"], [], ["T"])
