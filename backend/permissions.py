"""Permission checks: base access for the auth middleware and ``require_perm`` for routes."""

from __future__ import annotations

from collections.abc import Callable
from operator import attrgetter

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.auth import _is_auth_required
from backend.database import AsyncSessionLocal, get_session
from backend.models import PaperlessIQConfig
from backend.orm_models import UserPermissionsORM
from backend.settings_service import _settings_svc


async def _check_can_access(username: str) -> bool:
    """Return True if *username* has at least can_access permission.

    NG admins bypass individual flags when sync_ng_admins is enabled.
    Called from middleware — uses a fresh session, not Depends.
    """
    config = _settings_svc.config
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(UserPermissionsORM).where(UserPermissionsORM.username == username)
        )
        perms = result.scalar_one_or_none()
        if perms is None:
            return False
        if perms.ng_admin and config.sync_ng_admins:
            return True
        return bool(perms.can_access)


# Permissions that belong to an optional module are only effective while the
# module is enabled: perm → (config flag getter, message when disabled).
_MODULE_PERMS: dict[str, tuple[Callable[[PaperlessIQConfig], bool], str]] = {
    "can_groom": (attrgetter("grooming_enabled"), "Grooming is not enabled. Enable it in Settings → AI Provider."),
    "can_firefly": (attrgetter("firefly_enabled"), "The Firefly III module is not enabled. Enable it in Settings → Firefly III."),
}


def _module_disabled_detail(perm: str, config: PaperlessIQConfig) -> str:
    """Return the 403 message if *perm* belongs to a disabled module, else ''."""
    gate = _MODULE_PERMS.get(perm)
    if gate and not gate[0](config):
        return gate[1]
    return ""


async def is_admin(request: Request, session: AsyncSession = Depends(get_session)) -> bool:
    """Dependency: is the user a Paperless NGX admin? Without auth, everyone is.

    For what no permission flag grants, so ``sync_ng_admins`` does not matter.
    """
    if not _is_auth_required():
        return True
    username = getattr(request.state, "user", None)
    row = await session.get(UserPermissionsORM, username) if username else None
    return bool(row and row.ng_admin)


def require_perm(*perms: str):
    """Return a FastAPI dependency that checks one or more permission flags.

    The user is granted access if ANY of the listed permissions is True,
    or if they are an NG admin with sync_ng_admins enabled.
    """
    async def _dep(
        request: Request,
        session: AsyncSession = Depends(get_session),
    ) -> None:
        if not _is_auth_required():
            return
        username = getattr(request.state, "user", None)
        if not username:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authenticated")
        result = await session.execute(
            select(UserPermissionsORM).where(UserPermissionsORM.username == username)
        )
        perms_row = result.scalar_one_or_none()
        config = _settings_svc.config
        if perms_row and perms_row.ng_admin and config.sync_ng_admins:
            # ng_admin bypass, but module permissions stay gated on their module switch
            if len(perms) == 1 and _module_disabled_detail(perms[0], config):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=_module_disabled_detail(perms[0], config),
                )
            return
        if perms_row and any(getattr(perms_row, p, False) for p in perms):
            for p in perms:
                if detail := _module_disabled_detail(p, config):
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires permission: {' or '.join(perms)}",
        )
    return _dep
