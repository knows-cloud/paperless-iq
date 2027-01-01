"""Suggestion quality evaluation: analyze curated documents blind and compare with their metadata (D-44).

The analysis runs through ``ManualAnalysisService``, the path the application uses. Nothing is
written to Paperless.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, NamedTuple

import httpx
from pydantic import BaseModel, Field

from backend.auto_apply import reason_to_wait
from backend.manual_analysis import ManualAnalysisService
from backend.models import PaperlessIQConfig
from backend.paperless_client import PaperlessNGXClient
from backend.past_corrections import HEADING as CORRECTIONS_HEADING
from backend.protocols import LLMProvider, VectorStore
from backend.vectors import SimilarDocument

# Metadata field of a suggestion -> the entity list that names its ID.
_SINGLE_FIELDS = {
    "correspondent": "correspondents",
    "document_type": "document_types",
    "storage_path": "storage_paths",
}
_DOCUMENT_KEYS = ("id", "tags", "custom_fields", *_SINGLE_FIELDS)
_LEVELS = ("high", "medium", "low", "unrated")
_ALL_VALUES = "all values"


async def _refuse_writes(request: httpx.Request) -> None:
    if request.method != "GET":
        raise RuntimeError(f"the evaluation is read-only; refusing {request.method} {request.url.path}")


class EvalPaperlessClient(PaperlessNGXClient):
    """Read-only client that hands the analyzer a document without its metadata."""

    def __init__(self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        super().__init__(base_url, token, transport=transport)
        self._http.event_hooks["request"].append(_refuse_writes)

    async def get_document(self, document_id: int) -> dict[str, Any]:
        document = await super().get_document(document_id)
        # An allow list: whatever the analyzer starts to read later must not leak the answer.
        return {"id": document_id, "content": document.get("content") or ""}


class _WithoutOwnDocument:
    """The analyzer's view of the vector store: the document under test is never its own neighbour."""

    def __init__(self, store: VectorStore) -> None:
        self._store = store
        self.document_id = 0
        self.outcome: Literal["used", "failed", "not used"] = "not used"

    async def count(self) -> int:
        return await self._store.count()

    async def query_similar_metadata(
        self,
        text: str,
        top_n: int,
        exclude_tag_id: int | None = None,
        exclude_doc_id: int | None = None,  # noqa: ARG002 - the document under test is always excluded
        min_score: float = 0.0,
    ) -> list[SimilarDocument]:
        # The analyzer swallows errors of this call, so remember them here.
        self.outcome = "failed"
        result = await self._store.query_similar_metadata(
            text, top_n, exclude_tag_id=exclude_tag_id, exclude_doc_id=self.document_id, min_score=min_score
        )
        self.outcome = "used"
        return result


class Metadata(BaseModel):
    correspondent: str | None = None
    document_type: str | None = None
    storage_path: str | None = None
    tags: list[str] = []
    custom_fields: dict[str, str] = {}  # in the comparable form of ``_comparable``


class DocumentResult(BaseModel):
    case: int
    document_id: int
    current: Metadata
    suggested: Metadata = Metadata()
    similar_search: Literal["used", "failed", "not used"] = "not used"
    corrections_used: bool = False  # earlier corrections were in the prompt
    error: str | None = None
    ratings: dict[str, str] = {}  # the model's confidence per field (D-53)
    passes_gate: bool = False  # auto-apply with scope "confident" would write it
    link_fields: frozenset[str] = Field(default=frozenset(), exclude=True)  # never scored
    tags_suggested: bool = Field(default=False, exclude=True)  # ``suggested.tags`` lacks the inbox tag


class Score(NamedTuple):
    hits: int
    total: int

    @property
    def value(self) -> float | None:
        return self.hits / self.total if self.total else None


class Tally(NamedTuple):
    """Suggested values of one confidence level; ``no_reference`` ones are not part of ``total``."""

    hits: int
    total: int
    no_reference: int

    @property
    def value(self) -> float | None:
        return Score(self.hits, self.total).value


def _comparable(value: object, data_type: str) -> str:
    """Value of a custom field in the form both sides are compared in; "" means no value."""
    text = "" if value is None else str(value).strip().casefold()
    if data_type == "boolean" and text:
        return str(text in ("true", "1", "yes", "on"))  # as on approval
    if data_type in ("monetary", "integer", "float"):
        # Paperless stores money as "EUR500.00"; the currency is not compared.
        number = re.sub(r"^[a-z]{3}", "", text).replace(",", ".")
        try:
            return str(Decimal(number).normalize())
        except InvalidOperation:
            return text
    return text


def _current_metadata(
    document: Mapping[str, Any],
    maps: Mapping[str, Mapping[int, str]],
    definitions: Mapping[int, Mapping[str, Any]],
) -> Metadata:
    fields: dict[str, str] = {}
    entries: list[dict[str, Any]] = document.get("custom_fields") or []
    for entry in entries:
        definition = definitions.get(entry["field"])
        # The LLM cannot know document IDs, so links are not scored.
        if definition is None or definition["data_type"] == "documentlink":
            continue
        value = entry.get("value")
        if definition["data_type"] == "select":
            options: list[dict[str, Any]] = definition["extra_data"].get("select_options", [])
            labels = {option.get("id"): option.get("label") for option in options}
            value = labels.get(value, value)
        if text := _comparable(value, definition["data_type"]):
            fields[definition["name"]] = text
    tag_ids: list[int] = document.get("tags") or []
    return Metadata(
        tags=[maps["tags"][i] for i in tag_ids if i in maps["tags"]],
        custom_fields=fields,
        **{field: maps[kind].get(document.get(field) or 0) for field, kind in _SINGLE_FIELDS.items()},
    )


async def sample_documents(client: PaperlessNGXClient, inbox_tag_id: int | None, count: int) -> list[dict[str, Any]]:
    """``count`` documents without the inbox tag.

    Ordered by a hash of the ID: a repeated run picks the same documents, and new documents in the
    archive replace only a few of them.
    """
    curated: list[dict[str, Any]] = []
    async for page in client.document_pages({"page_size": 100}):
        curated += [
            {key: doc.get(key) for key in _DOCUMENT_KEYS}
            for doc in page
            if inbox_tag_id not in (doc.get("tags") or [])
        ]
    curated.sort(key=lambda doc: hashlib.sha256(str(doc["id"]).encode()).digest())
    return curated[:count]


async def run_documents(
    documents: Sequence[Mapping[str, Any]],
    client: EvalPaperlessClient,
    config: PaperlessIQConfig,
    provider: LLMProvider,
    vector_store: VectorStore,
) -> list[DocumentResult]:
    """Analyze the documents one after another."""
    maps = await client.entity_maps()
    definitions = {d["id"]: d for d in await client.list_custom_field_definitions()}
    types = {d["name"].casefold(): d["data_type"] for d in definitions.values()}
    inbox_tag = maps["tags"].get(config.inbox_tag_id or 0, "").casefold()
    links = frozenset(d["name"] for d in definitions.values() if d["data_type"] == "documentlink")
    # Bedrock Knowledge Bases cannot list similar metadata; the analyzer then skips that step.
    store = _WithoutOwnDocument(vector_store) if hasattr(vector_store, "query_similar_metadata") else None
    service = ManualAnalysisService(config, {config.llm_provider: provider}, client, vector_store=store)

    results: list[DocumentResult] = []
    for number, document in enumerate(documents, start=1):
        result = DocumentResult(
            case=number,
            document_id=document["id"],
            current=_current_metadata(document, maps, definitions),
            link_fields=links,
        )
        results.append(result)
        if store is not None:
            store.document_id, store.outcome = document["id"], "not used"
        try:
            suggestion = await service.analyze(document["id"])
        except Exception as exc:
            result.error = f"{type(exc).__name__}: {exc}"
        else:
            result.corrections_used = CORRECTIONS_HEADING in suggestion.prompt_used
            result.ratings = json.loads(suggestion.confidence_json or "{}")
            # On the suggestion as auto-apply would see it, inbox tag included.
            result.passes_gate = reason_to_wait(suggestion, "confident") is None
            result.tags_suggested = bool(suggestion.tags)
            result.suggested = Metadata(
                correspondent=suggestion.correspondent,
                document_type=suggestion.document_type,
                storage_path=suggestion.storage_path,
                tags=[t for t in suggestion.tags if t.casefold() != inbox_tag],
                custom_fields={
                    name: _comparable(value, types.get(name.casefold(), ""))
                    for name, value in suggestion.custom_fields.items()
                },
            )
        if store is not None:
            result.similar_search = store.outcome
    return results


def _folded(names: Sequence[str]) -> set[str]:
    return {name.casefold() for name in names}


def _matches(result: DocumentResult, field: str) -> bool | None:
    """None: the document has no value for the field, so there is nothing to find."""
    current: str | None = getattr(result.current, field)
    suggested: str | None = getattr(result.suggested, field)
    if current is None:
        return None
    return suggested is not None and suggested.casefold() == current.casefold()


def _field_hits(result: DocumentResult) -> dict[str, bool]:
    suggested = {name.casefold(): value for name, value in result.suggested.custom_fields.items()}
    return {name: suggested.get(name.casefold()) == value for name, value in result.current.custom_fields.items()}


def _tag_counts(result: DocumentResult) -> tuple[int, int, int]:
    """(correct, current, suggested)"""
    current, suggested = _folded(result.current.tags), _folded(result.suggested.tags)
    return len(current & suggested), len(current), len(suggested)


def summarize(results: Sequence[DocumentResult]) -> dict[str, Score]:
    """Scores over all documents (tags are counted across documents); a failed one counts as a miss."""
    metrics: dict[str, Score] = {}
    for field in _SINGLE_FIELDS:
        matches = [m for r in results if (m := _matches(r, field)) is not None]
        metrics[field] = Score(sum(matches), len(matches))
    counts = [_tag_counts(r) for r in results]
    correct, current, suggested = (sum(c[i] for c in counts) for i in range(3))
    metrics["tags_precision"] = Score(correct, suggested)
    metrics["tags_recall"] = Score(correct, current)
    metrics["tags_f1"] = Score(2 * correct, current + suggested)
    fields: dict[str, list[bool]] = {}
    for result in results:
        for name, hit in _field_hits(result).items():
            fields.setdefault(name, []).append(hit)
    for name, hits in sorted(fields.items()):
        metrics[f"field: {name}"] = Score(sum(hits), len(hits))
    return metrics


def _verdicts(result: DocumentResult) -> list[tuple[str, str, bool | None]]:
    """(metric name, rating key, correct) per suggested value; None: the document has no value."""
    verdicts = [(f, f, _matches(result, f)) for f in _SINGLE_FIELDS if getattr(result.suggested, f)]
    # The list is one value with one rating. One of only the inbox tag counts too: it would replace all tags.
    if result.tags_suggested:
        current = _folded(result.current.tags)
        verdicts.append(("tags", "tags", _folded(result.suggested.tags) == current if current else None))
    fields = {name.casefold(): value for name, value in result.current.custom_fields.items()}
    for name, value in result.suggested.custom_fields.items():
        if value and name not in result.link_fields:
            expected = fields.get(name.casefold())
            verdicts.append((f"field: {name}", f"cf:{name}", None if expected is None else value == expected))
    return verdicts


def by_confidence(results: Sequence[DocumentResult]) -> dict[str, dict[str, Tally]]:
    """Confidence level -> metric name (or all values together) -> how often the suggestion is right."""
    levels: dict[str, dict[str, list[bool | None]]] = {level: {_ALL_VALUES: []} for level in _LEVELS}
    for result in results:
        for name, key, correct in _verdicts(result):
            names = levels[result.ratings.get(key, "unrated")]
            names[_ALL_VALUES].append(correct)
            names.setdefault(name, []).append(correct)
    return {
        level: {
            name: Tally(values.count(True), len(values) - values.count(None), values.count(None))
            for name, values in names.items()
        }
        for level, names in levels.items()
    }


def gate_counts(results: Sequence[DocumentResult]) -> dict[str, int]:
    """How many documents pass the ``confident`` rule, and in how many of those no scored value is wrong."""
    passed = [r for r in results if r.passes_gate]
    return {
        "analysed": sum(r.error is None for r in results),
        "passed": len(passed),
        "all_correct": sum(all(correct is not False for *_, correct in _verdicts(r)) for r in passed),
    }


def _confidence_lines(results: Sequence[DocumentResult]) -> list[str]:
    levels = by_confidence(results)
    seen = {name for names in levels.values() for name in names}
    order = [_ALL_VALUES, *_SINGLE_FIELDS, "tags", *sorted(n for n in seen if n.startswith("field: "))]
    lines = [f"{'by confidence':<30}" + "".join(f"{level:>12}" for level in _LEVELS)]
    for name in (n for n in order if n in seen):
        cells = (levels[level].get(name) for level in _LEVELS)
        row = "".join(
            f"{f'{t.hits}/{t.total} +{t.no_reference}' if t and (t.total or t.no_reference) else '-':>12}"
            for t in cells
        )
        lines.append(f"{name:<30}{row}")
        if name == _ALL_VALUES:
            shares = (levels[level][name].value for level in _LEVELS)
            lines.append(f"{'share correct':<30}" + "".join(f"{'-' if v is None else f'{v:.3f}':>12}" for v in shares))
    lines.append("correct/total of the suggested values; +n: no reference, the document has no value there")
    lines.append("title and date are not scored (D-52), although the confident rule checks their rating too")
    gate = gate_counts(results)
    lines.append("")
    lines.append(f"{'analysed documents':<30}{gate['analysed']:>6}")
    lines.append(f"{'pass the confident rule':<30}{gate['passed']:>6}")
    lines.append(f"{'  no scored value wrong':<30}{gate['all_correct']:>6}")
    return lines


def format_table(results: Sequence[DocumentResult]) -> str:
    """No titles or metadata values; custom field names are the only text from the archive."""
    yes_no = {True: "yes", False: "no", None: "-"}
    lines = [f"{'case':>4}  {'document':>8}  {'corr':>4}  {'type':>4}  {'path':>4}  {'tags':>8}  {'fields':>6}"]
    for r in results:
        single = "  ".join(f"{yes_no[_matches(r, field)]:>4}" for field in _SINGLE_FIELDS)
        tags = "/".join(str(n) for n in _tag_counts(r))
        hits = _field_hits(r)
        lines.append(
            f"{r.case:>4}  {r.document_id:>8}  {single}  {tags:>8}  {f'{sum(hits.values())}/{len(hits)}':>6}"
            + ("  ERROR" if r.error else "")
        )
    lines.append("tags: correct/current/suggested; fields: correct/current")
    lines.append("")
    for name, score in summarize(results).items():
        value = "-" if score.value is None else f"{score.value:.3f}"
        count = "" if name == "tags_f1" else f"  ({score.hits}/{score.total})"
        lines.append(f"{name:<30}{value:>6}{count}")
    lines.append(f"{'documents':<30}{len(results):>6}")
    lines.append(f"{'similar search used':<30}{sum(r.similar_search == 'used' for r in results):>6}")
    lines.append(f"{'similar search failed':<30}{sum(r.similar_search == 'failed' for r in results):>6}")
    lines.append(f"{'earlier corrections used':<30}{sum(r.corrections_used for r in results):>6}")
    lines.append(f"{'errors':<30}{sum(r.error is not None for r in results):>6}")
    lines += ["", *_confidence_lines(results)]
    return "\n".join(lines)
