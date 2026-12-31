"""HTTP routes for auth (login, logout, current user) and PIQ user permissions.

``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app_state import get_app_state
from backend.auth import (
    PaperlessUnreachableError,
    _is_auth_required,  # pyright: ignore[reportPrivateUsage]  # package-internal
    check_login_rate_limit,
    create_session,
    get_session_user,
    revoke_session,
    validate_paperless_credentials,
)
from backend.database import AsyncSessionLocal, get_session
from backend.orm_models import UserPermissionsORM
from backend.paperless_client import PaperlessNGXClient
from backend.settings_service import _settings_svc  # pyright: ignore[reportPrivateUsage]  # package-internal

logger = logging.getLogger(__name__)


class LoginBody(BaseModel):
    username: str
    password: str


class PiqUserUpdate(BaseModel):
    can_access: bool = False
    can_view_queue: bool = False
    can_approve: bool = False
    can_analyze: bool = False
    can_discover: bool = False
    can_settings: bool = False
    can_groom: bool = False
    can_firefly: bool = False


async def _upsert_user_permissions(username: str, is_ng_admin: bool) -> None:
    """Create or update the user_permissions row for *username* after login.

    When sync_ng_admins is enabled and the user is an NG admin, they are
    automatically granted all permissions.  Existing explicit grants are never
    downgraded — only ng_admin cache is refreshed for non-admin users.
    """
    config = _settings_svc.config
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(UserPermissionsORM).where(UserPermissionsORM.username == username)
        )
        perms = result.scalar_one_or_none()
        now = datetime.now(UTC)

        if perms is None:
            if is_ng_admin and config.sync_ng_admins:
                perms = UserPermissionsORM(
                    username=username, ng_admin=True,
                    can_access=True, can_view_queue=True, can_approve=True,
                    can_analyze=True, can_discover=True, can_settings=True,
                    updated_at=now,
                )
            else:
                perms = UserPermissionsORM(
                    username=username, ng_admin=is_ng_admin, updated_at=now
                )
            session.add(perms)
        else:
            perms.ng_admin = is_ng_admin
            perms.updated_at = now
            # Auto-upgrade when a user gains NG admin status and sync is on
            if is_ng_admin and config.sync_ng_admins and not perms.can_access:
                perms.can_access = True
                perms.can_view_queue = True
                perms.can_approve = True
                perms.can_analyze = True
                perms.can_discover = True
                perms.can_settings = True

        await session.commit()


def make_router(require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/auth/login", tags=["auth"])
    async def login(body: LoginBody, request: Request) -> dict[str, Any]:
        """Validate credentials against Paperless NGX and issue a session token.

        Returns ``{"token": "...", "user": "..."}`` on success.
        Returns HTTP 401 on invalid credentials.
        Returns HTTP 502 when Paperless NGX cannot be reached.
        Returns HTTP 429 when the per-IP login rate limit is exceeded.
        """
        client_ip = request.client.host if request.client else "unknown"
        if not check_login_rate_limit(client_ip):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many login attempts. Please wait a few minutes and try again.",
            )

        try:
            ok, _ng_token, is_ng_admin = await validate_paperless_credentials(body.username, body.password)
        except PaperlessUnreachableError as exc:
            # Don't disguise a network/config problem as a credential error.
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    f"Cannot reach Paperless NGX at {exc.url}. Check that PAPERLESS_URL "
                    "is correct and that Paperless is reachable from this container."
                ),
            )
        if not ok:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password",
            )

        await _upsert_user_permissions(body.username, is_ng_admin)

        token = create_session(body.username)
        return {"token": token, "user": body.username}


    @router.post("/api/auth/logout", tags=["auth"])
    async def logout(request: Request) -> dict[str, Any]:
        """Revoke the current session token."""
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            revoke_session(auth_header[7:])
        return {"detail": "Logged out"}


    @router.get("/api/auth/me", tags=["auth"])
    async def auth_me(request: Request) -> dict[str, Any]:
        """Return current auth state.

        Response shape: ``{"user": str | null, "auth_required": bool}``

        - ``auth_required`` is True when PAPERLESS_URL is configured.
        - ``user`` is the authenticated username, or null when not logged in / open mode.
        """
        auth_required = bool(os.environ.get("PAPERLESS_URL", "").strip())
        user: str | None = None
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            user = get_session_user(auth_header[7:])
        return {"user": user, "auth_required": auth_required}


    @router.get("/api/piq-users/me", tags=["users"])
    async def get_my_permissions(request: Request) -> dict[str, Any]:
        """Return the effective permissions for the currently authenticated user.

        When auth is not required (no PAPERLESS_URL), returns a fully-permissive
        response so unauthenticated dev mode works without front-end guards.
        """
        grooming_enabled = _settings_svc.config.grooming_enabled
        firefly_enabled = _settings_svc.config.firefly_enabled
        if not _is_auth_required():
            return {
                "username": "anonymous",
                "ng_admin": True,
                "can_access": True,
                "can_view_queue": True,
                "can_approve": True,
                "can_analyze": True,
                "can_discover": True,
                "can_settings": True,
                "can_groom": grooming_enabled,
                "can_firefly": firefly_enabled,
                "contracts_enabled": _settings_svc.config.contracts_enabled,
            }

        username = getattr(request.state, "user", None)
        if not username:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

        async with AsyncSessionLocal() as db:
            row = await db.get(UserPermissionsORM, username)
            if row is None:
                return {
                    "username": username,
                    "ng_admin": False,
                    "can_access": False,
                    "can_view_queue": False,
                    "can_approve": False,
                    "can_analyze": False,
                    "can_discover": False,
                    "can_settings": False,
                    "can_groom": False,
                    "can_firefly": False,
                    "contracts_enabled": _settings_svc.config.contracts_enabled,
                }
            config = _settings_svc.config
            effective_all = row.ng_admin and config.sync_ng_admins
            grooming_enabled = config.grooming_enabled
            firefly_enabled = config.firefly_enabled
            return {
                "username": row.username,
                "ng_admin": row.ng_admin,
                "can_access": effective_all or row.can_access,
                "can_view_queue": effective_all or row.can_view_queue,
                "can_approve": effective_all or row.can_approve,
                "can_analyze": effective_all or row.can_analyze,
                "can_discover": effective_all or row.can_discover,
                "can_settings": effective_all or row.can_settings,
                "can_groom": ((effective_all or row.can_groom) and grooming_enabled),
                "can_firefly": ((effective_all or row.can_firefly) and firefly_enabled),
                "contracts_enabled": config.contracts_enabled,
            }


    @router.get("/api/piq-users", tags=["users"],
                dependencies=[Depends(require_perm("can_settings"))])
    async def list_piq_users(
        request: Request,
        session: AsyncSession = Depends(get_session),
    ) -> list[dict[str, Any]]:
        """List all user permission records, merged with all Paperless NGX users.

        Users who have never logged into PIQ appear with deny-all defaults and
        has_piq_record=false so the UI can distinguish them.
        """
        result = await session.execute(select(UserPermissionsORM))
        rows = result.scalars().all()
        config = _settings_svc.config

        piq_records: dict[str, dict[str, Any]] = {}
        for row in rows:
            effective_all = row.ng_admin and config.sync_ng_admins
            piq_records[row.username] = {
                "username": row.username,
                "ng_admin": row.ng_admin,
                "can_access": effective_all or row.can_access,
                "can_view_queue": effective_all or row.can_view_queue,
                "can_approve": effective_all or row.can_approve,
                "can_analyze": effective_all or row.can_analyze,
                "can_discover": effective_all or row.can_discover,
                "can_settings": effective_all or row.can_settings,
                "can_groom": effective_all or row.can_groom,
                "can_firefly": effective_all or row.can_firefly,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                "has_piq_record": True,
            }

        # Merge with all Paperless NGX users so admins can pre-set permissions
        # before a user's first login. Gracefully skipped if NG is unavailable.
        pc: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
        if pc:
            try:
                async for ng_users in pc.user_pages():
                    for ng_user in ng_users:
                        uname = ng_user.get("username", "")
                        if uname and uname not in piq_records:
                            piq_records[uname] = {
                                "username": uname,
                                "ng_admin": bool(ng_user.get("is_superuser") or ng_user.get("is_staff")),
                                "can_access": False,
                                "can_view_queue": False,
                                "can_approve": False,
                                "can_analyze": False,
                                "can_discover": False,
                                "can_settings": False,
                                "can_groom": False,
                                "can_firefly": False,
                                "updated_at": None,
                                "has_piq_record": False,
                            }
            except Exception:
                logger.debug("Could not fetch Paperless NGX user list for merging.", exc_info=True)

        return sorted(piq_records.values(), key=lambda u: u["username"].lower())


    @router.put("/api/piq-users/{username}", tags=["users"],
                dependencies=[Depends(require_perm("can_settings"))])
    async def update_piq_user(
        username: str,
        body: PiqUserUpdate,
        session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """Create or update permission flags for a user (upsert)."""
        row = await session.get(UserPermissionsORM, username)
        if row is None:
            row = UserPermissionsORM(username=username)
            session.add(row)
        row.can_access = body.can_access
        row.can_view_queue = body.can_view_queue
        row.can_approve = body.can_approve
        row.can_analyze = body.can_analyze
        row.can_discover = body.can_discover
        row.can_settings = body.can_settings
        row.can_groom = body.can_groom
        row.can_firefly = body.can_firefly
        row.updated_at = datetime.now(UTC)
        await session.commit()
        return {"detail": f"Permissions updated for '{username}'."}


    @router.delete("/api/piq-users/{username}", tags=["users"],
                   dependencies=[Depends(require_perm("can_settings"))])
    async def delete_piq_user(
        username: str,
        session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        """Delete a user's permission record (they will be denied all access on next login)."""
        row = await session.get(UserPermissionsORM, username)
        if row is None:
            raise HTTPException(status_code=404, detail=f"User '{username}' not found.")
        await session.delete(row)
        await session.commit()
        return {"detail": f"Permission record for '{username}' deleted."}

    return router
