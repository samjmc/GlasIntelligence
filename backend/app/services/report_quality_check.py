"""Deterministic quality check run on every finished report (no LLM).

Each check guards a defect seen in a live report and since fixed at its source, so that a
regression is flagged on the report instead of reaching the user silently:

========================  ========  ==========================================================
check                     severity  what it flags
========================  ========  ==========================================================
tool_markup               fail      raw LLM tool-call markup (DSML, <tool_call>, invoke name=)
forecast_framing          warn      "forecast"/"prediction"/"predictive" in the title, summary
                                    or a section title ("not a forecast" is fine)
unlabelled_quote          fail      an agent blockquote without "Simulated response from ...
                                    (agent)" or "(simulated agent response)"
probability_sum           fail      a mutually exclusive set whose midpoints do not sum to 100%
                                    (+/- 2): the scenario ladder, and any "Mutually exclusive
                                    alternatives" group written in the probability-assessment
                                    format. Independent outcomes are never summed.
empty_section             fail      a section heading with no body, or a placeholder body such
                                    as "Decision recommendation not available"
personal_name_speaker     warn      a quote attributed to what looks like a person's name
                                    (2-3 capitalised words) that is not a simulation agent.
                                    Heuristic, hence warn. Citations in the source list are not
                                    attributions and are never checked.
round_count               warn      "N rounds" that contradicts the executed round count
========================  ========  ==========================================================

Overall status: "fail" if any fail finding, else "warn" if any warn finding, else "pass".
The result is stored next to the report as ``quality_check.json`` (report_agent.py owns
``meta.json``) and added to the report API responses as ``quality_check``. Reports written
before this check existed have no file, so their ``quality_check`` is None.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from ..utils.logger import get_logger

logger = get_logger("glas.report_quality_check")

QUALITY_CHECK_VERSION = 1
QUALITY_CHECK_FILENAME = "quality_check.json"

FAIL = "fail"
WARN = "warn"
PASS = "pass"

SEVERITY = {
    "tool_markup": FAIL,
    "forecast_framing": WARN,
    "unlabelled_quote": FAIL,
    "probability_sum": FAIL,
    "empty_section": FAIL,
    "personal_name_speaker": WARN,
    "round_count": WARN,
}

PROBABILITY_TOLERANCE = 2.0
MAX_FINDINGS_PER_CHECK = 10
EXCERPT_CHARS = 160


@dataclass
class Finding:
    check: str
    severity: str
    message: str
    excerpt: str


def _finding(check: str, message: str, excerpt: str) -> Finding:
    excerpt = " ".join(excerpt.split())
    if len(excerpt) > EXCERPT_CHARS:
        excerpt = excerpt[: EXCERPT_CHARS - 1] + "…"
    return Finding(check=check, severity=SEVERITY[check], message=message, excerpt=excerpt)


def _is_heading(line: str) -> bool:
    return bool(re.match(r"^#{1,6}\s", line.strip()))


# ====================================================================== 1. tool-call markup

# Own patterns, not report_agent's: this check exists to catch that code regressing.
_TOOL_MARKUP_RE = re.compile(
    r"[｜|]+\s*DSML\s*[｜|]+"  # DeepSeek DSML: <｜｜DSML｜｜ invoke ...>
    r"|[｜|]\s*tool[▁_ ]calls?[▁_ ]"  # DeepSeek special tokens: <｜tool▁calls▁begin｜>
    r"|</?\s*tool_call\b"
    r"|</?\s*(?:function_calls|invoke|parameter)\b"
    r"|\binvoke\s+name\s*=",
    re.IGNORECASE,
)


def check_tool_markup(lines: list[str]) -> list[Finding]:
    return [
        _finding("tool_markup", "Raw tool-call markup from the model is in the report text.", line)
        for line in lines
        if _TOOL_MARKUP_RE.search(line)
    ]


# ====================================================================== 2. forecast framing

_FORECAST_RE = re.compile(r"(?<!not a )(?<!not an )(?<!not )\b(forecast\w*|predict\w*)\b", re.IGNORECASE)


def _title_summary_sections(lines: list[str]) -> list[tuple[str, str]]:
    """(label, text) for the H1 title, the summary blockquote right under it, and every H2."""
    out: list[tuple[str, str]] = []
    title_seen = summary_seen = False
    for line in lines:
        stripped = line.strip()
        if not title_seen and re.match(r"^#\s", stripped):
            out.append(("title", stripped[2:].strip()))
            title_seen = True
        elif title_seen and not summary_seen and stripped:
            summary_seen = True
            if stripped.startswith(">"):
                out.append(("summary", stripped.lstrip("> ").strip()))
        if re.match(r"^##\s", stripped):
            out.append(("section title", stripped[3:].strip()))
    return out


def check_forecast_framing(lines: list[str]) -> list[Finding]:
    return [
        _finding(
            "forecast_framing",
            f'The {label} calls the report a forecast or prediction ("{m.group(1)}"); it is a simulated rehearsal.',
            text,
        )
        for label, text in _title_summary_sections(lines)
        if (m := _FORECAST_RE.search(text))
    ]


# ====================================================================== 3. unlabelled quotes

_LABEL_RE = re.compile(r"simulated response from\b.*\(agent\)|\(simulated agent response\)", re.IGNORECASE)


def _blockquotes(lines: list[str]) -> list[tuple[int, list[str]]]:
    """(start index, lines) of each run of consecutive '>' lines."""
    blocks: list[tuple[int, list[str]]] = []
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith(">"):
            start = i
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                i += 1
            blocks.append((start, lines[start:i]))
        else:
            i += 1
    return blocks


def _summary_index(lines: list[str]) -> int | None:
    """Index of the summary blockquote the report header puts right under the H1 title."""
    for i, line in enumerate(lines):
        if re.match(r"^#\s", line.strip()):
            for j in range(i + 1, len(lines)):
                if lines[j].strip():
                    return j if lines[j].lstrip().startswith(">") else None
            return None
    return None


def check_unlabelled_quotes(lines: list[str]) -> list[Finding]:
    """Every blockquote except the header summary holds an agent statement (the section prompt
    forbids blockquotes for anything else). A block counts as labelled when one of its lines
    carries the label, or the line introducing it says "Simulated response from ... (agent)"
    (the two forms report_agent.label_simulated_quotes accepts)."""
    summary = _summary_index(lines)
    findings = []
    for start, block in _blockquotes(lines):
        if start == summary:
            continue
        lead = next((line for line in reversed(lines[:start]) if line.strip()), "")
        if any(_LABEL_RE.search(line) for line in block) or _LABEL_RE.search(lead):
            continue
        findings.append(
            _finding("unlabelled_quote", "A quote from a simulated agent is not labelled as simulated.", block[0])
        )
    return findings


# ====================================================================== 4. probabilities

# report_payload.render_scenarios_markdown: header, then one line per scenario
#   **Base case: ...** _(midpoint 50%, range 40–60%)_
_LADDER_HEADER_RE = re.compile(r"\*\*Scenario ladder\*\*.*mutually exclusive", re.IGNORECASE)
_LADDER_LINE_RE = re.compile(r"^\*\*(?P<name>.+?)\*\*\s*_\(midpoint (?P<mid>\d+(?:\.\d+)?)%, range ")
# quantitative_analysis_service.ProbabilityAssessment.to_text: a group header, then per outcome
#   Probability: 40% - 60% (midpoint: 50%)
# followed by an "Independent outcomes" block whose midpoints must never be summed.
_GROUP_HEADER_RE = re.compile(r"Mutually exclusive alternatives(?: \((?P<group>[^)]*)\))?", re.IGNORECASE)
_GROUP_LINE_RE = re.compile(r"\(midpoint: (?P<mid>\d+(?:\.\d+)?)%\)")
_GROUP_END_RE = re.compile(r"Independent outcomes|never add, sum or combine", re.IGNORECASE)


def _exclusive_sets(lines: list[str]) -> list[tuple[str, str, list[float]]]:
    """(label, header line, midpoints) for each mutually exclusive set the report writes."""
    sets: list[tuple[str, str, list[float]]] = []
    current: tuple[str, str, list[float], re.Pattern[str]] | None = None
    for line in lines:
        stripped = line.strip()
        header: tuple[str, str, list[float], re.Pattern[str]] | None = None
        if _LADDER_HEADER_RE.search(stripped):
            header = ("Scenario ladder", stripped, [], _LADDER_LINE_RE)
        elif m := _GROUP_HEADER_RE.search(stripped):
            header = (
                f"Mutually exclusive alternatives ({m.group('group') or 'unnamed'})",
                stripped,
                [],
                _GROUP_LINE_RE,
            )
        if header or _is_heading(stripped) or (current and _GROUP_END_RE.search(stripped)):
            if current:
                sets.append(current[:3])
            current = header
            continue
        if current and (m := current[3].search(stripped)):
            current[2].append(float(m.group("mid")))
    if current:
        sets.append(current[:3])
    return sets


def check_probability_sums(lines: list[str]) -> list[Finding]:
    findings = []
    for label, header, mids in _exclusive_sets(lines):
        total = sum(mids)
        if len(mids) >= 2 and abs(total - 100) > PROBABILITY_TOLERANCE:
            shown = " + ".join(f"{m:g}" for m in mids)
            findings.append(
                _finding(
                    "probability_sum",
                    f"{label}: the outcomes are mutually exclusive but their midpoints sum to "
                    f"{total:g}% ({shown}), not 100%.",
                    header,
                )
            )
    return findings


# ====================================================================== 5. empty sections

_PLACEHOLDER_RE = re.compile(
    r"\b(?:not available|could not be generated|to be determined|tbd|placeholder)\b",
    re.IGNORECASE,
)
_SHORT_PLACEHOLDER_LINE_RE = re.compile(r"^[\W_]*[\w ,'’-]{0,60}\bnot available[\W_]*$", re.IGNORECASE)
PLACEHOLDER_BODY_CHARS = 200


def _sections(lines: list[str]) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    for line in lines:
        stripped = line.strip()
        if re.match(r"^##\s", stripped):
            sections.append((stripped[3:].strip(), []))
        elif re.match(r"^#\s", stripped):
            sections.append(("", []))  # the title ends the previous section; it is not one itself
        elif sections:
            sections[-1][1].append(line)
    return [(title, body) for title, body in sections if title]


def check_empty_sections(lines: list[str]) -> list[Finding]:
    findings = []
    for title, body in _sections(lines):
        text = "\n".join(line for line in body if line.strip() and line.strip() != "---").strip()
        plain = re.sub(r"[*_()>\[\]]", "", text).strip()
        if not plain:
            findings.append(_finding("empty_section", f'Section "{title}" has a heading but no content.', title))
        elif (len(plain) <= PLACEHOLDER_BODY_CHARS and _PLACEHOLDER_RE.search(plain)) or "could not be generated" in (
            plain.lower()
        ):
            findings.append(
                _finding("empty_section", f'Section "{title}" holds only a placeholder, not content.', plain)
            )
        else:
            findings.extend(
                _finding("empty_section", f'Section "{title}" contains a placeholder line.', line)
                for line in body
                if _SHORT_PLACEHOLDER_LINE_RE.match(line.strip())
            )
    return findings


# ====================================================================== 6. personal names as speakers

_SPEAKER_RES = (
    re.compile(r"simulated response from\s+(?P<speaker>[^\n:]+?)\s*\(agent\)", re.IGNORECASE),
    re.compile(r"[—–]\s*(?P<speaker>[^\n_—–\"“”]+?)\s*_?\(simulated agent response\)", re.IGNORECASE),
)
_NAME_WORD = r"[A-Z][a-z]+(?:[-'’][A-Z]?[a-z]+)?"
_PERSON_NAME_RE = re.compile(rf"^{_NAME_WORD}(?:\s+(?:[A-Z]\.\s+)?{_NAME_WORD}){{1,2}}$")
# Words that make a capitalised pair an organisation, not a person ("Revolut Mobile").
_ORG_WORDS = frozenset(
    re.findall(
        r"\w+",
        "agency association authority bank board capital college commission consumers council department energy "
        "foundation group health holdings institute insurance ireland irish limited ltd media mobile network news "
        "office partners party pharmacy plc post retail services telecom times union university",
    )
)


def _norm(name: str) -> str:
    return " ".join(name.casefold().split())


def check_personal_name_speakers(lines: list[str], agent_names: set[str] | None = None) -> list[Finding]:
    """Person-type entities become role-named agents ("A fintech CEO"), so a quote attributed to
    something shaped like a personal name is suspect unless that name is a simulation agent."""
    known = {_norm(n) for n in agent_names or ()}
    findings = []
    seen: set[str] = set()
    for line in lines:
        for pattern in _SPEAKER_RES:
            for m in pattern.finditer(line):
                speaker = m.group("speaker").strip(" *\"'“”")
                key = _norm(speaker)
                if key in seen or key in known or not _PERSON_NAME_RE.match(speaker):
                    continue
                if {w.casefold() for w in speaker.split()} & _ORG_WORDS:
                    continue
                seen.add(key)
                findings.append(
                    _finding(
                        "personal_name_speaker",
                        f'A simulated quote is attributed to "{speaker}", which looks like a real person\'s name '
                        "and is not one of the simulation's agents. Agents for people should have role names.",
                        line,
                    )
                )
    return findings


# ====================================================================== 7. round count

# Phrases that state the run's total length: "over 10 rounds", "a 10-round simulation".
_TOTAL_ROUNDS_RES = (
    re.compile(
        r"\b(?:over|across|after|spanning|lasting|for)\s+(?P<n>\d+)\s+(?:simulated\s+|simulation\s+)?rounds\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?P<n>\d+)-round\b", re.IGNORECASE),
    re.compile(r"\bRounds executed:\s*(?P<n>\d+)\b", re.IGNORECASE),
)
# Any other "N rounds" ("in the first 3 rounds") may be part of the run, so only N > executed is wrong.
_ANY_ROUNDS_RE = re.compile(r"\b(?P<n>\d+)\s+(?:simulated\s+|simulation\s+)?rounds\b", re.IGNORECASE)


def check_round_count(lines: list[str], executed_rounds: int | None) -> list[Finding]:
    if not executed_rounds:
        return []
    findings: list[Finding] = []
    for line in lines:
        claimed: set[int] = set()
        for pattern in _TOTAL_ROUNDS_RES:
            claimed.update(int(m.group("n")) for m in pattern.finditer(line))
        claimed.update(n for m in _ANY_ROUNDS_RE.finditer(line) if (n := int(m.group("n"))) > executed_rounds)
        findings.extend(
            _finding(
                "round_count",
                f"The report says {n} rounds, but the simulation executed {executed_rounds}.",
                line,
            )
            for n in sorted(claimed)
            if n != executed_rounds
        )
    return findings


# ====================================================================== run

CHECKS = (
    "tool_markup",
    "forecast_framing",
    "unlabelled_quote",
    "probability_sum",
    "empty_section",
    "personal_name_speaker",
    "round_count",
)


def check_report(
    markdown: str, *, agent_names: set[str] | None = None, executed_rounds: int | None = None
) -> dict[str, Any]:
    """Run every check on a report's markdown. Pure: reads nothing from disk."""
    lines = (markdown or "").split("\n")
    per_check = (
        check_tool_markup(lines),
        check_forecast_framing(lines),
        check_unlabelled_quotes(lines),
        check_probability_sums(lines),
        check_empty_sections(lines),
        check_personal_name_speakers(lines, agent_names),
        check_round_count(lines, executed_rounds),
    )
    findings = [f for found in per_check for f in found[:MAX_FINDINGS_PER_CHECK]]
    severities = {f.severity for f in findings}
    status = FAIL if FAIL in severities else WARN if WARN in severities else PASS
    return {
        "version": QUALITY_CHECK_VERSION,
        "status": status,
        "findings": [asdict(f) for f in findings],
        "checks_run": list(CHECKS),
        "executed_rounds": executed_rounds,
        "checked_at": datetime.now().isoformat(),
    }


# ====================================================================== context and storage


def _sim_dir(simulation_id: str) -> str:
    from .simulation_manager import SimulationManager

    return os.path.join(SimulationManager.SIMULATION_DATA_DIR, simulation_id)


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load_agent_names(simulation_id: str) -> set[str]:
    """Names the simulation's agents go by (reddit_profiles.json, plus the config's entity names)."""
    names: set[str] = set()
    profiles = _read_json(os.path.join(_sim_dir(simulation_id), "reddit_profiles.json"))
    for profile in profiles if isinstance(profiles, list) else []:
        if isinstance(profile, dict):
            names.update(str(profile[k]) for k in ("name", "realname", "username") if profile.get(k))
    config = _read_json(os.path.join(_sim_dir(simulation_id), "simulation_config.json"))
    agent_configs = config.get("agent_configs") if isinstance(config, dict) else None
    for agent in agent_configs if isinstance(agent_configs, list) else []:
        if isinstance(agent, dict) and agent.get("entity_name"):
            names.add(str(agent["entity_name"]))
    return names


def load_executed_rounds(simulation_id: str, report_id: str) -> int | None:
    """Rounds the simulation ran: from its action timeline, else the report payload's basis."""
    from .quantitative_analysis_service import executed_rounds
    from .report_agent import ReportManager
    from .simulation_runner import SimulationRunner

    try:
        rounds = executed_rounds(SimulationRunner.get_timeline(simulation_id))
        if rounds:
            return rounds
    except Exception as e:
        logger.warning(f"Quality check: could not read the timeline of {simulation_id}: {e}")
    payload = ReportManager.load_payload_v1(report_id) or {}
    basis_rounds = (payload.get("simulation_basis") or {}).get("executed_rounds")
    return basis_rounds if isinstance(basis_rounds, int) and basis_rounds > 0 else None


def _quality_check_path(report_id: str) -> str:
    from .report_agent import ReportManager

    return os.path.join(ReportManager._get_report_folder(report_id), QUALITY_CHECK_FILENAME)


def save_quality_check(report_id: str, result: dict[str, Any]) -> None:
    path = _quality_check_path(report_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


def load_quality_check(report_id: str) -> dict[str, Any] | None:
    """The stored result, or None for a report checked never (older reports) or unreadably."""
    result = _read_json(_quality_check_path(report_id))
    return result if isinstance(result, dict) else None


def run_quality_check_safely(report: Any) -> dict[str, Any] | None:
    """Check a finished report, store the result and log problems. Never raises: a broken
    check must not fail or block the report it is checking."""
    try:
        result = check_report(
            report.markdown_content,
            agent_names=load_agent_names(report.simulation_id),
            executed_rounds=load_executed_rounds(report.simulation_id, report.report_id),
        )
        save_quality_check(report.report_id, result)
        if result["status"] != PASS:
            summary = "; ".join(f"{f['check']}: {f['message']}" for f in result["findings"][:5])
            log = logger.error if result["status"] == FAIL else logger.warning
            log(f"Report {report.report_id} quality check {result['status']}: {summary}")
        return result
    except Exception:
        logger.exception(f"Quality check crashed for report {getattr(report, 'report_id', '?')}; report unaffected")
        return None


def with_quality_check(report_dict: dict[str, Any]) -> dict[str, Any]:
    """A report's API dict plus its stored quality check (None when it has none)."""
    try:
        quality_check = load_quality_check(report_dict["report_id"])
    except Exception:
        logger.exception("Could not load a report's quality check")
        quality_check = None
    return {**report_dict, "quality_check": quality_check}
