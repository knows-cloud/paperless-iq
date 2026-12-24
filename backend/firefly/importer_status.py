"""Read-only bank importer status (Step 10).

Two sources, both only read:

* ``json`` — the ops side publishes a small JSON document at ``firefly_status_url``.
* ``prometheus`` — ``firefly_status_url`` is a Prometheus base URL; PIQ runs one
  instant query for the ``<prefix>*`` metrics a node-exporter textfile collector
  exports (``last_run_timestamp_seconds``, ``last_success_timestamp_seconds``,
  ``last_run_ok``, ``last_run_imported``, ``session_valid_until_seconds``).

For the JSON source: Only known fields are passed
on, so nothing else in that document ever reaches the browser. Expected keys
(all optional)::

    {"finished": "2026-03-01T06:00:00Z", "ok": true, "imported": 12,
     "last_success": "2026-03-01T06:00:00Z", "consent_valid_until": "2026-05-30T12:00:00Z",
     "errors": 0}
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import Any

import httpx

MAX_BYTES = 64 * 1024
CONSENT_WARN_DAYS = 14
STALE_HOURS = 36


class StatusError(Exception):
    pass


def _ts(v: Any) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        d = datetime.fromisoformat(v)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def summarise(raw: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    finished, success = _ts(raw.get("finished")), _ts(raw.get("last_success"))
    consent = _ts(raw.get("consent_valid_until") or raw.get("session_valid_until"))
    ok = raw.get("ok") if isinstance(raw.get("ok"), bool) else None
    errors = raw.get("errors")
    errors = len(errors) if isinstance(errors, list) else errors if isinstance(errors, int) else None
    imported = raw.get("imported") if isinstance(raw.get("imported"), int) else None
    days_left = (consent - now).days if consent else None
    warnings = []
    if days_left is not None and days_left < CONSENT_WARN_DAYS:
        warnings.append("consent_expiring" if days_left >= 0 else "consent_expired")
    if ok is False:
        warnings.append("last_run_failed")
    if success and (now - success).total_seconds() > STALE_HOURS * 3600:
        warnings.append("stale")
    return {
        "finished": _iso(finished), "ok": ok, "imported": imported, "errors": errors,
        "last_success": _iso(success), "consent_valid_until": _iso(consent),
        "consent_days_left": days_left, "warnings": warnings,
    }


async def _get_json(url: str, params: dict[str, str] | None, transport: httpx.AsyncBaseTransport | None) -> Any:
    """GET a JSON document (no redirects, size-capped)."""
    try:
        async with (
            # The Firefly data importer, not Paperless.
            httpx.AsyncClient(timeout=10.0, follow_redirects=False, transport=transport) as client,  # noqa: TID251
            client.stream("GET", url, params=params, headers={"Accept": "application/json"}) as resp,
        ):
            if resp.status_code != 200:
                raise StatusError(f"Status URL returned HTTP {resp.status_code}.")
            body = b""
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise StatusError("Status document is too large.")
    except httpx.HTTPError as exc:
        raise StatusError(f"Could not fetch the status URL ({type(exc).__name__}).") from exc
    try:
        return json.loads(body)
    except ValueError as exc:
        raise StatusError("Status document is not valid JSON.") from exc


async def fetch_status(url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Status from a JSON document."""
    data = await _get_json(url, None, transport)
    if not isinstance(data, dict):
        raise StatusError("Status document must be a JSON object.")
    return summarise(data)


METRICS = {
    "last_run_timestamp_seconds": "finished",
    "last_success_timestamp_seconds": "last_success",
    "session_valid_until_seconds": "consent_valid_until",
    "last_run_ok": "ok",
    "last_run_imported": "imported",
}


def from_prometheus(result: list[dict[str, Any]], prefix: str) -> dict[str, Any]:
    """Map an instant-query vector to the JSON document shape (newest value per metric)."""
    raw: dict[str, Any] = {}
    for series in result:
        name = str((series.get("metric") or {}).get("__name__") or "").removeprefix(prefix)
        key = METRICS.get(name)
        try:
            value = float((series.get("value") or [0, "nan"])[1])
        except (TypeError, ValueError, IndexError):
            continue
        if key is None or math.isnan(value):
            continue
        if key in ("finished", "last_success", "consent_valid_until"):
            if value > 0:
                iso = datetime.fromtimestamp(value, UTC).isoformat()
                raw[key] = max(raw.get(key) or iso, iso)
        elif key == "ok":
            raw[key] = value >= 1
        else:
            raw[key] = int(value)
    return raw


async def fetch_prometheus(base_url: str, prefix: str, *, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Status from Prometheus: one instant query for the ``<prefix>*`` metrics."""
    names = "|".join(METRICS)
    query = f'{{__name__=~"{prefix}({names})"}}'  # prefix is validated as a metric-name prefix
    data = await _get_json(base_url.rstrip("/") + "/api/v1/query", {"query": query}, transport)
    if not isinstance(data, dict) or data.get("status") != "success":
        raise StatusError("Prometheus query failed.")
    result = (data.get("data") or {}).get("result")
    if not isinstance(result, list) or not result:
        raise StatusError(f"Prometheus has no {prefix}* metrics.")
    return summarise(from_prometheus(result, prefix))
