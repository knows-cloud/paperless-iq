"""The cases file of the retrieval eval: its format, reader and writer."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from backend.database import DATA_DIR

CASES_FILE = DATA_DIR / "eval" / "discovery_cases.jsonl"
# Appends stop here, so that answer feedback cannot fill the data volume.
_MAX_CASES_BYTES = 5_000_000


class HistoryTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str = Field(max_length=20_000)


class EvalCase(BaseModel):
    """One line of the cases file."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1)
    expected_doc_ids: list[PositiveInt] = Field(min_length=1)
    expected_phrase: str | None = Field(default=None, min_length=1)
    history: list[HistoryTurn] = []


class CasesFileFullError(Exception):
    pass


def append_case(path: Path, case: EvalCase) -> None:
    """Add ``case`` as one line; a line the file already has is not added again."""
    line = case.model_dump_json(exclude_defaults=True).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_bytes() if path.exists() else b""
    if line in existing.split(b"\n"):
        return
    # A hand-edited file may lack the final newline.
    separator = b"\n" if existing and not existing.endswith(b"\n") else b""
    if len(existing) + len(separator) + len(line) + 1 > _MAX_CASES_BYTES:
        raise CasesFileFullError(f"{path} has reached {_MAX_CASES_BYTES} bytes.")
    with path.open("ab") as file:
        file.write(separator + line + b"\n")


def load_cases(path: Path) -> list[EvalCase]:
    return load_jsonl(path, EvalCase)


def load_jsonl[Case: BaseModel](path: Path, model: type[Case]) -> list[Case]:
    """One ``model`` per non-empty line; a file without cases is an error."""
    cases: list[Case] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        if not line.strip():
            continue
        try:
            cases.append(model.model_validate_json(line))
        except ValidationError as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
    if not cases:
        raise ValueError(f"{path}: no cases")
    return cases
