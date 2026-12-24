"""Typed view of the process-wide objects kept on ``app.state`` (D-30)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, cast

from backend.manual_analysis import ManualAnalysisService
from backend.memory_store import MemoryStore
from backend.ollama_queue import OllamaQueue
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import VectorStore
from backend.provider_registry import ProviderRegistry
from backend.rate_limiter import RateLimiter


@dataclass
class AppState:
    """Schema of what ``main.py`` shares between lifespan, routes and loops."""

    providers: ProviderRegistry | None = None
    paperless_client: PaperlessNGXClient | None = None
    manual_analysis_svc: ManualAnalysisService | None = None
    rate_limiter: RateLimiter | None = None
    vector_store: VectorStore | None = None
    ollama_queue: OllamaQueue | None = None
    memory_store: MemoryStore | None = None

    inbox_task: asyncio.Task[Any] | None = None
    scheduler_task: asyncio.Task[Any] | None = None
    grooming_scan_task: asyncio.Task[Any] | None = None
    firefly_rematch_task: asyncio.Task[Any] | None = None
    firefly_merge_task: asyncio.Task[Any] | None = None
    session_expiry_task: asyncio.Task[Any] | None = None
    audit_cleanup_task: asyncio.Task[Any] | None = None
    embed_health_monitor_task: asyncio.Task[Any] | None = None
    daily_reembed_task: asyncio.Task[Any] | None = None
    content_drift_task: asyncio.Task[Any] | None = None


def _check_field(name: str) -> None:
    if name not in AppState.__dataclass_fields__:
        raise AttributeError(f"AppState has no field {name!r}")


class _AppStateView:
    """Read and write the ``AppState`` fields of an ``app.state`` object in place."""

    __slots__ = ("_target",)

    def __init__(self, target: object) -> None:
        object.__setattr__(self, "_target", target)

    def __getattr__(self, name: str) -> Any:
        _check_field(name)
        return getattr(self._target, name, None)

    def __setattr__(self, name: str, value: object) -> None:
        _check_field(name)
        setattr(self._target, name, value)


def get_app_state(app: Any) -> AppState:
    """Return ``app.state`` typed as :class:`AppState`.

    Nothing is copied, so ``app.state`` stays the only storage. A field that was
    never set reads as ``None``; a name that is not a field raises.
    """
    return cast(AppState, _AppStateView(app.state))
