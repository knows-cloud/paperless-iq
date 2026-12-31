"""HTTP routes of the Firefly III module (D-28).

``main.py`` includes the router returned by :func:`make_router`; nothing else
in ``main.py`` knows about Firefly. Config access and permission checks are
injected by ``main.py``. The routes live in ``backend/firefly/routes/``; this
module only composes them.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from backend.firefly.routes import (
    automation,
    category_rules,
    connection,
    contract_gaps,
    counterparty_csv,
    counterparty_merge,
    counterparty_rules,
    counterparty_spellings,
    importer,
    matching,
    orders,
    planning,
    review_lists,
)
from backend.firefly.routes.context import FireflyContext
from backend.models import PaperlessIQConfig


def make_router(
    get_config: Callable[[], PaperlessIQConfig],
    require_perm: Callable[..., Any],
    get_llm: Callable[[], Any | None] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/firefly", tags=["firefly"])
    ctx = FireflyContext(get_config, require_perm, get_llm)

    # Keep this order: it is the route registration and OpenAPI order.
    connection.register(router, ctx)
    orders.register(router, ctx)
    scheduled_match = matching.register(router, ctx)
    category_rules.register(router, ctx)
    counterparty_rules.register(router, ctx)
    counterparty_spellings.register(router, ctx)
    apply_matches = counterparty_merge.register(router, ctx)
    scheduled_automation = automation.register(router, ctx, apply_matches)
    counterparty_csv.register(router, ctx)
    review_lists.register(router, ctx)
    planning.register(router, ctx)
    contract_gaps.register(router, ctx)
    importer.register(router, ctx)

    router.scheduled_match = scheduled_match  # type: ignore[attr-defined]
    router.scheduled_automation = scheduled_automation  # type: ignore[attr-defined]
    router.reset_caches = ctx.reset_caches  # type: ignore[attr-defined]
    return router
