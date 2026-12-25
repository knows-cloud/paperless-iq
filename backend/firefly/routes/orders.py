"""Shop order import: parsers, profiles, uploads."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import service
from backend.firefly.orders import MAX_FILE_BYTES, PARSERS
from backend.firefly.routes.context import FireflyContext


class ProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    parser: str = "azad_items_csv"


class UploadBody(BaseModel):
    profile_id: int
    filename: str = Field(default="", max_length=255)
    # File text read in the browser. JSON instead of multipart keeps the app
    # free of an extra form-parsing dependency; size is capped below.
    content: str = Field(max_length=MAX_FILE_BYTES)
    # field → column header, for files whose columns are not detected automatically
    column_map: dict[str, str] = Field(default_factory=dict, max_length=20)


def register(router: APIRouter, ctx: FireflyContext) -> None:
    module_deps = ctx.module_deps

    @router.get("/parsers", dependencies=module_deps)
    async def parsers() -> list[dict[str, str]]:
        return [{"key": k, "shop": v[0], "label": v[1]} for k, v in PARSERS.items()]

    @router.get("/profiles", dependencies=module_deps)
    async def list_profiles(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
        return await service.list_profiles(session)

    @router.post("/profiles", dependencies=module_deps)
    async def create_profile(body: ProfileCreate, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        try:
            p = await service.create_profile(session, body.name, body.parser)
        except service.OrderImportError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail()) from exc
        await session.commit()
        return {"id": p.id, "name": p.name, "shop": p.shop, "parser": p.parser, "items": 0, "orders": 0}

    @router.delete("/profiles/{profile_id}", dependencies=module_deps)
    async def delete_profile(profile_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, str]:
        await service.delete_profile(session, profile_id)
        await session.commit()
        return {"detail": "deleted"}

    @router.post("/uploads", dependencies=module_deps)
    async def upload(body: UploadBody, request: Request, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        try:
            result = await service.import_file(
                session, body.profile_id, body.filename, body.content,
                username=str(getattr(request.state, "user", "") or ""), column_map=body.column_map,
            )
        except service.OrderImportError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail()) from exc
        await session.commit()
        return result

    @router.get("/uploads", dependencies=module_deps)
    async def list_uploads(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
        return await service.list_uploads(session)

    @router.delete("/uploads/{upload_id}", dependencies=module_deps)
    async def delete_upload(upload_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, str]:
        await service.delete_upload(session, upload_id)
        await session.commit()
        return {"detail": "deleted"}

    @router.get("/orders/summary", dependencies=module_deps)
    async def summary(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        return await service.order_summary(session)
