"""Smoke test of the contract eval with a fake LLM. No quality claim."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import backend.eval.__main__ as cli
from backend.contracts import fields
from backend.contracts.terms import map_end_date, map_notice_period, map_renewal
from backend.eval.contracts import CASES_FILE, load_contract_cases


def _answer(value: str = "", quote: str = "") -> dict[str, str]:
    return {"value": value, "confidence": "high", "quote": quote}


def _reply(end: str, notice: str) -> str:
    return json.dumps(
        {
            "vertragsende": _answer(end, end),
            "kuendigungsfrist": _answer(notice, notice),
            "verlaengerung": _answer(),
            "vertragsnummer": _answer(),
            "vertragsstatus": _answer(),
            "cancellation_confirmation": False,
        }
    )


class _FakeProvider:
    async def complete(self, prompt: str, max_tokens: int, output_schema: dict[str, Any] | None = None) -> str:
        assert output_schema
        document = prompt.partition("Document:\n")[2]
        if "broken" in document:
            return "no JSON"
        return _reply("31.12.2027", "3 Monate" if "3 Monate" in document else "")


class _Registry:
    def for_llm(self) -> _FakeProvider:
        return _FakeProvider()


def test_the_run_writes_metrics_and_lists_wrong_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def load() -> None:
        pass

    monkeypatch.setattr(cli._settings_svc, "load_from_db", load)
    monkeypatch.setattr(cli, "get_machine_key", lambda: "key")
    monkeypatch.setattr(cli, "build_providers", lambda *_: _Registry())
    cases = [
        {"id": "x1", "text": "Ende 31.12.2027, Frist 3 Monate", "expected": {"Vertragsende": "2027-12-31"}},
        {"id": "x2", "text": "Ende 31.12.2027", "uncertain": ["Vertragsende", "Kündigungsfrist"]},
        {"id": "x3", "text": "broken", "expected": {"Vertragsende": "2027-12-31"}},
    ]
    cases_file = tmp_path / "cases.jsonl"
    cases_file.write_text("\n".join(json.dumps(case | {"today": "2027-01-01"}) for case in cases), encoding="utf-8")

    assert cli.main(["contracts", "--cases", str(cases_file), "--out", str(tmp_path / "out")]) == 1

    report = json.loads(next((tmp_path / "out").glob("contracts-*.json")).read_text(encoding="utf-8"))
    metrics = {name: (score["hits"], score["total"]) for name, score in report["metrics"].items()}
    assert metrics["Vertragsende precision"] == (1, 2)
    assert metrics["Vertragsende recall"] == (1, 2)
    assert metrics["Vertragsende ambiguous -> uncertain"] == (0, 1)
    assert metrics["Kündigungsfrist precision"] == (0, 1)
    assert metrics["Kündigungsfrist ambiguous -> uncertain"] == (0, 1)
    assert report["cases"][2]["error"].startswith("ValidationError")
    output = capsys.readouterr().out
    assert "x1: Kündigungsfrist = 3 Monate (expected none)" in output
    assert "x2: Vertragsende = 2027-12-31 (expected none)" in output


def test_the_bundled_cases_are_consistent() -> None:
    cases = load_contract_cases(CASES_FILE)
    assert len({case.id for case in cases}) == len(cases) >= 25
    assert sum(bool(case.uncertain) for case in cases) >= 8
    options = {fields.NOTICE_PERIOD: map_notice_period, fields.RENEWAL: map_renewal}
    for case in cases:
        assert not set(case.expected) & set(case.uncertain), case.id
        for name, mapping in options.items():
            if name in case.expected:
                assert mapping(case.expected[name]) == case.expected[name], case.id
        if end := case.expected.get(fields.CONTRACT_END):
            assert map_end_date(end) == end and date.fromisoformat(end) >= case.today, case.id
        if number := case.expected.get(fields.CONTRACT_NUMBER):
            assert number in case.text, case.id


def test_an_unknown_field_in_a_case_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "cases.jsonl"
    path.write_text('{"id":"x","today":"2027-01-01","text":"t","uncertain":["Ende"]}', encoding="utf-8")
    with pytest.raises(ValueError, match="unknown fields"):
        load_contract_cases(path)
