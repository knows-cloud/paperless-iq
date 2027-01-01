"""Storing the turns of a Discovery conversation."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import update as sa_update

from backend.database import AsyncSessionLocal
from backend.orm_models import ConversationSessionORM
from backend.protocols import LLMProvider

logger = logging.getLogger(__name__)

# How many recent turns to keep verbatim before compressing older ones.
VERBATIM_WINDOW = 8


@dataclass(frozen=True)
class StoredSession:
    """A conversation as it was before the current question."""

    id: str | None  # None: not saved yet
    turns: list[dict[str, str]]
    summary: str | None


async def save_turn(session: StoredSession, question: str, answer: str, provider: LLMProvider) -> str:
    """Append a question and its answer to the session and save it; returns the session ID.

    Turns that no longer fit the verbatim window are compressed into the summary.
    Best effort: a failure is logged, not raised.
    """
    # Auto-create a session ID on the first turn so memory extraction works
    # even when the frontend didn't explicitly create a session upfront.
    session_id = str(uuid4()) if session.id is None else session.id

    new_turns: list[dict[str, str]] = [
        *session.turns,
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
    ]
    new_summary = session.summary

    # When the verbatim window overflows, compress the oldest turns.
    if len(new_turns) > VERBATIM_WINDOW:
        to_compress = new_turns[:-VERBATIM_WINDOW]
        new_turns = new_turns[-VERBATIM_WINDOW:]
        try:
            compress_parts: list[str] = []
            if session.summary:
                compress_parts.append(f"[Prior summary]: {session.summary}")
            compress_parts.append("\n".join(
                f"{'User' if t['role'] == 'user' else 'Assistant'}: {t['content'][:500]}"
                for t in to_compress
            ))
            summarize_prompt = (
                "Summarize this conversation excerpt in 4-6 concise sentences. "
                "Focus on what was asked, which documents were referenced, and any "
                "key facts established (names, dates, amounts, contract terms). "
                "Output ONLY the summary.\n\n"
                + "\n\n".join(compress_parts)
                + "\n\nSummary:"
            )
            new_summary = (await provider.complete(summarize_prompt, 300)).strip() or session.summary
            logger.info("Discovery: compressed %d turns into summary", len(to_compress))
        except Exception:
            logger.warning("Discovery: summarisation failed, keeping old summary", exc_info=True)
            new_summary = session.summary

    try:
        async with AsyncSessionLocal() as db:
            existing = await db.get(ConversationSessionORM, session_id)
            if existing:
                await db.execute(
                    sa_update(ConversationSessionORM)
                    .where(ConversationSessionORM.id == session_id)
                    .values(
                        turns=new_turns,
                        summary=new_summary,
                        updated_at=datetime.now(UTC),
                    )
                )
            else:
                db.add(ConversationSessionORM(
                    id=session_id,
                    turns=new_turns,
                    summary=new_summary,
                ))
            await db.commit()
    except Exception:
        logger.warning("Discovery: failed to persist session %s", session_id, exc_info=True)

    return session_id
