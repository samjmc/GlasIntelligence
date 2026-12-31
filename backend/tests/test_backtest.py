"""Tests for the backtesting harness (backend/app/services/backtest/)."""

from __future__ import annotations

import json
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from app.services.backtest import scoring
from app.services.backtest.as_of_search import AsOfTavilyClient, filter_results_as_of, parse_published_date
from app.services.backtest.baseline import build_messages, chatbot_forecasts
from app.services.backtest.cases import (
    MAX_OUTCOME_DATE,
    CaseValidationError,
    build_requirement,
    load_cases,
    parse_case,
)
from app.services.backtest.matcher import match_questions, report_estimates
from app.services.backtest.runner import load_results, save_results
from app.services.search_research_agent import SearchResearchAgent


def _raw_case(**overrides):
    case = {
        "id": "c1",
        "title": "Test case",
        "kind": "regulator decision",
        "as_of": "2025-06-01",
        "scenario": "A regulator must decide on a merger.",
        "questions": [
            {
                "id": "q1",
                "text": "The regulator clears the merger by 31 December 2025.",
                "outcome": True,
                "outcome_date": "2025-12-05",
                "source_url": "https://example.gov/decision",
            },
            {
                "id": "q2",
                "text": "The regulator clears it with no remedies.",
                "outcome": False,
                "outcome_date": "2025-12-05",
                "source_url": "https://example.gov/decision",
            },
        ],
    }
    case.update(overrides)
    return case


def _case():
    return parse_case(_raw_case())


# ====================================================================== cases


def test_shipped_case_file_is_valid():
    cases = load_cases()
    assert len(cases) == 8
    questions = [q for c in cases for q in c.questions]
    assert len(questions) >= 8
    for c in cases:
        for q in c.questions:
            assert c.as_of < q.outcome_date <= MAX_OUTCOME_DATE, (c.id, q.id)
            assert q.source_url.startswith("https://"), (c.id, q.id)
    # Both outcomes appear, so "always yes" cannot score perfectly.
    assert {q.outcome for q in questions} == {True, False}


def test_case_rejects_outcome_on_or_before_as_of():
    raw = _raw_case()
    raw["questions"][0]["outcome_date"] = "2025-06-01"
    with pytest.raises(CaseValidationError, match="must be after as_of"):
        parse_case(raw)


def test_case_rejects_unsettled_outcome_date():
    raw = _raw_case()
    raw["questions"][0]["outcome_date"] = "2026-11-15"
    with pytest.raises(CaseValidationError, match="not settled"):
        parse_case(raw)


@pytest.mark.parametrize("url", [None, "", "http://example.gov/decision", "example.gov"])
def test_case_rejects_missing_or_non_https_source(url):
    raw = _raw_case()
    raw["questions"][0]["source_url"] = url
    with pytest.raises(CaseValidationError, match="source_url"):
        parse_case(raw)


def test_case_rejects_non_boolean_outcome():
    raw = _raw_case()
    raw["questions"][0]["outcome"] = "yes"
    with pytest.raises(CaseValidationError, match="outcome"):
        parse_case(raw)


def test_load_cases_only_rejects_unknown_ids(tmp_path):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"cases": [_raw_case()]}), encoding="utf-8")
    assert [c.id for c in load_cases(str(path), only=["c1"])] == ["c1"]
    with pytest.raises(CaseValidationError, match="unknown case ids: nope"):
        load_cases(str(path), only=["nope"])


def test_requirement_states_as_of_date_and_every_question():
    req = build_requirement(_case())
    assert req.startswith("Today's date is 1 June 2025 (2025-06-01).")
    assert "Treat anything after this date as unknown" in req
    assert "1. The regulator clears the merger by 31 December 2025." in req
    assert "2. The regulator clears it with no remedies." in req


# ====================================================================== as-of search filter


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2025-03-10", date(2025, 3, 10)),
        ("2025-03-10T23:59:00Z", date(2025, 3, 10)),
        ("Mon, 10 Mar 2025 12:00:00 GMT", date(2025, 3, 10)),
        ("", None),
        (None, None),
        ("last week", None),
    ],
)
def test_parse_published_date(value, expected):
    assert parse_published_date(value) == expected


def test_filter_keeps_on_or_before_as_of_and_drops_later_and_undated():
    as_of = date(2025, 6, 1)
    results = [
        {"url": "a", "published_date": "2025-05-31"},
        {"url": "b", "published_date": "2025-06-01"},
        {"url": "c", "published_date": "2025-06-02"},
        {"url": "d", "published_date": None},
        {"url": "e"},
        {"url": "f", "published_date": "not a date"},
    ]
    kept, after, undated = filter_results_as_of(results, as_of)
    assert [r["url"] for r in kept] == ["a", "b"]
    assert [r["published"] for r in kept] == ["2025-05-31", "2025-06-01"]
    assert (after, undated) == (1, 3)


def test_as_of_client_asks_tavily_for_dated_results_and_filters_them():
    client = AsOfTavilyClient(api_key="k", as_of=date(2025, 6, 1))
    resp = MagicMock()
    resp.json.return_value = {
        "results": [
            {"title": "Old", "url": "https://x/old", "content": "old news", "published_date": "2025-05-20"},
            {"title": "Late", "url": "https://x/late", "content": "the outcome", "published_date": "2025-07-01"},
            {"title": "Undated", "url": "https://x/undated", "content": "?"},
        ]
    }
    with patch("app.services.backtest.as_of_search.requests.post", return_value=resp) as post:
        out = client.search("merger decision", max_results=3)

    body = post.call_args.kwargs["json"]
    assert body["end_date"] == "2025-06-02"  # Tavily's end_date is exclusive; as_of itself is kept
    assert body["include_published_date"] is True
    assert body["filter_by_published_date"] is True
    assert [r["url"] for r in out] == ["https://x/old"]
    assert out[0]["content"].startswith("[Published 2025-05-20] ")
    assert set(out[0]) >= {"title", "url", "content"}  # what SearchResearchAgent reads
    assert client.stats() == {
        "as_of": "2025-06-01",
        "queries": 1,
        "results_kept": 1,
        "dropped_dated_after_as_of": 1,
        "dropped_undated": 1,
    }


def test_as_of_client_returns_empty_on_error():
    client = AsOfTavilyClient(api_key="k", as_of=date(2025, 6, 1))
    with patch("app.services.backtest.as_of_search.requests.post", side_effect=Exception("down")):
        assert client.search("q") == []


@patch("app.services.search_research_agent.TavilyClient")
@patch("app.services.search_research_agent.LLMClient")
def test_search_research_agent_uses_injected_search_client(MockLLM, MockTavily):
    llm = MagicMock()
    MockLLM.return_value = llm
    llm.chat.side_effect = ['["query one"]', "## Background & Context\nText.\n"]
    llm.chat_json.side_effect = [{"score": 9.0, "gaps": [], "follow_up_queries": []}, {}, {}]
    injected = MagicMock()
    injected.search.return_value = [
        {"title": "A", "url": "https://example.com/a", "content": "[Published 2025-05-01] A"}
    ]

    SearchResearchAgent(search_client=injected).run("scenario")

    injected.search.assert_called_once_with("query one", max_results=5)
    MockTavily.assert_not_called()


# ====================================================================== scoring


def test_hit_score_sides_of_fifty():
    assert scoring.hit_score(0.8, 1) == 1.0
    assert scoring.hit_score(0.8, 0) == 0.0
    assert scoring.hit_score(0.2, 0) == 1.0
    assert scoring.hit_score(0.5, 1) == 0.5


def test_score_question_brier_and_missing_forecast_counts_as_coin():
    case = _case()
    s = scoring.score_question(case, "q1", simulation_p=0.8, chatbot_p=None)
    assert s.outcome == 1
    assert s.simulation_brier == pytest.approx(0.04)
    assert s.chatbot_brier == pytest.approx(0.25)
    assert s.coin_brier == pytest.approx(0.25)


def test_summary_means_hit_rate_and_skill():
    case = _case()
    scores = [
        scoring.score_question(case, "q1", simulation_p=0.8, chatbot_p=0.6),  # outcome YES
        scoring.score_question(case, "q2", simulation_p=0.3, chatbot_p=None),  # outcome NO
    ]
    s = scoring.summarise(scores, n_cases=1)
    sim, chat, coin = s["methods"]["simulation"], s["methods"]["chatbot"], s["methods"]["coin"]
    assert sim["brier"] == pytest.approx((0.04 + 0.09) / 2)
    assert chat["brier"] == pytest.approx((0.16 + 0.25) / 2)
    assert coin["brier"] == pytest.approx(0.25)
    assert sim["hit_rate"] == pytest.approx(1.0)
    assert chat["hit_rate"] == pytest.approx(0.75)  # one right, one at 50% (missing)
    assert coin["hit_rate"] == pytest.approx(0.5)
    assert (sim["answered"], chat["answered"]) == (2, 1)
    assert chat["brier_answered_only"] == pytest.approx(0.16)
    assert sim["skill_vs_coin"] == pytest.approx(1 - 0.065 / 0.25)
    assert s["head_to_head"] == {"simulation_better": 2, "chatbot_better": 0, "tied": 0}
    assert "simulation's mean Brier score (0.065) was lower" in s["verdict"]
    assert "Small sample: 2 questions from 1 past events" in s["caveat"]


def test_build_scorecard_and_markdown_from_results():
    case = _case()
    results = {
        "cases": {"c1": {"status": "completed", "report_id": "report_x"}},
        "baseline": {"c1": {"model": "m", "probabilities": {"q1": 0.7, "q2": 0.4}}},
        "matches": {
            "c1": [
                {"question_id": "q1", "probability": 0.9, "estimate_outcome": "Merger cleared", "relation": "same"},
                {"question_id": "q2", "probability": None, "reason": "no estimate", "relation": "none"},
            ]
        },
    }
    card = scoring.build_scorecard([case], results)
    rows = {q["question_id"]: q for q in card["questions"]}
    assert rows["q1"]["simulation_p"] == 0.9
    assert rows["q2"]["simulation_p"] is None
    assert rows["q2"]["simulation_brier"] == pytest.approx(0.25)
    assert rows["q2"]["note"].startswith("no matching estimate")
    md = scoring.render_markdown(card)
    assert "| Glas simulation report | 1/2 |" in md
    assert "Small sample" in md
    assert "YES ([source](https://example.gov/decision))" in md


def test_failed_case_is_scored_as_coin_with_note():
    card = scoring.build_scorecard([_case()], {"cases": {"c1": {"status": "failed"}}})
    assert all(q["simulation_brier"] == pytest.approx(0.25) for q in card["questions"])
    assert card["questions"][0]["note"] == "no report (failed)"


def test_verdict_never_crowns_a_side_that_gave_no_forecasts():
    # Measured with a real one-case run: no simulation, a bad chatbot answer, and the old verdict
    # said the simulation was better because its missing answers count as 50%.
    case = _case()
    scores = [scoring.score_question(case, "q1", None, 0.1), scoring.score_question(case, "q2", None, 0.9)]
    verdict = scoring.summarise(scores, n_cases=1)["verdict"]
    assert verdict == "No comparison yet: the simulation answered 0 and the plain chatbot 2 of 2 questions."


def test_verdict_says_when_a_side_answered_only_some_questions():
    case = _case()
    scores = [scoring.score_question(case, "q1", 0.9, 0.6), scoring.score_question(case, "q2", None, 0.4)]
    verdict = scoring.summarise(scores, n_cases=1)["verdict"]
    assert verdict.endswith(
        "The simulation answered 1 and the chatbot 2 of 2 questions; each missing answer counts as 50%."
    )


# ====================================================================== matcher


_PAYLOAD = {
    "quant": {
        "risks": {
            "probability_assessment": {
                "estimates": [
                    {"outcome": "Regulator clears merger with remedies", "probability_range": {"mid": 70}},
                    {"outcome": "Regulator blocks merger", "probability_range": {"mid": 20}},
                    {"outcome": "No number", "probability_range": {}},
                ]
            }
        }
    },
    "scenarios": [{"name": "Base case", "probability_range": {"mid": 55}, "_meta": {"mc_mean": 52}}],
}


def test_report_estimates_reads_outcomes_and_scenarios():
    est = report_estimates(_PAYLOAD)
    assert [(e["id"], e["outcome"], e["probability"]) for e in est] == [
        ("pa1", "Regulator clears merger with remedies", 0.7),
        ("pa2", "Regulator blocks merger", 0.2),
        ("sc1", "Base case", 0.52),  # Monte Carlo mean, as the calibration ledger records it
    ]
    assert report_estimates(None) == []


def test_matcher_maps_same_and_opposite_and_logs_mapping():
    llm = MagicMock()
    llm.chat_json.return_value = {
        "matches": [
            {"question_id": "q1", "estimate_id": "pa1", "relation": "same", "reason": "clearance"},
            {"question_id": "q2", "estimate_id": "pa1", "relation": "opposite", "reason": "remedies required"},
        ]
    }
    # The app's loggers do not propagate, so caplog cannot see them; check the calls instead.
    with patch("app.services.backtest.matcher.logger") as log:
        matches = match_questions(_case(), report_estimates(_PAYLOAD), llm)
    logged = [c.args[0] % c.args[1:] for c in log.info.call_args_list]

    assert [(m.question_id, m.estimate_id, m.relation) for m in matches] == [
        ("q1", "pa1", "same"),
        ("q2", "pa1", "opposite"),
    ]
    assert matches[0].probability == pytest.approx(0.7)
    assert matches[1].probability == pytest.approx(0.3)
    assert logged == [
        "[c1] q1 -> pa1 (same) p=0.70: Regulator clears merger with remedies",
        "[c1] q2 -> pa1 (opposite) p=0.30: Regulator clears merger with remedies",
    ]
    # The matcher must not see probabilities or outcomes, so it cannot steer the score.
    prompt = llm.chat_json.call_args.kwargs["messages"][1]["content"]
    assert "0.7" not in prompt and "probability" not in prompt and "outcome_date" not in prompt


def test_matcher_unknown_estimate_or_none_relation_is_unmatched():
    llm = MagicMock()
    llm.chat_json.return_value = {
        "matches": [
            {"question_id": "q1", "estimate_id": "pa9", "relation": "same"},
            {"question_id": "q2", "estimate_id": None, "relation": "none", "reason": "not covered"},
        ]
    }
    matches = match_questions(_case(), report_estimates(_PAYLOAD), llm)
    assert [(m.estimate_id, m.relation, m.probability) for m in matches] == [(None, "none", None)] * 2
    assert matches[1].reason == "not covered"


def test_matcher_failure_and_no_estimates_leave_questions_unmatched():
    llm = MagicMock()
    llm.chat_json.side_effect = RuntimeError("api down")
    assert all(m.probability is None for m in match_questions(_case(), report_estimates(_PAYLOAD), llm))
    assert all(m.reason == "report has no estimates" for m in match_questions(_case(), [], llm))


# ====================================================================== chatbot baseline


def test_chatbot_baseline_tells_model_the_date_and_parses_probabilities():
    llm = MagicMock()
    llm.model = "deepseek-v4-pro"
    llm.chat_json.return_value = {
        "forecasts": [{"question_id": "q1", "probability": 72}, {"question_id": "q2", "probability": 140}]
    }
    out = chatbot_forecasts(_case(), llm)
    assert out["probabilities"] == {"q1": pytest.approx(0.72), "q2": 1.0}
    assert out["model"] == "deepseek-v4-pro"
    kwargs = llm.chat_json.call_args.kwargs
    assert kwargs["thinking"] is True
    assert "Today's date is 1 June 2025" in kwargs["messages"][0]["content"]


def test_chatbot_baseline_missing_answer_is_none_and_errors_never_raise():
    llm = MagicMock()
    llm.chat_json.return_value = {"forecasts": [{"question_id": "q1", "probability": "high"}]}
    assert chatbot_forecasts(_case(), llm)["probabilities"] == {"q1": None, "q2": None}
    llm.chat_json.side_effect = RuntimeError("boom")
    assert chatbot_forecasts(_case(), llm)["error"] == "boom"


def test_chatbot_prompt_lists_questions_without_outcomes():
    user = build_messages(_case())[1]["content"]
    assert "q1: The regulator clears the merger" in user
    assert "example.gov" not in user and "2025-12-05" not in user


# ====================================================================== results file


def test_results_file_round_trip(tmp_path):
    path = str(tmp_path / "out" / "results.json")
    assert load_results(path) == {"cases": {}, "baseline": {}, "matches": {}}
    save_results(path, {"cases": {"c1": {"status": "completed"}}, "baseline": {}, "matches": {}})
    assert load_results(path)["cases"]["c1"]["status"] == "completed"
