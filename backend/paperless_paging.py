"""Pagination helper for Paperless-compatible list endpoints."""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin


def next_page_url(current_url: str, data: Any) -> str | None:
    """Return the absolute URL of the next page, or ``None`` on the last page.

    Paperless-ngx returns an absolute ``next`` URL, but other implementations of
    its API (e.g. SeedDMS) return only a path or query string. Relative values
    are resolved against the URL of the page just fetched; absolute ones are
    returned unchanged.
    """
    nxt = data.get("next") if isinstance(data, dict) else None
    if not nxt or not isinstance(nxt, str):
        return None
    return urljoin(current_url, nxt)
