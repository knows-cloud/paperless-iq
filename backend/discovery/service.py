"""Discovery business logic, independent of the HTTP routes."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import update as sa_update

from backend.analyzer import _parse_llm_response  # pyright: ignore[reportPrivateUsage]  # the one JSON reply parser
from backend.database import AsyncSessionLocal
from backend.discovery.prompts import (
    _REWRITE_PROMPT,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _REWRITE_SCHEMA,  # pyright: ignore[reportPrivateUsage]  # package-internal
)
from backend.memory_store import MemoryStore
from backend.models import PaperlessIQConfig
from backend.orm_models import ConversationSessionORM, UserMemoryORM
from backend.protocols import LLMProvider

logger = logging.getLogger(__name__)

_MAX_QUERY_CHARS = 300


async def rewrite_question(
    provider: LLMProvider,
    question: str,
    history: list[dict[str, str]],
    summary: str | None,
    timeout: float | None,
) -> str:
    """The follow-up ``question`` as a standalone search query (D-56).

    Best effort: if the call or its reply is unusable, the question itself is returned.
    """
    lines = [f"[Earlier context]: {summary}"] if summary else []
    lines.extend(f"{'User' if h['role'] == 'user' else 'Assistant'}: {h['content'][:400]}" for h in history[-6:])
    prompt = _REWRITE_PROMPT.format(conversation="\n".join(lines), question=question)
    try:
        raw = await asyncio.wait_for(provider.complete(prompt, 200, output_schema=_REWRITE_SCHEMA), timeout=timeout)
        reply = _parse_llm_response(raw)
        # Valid JSON need not be an object, whatever the annotation says.
        query = reply.get("search_query") if isinstance(reply, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance]
        if isinstance(query, str) and 0 < len(query := query.strip()) <= _MAX_QUERY_CHARS:
            return query
        logger.warning("Discovery: the rewrite reply holds no usable search query")
    except Exception:
        logger.warning("Discovery: query rewrite failed", exc_info=True)
    return question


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
