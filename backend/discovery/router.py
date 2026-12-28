"""HTTP routes of Discovery: semantic search, chat, sessions and memories.

``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm``.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app_state import get_app_state
from backend.database import AsyncSessionLocal, get_session
from backend.discovery.context import cap_per_document, fill_token_budget
from backend.discovery.prompts import _DISCOVERY_DEFAULT_SYSTEM_PROMPT  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.discovery.service import (
    _extract_memories_from_session,  # pyright: ignore[reportPrivateUsage]  # package-internal
    rewrite_question,
    search_filter,
)
from backend.orm_models import ConversationSessionORM, UserMemoryORM
from backend.provider_registry import (
    _llm_provider,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _utility_provider,  # pyright: ignore[reportPrivateUsage]  # package-internal
)
from backend.settings_service import _settings_svc  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.vectors import Candidate
from backend.vectors.base import format_passage_header

logger = logging.getLogger(__name__)

# How many recent turns to keep verbatim before compressing older ones.
_DISCOVER_VERBATIM_WINDOW = 8

class DiscoverBody(BaseModel):
    question: str
    top_n: int | None = Field(None, ge=1, le=50)  # None = the discovery_top_n setting
    # Session-based memory (Phase 2).  When provided the backend loads history
    # from the DB and persists the new turn automatically.
    session_id: str | None = None
    # Inline history fallback (Phase 1).  Used when session_id is absent.
    # Capped server-side to the last 8 entries (4 Q&A pairs).
    history: list[dict[str, str]] = []


class MemoryUpdateBody(BaseModel):
    text: str


def make_router(require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/api/search", tags=["search"],
                dependencies=[Depends(require_perm("can_discover"))])
    async def semantic_search(
        request: Request,
        q: str = Query(..., min_length=1, description="Natural language query"),
        top_n: int = Query(default=5, ge=1, le=50),
    ) -> dict[str, Any]:
        """Search the document archive using semantic similarity."""
        vs = get_app_state(request.app).vector_store
        if vs is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Vector store not configured. Enable smart entity selection in settings.",
            )
        try:
            results = await vs.query(q, top_n)
            return {
                "results": [r.model_dump(mode="json") for r in results],
                "query": q,
                "top_n": top_n,
            }
        except Exception as exc:
            logger.exception("Semantic search failed")
            raise HTTPException(status_code=500, detail=f"Search failed: {exc}")

    # ---------------------------------------------------------------------------
    # Discovery session management
    # ---------------------------------------------------------------------------

    @router.delete("/api/discover/sessions/{session_id}", tags=["search"],
                   dependencies=[Depends(require_perm("can_discover"))])
    async def delete_discover_session(session_id: str, request: Request) -> dict[str, Any]:
        """Close a Discovery session: extract long-term memories, then delete."""
        config = _settings_svc.config
        providers = get_app_state(request.app).providers
        memory_store = get_app_state(request.app).memory_store

        async with AsyncSessionLocal() as db:
            session = await db.get(ConversationSessionORM, session_id)
            if session and providers and memory_store:
                provider = _llm_provider(providers, config)
                if provider:
                    try:
                        await _extract_memories_from_session(session, provider, memory_store, config)
                    except Exception:
                        logger.warning("Session close: memory extraction failed", exc_info=True)

            await db.execute(
                sa_delete(ConversationSessionORM).where(ConversationSessionORM.id == session_id)
            )
            await db.commit()

        return {"deleted": session_id}

    # ---------------------------------------------------------------------------
    # Long-term memory management
    # ---------------------------------------------------------------------------

    @router.get("/api/memories", tags=["memory"],
                dependencies=[Depends(require_perm("can_discover"))])
    async def list_memories(
        db: Annotated[AsyncSession, Depends(get_session)],
    ) -> list[dict[str, Any]]:
        """Return all stored long-term memory facts, newest first."""
        rows = await db.execute(select(UserMemoryORM).order_by(UserMemoryORM.created_at.desc()))
        return [
            {
                "id": m.id,
                "text": m.text,
                "created_at": m.created_at.isoformat(),
                "updated_at": m.updated_at.isoformat(),
                "source_session_id": m.source_session_id,
            }
            for m in rows.scalars()
        ]

    @router.put("/api/memories/{memory_id}", tags=["memory"],
                dependencies=[Depends(require_perm("can_discover"))])
    async def update_memory(
        memory_id: str,
        body: MemoryUpdateBody,
        request: Request,
        db: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, Any]:
        """Edit the text of a memory and re-embed it."""
        memory_store = get_app_state(request.app).memory_store
        mem = await db.get(UserMemoryORM, memory_id)
        if mem is None:
            raise HTTPException(status_code=404, detail="Memory not found.")
        await db.execute(
            sa_update(UserMemoryORM)
            .where(UserMemoryORM.id == memory_id)
            .values(text=body.text.strip(), updated_at=datetime.now(UTC))
        )
        await db.commit()
        if memory_store:
            try:
                await memory_store.upsert(memory_id, body.text.strip())
            except Exception:
                logger.warning("Failed to re-embed memory %s", memory_id, exc_info=True)
        return {"id": memory_id, "text": body.text.strip()}

    @router.delete("/api/memories/{memory_id}", tags=["memory"],
                   dependencies=[Depends(require_perm("can_discover"))])
    async def delete_memory(
        memory_id: str,
        request: Request,
        db: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, Any]:
        """Delete a single memory from both the DB and the vector store."""
        memory_store = get_app_state(request.app).memory_store
        await db.execute(sa_delete(UserMemoryORM).where(UserMemoryORM.id == memory_id))
        await db.commit()
        if memory_store:
            try:
                await memory_store.delete(memory_id)
            except Exception:
                logger.warning("Failed to delete memory %s from vector store", memory_id, exc_info=True)
        return {"deleted": memory_id}

    @router.delete("/api/memories", tags=["memory"],
                   dependencies=[Depends(require_perm("can_discover"))])
    async def clear_all_memories(
        request: Request,
        db: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, Any]:
        """Delete every long-term memory from both the DB and the vector store."""
        memory_store = get_app_state(request.app).memory_store
        await db.execute(sa_delete(UserMemoryORM))
        await db.commit()
        if memory_store:
            try:
                await memory_store.delete_all()
            except Exception:
                logger.warning("Failed to clear memory vector store", exc_info=True)
        return {"cleared": True}

    # ---------------------------------------------------------------------------
    # Document discovery (RAG)
    # ---------------------------------------------------------------------------

    @router.post("/api/discover", tags=["search"],
                 dependencies=[Depends(require_perm("can_discover"))])
    async def discover(body: DiscoverBody, request: Request) -> dict[str, Any]:
        """RAG-powered document discovery: find relevant docs and answer the question.

        1. Embeds the question and finds similar documents via vector store
        2. Builds a context from the top-N document passages
        3. Sends the question + context to the LLM for a grounded answer with quotes
        """
        # An empty/whitespace question would be sent to the embedder as empty text,
        # which some backends (e.g. Bedrock Titan/Cohere) reject with an opaque
        # "Malformed request" ValidationException. Reject it up front instead.
        if not body.question or not body.question.strip():
            raise HTTPException(status_code=400, detail="Question must not be empty.")

        vs = get_app_state(request.app).vector_store
        if vs is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Vector store not available.",
            )
        providers = get_app_state(request.app).providers
        if not providers:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="LLM provider not configured.",
            )

        config = _settings_svc.config
        provider = _llm_provider(providers, config)
        if provider is None:
            raise HTTPException(status_code=503, detail="LLM provider not available.")

        # ── Load session (Phase 2) or fall back to inline history (Phase 1) ──────
        session_id: str | None = body.session_id
        stored_turns: list[dict[str, str]] = []
        stored_summary: str | None = None

        if session_id:
            async with AsyncSessionLocal() as db:
                sess_row = await db.get(ConversationSessionORM, session_id)
                if sess_row:
                    stored_turns = sess_row.turns or []
                    stored_summary = sess_row.summary
                # else: unknown session ID — treat as a fresh session with that ID

            history = stored_turns
        else:
            # Phase 1 fallback: inline history from request body
            history = [
                h for h in body.history[-_DISCOVER_VERBATIM_WINDOW:]
                if h.get("role") in ("user", "assistant") and h.get("content", "").strip()
            ]

        # ── Follow-ups are rewritten into a standalone search query (D-56) ──────
        # Not only when the search finds nothing: with dense or hybrid scores it
        # almost always finds something, also for "when does it expire?".
        search_question = body.question
        filters: dict[str, Any] = {}
        utility = _utility_provider(providers, config)
        if utility and (history or stored_summary):
            rewrite = await rewrite_question(
                utility, body.question, history, stored_summary, config.llm_timeout_seconds or None
            )
            search_question = rewrite.search_query
            filters = await search_filter(rewrite, get_app_state(request.app).paperless_client)
            if filters:  # the values are the user's data
                logger.info("Discovery: filtering by %s", ", ".join(filters))

        # ── Retrieve relevant long-term memories ────────────────────────────────
        memory_store = get_app_state(request.app).memory_store
        injected_memories: list[str] = []
        if memory_store and config.memory_enabled:
            try:
                mem_pairs = await memory_store.query(search_question, top_n=5)
                relevant_ids = [mid for mid, score in mem_pairs if score > 0.50]
                if relevant_ids:
                    async with AsyncSessionLocal() as db:
                        rows = await db.execute(
                            select(UserMemoryORM).where(UserMemoryORM.id.in_(relevant_ids))
                        )
                        injected_memories = [row.text for row in rows.scalars()]
            except Exception:
                logger.warning("Discovery: memory retrieval failed", exc_info=True)

        # ── Search ──────────────────────────────────────────────────────────────
        top_n = body.top_n or config.discovery_top_n

        async def _search(q: str) -> list[Candidate]:
            try:
                # The store applies search_min_score; ``score`` here may only be relative.
                return await vs.query_chunks(q, top_n * 4, filters or None, top_n_documents=top_n)
            except Exception as exc:
                exc_str = str(exc)
                if "dimension" in exc_str.lower() and (
                    "expected" in exc_str.lower() or "got" in exc_str.lower()
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Vector dimension mismatch: the embedding model was changed after "
                            "the index was built. Go to Settings → Processing and click "
                            "'Re-index Vector Store' to rebuild with the new model."
                        ),
                    )
                raise HTTPException(status_code=500, detail=f"Vector search failed: {exc}")

        chunks = await _search(search_question)

        logger.info("Discovery: %d chunks", len(chunks))
        for c in chunks[:top_n]:
            logger.info("  chunk: doc_id=%s score=%.3f title=%r", c.document_id, c.score, c.title)

        if not chunks:
            lang = (config.target_language or "").strip()
            no_results_msg = (
                "Keine relevanten Dokumente für Ihre Frage gefunden." if lang.startswith("de")
                else "No relevant documents found for your question."
            )
            return {
                "answer": no_results_msg,
                "sources": [],
                "question": body.question,
                "session_id": session_id,
            }

        # Determine the public base URL for browser-facing deeplinks.
        # PAPERLESS_URL is the internal Docker network address; paperless_public_url is what
        # the user's browser can actually reach.
        internal_base = os.getenv("PAPERLESS_URL", "").rstrip("/")
        public_base = (config.paperless_public_url or "").rstrip("/")

        def _public_deeplink(url: str) -> str:
            """Rewrite an internal deeplink to use the public base URL."""
            if public_base and internal_base and url.startswith(internal_base):
                return public_base + url[len(internal_base):]
            return url

        # The model reads at most three chunks per document, widened by their neighbours, up to
        # the token budget (D-61). The sources list exactly the documents it reads.
        hits = cap_per_document(chunks)
        passages = fill_token_budget(await vs.with_neighbours(hits), hits, config.discovery_context_tokens)
        # The sources keep the match itself, not the widened passage.
        matches = {(c.document_id, c.chunk_index): c.passage for c in reversed(hits)}
        # Insertion order is citation order: [N] always refers to seen_doc_ids[N-1].
        seen_doc_ids: list[int] = []
        # Best passage per document (for snippet and score in the sources panel)
        best_per_doc: dict[int, Candidate] = {}
        for passage in passages:
            doc_id = passage.document_id
            if doc_id not in seen_doc_ids:
                seen_doc_ids.append(doc_id)
            if doc_id not in best_per_doc or passage.score > best_per_doc[doc_id].score:
                best_per_doc[doc_id] = passage
        logger.info("Discovery: %d passages of %d documents in the context", len(passages), len(seen_doc_ids))
        context_parts = [
            f"[{seen_doc_ids.index(p.document_id) + 1}] {format_passage_header(p)} (ID {p.document_id})\n{p.passage}"
            for p in passages
        ]

        # Build source list in citation order so [1] → sources[0], [2] → sources[1], etc.
        # This guarantees the panel always has exactly as many entries as the highest citation number.
        sources: list[dict[str, Any]] = []
        for doc_id in seen_doc_ids:
            info = best_per_doc[doc_id]
            sources.append({
                "document_id": doc_id,
                "title": info.title,
                "score": round(info.score, 3),
                "deeplink_url": _public_deeplink(info.deeplink_url),
                "snippet": matches[doc_id, info.chunk_index][:1500],
            })

        context = "\n\n".join(context_parts)
        lang = (config.target_language or "").strip()
        lang_rule = (
            f"- Always write your answer in {lang}.\n"
            if lang
            else "- Respond in the same language the user used for their question.\n"
        )

        # ── Build multi-turn messages ────────────────────────────────────────────
        # System message holds the persistent instructions + any rolling summary of
        # turns that were compressed away in earlier rounds.
        prompt_body = (config.discovery_system_prompt or "").strip() or _DISCOVERY_DEFAULT_SYSTEM_PROMPT
        system_content = lang_rule + prompt_body
        if injected_memories:
            system_content += (
                "\n\nWhat I already know about your documents (from past conversations):\n"
                + "\n".join(f"- {m}" for m in injected_memories)
            )
        if stored_summary:
            system_content += (
                "\n\nContext from earlier in this conversation "
                "(summary of prior exchanges):\n" + stored_summary
            )

        # Current user message: fresh document context + the actual question
        current_user_msg = f"Documents:\n{context}\n\nQuestion: {body.question}"

        llm_messages: list[dict[str, str]] = [{"role": "system", "content": system_content}]
        llm_messages.extend(history)
        llm_messages.append({"role": "user", "content": current_user_msg})

        try:
            _llm_timeout = config.llm_timeout_seconds or None
            answer = await asyncio.wait_for(provider.chat(llm_messages, 2048), timeout=_llm_timeout)
        except TimeoutError:
            raise HTTPException(
                status_code=504,
                detail=(
                    f"LLM did not respond within {config.llm_timeout_seconds}s. "
                    "The model may be loading or the response is very long. "
                    "Increase 'LLM Timeout' in Settings → AI Provider, or try a smaller model."
                ),
            )
        except Exception as exc:
            logger.exception("Discovery LLM call failed")
            raise HTTPException(status_code=500, detail=f"LLM call failed: {exc}")

        # ── Persist session ──────────────────────────────────────────────────────
        # Auto-create a session ID on the first turn so memory extraction works
        # even when the frontend didn't explicitly create a session upfront.
        if session_id is None:
            session_id = str(uuid4())

        if session_id is not None:  # pyright: ignore[reportUnnecessaryComparison]  # runtime guard kept
            new_turns: list[dict[str, str]] = [
                *stored_turns,
                {"role": "user", "content": body.question},
                {"role": "assistant", "content": answer},
            ]
            new_summary = stored_summary

            # When the verbatim window overflows, compress the oldest turns.
            if len(new_turns) > _DISCOVER_VERBATIM_WINDOW:
                to_compress = new_turns[:-_DISCOVER_VERBATIM_WINDOW]
                new_turns   = new_turns[-_DISCOVER_VERBATIM_WINDOW:]
                try:
                    compress_parts: list[str] = []
                    if stored_summary:
                        compress_parts.append(f"[Prior summary]: {stored_summary}")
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
                    new_summary = (await provider.complete(summarize_prompt, 300)).strip() or stored_summary
                    logger.info("Discovery: compressed %d turns into summary", len(to_compress))
                except Exception:
                    logger.warning("Discovery: summarisation failed, keeping old summary", exc_info=True)
                    new_summary = stored_summary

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

        return {
            "answer": answer,
            "sources": sources,
            "question": body.question,
            "session_id": session_id,
        }

    return router
