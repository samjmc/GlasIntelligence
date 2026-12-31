"""Automatic quality check on finished reports (app/services/report_quality_check.py).

The clean fixture is a whole report in the shape the live pipeline writes (disclaimer, title,
summary blockquote, the deterministic grounding / scenario / decision renderers' output, and
LLM sections with both quote-label forms). Each defect fixture is that report with one defect
seen in a live review (2026-11) put back in.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.api import report as report_api
from app.models.task import TaskManager, TaskStatus
from app.services import quantitative_analysis_service as qas
from app.services import report_agent as ra
from app.services import report_payload as rp
from app.services import report_quality_check as rqc
from app.services.simulation_runner import SimulationRunner

FIXTURES = Path(__file__).parent / "fixtures" / "report_quality"
CLEAN = (FIXTURES / "clean_report.md").read_text(encoding="utf-8")
AGENTS = {"Vodafone Ireland", "Three Ireland", "a consumer-advocacy group", "a fintech CEO", "a regional newspaper"}

# Report B (Revolut Mobile), section "Risk Matrix and Recommendations", as shipped.
DSML_BLOCK = (
    "Let me get first-person risk and mitigation statements from the key agents.\n\n"
    "<｜｜DSML｜｜ calls>\n"
    '<｜｜DSML｜｜ invoke name="interview_agents">\n'
    '<｜｜DSML｜｜ parameter name="topic" string="true">What are the biggest risks you see in '
    "the Revolut Mobile launch?</｜｜DSML｜｜ parameter>\n"
    "</｜｜DSML｜｜ invoke>\n"
    "</｜｜DSML｜｜ calls>"
)
FINTECH_QUOTE = (
    '> Simulated response from a fintech CEO (agent): "If the network drops calls, the brand takes the hit, '
    'not the host network."'
)
DECISION_BODY = CLEAN[CLEAN.index("**Verdict:") : CLEAN.index("## Risks and Watch Points")]


def _replace(old: str, new: str, text: str = CLEAN) -> str:
    assert old in text, f"fixture no longer contains {old!r}"
    return text.replace(old, new)


FIXTURE_DSML = _replace("## Risks and Watch Points\n", "## Risks and Watch Points\n\n" + DSML_BLOCK + "\n")
FIXTURE_UNLABELLED_QUOTE = _replace(FINTECH_QUOTE, "> If the network drops calls, the brand takes the hit.")
FIXTURE_LADDER_115 = _replace(
    "_(midpoint 30%, range 20–40%)_",
    "_(midpoint 35%, range 25–45%)_",
    _replace("_(midpoint 50%, range 40–60%)_", "_(midpoint 60%, range 50–70%)_"),
)
FIXTURE_FORECAST_TITLE = _replace("Six-Month Market Reaction Rehearsal", "Six-Month Market Reaction Forecast")
FIXTURE_DECISION_NOT_AVAILABLE = _replace(DECISION_BODY, "Decision recommendation not available\n\n")
FIXTURE_DECISION_HEADING_ONLY = _replace(DECISION_BODY, "")
FIXTURE_11_ROUNDS = _replace("19 simulated agents over 10 rounds", "19 simulated agents over 11 rounds")
FIXTURE_PERSON_SPEAKER = _replace(
    "Simulated response from a fintech CEO (agent)", "Simulated response from Luke Kehoe (agent)"
)


def _run(markdown, agents=AGENTS, rounds=10):
    return rqc.check_report(markdown, agent_names=agents, executed_rounds=rounds)


def _checks(result):
    return [f["check"] for f in result["findings"]]


# ====================================================================== whole report


def test_clean_report_passes():
    result = _run(CLEAN)
    assert result["status"] == "pass", result["findings"]
    assert result["findings"] == []
    assert result["checks_run"] == list(rqc.CHECKS) and len(rqc.CHECKS) == 7


def test_clean_report_passes_without_simulation_context():
    """Old simulations may have no profiles and no timeline; that alone must not flag anything."""
    assert _run(CLEAN, agents=None, rounds=None)["status"] == "pass"


@pytest.mark.parametrize(
    ("fixture", "check", "status"),
    [
        (FIXTURE_DSML, "tool_markup", "fail"),
        (FIXTURE_UNLABELLED_QUOTE, "unlabelled_quote", "fail"),
        (FIXTURE_LADDER_115, "probability_sum", "fail"),
        (FIXTURE_FORECAST_TITLE, "forecast_framing", "warn"),
        (FIXTURE_DECISION_NOT_AVAILABLE, "empty_section", "fail"),
        (FIXTURE_DECISION_HEADING_ONLY, "empty_section", "fail"),
        (FIXTURE_11_ROUNDS, "round_count", "warn"),
        (FIXTURE_PERSON_SPEAKER, "personal_name_speaker", "warn"),
    ],
)
def test_each_defect_fixture_is_flagged_by_its_check_only(fixture, check, status):
    result = _run(fixture)
    assert set(_checks(result)) == {check}, result["findings"]
    assert result["status"] == status
    for f in result["findings"]:
        assert f["severity"] == rqc.SEVERITY[check] and f["message"] and f["excerpt"]


def test_fail_outranks_warn():
    both = _replace("Six-Month Market Reaction Rehearsal", "Six-Month Market Reaction Forecast", FIXTURE_DSML)
    result = _run(both)
    assert set(_checks(result)) == {"tool_markup", "forecast_framing"}
    assert result["status"] == "fail"


# ====================================================================== 1. tool-call markup


def test_dsml_block_is_flagged_with_its_line():
    findings = rqc.check_tool_markup(FIXTURE_DSML.split("\n"))
    assert len(findings) == 5  # calls, invoke, parameter, /invoke, /calls
    assert "DSML" in findings[0].excerpt


@pytest.mark.parametrize(
    "line",
    [
        '<tool_call>{"name": "quick_search", "parameters": {"query": "risks"}}</tool_call>',
        'invoke name="interview_agents"',
        "<invoke>",
        "<｜tool▁calls▁begin｜>",
    ],
)
def test_other_tool_markup_is_flagged(line):
    assert rqc.check_tool_markup([line])


def test_prose_about_invoking_is_not_markup():
    lines = ["Vodafone's parameters were unchanged; invoke the fallback plan.", "The tool call centre stayed open."]
    assert rqc.check_tool_markup(lines) == []


# ====================================================================== 2. forecast framing


@pytest.mark.parametrize(
    ("old", "new", "where"),
    [
        ("Six-Month Market Reaction Rehearsal", "Predictive Impact Rehearsal", "title"),
        ("> A 19-agent simulation shows", "> The prediction: a 19-agent simulation shows", "summary"),
        ("## Stakeholder Reactions", "## Predicted Stakeholder Reactions", "section title"),
    ],
)
def test_forecast_words_in_title_summary_or_section_title_warn(old, new, where):
    findings = rqc.check_forecast_framing(_replace(old, new).split("\n"))
    assert len(findings) == 1 and f"The {where} " in findings[0].message


def test_disclaimer_and_negations_are_not_forecast_framing():
    text = _replace(
        "> A 19-agent simulation shows", "> Not a forecast: a 19-agent simulation shows"
    )  # body disclaimer also says "not market forecasts"
    text = _replace("Revolut wins early adopters", "Agents predicted Revolut wins early adopters", text)  # body
    assert rqc.check_forecast_framing(text.split("\n")) == []


# ====================================================================== 3. unlabelled quotes


def test_unlabelled_quote_is_flagged_once_per_block():
    text = _replace(FINTECH_QUOTE, "> If the network drops calls,\n> the brand takes the hit.")
    findings = rqc.check_unlabelled_quotes(text.split("\n"))
    assert len(findings) == 1 and "If the network drops calls" in findings[0].excerpt


def test_label_forms_and_header_summary_pass():
    # CLEAN has the summary blockquote, an inline "Simulated response from ... (agent)" quote, a
    # quote introduced by that line, and one carrying the "(simulated agent response)" label.
    assert rqc.check_unlabelled_quotes(CLEAN.split("\n")) == []
    assert rqc.check_unlabelled_quotes(ra.label_simulated_quotes("> Prices hold.").split("\n")) == []


def test_word_simulated_alone_is_not_a_label():
    assert rqc.check_unlabelled_quotes(["Intro.", "", "> The simulated market will not wait."])


# ====================================================================== 4. probabilities


def _scenario(name, low, mid, high):
    return {"name": name, "probability_range": {"low": low, "mid": mid, "high": high}, "outcome_narrative": "x"}


def test_ladder_rendered_by_the_real_renderer_is_checked():
    bad = rp.render_scenarios_markdown(
        [_scenario("Base", 50, 60, 70), _scenario("Upside", 25, 35, 45), _scenario("Stress", 10, 20, 30)]
    )
    findings = rqc.check_probability_sums(bad.split("\n"))
    assert len(findings) == 1 and "sum to 115%" in findings[0].message and "60 + 35 + 20" in findings[0].message

    good = rp.render_scenarios_markdown(
        [_scenario("Base", 42, 52, 62), _scenario("Upside", 21, 31, 41), _scenario("Stress", 7, 17, 27)]
    )
    assert rqc.check_probability_sums(good.split("\n")) == []


def test_ladder_within_two_points_passes():
    text = _replace("_(midpoint 50%, range 40–60%)_", "_(midpoint 52%, range 40–60%)_")
    assert rqc.check_probability_sums(text.split("\n")) == []


def _estimate(outcome, mid, group):
    return qas.ProbabilityEstimate(
        outcome=outcome, probability_low=mid - 10, probability_mid=mid, probability_high=mid + 10, exclusive_group=group
    )


# Report A (Irish vape minimum price): four alternatives summing to ~120%
VAPE = [("Implemented as planned", 50), ("Delayed beyond Jan 2027", 30), ("Implemented with amendments", 25)]
VAPE.append(("Abandoned", 16))


def test_exclusive_group_in_assessment_format_must_sum_to_100():
    text = qas.ProbabilityAssessment(estimates=[_estimate(o, m, "implementation") for o, m in VAPE]).to_text()
    findings = rqc.check_probability_sums(text.split("\n"))
    assert len(findings) == 1 and "(implementation)" in findings[0].message and "121%" in findings[0].message


def test_independent_outcomes_are_never_summed():
    estimates = [_estimate("Base", 60, "path"), _estimate("Stress", 40, "path")]
    estimates += [_estimate(o, m, None) for o, m in VAPE]  # 121% but independent
    text = qas.ProbabilityAssessment(estimates=estimates).to_text()
    assert "Independent outcomes" in text
    assert rqc.check_probability_sums(text.split("\n")) == []


# ====================================================================== 5. empty sections


def test_unavailable_section_message_is_flagged():
    text = _replace(DECISION_BODY, ra.SECTION_UNAVAILABLE_MSG + "\n\n")
    findings = rqc.check_empty_sections(text.split("\n"))
    assert len(findings) == 1 and "Decision Recommendation" in findings[0].message


def test_placeholder_line_inside_a_real_section_is_flagged():
    text = _replace("**Recommended Actions**", "Decision recommendation not available\n\n**Recommended Actions**")
    assert len(rqc.check_empty_sections(text.split("\n"))) == 1


def test_prose_saying_not_available_is_not_a_placeholder():
    text = _replace(
        "Consumer-side agents were more cautious",
        "Pricing data for the MVNO tier was not available to most consumer agents, so they compared headline "
        "prices only. Consumer-side agents were more cautious",
    )
    assert rqc.check_empty_sections(text.split("\n")) == []


# ====================================================================== 6. personal names as speakers


def test_source_list_author_is_a_citation_not_a_speaker():
    assert "| Luke Kehoe" in CLEAN
    assert rqc.check_personal_name_speakers(CLEAN.split("\n"), AGENTS) == []
    assert rqc.check_personal_name_speakers(CLEAN.split("\n"), None) == []


def test_person_name_speaker_warns_unless_it_is_an_agent():
    lines = FIXTURE_PERSON_SPEAKER.split("\n")
    findings = rqc.check_personal_name_speakers(lines, AGENTS)
    assert len(findings) == 1 and '"Luke Kehoe"' in findings[0].message
    assert rqc.check_personal_name_speakers(lines, AGENTS | {"Luke Kehoe"}) == []


def test_dash_attribution_is_read():
    line = '> "Prices hold." — Mary Byrne _(simulated agent response)_'
    assert len(rqc.check_personal_name_speakers([line], set())) == 1
    role = '> "Prices hold." — a pricing analyst _(simulated agent response)_'
    assert rqc.check_personal_name_speakers([role], set()) == []


def test_two_word_organisations_are_not_people():
    lines = [
        "> Simulated response from Revolut Mobile (agent): x",
        "> Simulated response from Three Ireland (agent): y",
    ]
    assert rqc.check_personal_name_speakers(lines, set()) == []


# ====================================================================== 7. round count


def test_more_rounds_than_executed_warns_anywhere():
    findings = rqc.check_round_count(["Across the 12 rounds agents settled."], 10)
    assert len(findings) == 1 and "says 12 rounds" in findings[0].message


def test_total_claim_below_executed_warns():
    assert len(rqc.check_round_count(["A 6-round simulation."], 10)) == 1


def test_partial_mentions_and_unknown_rounds_pass():
    assert rqc.check_round_count(["In the first 3 rounds prices fell; over 10 rounds they settled."], 10) == []
    assert rqc.check_round_count(["Over 11 rounds."], None) == []


# ====================================================================== simulation context


def test_agent_names_come_from_profiles_and_config(monkeypatch, tmp_path):
    sim = tmp_path / "sim_1"
    sim.mkdir()
    (sim / "reddit_profiles.json").write_text(
        json.dumps([{"name": "A fintech CEO", "username": "fintech_ceo_1"}]), encoding="utf-8"
    )
    (sim / "simulation_config.json").write_text(
        json.dumps({"agent_configs": [{"entity_name": "Vodafone Ireland"}]}), encoding="utf-8"
    )
    monkeypatch.setattr(rqc, "_sim_dir", lambda sid: str(tmp_path / sid))
    assert rqc.load_agent_names("sim_1") == {"A fintech CEO", "fintech_ceo_1", "Vodafone Ireland"}
    assert rqc.load_agent_names("missing") == set()


def test_executed_rounds_from_timeline_then_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(ra.ReportManager, "REPORTS_DIR", str(tmp_path))
    timeline = [{"round_num": r} for r in range(0, 11)]
    monkeypatch.setattr(SimulationRunner, "get_timeline", classmethod(lambda cls, sid: timeline))
    assert rqc.load_executed_rounds("s", "r1") == 10

    monkeypatch.setattr(SimulationRunner, "get_timeline", classmethod(lambda cls, sid: []))
    ra.ReportManager.save_payload_v1("r1", {"simulation_basis": {"executed_rounds": 8}})
    assert rqc.load_executed_rounds("s", "r1") == 8
    assert rqc.load_executed_rounds("s", "r_none") is None


# ====================================================================== hook and API


def _report(report_id="report_qc1", markdown=CLEAN, status=ra.ReportStatus.COMPLETED):
    return ra.Report(
        report_id=report_id,
        simulation_id="sim_qc",
        graph_id="g1",
        simulation_requirement="Revolut Mobile launches in Ireland",
        status=status,
        markdown_content=markdown,
        created_at="2026-11-18T10:00:00",
    )


@pytest.fixture
def report_env(monkeypatch, tmp_path):
    """Reports on tmp_path, a 10-round timeline, and the generate endpoint's thread run inline."""
    monkeypatch.setattr(ra.ReportManager, "REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(
        SimulationRunner, "get_timeline", classmethod(lambda cls, sid: [{"round_num": r} for r in range(11)])
    )
    monkeypatch.setattr(rqc, "_sim_dir", lambda sid: str(tmp_path / "simulations" / sid))
    state = SimpleNamespace(project_id="p1", graph_id="g1")
    monkeypatch.setattr(report_api, "SimulationManager", lambda: SimpleNamespace(get_simulation=lambda sid: state))
    project = SimpleNamespace(project_id="p1", graph_id="g1", simulation_requirement="Revolut Mobile launches")
    monkeypatch.setattr(report_api.ProjectManager, "get_project", staticmethod(lambda pid: project))
    monkeypatch.setattr(report_api.ZepGraphMemoryManager, "wait_until_drained", staticmethod(lambda *a, **k: True))
    monkeypatch.setattr(report_api, "record_predictions_for_report", lambda *a, **k: None)

    class _InlineThread:
        def __init__(self, target, daemon=None):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(report_api.threading, "Thread", _InlineThread)
    return tmp_path


def _generate(api, monkeypatch, markdown=CLEAN):
    class _Agent:
        def __init__(self, **kwargs):
            pass

        def generate_report(self, progress_callback=None, report_id=None):
            return _report(report_id=report_id, markdown=markdown)

    monkeypatch.setattr(report_api, "ReportAgent", _Agent)
    data = api.post("/api/report/generate", json={"simulation_id": "sim_qc", "force_regenerate": True}).get_json()
    assert data["success"], data
    return data["data"]["report_id"], TaskManager().get_task(data["data"]["task_id"])


def test_finished_report_is_checked_stored_and_returned(api, monkeypatch, report_env):
    report_id, task = _generate(api, monkeypatch, markdown=FIXTURE_DSML)

    assert task.status == TaskStatus.COMPLETED
    stored = json.loads((report_env / "reports" / report_id / "quality_check.json").read_text(encoding="utf-8"))
    assert stored["status"] == "fail" and _checks(stored) == ["tool_markup"] * 5
    assert stored["executed_rounds"] == 10

    body = api.get(f"/api/report/{report_id}").get_json()
    assert body["data"]["quality_check"] == stored
    assert body["data"]["markdown_content"] == FIXTURE_DSML
    assert api.get(f"/api/report/{report_id}/quality-check").get_json()["data"] == stored
    assert api.get("/api/report/by-simulation/sim_qc").get_json()["data"]["quality_check"] == stored


def test_a_crashing_check_never_fails_the_report(api, monkeypatch, report_env):
    def _boom(*a, **k):
        raise RuntimeError("check bug")

    monkeypatch.setattr(rqc, "check_report", _boom)
    report_id, task = _generate(api, monkeypatch)

    assert task.status == TaskStatus.COMPLETED and task.result["report_id"] == report_id
    assert not (report_env / "reports" / report_id / "quality_check.json").exists()
    body = api.get(f"/api/report/{report_id}").get_json()
    assert body["success"] and body["data"]["status"] == "completed" and body["data"]["quality_check"] is None


def test_safe_runner_returns_none_on_any_error(monkeypatch, report_env):
    monkeypatch.setattr(rqc, "load_agent_names", lambda sid: (_ for _ in ()).throw(OSError("disk")))
    assert rqc.run_quality_check_safely(_report()) is None
    assert rqc.run_quality_check_safely(object()) is None  # not even a report


def test_report_without_quality_check_still_reads(api, report_env):
    """A report written before the check existed: no quality_check.json, older meta.json."""
    ra.ReportManager.save_report(_report(report_id="report_old"))
    body = api.get("/api/report/report_old").get_json()
    assert body["success"] and body["data"]["quality_check"] is None
    assert body["data"]["markdown_content"] == CLEAN
    qc = api.get("/api/report/report_old/quality-check").get_json()
    assert qc == {"success": True, "data": None}
    assert api.get("/api/report/report_missing/quality-check").status_code == 404
