"""State and helpers shared by the Firefly route modules.

:class:`FireflyContext` is created once per ``make_router()`` call. Route modules
build Firefly clients as ``context.client_from_config(...)`` (module attribute,
not a ``from`` import) so tests have one place to patch.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend import database
from backend.firefly import counterparties as cp
from backend.firefly import planning as pl
from backend.firefly.client import FireflyClient, FireflyError
from backend.models import PaperlessIQConfig

logger = logging.getLogger(__name__)

_CATEGORY_TTL = 60.0
_PLANNING_TTL = 1800.0  # bookings change once a day; own writes update the cache in place


def stored_token(config: PaperlessIQConfig) -> str:
    raw = config.firefly_token
    return raw.decode("latin-1") if isinstance(raw, bytes) else str(raw or "")


def client_from_config(config: PaperlessIQConfig) -> FireflyClient:
    """Build a client from saved settings (raises FireflyError if incomplete)."""
    return FireflyClient(config.firefly_url, stored_token(config))


JobFn = Callable[[AsyncSession, FireflyClient], Awaitable[dict[str, Any]]]


class JobRunner:
    """One background Firefly job at a time (match, apply or revert).

    Matching pages through months of bookings and may call the LLM; apply and
    revert write group by group. A single slot keeps them from overlapping.
    Uses its own DB session (D-05); state is kept in memory.
    """

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self.state: dict[str, Any] = {
            "job": None, "running": False, "started_at": None, "finished_at": None, "stats": None, "error": None,
            "progress": None,
        }

    def progress(self, done: int, total: int) -> None:
        self.state["progress"] = {"done": done, "total": total}

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, job: str, config: PaperlessIQConfig, fn: JobFn) -> None:
        self.state = {
            "job": job, "running": True, "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None, "stats": None, "error": None, "progress": None,
        }
        self._task = asyncio.create_task(self._run(config, fn))

    async def wait(self) -> None:
        if self._task is not None:
            await self._task

    async def _run(self, config: PaperlessIQConfig, fn: JobFn) -> None:
        try:
            client = client_from_config(config)
            try:
                async with database.AsyncSessionLocal() as session:
                    stats = await fn(session, client)
                    await session.commit()
            finally:
                await client.aclose()
            self.state["stats"] = stats
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly %s failed: %s (%s)", self.state["job"], exc.generic, exc.remote)
            self.state["error"] = exc.generic
        except Exception:
            logger.exception("Firefly %s failed unexpectedly", self.state["job"])
            self.state["error"] = "An unexpected error occurred. Check server logs."
        finally:
            self.state["running"] = False
            self.state["finished_at"] = datetime.now(UTC).isoformat()


def bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def bad_gateway(exc: FireflyError) -> HTTPException:
    if exc.remote:
        logger.warning("Firefly call failed: %s (%s)", exc.generic, exc.remote)
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.generic)


def actor(request: Request) -> str:
    return str(getattr(request.state, "user", "") or "")


def busy() -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Another Firefly job is still running.")


class FireflyContext:
    """Injected dependencies, the job slot and the caches of one Firefly router."""

    def __init__(
        self,
        get_config: Callable[[], PaperlessIQConfig],
        require_perm: Callable[..., Any],
        get_llm: Callable[[], Any | None] | None,
    ) -> None:
        self.get_config = get_config
        self.require_perm = require_perm
        self.get_llm = get_llm
        self.runner = JobRunner()
        # Sample draws for bulk approval: token → ids. In memory on purpose — a
        # restart only means drawing a new sample.
        self.samples: dict[str, dict[str, Any]] = {}
        self.category_cache: dict[str, Any] = {"at": 0.0, "names": []}
        self.planning_cache: dict[str, Any] = {"at": 0.0, "data": None}
        self.cp_lock = asyncio.Lock()  # one rule-group rewrite at a time
        self.accounts_cache: dict[str, Any] = {"at": 0.0, "rows": []}
        self.module_deps = [Depends(self.require_enabled), Depends(require_perm("can_firefly"))]

    def require_enabled(self) -> None:
        """404 for every module route while the module is off (also in no-auth dev mode)."""
        if not self.get_config().firefly_enabled:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Firefly III module is disabled.")

    def reset_caches(self) -> None:
        """Forget cached Firefly data (settings change, tests)."""
        self.invalidate_accounts()
        self.category_cache.update(at=0.0, names=[])
        self.planning_cache.update(at=0.0, data=None)

    def today(self) -> date:
        try:
            return datetime.now(ZoneInfo(self.get_config().firefly_timezone)).date()
        except (ZoneInfoNotFoundError, ValueError):
            return datetime.now(UTC).date()

    # ── Planning data ────────────────────────────────────────────────────────

    async def planning_data(self, client: FireflyClient, refresh: bool = False) -> dict[str, Any]:
        """Withdrawals of the last 25 months plus subscriptions, budgets and rules (cached 30 minutes)."""
        today = self.today()
        cached = self.planning_cache["data"]
        if (not refresh and cached is not None and cached["today"] == today
                and time.monotonic() - self.planning_cache["at"] < _PLANNING_TTL):
            return cached
        start = pl.window_start(today, pl.LOOKBACK_MONTHS)
        groups = await client.list_transactions(start.isoformat(), today.isoformat(), "withdrawal")
        bookings = pl.bookings_from_groups(groups)
        data = {"today": today, "start": start, "bookings": bookings, "currency": pl.main_currency(bookings)}
        await self.refresh_planning_lists(client, data)
        self.planning_cache.update(at=time.monotonic(), data=data)
        return data

    async def refresh_planning_lists(self, client: FireflyClient, data: dict[str, Any]) -> None:
        """Reload subscriptions, budgets and rules (fast) and recompute the streams."""
        rules: list[dict[str, Any]] = []
        for g in await client.list_rule_groups():
            if (g.get("attributes") or {}).get("active", True):
                rules += await client.list_group_rules(g["id"])
        budget_start = pl.window_start(data["today"], pl.MAX_MONTHS)
        data.update(
            subscriptions=await client.list_subscriptions(),
            budgets=await client.list_budgets(),
            limits=await client.list_budget_limits(budget_start.isoformat(), data["today"].isoformat()),
            rule_categories=pl.budget_rule_categories(rules),
            streams=pl.detect_streams(data["bookings"]),
        )

    # ── Categories ───────────────────────────────────────────────────────────

    async def firefly_categories(self, force: bool = False) -> list[str]:
        """Firefly category names, cached for a minute (502 if Firefly is unreachable)."""
        if not force and self.category_cache["names"] and time.monotonic() - self.category_cache["at"] < _CATEGORY_TTL:
            return self.category_cache["names"]
        client = client_from_config(self.get_config())
        try:
            rows = await client.list_categories()
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly categories failed: %s (%s)", exc.generic, exc.remote)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.generic) from exc
        finally:
            await client.aclose()
        names = sorted({str((c.get("attributes") or {}).get("name") or "") for c in rows} - {""}, key=str.casefold)
        self.category_cache.update(at=time.monotonic(), names=names)
        return names

    async def require_category(self, name: str) -> None:
        """Refuse names Firefly does not know — it would silently create them."""
        if name.strip() in await self.firefly_categories():
            return
        if name.strip() in await self.firefly_categories(force=True):  # created in Firefly a moment ago
            return
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Category does not exist in Firefly: {name.strip()}. Create it in Firefly first.",
        )

    # ── Counterparty accounts and rules ──────────────────────────────────────

    async def accounts(self, client: FireflyClient, force: bool = False) -> list[dict[str, Any]]:
        if not force and self.accounts_cache["rows"] and time.monotonic() - self.accounts_cache["at"] < _CATEGORY_TTL:
            return self.accounts_cache["rows"]
        rows = await cp.list_counterparty_accounts(client)
        self.accounts_cache.update(at=time.monotonic(), rows=rows)
        return rows

    def invalidate_accounts(self) -> None:
        self.accounts_cache.update(at=0.0, rows=[])

    async def rewrite(
        self, client: FireflyClient, change: Callable[[dict[int, cp.Assignment]], None],
    ) -> dict[str, int]:
        """Read the group fresh, apply ``change`` to the mapping, write the difference."""
        group = self.get_config().firefly_counterparty_group
        async with self.cp_lock:
            state = await cp.safe_read_state(client, group)
            new = dict(state.mapping)
            change(new)
            return await cp.write_mapping(client, group, new, state)

    # ── Budget rules ─────────────────────────────────────────────────────────

    async def budget_rules_after(self, client: FireflyClient, dates: list[str]) -> dict[str, Any]:
        """Budget rules after PIQ set categories; a failure here never fails the write itself."""
        try:
            return await self.apply_budget_rules(client, min(dates), max(dates))
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly budget rules failed: %s (%s)", exc.generic, exc.remote)
            return {"status": "failed", "error": exc.generic}

    async def apply_budget_rules(
        self, client: FireflyClient, start: date | str, end: date | str, dry_run: bool = False,
    ) -> dict[str, Any]:
        """Run the "PIQ – budgets" rules over [start, end].

        Firefly only runs rules when a booking is created. A category set later
        (review, PIQ splits, by hand) therefore never got its budget. The rules
        only touch bookings without a budget, so running them again is harmless.
        """
        start, end = str(start)[:10], str(end)[:10]
        group = next((g for g in await client.list_rule_groups()
                      if str((g.get("attributes") or {}).get("title") or "") == pl.BUDGET_GROUP), None)
        if group is None:
            return {"status": "no_group"}
        if not (group.get("attributes") or {}).get("active", True):
            return {"status": "inactive"}
        if dry_run:
            return {"status": "would_run", "start": start, "end": end}
        await client.trigger_rule_group(group["id"], start, end)
        data = self.planning_cache["data"]
        if data is not None:
            data["bookings"] = self._assign_by_rules(data, date.fromisoformat(start), date.fromisoformat(end))
        return {"status": "ran", "start": start, "end": end}

    def _assign_by_rules(self, data: dict[str, Any], start: date, end: date) -> list[pl.Booking]:
        """Update cached bookings the way the budget rules just did."""
        ids = {str((b.get("attributes") or {}).get("name") or ""): int(b["id"]) for b in data["budgets"]}
        per_budget: dict[int, set[str]] = {}
        for cat, budget in data["rule_categories"].items():
            if budget in ids:
                per_budget.setdefault(ids[budget], set()).add(cat)
        bookings = data["bookings"]
        for bid, cats in per_budget.items():
            bookings = pl.assign_budget(bookings, bid, cats, start, end)
        return bookings
