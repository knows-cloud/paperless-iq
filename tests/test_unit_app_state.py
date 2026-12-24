"""get_app_state() is a view on app.state, not a copy (D-30)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI

from backend.app_state import get_app_state


def test_view_shares_storage_with_app_state():
    app = FastAPI()
    state = get_app_state(app)

    # Unset fields read as None instead of raising
    assert state.paperless_client is None

    marker = object()
    app.state.paperless_client = marker
    assert state.paperless_client is marker

    state.providers = marker  # type: ignore[assignment]
    assert app.state.providers is marker


def test_unknown_field_raises():
    state = get_app_state(FastAPI())

    with pytest.raises(AttributeError):
        _ = state.paperles_client  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        state.paperles_client = None  # type: ignore[attr-defined]
