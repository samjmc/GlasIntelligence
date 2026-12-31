"""Score backtest forecasts against known outcomes and render the scorecard.

Three forecasters per question:
- ``simulation``: the report's estimate, as mapped by the matcher;
- ``chatbot``: one plain LLM answer (baseline.py);
- ``coin``: always 50%.

Brier score = (p - outcome)^2, lower is better; the coin always scores 0.25. A missing
forecast (pipeline failed, or no estimate matched) is scored as 50%, so it can never
look better than the coin, and is counted in ``answered``. Hit rate counts a forecast on
the right side of 50% as 1, the wrong side as 0, and exactly 50% as 0.5.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from ..forecast_scoring import brier_score, brier_score_batch
from .cases import BacktestCase

COIN = 0.5
METHODS = ("simulation", "chatbot", "coin")

CAVEAT = (
    "Small sample: {n} questions from {cases} past events. A difference of a few hundredths in Brier "
    "score is within noise at this size. This shows how the tool did on these events; it is not a "
    "guarantee of future accuracy. The language model may also have seen some outcomes in its training "
    "data, which would flatter both the simulation and the chatbot."
)


def hit_score(p: float, outcome: int) -> float:
    """1.0 on the right side of 50%, 0.0 on the wrong side, 0.5 at exactly 50%."""
    if p == COIN:
        return 0.5
    return 1.0 if (p > COIN) == bool(outcome) else 0.0


@dataclass
class QuestionScore:
    case_id: str
    question_id: str
    question: str
    outcome: int
    source_url: str
    simulation_p: float | None
    chatbot_p: float | None
    simulation_brier: float
    chatbot_brier: float
    coin_brier: float
    matched_estimate: str = ""
    relation: str = ""
    note: str = ""


def score_question(
    case: BacktestCase,
    question_id: str,
    simulation_p: float | None,
    chatbot_p: float | None,
    matched_estimate: str = "",
    relation: str = "",
    note: str = "",
) -> QuestionScore:
    q = next(q for q in case.questions if q.id == question_id)
    outcome = int(q.outcome)
    return QuestionScore(
        case_id=case.id,
        question_id=q.id,
        question=q.text,
        outcome=outcome,
        source_url=q.source_url,
        simulation_p=simulation_p,
        chatbot_p=chatbot_p,
        simulation_brier=brier_score(COIN if simulation_p is None else simulation_p, outcome),
        chatbot_brier=brier_score(COIN if chatbot_p is None else chatbot_p, outcome),
        coin_brier=brier_score(COIN, outcome),
        matched_estimate=matched_estimate,
        relation=relation,
        note=note,
    )


def _method_summary(probs: list[float | None], outcomes: list[int]) -> dict[str, Any]:
    filled = [COIN if p is None else p for p in probs]
    brier, _ = brier_score_batch(filled, outcomes)
    answered = [(p, o) for p, o in zip(probs, outcomes, strict=True) if p is not None]
    brier_answered = brier_score_batch([p for p, _ in answered], [o for _, o in answered])[0] if answered else None
    return {
        "n": len(filled),
        "answered": len(answered),
        "brier": brier,
        "brier_answered_only": brier_answered,
        "hit_rate": sum(hit_score(p, o) for p, o in zip(filled, outcomes, strict=True)) / len(filled),
        # 1 - Brier/0.25: share of the coin's error removed; > 0 beats the coin, < 0 is worse.
        "skill_vs_coin": 1.0 - brier / 0.25,
    }


def summarise(scores: list[QuestionScore], n_cases: int) -> dict[str, Any]:
    if not scores:
        return {"n_questions": 0, "n_cases": n_cases, "methods": {}, "verdict": "No questions were scored."}
    outcomes = [s.outcome for s in scores]
    methods = {
        "simulation": _method_summary([s.simulation_p for s in scores], outcomes),
        "chatbot": _method_summary([s.chatbot_p for s in scores], outcomes),
        "coin": _method_summary([COIN] * len(scores), outcomes),
    }
    sim_better = sum(1 for s in scores if s.simulation_brier < s.chatbot_brier)
    chat_better = sum(1 for s in scores if s.chatbot_brier < s.simulation_brier)
    sim, chat = methods["simulation"]["brier"], methods["chatbot"]["brier"]
    sim_answered, chat_answered = methods["simulation"]["answered"], methods["chatbot"]["answered"]
    if sim_answered == 0 or chat_answered == 0:
        # A missing forecast scores as 50%, so comparing against nothing would crown the side that did not answer.
        verdict = (
            f"No comparison yet: the simulation answered {sim_answered} and the plain chatbot "
            f"{chat_answered} of {len(scores)} questions."
        )
    elif sim < chat:
        verdict = f"On these questions the simulation's mean Brier score ({sim:.3f}) was lower (better) than the plain chatbot's ({chat:.3f})."
    elif chat < sim:
        verdict = f"On these questions the plain chatbot's mean Brier score ({chat:.3f}) was lower (better) than the simulation's ({sim:.3f})."
    else:
        verdict = f"On these questions the simulation and the plain chatbot had the same mean Brier score ({sim:.3f})."
    if sim_answered and chat_answered and min(sim_answered, chat_answered) < len(scores):
        verdict += (
            f" The simulation answered {sim_answered} and the chatbot {chat_answered} of {len(scores)} "
            "questions; each missing answer counts as 50%."
        )
    return {
        "n_questions": len(scores),
        "n_cases": n_cases,
        "methods": methods,
        "head_to_head": {
            "simulation_better": sim_better,
            "chatbot_better": chat_better,
            "tied": len(scores) - sim_better - chat_better,
        },
        "verdict": verdict,
        "caveat": CAVEAT.format(n=len(scores), cases=n_cases),
    }


def build_scorecard(cases: list[BacktestCase], results: dict[str, Any]) -> dict[str, Any]:
    """Score every question of every case from a results dict (see runner.py for its shape)."""
    scores: list[QuestionScore] = []
    case_rows = results.get("cases") or {}
    baseline_rows = results.get("baseline") or {}
    match_rows = results.get("matches") or {}
    for case in cases:
        run = case_rows.get(case.id) or {}
        chat_probs = (baseline_rows.get(case.id) or {}).get("probabilities") or {}
        matches = {m.get("question_id"): m for m in match_rows.get(case.id) or [] if isinstance(m, dict)}
        for q in case.questions:
            m = matches.get(q.id) or {}
            if run.get("status") != "completed":
                note = f"no report ({run.get('status') or 'not run'})"
            elif m.get("probability") is None:
                note = f"no matching estimate: {m.get('reason') or 'not matched'}"
            else:
                note = ""
            scores.append(
                score_question(
                    case,
                    q.id,
                    m.get("probability"),
                    chat_probs.get(q.id),
                    matched_estimate=str(m.get("estimate_outcome") or ""),
                    relation=str(m.get("relation") or ""),
                    note=note,
                )
            )
    return {
        "summary": summarise(scores, n_cases=len(cases)),
        "questions": [asdict(s) for s in scores],
        "cases": {
            c.id: {
                "title": c.title,
                "as_of": c.as_of.isoformat(),
                "report_id": (case_rows.get(c.id) or {}).get("report_id"),
                "status": (case_rows.get(c.id) or {}).get("status") or "not run",
                "chatbot_model": (baseline_rows.get(c.id) or {}).get("model"),
            }
            for c in cases
        },
    }


def _pct(p: float | None) -> str:
    return "-" if p is None else f"{p * 100:.0f}%"


def render_markdown(scorecard: dict[str, Any]) -> str:
    s = scorecard["summary"]
    lines = ["# Glas backtest scorecard", ""]
    if not s.get("methods"):
        return "\n".join(lines + [s.get("verdict", "No questions were scored."), ""])
    lines += [
        s["verdict"],
        "",
        f"> {s['caveat']}",
        "",
        "## Summary",
        "",
        "| Forecaster | Questions answered | Mean Brier (lower is better) | Right side of 50% | Skill vs coin |",
        "|---|---|---|---|---|",
    ]
    labels = {
        "simulation": "Glas simulation report",
        "chatbot": "Plain chatbot (one call)",
        "coin": "Coin flip (always 50%)",
    }
    for name in METHODS:
        m = s["methods"][name]
        lines.append(
            f"| {labels[name]} | {m['answered']}/{m['n']} | {m['brier']:.3f} | {m['hit_rate'] * 100:.0f}% | {m['skill_vs_coin']:+.2f} |"
        )
    h = s["head_to_head"]
    lines += [
        "",
        f"Question by question: simulation better on {h['simulation_better']}, chatbot better on "
        f"{h['chatbot_better']}, tied on {h['tied']}.",
        "",
        "A missing forecast (no report, or no estimate matched the question) is scored as 50%.",
        "",
        "## Per question",
        "",
        "| Case | Question | Outcome | Simulation | Chatbot | Brier sim | Brier chat | Brier coin | Report estimate used |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for q in scorecard["questions"]:
        used = q["matched_estimate"] or q["note"] or "-"
        if q["relation"] == "opposite":
            used = f"NOT: {used}"
        lines.append(
            f"| {q['case_id']} | {q['question']} | {'YES' if q['outcome'] else 'NO'} ([source]({q['source_url']})) | "
            f"{_pct(q['simulation_p'])} | {_pct(q['chatbot_p'])} | {q['simulation_brier']:.3f} | "
            f"{q['chatbot_brier']:.3f} | {q['coin_brier']:.3f} | {used.replace('|', '/')} |"
        )
    lines += ["", "## Cases", "", "| Case | As of | Status | Report |", "|---|---|---|---|"]
    for case_id, c in scorecard["cases"].items():
        lines.append(f"| {case_id} | {c['as_of']} | {c['status']} | {c.get('report_id') or '-'} |")
    lines.append("")
    return "\n".join(lines)
