"""Status of the external bank importer."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from backend.firefly import importer_status
from backend.firefly.routes.context import FireflyContext


def register(router: APIRouter, ctx: FireflyContext) -> None:
    get_config, module_deps = ctx.get_config, ctx.module_deps

    @router.get("/importer-status", dependencies=module_deps)
    async def importer_state() -> dict[str, Any]:
        config = get_config()
        url = config.firefly_status_url
        if not url:
            return {"configured": False}
        try:
            if config.firefly_status_source == "prometheus":
                return {"configured": True, **await importer_status.fetch_prometheus(url, config.firefly_status_metric_prefix)}
            return {"configured": True, **await importer_status.fetch_status(url)}
        except importer_status.StatusError as exc:
            return {"configured": True, "error": str(exc)}
