"""The BM25 sparse encoder of hybrid search uses the language of the documents."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest
import qdrant_client  # noqa: F401  # import before a test swaps ``fastembed``: it caches what it finds

from backend.models import PaperlessIQConfig
from backend.vector_factory import make_vector_store
from tests.test_route_settings import _no_persist
from tests.test_unit_vector_factory import _MockLLMProvider

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


def _config(**overrides: Any) -> PaperlessIQConfig:
    return PaperlessIQConfig(llm_provider="ollama", llm_model="llama3", **overrides)


@pytest.mark.parametrize(
    ("setting", "target_language", "expected"),
    [
        ("auto", None, "english"),
        ("auto", "German", "german"),
        ("auto", " deutsch ", "german"),
        ("auto", "de-DE", "german"),
        ("auto", "Brazilian Portuguese", "portuguese"),
        ("auto", "Français", "french"),
        ("auto", "Japanese", "english"),  # no Snowball stemmer
        ("auto", "no preference", "norwegian"),  # ISO code as first word
        ("auto", "Swiss German (de)", "german"),
        ("auto", "Write it in Japanese", "english"),  # codes only count as the first word
        ("german", "French", "german"),
    ],
)
def test_encoder_gets_the_language(
    monkeypatch: pytest.MonkeyPatch, setting: str, target_language: str | None, expected: str
) -> None:
    languages: list[str] = []

    def _encoder(model_name: str, language: str = "english") -> object:
        languages.append(language)
        return object()

    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(SparseTextEmbedding=_encoder))
    cfg = _config(
        vector_store_backend="qdrant",
        qdrant_url=":memory:",
        qdrant_hybrid_search=True,
        qdrant_sparse_language=setting,
        target_language=target_language,
    )
    store: Any = make_vector_store(cfg, _MockLLMProvider(), 1, providers={})

    store._ensure_sparse_encoder()

    assert languages == [expected]


_HYBRID = {"vector_store_backend": "qdrant", "qdrant_hybrid_search": True}


@pytest.mark.parametrize(
    ("before", "change", "reindex"),
    [
        (_HYBRID, {"qdrant_sparse_language": "german"}, True),
        (_HYBRID, {"target_language": "German"}, True),
        ({**_HYBRID, "qdrant_sparse_language": "german"}, {"target_language": "French"}, False),
        ({**_HYBRID, "qdrant_hybrid_search": False}, {"target_language": "German"}, False),
        ({**_HYBRID, "vector_store_backend": "local"}, {"qdrant_sparse_language": "german"}, False),
    ],
)
async def test_language_change_asks_for_a_reindex(
    app_client: Any, before: dict[str, Any], change: dict[str, Any], reindex: bool
) -> None:
    from backend.main import _settings_svc

    _settings_svc._config = _config(qdrant_url=":memory:", **before)

    async with _no_persist():
        resp = await app_client.put("/api/settings", json=change)

    assert resp.status_code == 200
    assert resp.json().get("needs_reindex", False) is reindex
    if reindex:
        assert resp.json()["reindex_reason_code"] == "sparse_language_changed"
        assert resp.json()["can_migrate"] is False


async def test_unknown_language_is_rejected(app_client: Any) -> None:
    async with _no_persist():
        resp = await app_client.put("/api/settings", json={"qdrant_sparse_language": "klingon"})

    assert resp.status_code == 422
