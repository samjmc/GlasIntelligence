"""Backtest case set: loading, validation and the scenario prompt built from a case."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date
from typing import Any

DEFAULT_CASES_PATH = os.path.join(os.path.dirname(__file__), "cases.json")

# Outcomes must be settled. Nothing after this date may be used as a known outcome.
MAX_OUTCOME_DATE = date(2026, 10, 31)


class CaseValidationError(ValueError):
    """A case file entry is missing data or could leak hindsight."""


@dataclass(frozen=True)
class BacktestQuestion:
    id: str
    text: str
    outcome: bool  # True = the event in ``text`` happened
    outcome_date: date
    source_url: str
    source_note: str = ""


@dataclass(frozen=True)
class BacktestCase:
    id: str
    title: str
    kind: str
    as_of: date
    scenario: str
    questions: tuple[BacktestQuestion, ...]


def _parse_date(value: Any, where: str) -> date:
    if not isinstance(value, str):
        raise CaseValidationError(f"{where}: date must be a YYYY-MM-DD string, got {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise CaseValidationError(f"{where}: not a YYYY-MM-DD date: {value!r}") from None


def _required_text(raw: dict[str, Any], key: str, where: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CaseValidationError(f"{where}: '{key}' is required")
    return value.strip()


def _parse_question(raw: Any, case_id: str, as_of: date) -> BacktestQuestion:
    if not isinstance(raw, dict):
        raise CaseValidationError(f"case {case_id}: each question must be an object")
    qid = _required_text(raw, "id", f"case {case_id}")
    where = f"case {case_id} question {qid}"
    outcome = raw.get("outcome")
    if not isinstance(outcome, bool):
        raise CaseValidationError(f"{where}: 'outcome' must be true or false")
    outcome_date = _parse_date(raw.get("outcome_date"), where)
    if outcome_date <= as_of:
        raise CaseValidationError(f"{where}: outcome_date {outcome_date} must be after as_of {as_of}")
    if outcome_date > MAX_OUTCOME_DATE:
        raise CaseValidationError(f"{where}: outcome_date {outcome_date} is after {MAX_OUTCOME_DATE}; not settled")
    source_url = _required_text(raw, "source_url", where)
    if not source_url.startswith("https://"):
        raise CaseValidationError(f"{where}: source_url must be a public https URL")
    return BacktestQuestion(
        id=qid,
        text=_required_text(raw, "text", where),
        outcome=outcome,
        outcome_date=outcome_date,
        source_url=source_url,
        source_note=str(raw.get("source_note") or ""),
    )


def parse_case(raw: Any) -> BacktestCase:
    """One case from its JSON object; raises CaseValidationError on any problem."""
    if not isinstance(raw, dict):
        raise CaseValidationError("each case must be an object")
    case_id = _required_text(raw, "id", "case")
    where = f"case {case_id}"
    as_of = _parse_date(raw.get("as_of"), where)
    raw_questions = raw.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        raise CaseValidationError(f"{where}: at least one question is required")
    questions = tuple(_parse_question(q, case_id, as_of) for q in raw_questions)
    ids = [q.id for q in questions]
    if len(set(ids)) != len(ids):
        raise CaseValidationError(f"{where}: question ids must be unique")
    return BacktestCase(
        id=case_id,
        title=_required_text(raw, "title", where),
        kind=str(raw.get("kind") or ""),
        as_of=as_of,
        scenario=_required_text(raw, "scenario", where),
        questions=questions,
    )


def load_cases(path: str = DEFAULT_CASES_PATH, only: list[str] | None = None) -> list[BacktestCase]:
    """Load and validate every case; ``only`` keeps the listed case ids (all must exist)."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    raw_cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(raw_cases, list) or not raw_cases:
        raise CaseValidationError(f"{path}: no cases")
    cases = [parse_case(c) for c in raw_cases]
    ids = [c.id for c in cases]
    if len(set(ids)) != len(ids):
        raise CaseValidationError(f"{path}: case ids must be unique")
    if only:
        missing = sorted(set(only) - set(ids))
        if missing:
            raise CaseValidationError(f"unknown case ids: {', '.join(missing)}")
        cases = [c for c in cases if c.id in only]
    return cases


def as_of_text(as_of: date) -> str:
    return f"{as_of.day} {as_of:%B %Y}"


def build_requirement(case: BacktestCase) -> str:
    """The scenario text given to the pipeline: the date, the scenario, then the questions to estimate."""
    lines = [
        f"Today's date is {as_of_text(case.as_of)} ({case.as_of.isoformat()}). "
        "Treat anything after this date as unknown: do not use or assume knowledge of later events.",
        "",
        case.scenario,
        "",
        "Estimate the probability of each of these outcomes:",
    ]
    lines += [f"{i}. {q.text}" for i, q in enumerate(case.questions, 1)]
    return "\n".join(lines)
