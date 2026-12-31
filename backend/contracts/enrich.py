"""Adds the contract fields to the suggestion of a contract-like document (D-68).

Only the suggestion changes: review, approval and auto-apply write it like any other field.
A cancellation confirmation also proposes ``inaktiv`` for its contract's document (D-72).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date
from http import HTTPStatus
from typing import Any

import httpx
from sqlalchemy.exc import SQLAlchemyError

from backend.contracts import fields, ownership, proposals, store
from backend.contracts.extraction import extract_terms
from backend.contracts.ownership import accepts, field_value
from backend.contracts.selection import (
    ContractDocument,
    contract_key,
    contract_values,
    newest_first,
    newest_per_contract,
    normalise_number,
)
from backend.contracts.terms import UNCERTAIN, Term
from backend.llm_output import MAX_QUOTE_CHARS
from backend.models import MetadataSuggestion, PaperlessIQConfig, iso_date
from backend.name_matching import same_ignoring_case
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import LLMProvider

logger = logging.getLogger(__name__)

_FOLDED_FIELDS = {name.casefold() for name in fields.FIELDS}


def _without_contract_fields(suggestion: MetadataSuggestion) -> MetadataSuggestion:
    """The general analysis does not decide these fields: drop its values and their notes."""

    def keep(key: str) -> bool:
        return key.removeprefix("cf:").casefold() not in _FOLDED_FIELDS

    def keep_notes(raw: str | None) -> str | None:
        notes = {k: v for k, v in json.loads(raw or "{}").items() if not k.startswith("cf:") or keep(k)}
        return json.dumps(notes, ensure_ascii=False) if notes else None

    return suggestion.model_copy(update={
        "custom_fields": {k: v for k, v in suggestion.custom_fields.items() if keep(k)},
        "confidence_json": keep_notes(suggestion.confidence_json),
        "evidence_json": keep_notes(suggestion.evidence_json),
    })


def _document_date(value: object) -> date | None:
    # Older Paperless versions return ``created`` with a time.
    day = iso_date(str(value or "")[:10])
    return date.fromisoformat(day) if day else None


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _printed_number(
    document: Mapping[str, Any],
    definitions: Mapping[str, Mapping[str, Any]],
    terms: Mapping[str, Term],
) -> str:
    """The document's contract number: its own field, else the certain one from the text."""
    definition = definitions.get(fields.CONTRACT_NUMBER.casefold())
    held = field_value(document, definition["id"]) if definition else ""
    return held if normalise_number(held) else terms[fields.CONTRACT_NUMBER].value or ""


async def read_document(
    document: Mapping[str, Any],
    definitions: Mapping[str, Mapping[str, Any]],
    provider: LLMProvider,
    config: PaperlessIQConfig,
    today: date,
) -> ContractDocument:
    """The stored result of a document with its metadata as of now, or a fresh one (saved)."""
    content: str = document.get("content") or ""
    document_date = _document_date(document.get("created"))
    if known := await store.stored(document["id"], text_hash=content_hash(content)):
        number = normalise_number(_printed_number(document, definitions, known.terms)) or None
        return replace(
            known, correspondent_id=document.get("correspondent"), number=number, document_date=document_date
        )
    terms, cancellation = await extract_terms(
        provider, content, today=today, max_chars=config.context_window_chars, document_id=document["id"]
    )
    read = ContractDocument(
        document_id=document["id"],
        correspondent_id=document.get("correspondent"),
        number=normalise_number(_printed_number(document, definitions, terms)) or None,
        document_date=document_date,
        terms=terms,
        cancellation=cancellation,
    )
    await store.save(read, text_hash=content_hash(content))
    return read


class ContractEnricher:
    """``ManualAnalysisService`` calls this after the analyzer."""

    def __init__(
        self,
        get_config: Callable[[], PaperlessIQConfig],
        providers: Mapping[str, LLMProvider],
        paperless: PaperlessNGXClient,
    ) -> None:
        self._get_config = get_config
        self._providers = providers
        self._paperless = paperless

    async def __call__(self, suggestion: MetadataSuggestion, text: str | None = None) -> MetadataSuggestion:
        """``text`` is what was analyzed, if it is not the document's text in Paperless."""
        config = self._get_config()
        if not config.contracts_enabled:
            return suggestion
        suggestion = _without_contract_fields(suggestion)
        try:
            return await self._enrich(suggestion, text, config)
        except Exception as exc:
            # A ValueError here quotes the LLM reply and a database error its parameters:
            # both would put document text in the log.
            logger.warning(
                "Contract fields failed for document %d (%s); suggestion has none.",
                suggestion.document_id, type(exc).__name__,
                exc_info=not isinstance(exc, (ValueError, SQLAlchemyError)),
            )
            return suggestion

    async def _enrich(
        self, suggestion: MetadataSuggestion, text: str | None, config: PaperlessIQConfig
    ) -> MetadataSuggestion:
        document = await self._paperless.get_document(suggestion.document_id)
        maps = await self._paperless.entity_maps_for(document)

        def entity_id(entity: str, suggested: str | None, current: int | None) -> int | None:
            if not suggested:
                return current
            names = {name: i for i, name in maps[entity].items()}
            found = same_ignoring_case(suggested, list(names))
            return None if found is None else names[found]  # None: a new entity

        type_id = entity_id("document_types", suggestion.document_type, document.get("document_type"))
        if type_id not in config.contract_document_type_ids:
            return suggestion

        provider = self._providers[suggestion.llm_provider]
        content: str = document.get("content") or ""
        today = date.today()
        terms, cancellation = await extract_terms(
            provider,
            content if text is None else text,
            today=today,
            max_chars=config.context_window_chars,
            document_id=suggestion.document_id,
        )
        definitions = {
            d["name"].casefold(): d for d in await self._paperless.list_custom_field_definitions()
        }
        printed = _printed_number(document, definitions, terms)
        analyzed = ContractDocument(
            document_id=suggestion.document_id,
            correspondent_id=entity_id("correspondents", suggestion.correspondent, document.get("correspondent")),
            number=normalise_number(printed) or None,
            document_date=_document_date(suggestion.created or document.get("created")),
            terms=terms,
            cancellation=cancellation,
        )
        await store.save(analyzed, text_hash=content_hash(content))

        others: list[ContractDocument] = []
        if analyzed.correspondent_id is not None:
            if analyzed.number:
                others = await self._rest_of_contract(analyzed, printed, definitions, provider, config, today)
            elif await self._has_other_contract_document(analyzed, config):
                # Without a number it is unclear which contract is meant.
                unclear = {name: UNCERTAIN if term.value else term for name, term in terms.items()}
                analyzed = replace(analyzed, terms=unclear)

        values, review = contract_values(analyzed, others, today=today)
        if analyzed.cancellation and not await self._propose_cancellation(analyzed, others, definitions):
            review = True
        return await self._add(suggestion, document, definitions, values, review=review)

    async def _propose_cancellation(
        self,
        confirmation: ContractDocument,
        others: list[ContractDocument],
        definitions: Mapping[str, Mapping[str, Any]],
    ) -> bool:
        """False if a person has to look: the contract is unclear, or a proposal was rejected."""
        if confirmation.terms[fields.STATUS].value != fields.STATUS_INACTIVE:
            return False
        # ``others`` is empty without a correspondent or a number.
        target = newest_per_contract(others, past_ends=True).get(contract_key(confirmation))
        if target is None:
            return False
        # A target newer than the confirmation means the contract runs again.
        if newest_first([confirmation, target])[0] is confirmation:
            return await proposals.propose_cancellation(
                confirmation, target, definitions, self._paperless.get_document
            )
        return True

    async def _has_other_contract_document(
        self, analyzed: ContractDocument, config: PaperlessIQConfig
    ) -> bool:
        page = await self._paperless.get_documents_page({
            "correspondent__id": analyzed.correspondent_id,
            "document_type__id__in": ",".join(map(str, config.contract_document_type_ids)),
            "page_size": 2,
        })
        return any(d["id"] != analyzed.document_id for d in page["results"])

    async def _rest_of_contract(  # noqa: PLR0913, PLR0917 -- private, one caller: passes its own context on
        self,
        analyzed: ContractDocument,
        printed: str,
        definitions: Mapping[str, Mapping[str, Any]],
        provider: LLMProvider,
        config: PaperlessIQConfig,
        today: date,
    ) -> list[ContractDocument]:
        """The other documents of the contract: known here, or with its number in Paperless."""
        number = analyzed.number or ""
        number_field = definitions.get(fields.CONTRACT_NUMBER.casefold())

        ids = set(await store.ids_with_number(number))
        if number_field is not None:
            query = json.dumps([number_field["name"], "exact", printed], ensure_ascii=False)
            params = {
                "custom_field_query": query,
                "correspondent__id": analyzed.correspondent_id,
                "page_size": 100,
            }
            async for page in self._paperless.document_pages(params):
                # Checked again: a Paperless that does not know the filter returns everything.
                ids |= {
                    d["id"] for d in page
                    if normalise_number(field_value(d, number_field["id"])) == number
                }

        others: list[ContractDocument] = []
        for document_id in sorted(ids - {analyzed.document_id}):
            try:
                document = await self._paperless.get_document(document_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == HTTPStatus.NOT_FOUND:
                    continue  # deleted since
                raise
            if (
                document.get("correspondent") != analyzed.correspondent_id
                or document.get("document_type") not in config.contract_document_type_ids
            ):
                continue
            other = await read_document(document, definitions, provider, config, today)
            if other.number == number:
                others.append(replace(other, correspondent_id=analyzed.correspondent_id))
        return others

    async def _add(
        self,
        suggestion: MetadataSuggestion,
        document: Mapping[str, Any],
        definitions: Mapping[str, Mapping[str, Any]],
        values: Mapping[str, tuple[str, str]],
        *,
        review: bool,
    ) -> MetadataSuggestion:
        custom = dict(suggestion.custom_fields)
        confidence: dict[str, str] = json.loads(suggestion.confidence_json or "{}")
        evidence: dict[str, str] = json.loads(suggestion.evidence_json or "{}")
        missing: list[str] = []
        written = await ownership.written(suggestion.document_id)
        for name, (value, quote) in values.items():
            definition = definitions.get(name.casefold())
            if definition is None or not accepts(definition, value):
                missing.append(name)
                continue
            if not ownership.may_write(definition, field_value(document, definition["id"]), written.get(name)):
                continue  # a human's (D-69)
            key = definition["name"]
            custom[key] = value
            confidence[f"cf:{key}"] = "high"  # it passed the certainty gate
            if quote:
                evidence[f"cf:{key}"] = " ".join(quote.split())[:MAX_QUOTE_CHARS]
        if missing:
            logger.warning(
                "Contract fields or options missing in Paperless, skipped for document %d: %s",
                suggestion.document_id, ", ".join(missing),
            )
        tags = suggestion.tags
        if review and same_ignoring_case(fields.REVIEW_TAG, tags) is None:
            tags = [*tags, fields.REVIEW_TAG]
        return suggestion.model_copy(update={
            "tags": tags,
            "custom_fields": custom,
            "confidence_json": json.dumps(confidence, ensure_ascii=False) if confidence else None,
            "evidence_json": json.dumps(evidence, ensure_ascii=False) if evidence else None,
        })
