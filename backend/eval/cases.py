"""The cases file of the retrieval eval: its format and its reader."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError


class HistoryTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str


class EvalCase(BaseModel):
    """One line of the cases file."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1)
    expected_doc_ids: list[PositiveInt] = Field(min_length=1)
    expected_phrase: str | None = Field(default=None, min_length=1)
    history: list[HistoryTurn] = []


def load_cases(path: Path) -> list[EvalCase]:
    cases: list[EvalCase] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            cases.append(EvalCase.model_validate_json(line))
        except ValidationError as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
    if not cases:
        raise ValueError(f"{path}: no cases")
    return cases
