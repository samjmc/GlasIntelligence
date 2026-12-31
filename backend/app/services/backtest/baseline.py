"""The "plain chatbot" baseline: one LLM call with the scenario and the date, no research or simulation.

This is what a user gets by pasting the scenario into a chat assistant. It is told the
same as-of date as the simulation and has no web access. It uses the stronger model
(deepseek-v4-pro on DeepSeek, see ``Config.agent_check_model``) with its reasoning on.
"""

from __future__ import annotations

from typing import Any

from ...config import Config, agent_check_model
from ...utils.llm_client import LLMClient
from ...utils.logger import get_logger
from .cases import BacktestCase, as_of_text

logger = get_logger("glas.backtest.baseline")

_SYSTEM = """\
You are a careful forecaster. Today's date is {as_of}. You have no web access. Do not use or \
assume any knowledge of events after today's date.

For each question, give the probability (0-100) that it resolves YES.
Return ONLY JSON: {{"forecasts": [{{"question_id": "q1", "probability": 35, "reason": "one sentence"}}]}}
"""


def baseline_model(override: str = "") -> str:
    return agent_check_model(override, Config.LLM_BASE_URL, Config.LLM_MODEL_NAME)


def build_messages(case: BacktestCase) -> list[dict[str, str]]:
    questions = "\n".join(f"- {q.id}: {q.text}" for q in case.questions)
    return [
        {"role": "system", "content": _SYSTEM.format(as_of=f"{as_of_text(case.as_of)} ({case.as_of.isoformat()})")},
        {"role": "user", "content": f"Scenario:\n{case.scenario}\n\nQuestions:\n{questions}"},
    ]


def parse_forecasts(case: BacktestCase, data: Any) -> dict[str, float | None]:
    """question_id -> probability in 0-1 (clamped), None when the answer is missing or not a number."""
    raw = data.get("forecasts") if isinstance(data, dict) else None
    given: dict[str, Any] = {}
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            given[str(item.get("question_id"))] = item.get("probability")
    out: dict[str, float | None] = {}
    for q in case.questions:
        value = given.get(q.id)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            out[q.id] = None
        else:
            out[q.id] = max(0.0, min(1.0, float(value) / 100.0))
    return out


def chatbot_forecasts(case: BacktestCase, llm: Any) -> dict[str, Any]:
    """Ask once; returns {"model", "probabilities", "raw"} or {"error"} (never raises)."""
    try:
        data = llm.chat_json(messages=build_messages(case), temperature=0.3, max_tokens=8000, thinking=True)
    except Exception as e:
        logger.warning("[%s] chatbot baseline failed: %s", case.id, e)
        return {"model": getattr(llm, "model", ""), "error": str(e), "probabilities": {}}
    return {
        "model": getattr(llm, "model", ""),
        "probabilities": parse_forecasts(case, data),
        "raw": data,
    }


def make_baseline_llm(model_override: str = "") -> LLMClient:
    return LLMClient(model=baseline_model(model_override))
