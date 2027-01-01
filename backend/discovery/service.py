"""Discovery business logic, independent of the HTTP routes."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import update as sa_update

from backend.database import AsyncSessionLocal
from backend.discovery.prompts import (
    _FIRST_QUESTION_PROMPT,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _REWRITE_PROMPT,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _REWRITE_SCHEMA,  # pyright: ignore[reportPrivateUsage]  # package-internal
)
from backend.llm_output import parse_llm_response
from backend.memory_store import MemoryStore
from backend.models import PaperlessIQConfig
from backend.name_matching import resolve_to_existing
from backend.orm_models import ConversationSessionORM, UserMemoryORM
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import LLMProvider
from backend.vectors.base import location_date_meta

logger = logging.getLogger(__name__)

_MAX_QUERY_CHARS = 300


class SelfQuery(BaseModel):
    """Reply of the rewrite call: the search query and the filters it asks for (D-57).

    A filter field of the wrong type counts as not set; it must not cost the query.
    """

    # The reply quotes the user's question: keep it out of the logged validation error.
    model_config = ConfigDict(frozen=True, str_strip_whitespace=True, hide_input_in_errors=True)

    search_query: str
    correspondent: str = ""
    document_type: str = ""
    tags: list[str] = []
    date_from: str = ""
    date_to: str = ""

    @field_validator("correspondent", "document_type", "date_from", "date_to", mode="before")
    @classmethod
    def _text_or_unset(cls, value: object) -> str:
        return value if isinstance(value, str) else ""

    @field_validator("tags", mode="before")
    @classmethod
    def _texts_only(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return [item for item in cast("list[object]", value) if isinstance(item, str)]


async def rewrite_question(
    provider: LLMProvider,
    question: str,
    history: list[dict[str, str]],
    summary: str | None,
    timeout: float | None,
) -> SelfQuery:
    """``question`` as a standalone search query with filters (D-56, D-57).

    Without ``history`` and ``summary`` (a first question) the query is the
    question as typed and only the filters come from the model. Best effort: if
    the call or its reply is unusable, the question is returned without filters.
    """
    lines = [f"[Earlier context]: {summary}"] if summary else []
    lines.extend(f"{'User' if h['role'] == 'user' else 'Assistant'}: {h['content'][:400]}" for h in history)
    template = _REWRITE_PROMPT if lines else _FIRST_QUESTION_PROMPT
    prompt = template.format(
        conversation="\n".join(lines), question=question, today=datetime.now(UTC).date().isoformat()
    )
    try:
        raw = await asyncio.wait_for(provider.complete(prompt, 1000, output_schema=_REWRITE_SCHEMA), timeout=timeout)
        reply = SelfQuery.model_validate(parse_llm_response(raw))
        if not lines:
            return reply.model_copy(update={"search_query": question})
        if 0 < len(reply.search_query) <= _MAX_QUERY_CHARS:
            return reply
        logger.warning("Discovery: the rewrite reply holds no usable search query")
    except Exception:
        logger.warning("Discovery: query rewrite failed", exc_info=True)
    return SelfQuery(search_query=question)


async def search_filter(query: SelfQuery, paperless: PaperlessNGXClient | None) -> dict[str, Any]:
    """``query``'s filters as a vector store ``entity_filter`` (D-57).

    Names are mapped to existing Paperless entities; what cannot be resolved,
    and dates that are no dates, are dropped.
    """
    result: dict[str, Any] = {}
    # Same conversion as the stored ``created_ts``.
    start = location_date_meta({"created": query.date_from}).get("created_ts")
    end = location_date_meta({"created": query.date_to}).get("created_ts")
    if start is None or end is None or start <= end:
        if start is not None:
            result["created_ts_gte"] = start
        if end is not None:
            result["created_ts_lte"] = end

    if paperless is None or not (query.correspondent or query.document_type or query.tags):
        return result
    try:
        maps = await paperless.entity_maps()
    except Exception:
        logger.warning("Discovery: entity lists unavailable, searching without entity filters", exc_info=True)
        return result

    if query.correspondent and (
        match := resolve_to_existing(query.correspondent, list(maps["correspondents"].values()), short_forms=True)
    ):
        result["correspondent"] = match
    if query.document_type and (
        match := resolve_to_existing(query.document_type, list(maps["document_types"].values()))
    ):
        result["document_type"] = match
    tags = maps["tags"]
    wanted = {resolve_to_existing(tag, list(tags.values())) for tag in query.tags}
    if tag_ids := [tag_id for tag_id, name in tags.items() if name in wanted]:
        result["tag_ids"] = tag_ids
    return result


async def _extract_memories_from_session(  # pyright: ignore[reportUnusedFunction]  # used by sibling modules
    session: ConversationSessionORM,
    provider: LLMProvider,
    memory_store: MemoryStore | None,
    config: PaperlessIQConfig,
) -> int:
    """Extract memorable facts from a conversation session and persist them.

    Called from two paths: explicit session close (DELETE /api/discover/sessions/{id})
    and the periodic _session_expiry_loop (sessions older than 24 hours).
    Returns the number of memories created or updated.
    """
    if not config.memory_enabled:
        return 0
    if memory_store is None:
        return 0

    # Build the full conversation text (summary + verbatim turns)
    parts: list[str] = []
    if getattr(session, "summary", None):
        parts.append(f"[Earlier summary]: {session.summary}")
    for t in (session.turns or []):
        role = "User" if t.get("role") == "user" else "Assistant"
        parts.append(f"{role}: {t.get('content', '')[:600]}")

    if not parts:
        return 0

    # Build language instruction — mirror analyzer.py pattern
    lang = (config.target_language or "").strip()
    lang_instruction = (
        f"Write every fact in {lang}.\n"
        if lang
        else ""
    )

    extraction_prompt = (
        "Analyze this conversation and extract memorable facts about the user's document archive.\n"
        "Output ONLY concrete, specific facts useful for future conversations — one per line.\n"
        "Rules for each fact:\n"
        "- Keep it atomic and under 150 characters.\n"
        "- Include the source document title or type in parentheses when it is clear from the\n"
        "  conversation (e.g. \"(Telekom invoice)\", \"(Allianz policy letter)\").\n"
        "- Include key identifiers: contract numbers, dates, amounts, parties.\n"
        "- Skip questions, greetings, navigational turns, and vague statements.\n"
        + lang_instruction +
        "If no memorable facts were established, output exactly: NONE\n\n"
        "Good examples:\n"
        "- Mobile contract ends 2025-08, 24 months, €30/month (Telekom invoice)\n"
        "- Home insurance policy #AH-123456, renews annually in March (Allianz letter)\n"
        "- Landlord is Meyer Immobilien GmbH (rental contract)\n"
        "- Net salary €3 420/month as of 2024-01 (pay slip Jan 2024)\n\n"
        f"Conversation:\n{chr(10).join(parts)}\n\nFacts:"
    )

    try:
        raw = (await provider.complete(extraction_prompt, 400)).strip()
    except Exception:
        logger.warning("Memory extraction: LLM call failed", exc_info=True)
        return 0

    if not raw or raw.upper().startswith("NONE"):
        return 0

    facts = [
        line.strip().lstrip("-•*·▸→").strip()
        for line in raw.splitlines()
        if len(line.strip().lstrip("-•*·▸→").strip()) > 5
    ]
    if not facts:
        return 0

    count = 0
    async with AsyncSessionLocal() as db:
        for fact in facts:
            try:
                existing_id = await memory_store.find_similar(fact)
                if existing_id:
                    await db.execute(
                        sa_update(UserMemoryORM)
                        .where(UserMemoryORM.id == existing_id)
                        .values(text=fact, updated_at=datetime.now(UTC))
                    )
                    await db.commit()
                    await memory_store.upsert(existing_id, fact)
                else:
                    mem = UserMemoryORM(
                        text=fact,
                        source_session_id=getattr(session, "id", None),
                        embedding_stored=True,
                    )
                    db.add(mem)
                    await db.commit()
                    await db.refresh(mem)
                    await memory_store.upsert(mem.id, fact)
                count += 1
            except Exception:
                logger.warning("Memory extraction: failed to store fact %r", fact, exc_info=True)

    logger.info("Memory extraction: %d fact(s) from session %s", count, getattr(session, "id", "?"))
    return count
