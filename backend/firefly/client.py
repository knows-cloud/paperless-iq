"""Async client for the Firefly III REST API (v6, ``/api/v1``).

Only ever talks to the configured base URL. The Personal Access Token is passed
in by the caller and never logged; error messages are built from status codes
and Firefly's own ``message`` field, never from request headers.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_MAX_PAGES = 500  # hard stop against a misbehaving server (500 × 50 = 25k rows)


class FireflyError(Exception):
    """A Firefly API call failed. ``status`` is the HTTP status (0 = no response).

    ``str(exc)`` includes Firefly's own error text (useful for validation errors
    against the configured instance). ``exc.generic`` is the same message
    *without* any text taken from the response body — use it wherever the URL
    may be user-supplied, so the endpoint cannot be used to read other hosts.
    """

    def __init__(self, message: str, status: int = 0, remote: str = "") -> None:
        super().__init__(f"{message}: {remote}" if remote else message)
        self.status = status
        self.generic = message
        self.remote = remote


class FireflyClient:
    """Thin async wrapper around the Firefly III API.

    Create one per configuration (URL + token); call :meth:`aclose` when the
    configuration changes or on shutdown. ``transport`` is for tests
    (``httpx.MockTransport``).
    """

    def __init__(self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not base_url or not token:
            raise FireflyError("Firefly III is not configured (URL and token required).")
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=f"{self.base_url}/api/v1",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.api+json",
                "Content-Type": "application/json",
            },
            timeout=_TIMEOUT,
            follow_redirects=False,  # a redirect usually means "login page" → treat as error
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------
    # Low level
    # ------------------------------------------------------------------

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            resp = await self._http.request(method, path, **kwargs)
        except httpx.ConnectError as exc:
            raise FireflyError("Could not connect to Firefly III. Check the URL.") from exc
        except httpx.TimeoutException as exc:
            raise FireflyError("Connection to Firefly III timed out.") from exc
        except httpx.HTTPError as exc:
            raise FireflyError(f"HTTP error talking to Firefly III: {type(exc).__name__}") from exc

        if resp.status_code in (301, 302, 303, 307, 308):
            raise FireflyError("Firefly III redirected the API call (wrong URL or missing token?).", resp.status_code)
        if resp.status_code == 401:
            raise FireflyError("Firefly III rejected the token (401).", 401)
        if resp.status_code >= 400:
            msg = ""
            try:
                body = resp.json()
                msg = str(body.get("message") or "")
                errors = body.get("errors")
                if isinstance(errors, dict) and errors:
                    first = next(iter(errors.values()))
                    if isinstance(first, list) and first:
                        msg = f"{msg} {first[0]}".strip()
            except Exception:
                pass  # non-JSON error body: status code alone is enough
            raise FireflyError(f"Firefly III returned HTTP {resp.status_code}", resp.status_code, msg[:300])
        if resp.status_code == 204 or not resp.content:
            return {}
        try:
            data = resp.json()
        except ValueError as exc:
            raise FireflyError("Firefly III returned a non-JSON response (is this the API URL?).", resp.status_code) from exc
        if not isinstance(data, dict):
            raise FireflyError("Unexpected Firefly III response shape.", resp.status_code)
        return data

    async def _paged(
        self, path: str, params: dict[str, Any] | None = None, page_size: int = 50,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield every item of a paginated list endpoint."""
        page = 1
        while page <= _MAX_PAGES:
            body = await self._request("GET", path, params={**(params or {}), "page": page, "limit": page_size})
            for item in body.get("data") or []:
                yield item
            pag = (body.get("meta") or {}).get("pagination") or {}
            total_pages = int(pag.get("total_pages") or 1)
            if page >= total_pages:
                return
            page += 1
        logger.warning("Firefly pagination stopped at %d pages for %s", _MAX_PAGES, path)

    # ------------------------------------------------------------------
    # Endpoints
    # ------------------------------------------------------------------

    async def about(self) -> dict[str, Any]:
        """``GET /about`` → ``{"version": "6.x", "api_version": "…", …}``."""
        return (await self._request("GET", "/about")).get("data") or {}

    async def list_categories(self) -> list[dict[str, Any]]:
        return [c async for c in self._paged("/categories")]

    async def list_accounts(self, account_type: str = "all") -> list[dict[str, Any]]:
        return [a async for a in self._paged("/accounts", {"type": account_type})]

    async def list_transactions(self, start: str, end: str, tx_type: str = "all") -> list[dict[str, Any]]:
        """Transaction groups with a date in [start, end] (``YYYY-MM-DD``).

        Large pages: 500 per request loads two years of bookings about five
        times faster than Firefly's default page size.
        """
        params = {"start": start, "end": end, "type": tx_type}
        return [g async for g in self._paged("/transactions", params, page_size=500)]

    async def search_transactions(self, query: str) -> list[dict[str, Any]]:
        """Firefly search syntax, e.g. ``description_contains:"AMZN" date_after:2026-01-01``."""
        return [g async for g in self._paged("/search/transactions", {"query": query})]

    async def get_group(self, group_id: int | str) -> dict[str, Any]:
        return (await self._request("GET", f"/transactions/{group_id}")).get("data") or {}

    async def put_group(self, group_id: int | str, body: dict[str, Any]) -> dict[str, Any]:
        """Replace a transaction group.

        Firefly rejects multi-split updates without ``group_title`` (422), so it
        is required here whenever more than one split is sent.
        """
        splits = body.get("transactions") or []
        if len(splits) > 1 and not body.get("group_title"):
            raise FireflyError("group_title is required when a transaction has more than one split.")
        return (await self._request("PUT", f"/transactions/{group_id}", json=body)).get("data") or {}

    async def get_account(self, account_id: int | str) -> dict[str, Any]:
        return (await self._request("GET", f"/accounts/{account_id}")).get("data") or {}

    async def list_rule_groups(self) -> list[dict[str, Any]]:
        return [g async for g in self._paged("/rule-groups")]

    async def create_rule_group(self, title: str, description: str) -> dict[str, Any]:
        body = {"title": title, "description": description, "active": True}
        return (await self._request("POST", "/rule-groups", json=body)).get("data") or {}

    async def list_group_rules(self, group_id: int | str) -> list[dict[str, Any]]:
        return [r async for r in self._paged(f"/rule-groups/{group_id}/rules")]

    async def create_rule(self, body: dict[str, Any]) -> dict[str, Any]:
        return (await self._request("POST", "/rules", json=body)).get("data") or {}

    async def update_rule(self, rule_id: int | str, body: dict[str, Any]) -> dict[str, Any]:
        return (await self._request("PUT", f"/rules/{rule_id}", json=body)).get("data") or {}

    async def delete_rule(self, rule_id: int | str) -> None:
        await self._request("DELETE", f"/rules/{rule_id}")

    async def test_rule_group(self, group_id: int | str, start: str, end: str) -> list[dict[str, Any]]:
        """Dry run: transactions the group's rules would change in [start, end]."""
        return [t async for t in self._paged(f"/rule-groups/{group_id}/test", {"start": start, "end": end})]

    async def trigger_rule_group(self, group_id: int | str, start: str, end: str) -> None:
        """Apply the group's rules to existing transactions in [start, end]."""
        await self._request("POST", f"/rule-groups/{group_id}/trigger", params={"start": start, "end": end})

    async def create_account(self, name: str, account_type: str, notes: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"name": name, "type": account_type}
        if notes:
            body["notes"] = notes
        return (await self._request("POST", "/accounts", json=body)).get("data") or {}

    async def update_account(self, account_id: int | str, body: dict[str, Any]) -> dict[str, Any]:
        """Partial update — Firefly only changes the fields that are sent."""
        return (await self._request("PUT", f"/accounts/{account_id}", json=body)).get("data") or {}

    async def delete_account(self, account_id: int | str) -> None:
        """Deletes the account AND its transactions — callers must check it is empty first."""
        await self._request("DELETE", f"/accounts/{account_id}")

    async def list_account_transactions(self, account_id: int | str) -> list[dict[str, Any]]:
        return [g async for g in self._paged(f"/accounts/{account_id}/transactions")]

    async def count_account_transactions(self, account_id: int | str) -> int:
        body = await self._request("GET", f"/accounts/{account_id}/transactions", params={"limit": 1, "page": 1})
        pag = (body.get("meta") or {}).get("pagination") or {}
        return int(pag.get("total") or len(body.get("data") or []))

    async def get_preference(self, name: str) -> Any:
        """A user preference's data, or ``None`` if it was never set."""
        try:
            body = await self._request("GET", f"/preferences/{name}")
        except FireflyError as exc:
            if exc.status == 404:
                return None
            raise
        return ((body.get("data") or {}).get("attributes") or {}).get("data")

    async def set_preference(self, name: str, data: Any) -> None:
        """Create or replace a user preference (Firefly's store is an upsert)."""
        await self._request("POST", "/preferences", json={"name": name, "data": data})

    async def trigger_rule(self, rule_id: int | str, start: str, end: str) -> None:
        """Apply one rule to existing transactions in [start, end]."""
        await self._request("POST", f"/rules/{rule_id}/trigger", params={"start": start, "end": end})

    # Subscriptions (called "bills" before Firefly 6.3; same objects)

    async def list_subscriptions(self) -> list[dict[str, Any]]:
        return [b async for b in self._paged("/subscriptions")]

    async def create_subscription(self, body: dict[str, Any]) -> dict[str, Any]:
        return (await self._request("POST", "/subscriptions", json=body)).get("data") or {}

    async def update_subscription(self, sub_id: int | str, body: dict[str, Any]) -> dict[str, Any]:
        """Firefly requires ``name`` in every update; other fields are partial."""
        return (await self._request("PUT", f"/subscriptions/{sub_id}", json=body)).get("data") or {}

    async def delete_subscription(self, sub_id: int | str) -> None:
        await self._request("DELETE", f"/subscriptions/{sub_id}")

    # Budgets

    async def list_budgets(self) -> list[dict[str, Any]]:
        return [b async for b in self._paged("/budgets")]

    async def create_budget(self, body: dict[str, Any]) -> dict[str, Any]:
        return (await self._request("POST", "/budgets", json=body)).get("data") or {}

    async def update_budget(self, budget_id: int | str, body: dict[str, Any]) -> dict[str, Any]:
        """Firefly requires ``name`` in every update; other fields are partial."""
        return (await self._request("PUT", f"/budgets/{budget_id}", json=body)).get("data") or {}

    async def delete_budget(self, budget_id: int | str) -> None:
        await self._request("DELETE", f"/budgets/{budget_id}")

    async def list_budget_limits(self, start: str, end: str) -> list[dict[str, Any]]:
        return [x async for x in self._paged("/budget-limits", {"start": start, "end": end})]
