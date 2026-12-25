"""Static frontend serving (single-container deployment)."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend" / "dist"


def mount_frontend(app: FastAPI) -> None:
    """Serve the built SPA, if present. Call after all API routers (catch-all route)."""
    if _FRONTEND_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=_FRONTEND_DIR / "assets"), name="static")

        # Pre-scan dist at startup so the catch-all handler never constructs a path
        # from user input — the dict maps request path → trusted resolved Path object,
        # breaking any taint chain between the URL and the FileResponse sink.
        _STATIC_FILES: dict[str, Path] = {
            p.relative_to(_FRONTEND_DIR).as_posix(): p
            for p in _FRONTEND_DIR.rglob("*")
            if p.is_file() and p.relative_to(_FRONTEND_DIR).as_posix() != "index.html"
        }

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str) -> Response:
            """Serve the SPA index.html for any non-API route.

            index.html is served with Cache-Control: no-store so browsers (Safari,
            Chrome, Firefox) always fetch the latest version after a container rebuild.
            JS/CSS assets use content-hash filenames and are served by the /assets
            StaticFiles mount — those can be cached indefinitely.
            """
            safe_path = _STATIC_FILES.get(full_path)
            if safe_path is not None:
                return FileResponse(safe_path)
            html = (_FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
            return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})
