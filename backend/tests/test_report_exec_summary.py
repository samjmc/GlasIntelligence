"""Executive summary at the top of every report: 3 takeaways + 1 action, guarded deterministically.

No network: the LLM is a MagicMock and report files go to tmp_path.
"""

import json
import re
from unittest.mock import MagicMock

import pytest

from app import config as app_config
from app.services import report_agent as ra
from app.services import report_payload as rp

GROUNDING = "Sources: user brief. 19 simulated agents over 10 rounds."
QUANT = "Retailers opposed the change in 62% of runs. Price stayed at EUR 5 in the base path, 30% midpoint."
GOOD = {
    "takeaways": [
        "Retailers opposed the change in 62% of runs.",
        "The base path kept the price at EUR 5.",
        "The model predicts that pushback starts with retailers.",
    ],
    "action": "Brief retail groups before the change is announced.",
}


@pytest.fixture
def agent(monkeypatch, tmp_path):
    monkeypatch.setattr(app_config.Config, "ENABLE_REPORT_PAYLOAD_V1", True)
    monkeypatch.setattr(app_config.Config, "UPLOAD_FOLDER", str(tmp_path))
    monkeypatch.setattr(ra.ReportManager, "REPORTS_DIR", str(tmp_path / "reports"))
    a = ra.ReportAgent(graph_id="g", simulation_id="s", simulation_requirement="r", llm_client=MagicMock())
    a.report_logger = ra.ReportLogger("rep")
    return a


def _outline():
    return ra.ReportOutline(
        title="Vape Price Rehearsal",
        summary="An 83-agent simulation shows retailers split.",
        sections=[
            ra.ReportSection(title="Grounding and assumptions", role="grounding_and_assumptions", content=GROUNDING),
            ra.ReportSection(title="Quantitative snapshot", role="quant_snapshot", content=QUANT),
        ],
    )


def _written(outline):
    for i, s in enumerate(outline.sections, start=1):
        ra.ReportManager.save_section("rep", i, s)
    return outline


def _log(tmp_path):
    path = tmp_path / "reports" / "rep" / "agent_log.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_summary_sits_after_title_before_grounding(agent, tmp_path):
    agent.llm.chat_json.return_value = GOOD
    outline = _written(_outline())

    assert agent._add_executive_summary("rep", outline) is True
    md = ra.ReportManager.assemble_full_report("rep", outline)

    assert md.startswith(rp.REPORT_DISCLAIMER_MD)
    title, summary_h, grounding_h = (md.index(h) for h in ("# Vape", "## Executive summary", "## Grounding"))
    assert title < summary_h < grounding_h
    block = md[summary_h:grounding_h]
    assert len(re.findall(r"^- ", block, re.MULTILINE)) == 3
    assert block.count("**Recommended action:** Brief retail groups") == 1
    # Grounding and the rest are still there, once each.
    assert md.count("## Grounding and assumptions") == 1 and md.count("## Quantitative snapshot") == 1


def test_report_page_gets_the_summary_as_section_one(agent, tmp_path):
    """The page renders the last planning_complete outline and section_complete by index."""
    agent.llm.chat_json.return_value = GOOD
    agent._add_executive_summary("rep", _written(_outline()))

    log = _log(tmp_path)
    outline = [e for e in log if e["action"] == "planning_complete"][-1]["details"]["outline"]
    assert [s["title"] for s in outline["sections"]] == [
        "Executive summary",
        "Grounding and assumptions",
        "Quantitative snapshot",
    ]
    sections = {e["section_index"]: e["details"]["content"] for e in log if e["action"] == "section_complete"}
    assert sections[1].startswith("## Executive summary") and "Recommended action:" in sections[1]
    assert sections[2].startswith("## Grounding and assumptions") and GROUNDING in sections[2]
    assert sections[3].startswith("## Quantitative snapshot")


def test_generate_report_puts_the_summary_first(agent, monkeypatch):
    monkeypatch.setattr(app_config.Config, "ENABLE_REPORT_PAYLOAD_V1", False)
    outline = _outline()
    contents = {s.title: s.content for s in outline.sections}
    monkeypatch.setattr(agent, "plan_outline", lambda progress_callback=None: outline)
    monkeypatch.setattr(agent, "_generate_section_react", lambda section, **kw: contents[section.title])
    agent.llm.chat_json.return_value = GOOD

    report = agent.generate_report(report_id="rep")

    assert report.status == ra.ReportStatus.COMPLETED
    md = report.markdown_content
    assert md.index("## Executive summary") < md.index("## Grounding and assumptions")
    assert report.outline.sections[0].role == rp.EXEC_SUMMARY_ROLE


def test_numbers_not_in_the_sections_are_dropped():
    data = dict(GOOD, takeaways=[*GOOD["takeaways"][:2], "Support reached 42% by round 7."])
    summary = ra.validate_executive_summary(data, f"{GROUNDING}\n{QUANT}")
    assert summary["takeaways"] == GOOD["takeaways"][:2]
    # Added-up probabilities (62% + 30% = 92%) are a new number, so they go too.
    data = dict(GOOD, takeaways=[*GOOD["takeaways"][:2], "Together the two paths cover 92% of runs."])
    assert len(ra.validate_executive_summary(data, QUANT)["takeaways"]) == 2


def test_forecast_words_are_rewritten():
    summary = ra.validate_executive_summary(GOOD, f"{GROUNDING}\n{QUANT}")
    assert len(summary["takeaways"]) == 3
    text = " ".join([*summary["takeaways"], summary["action"]])
    assert not re.search(r"forecast|predict", text, re.IGNORECASE)
    assert "The model simulates that pushback" in text


def test_llm_failure_leaves_no_summary_and_no_heading(agent):
    agent.llm.chat_json.side_effect = RuntimeError("provider down")
    outline = _written(_outline())

    assert agent._add_executive_summary("rep", outline) is False
    md = ra.ReportManager.assemble_full_report("rep", outline)
    assert "Executive summary" not in md
    assert [s.role for s in outline.sections] == ["grounding_and_assumptions", "quant_snapshot"]
    assert rp.render_executive_summary_markdown(None) == ""


def test_invalid_reply_is_retried_once_then_omitted(agent):
    agent.llm.chat_json.side_effect = [ValueError("Invalid JSON"), {"takeaways": ["a", "b"], "action": "x"}, GOOD]
    outline = _written(_outline())

    assert agent._add_executive_summary("rep", outline) is False
    assert agent.llm.chat_json.call_count == 2
    assert "Executive summary" not in ra.ReportManager.assemble_full_report("rep", outline)


def test_one_retry_recovers_a_bad_first_reply(agent):
    agent.llm.chat_json.side_effect = [ValueError("Invalid JSON"), GOOD]
    outline = _written(_outline())
    assert agent._add_executive_summary("rep", outline) is True
    kwargs = agent.llm.chat_json.call_args.kwargs
    assert kwargs["max_tokens"] <= 800
    assert QUANT in kwargs["messages"][1]["content"]


@pytest.mark.parametrize(
    "data",
    [
        {"takeaways": ["a", "b", "c", "d"], "action": "x"},
        {"takeaways": ["a", "b", "c"], "action": "  "},
        {"takeaways": ["a", "", "c"], "action": "x"},
        {"takeaways": ["a", "b", 5], "action": "x"},
        {"takeaways": "a, b, c", "action": "x"},
        {"takeaways": ["a", "b", "c"], "action": "Spend EUR 900 on outreach."},
        ["a", "b", "c"],
    ],
)
def test_unusable_replies_are_rejected(data):
    assert ra.validate_executive_summary(data, QUANT) is None


def test_prompt_carries_the_guardrails():
    p = ra.EXEC_SUMMARY_SYSTEM_PROMPT
    for phrase in ("Exactly 3 takeaways", "only numbers that appear", "Never add independent outcomes"):
        assert phrase in p
    assert "not a forecast" in p and "Never name a real individual" in p and "Do not quote agents" in p
