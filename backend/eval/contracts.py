"""Contract term evaluation: extract the terms of invented documents and compare (D-67).

Needs an LLM provider only; neither Paperless nor a vector store.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from backend.contracts import fields
from backend.contracts.extraction import extract_terms
from backend.contracts.terms import State, Term
from backend.eval.cases import load_jsonl
from backend.eval.suggestions import Score
from backend.protocols import LLMProvider

CASES_FILE = Path(__file__).with_name("contract_cases.jsonl")
SCORED_FIELDS = (fields.CONTRACT_END, fields.NOTICE_PERIOD)


class ContractCase(BaseModel):
    """One line of the cases file. A field in neither ``expected`` nor ``uncertain`` is absent."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    today: date
    text: str = Field(min_length=1)
    expected: dict[str, str] = {}
    uncertain: list[str] = []


class CaseResult(BaseModel):
    id: str
    expected: dict[str, str]
    ambiguous: list[str]
    states: dict[str, State] = {}
    values: dict[str, str] = {}
    error: str | None = None


def load_contract_cases(path: Path) -> list[ContractCase]:
    cases = load_jsonl(path, ContractCase)
    for case in cases:
        if unknown := {*case.expected, *case.uncertain} - set(fields.FIELDS):
            raise ValueError(f"{path}: case {case.id}: unknown fields {sorted(unknown)}")
    return cases


async def run_cases(cases: Sequence[ContractCase], provider: LLMProvider, max_chars: int) -> list[CaseResult]:
    """Extract one case after another; a failed one is recorded, not raised."""
    results: list[CaseResult] = []
    for number, case in enumerate(cases, start=1):
        result = CaseResult(id=case.id, expected=case.expected, ambiguous=case.uncertain)
        results.append(result)
        try:
            terms: dict[str, Term]
            terms, _ = await extract_terms(
                provider, case.text, today=case.today, max_chars=max_chars, document_id=number
            )
        except Exception as exc:
            result.error = f"{type(exc).__name__}: {exc}"
        else:
            result.states = {name: term.state for name, term in terms.items()}
            result.values = {name: term.value for name, term in terms.items() if term.value}
    return results


def wrong_values(results: Sequence[CaseResult]) -> list[tuple[str, str, str, str | None]]:
    """(case ID, field, filled value, expected value) of every filled value that is not the expected one."""
    return [
        (result.id, name, value, result.expected.get(name))
        for result in results
        for name, value in result.values.items()
        if value != result.expected.get(name)
    ]


def summarize(results: Sequence[CaseResult]) -> dict[str, Score]:
    """Precision, recall and caught ambiguity per scored field; a failed case counts as a miss."""
    metrics: dict[str, Score] = {}
    for name in SCORED_FIELDS:
        filled = [r for r in results if name in r.values]
        expected = [r for r in results if name in r.expected]
        ambiguous = [r for r in results if name in r.ambiguous]
        correct = sum(r.values[name] == r.expected.get(name) for r in filled)
        metrics[f"{name} precision"] = Score(correct, len(filled))
        metrics[f"{name} recall"] = Score(correct, len(expected))
        metrics[f"{name} ambiguous -> uncertain"] = Score(
            sum(r.states.get(name) == "uncertain" for r in ambiguous), len(ambiguous)
        )
    return metrics


def format_table(results: Sequence[CaseResult]) -> str:
    lines: list[str] = []
    for result in results:
        if result.error:
            lines.append(f"{result.id:<6}ERROR {result.error}")
            continue
        found = [f"{name}={value}" for name, value in result.values.items()]
        uncertain = [name for name, state in result.states.items() if state == "uncertain"]
        if uncertain:
            found.append(f"[{fields.REVIEW_TAG}: {', '.join(uncertain)}]")
        lines.append(f"{result.id:<6}{'; '.join(found) or '-'}")
    lines.append("")
    for name, score in summarize(results).items():
        value = "-" if score.value is None else f"{score.value:.3f}"
        lines.append(f"{name:<46}{value:>6}  ({score.hits}/{score.total})")
    lines.append(f"{'cases':<46}{len(results):>6}")
    lines.append(f"{'errors':<46}{sum(r.error is not None for r in results):>6}")
    wrong = wrong_values(results)
    lines.append(f"\nwrong filled values: {len(wrong)}")
    lines += [f"  {case}: {name} = {value} (expected {expected or 'none'})" for case, name, value, expected in wrong]
    return "\n".join(lines)
