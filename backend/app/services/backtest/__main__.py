"""Backtest CLI. Run from backend/ (in the app container: /app/backend).

    python -m app.services.backtest validate
    python -m app.services.backtest run --owner-user-id <uuid> [--case ID ...] [--out DIR]
    python -m app.services.backtest baseline [--case ID ...] [--out DIR]
    python -m app.services.backtest score --out DIR [--rematch]

``run`` is resumable: cases already completed in DIR/results.json are skipped. After the
pipeline it runs the chatbot baseline, the matcher and the scoring, and writes
DIR/scorecard.md and DIR/scorecard.json. See docs/backtesting.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any

from ...config import Config
from ...utils.logger import get_logger
from .cases import DEFAULT_CASES_PATH, BacktestCase, load_cases

logger = get_logger("glas.backtest")

DONE = ("completed", "no_estimates")


def _default_out() -> str:
    return os.path.join(Config.UPLOAD_FOLDER, "backtests", datetime.now().strftime("%Y%m%d-%H%M"))


def _results_path(out: str) -> str:
    return os.path.join(out, "results.json")


def run_baselines(cases: list[BacktestCase], results: dict[str, Any], path: str, model: str, force: bool) -> None:
    from .baseline import chatbot_forecasts, make_baseline_llm
    from .runner import save_results

    llm = make_baseline_llm(model)
    for case in cases:
        existing = results["baseline"].get(case.id)
        if existing and not existing.get("error") and not force:
            continue
        print(f"[{case.id}] chatbot baseline ({llm.model})...", flush=True)
        results["baseline"][case.id] = chatbot_forecasts(case, llm)
        save_results(path, results)


def run_matching(cases: list[BacktestCase], results: dict[str, Any], path: str, rematch: bool) -> None:
    from ...utils.llm_client import LLMClient
    from .matcher import match_questions
    from .runner import save_results

    llm: LLMClient | None = None
    for case in cases:
        row = results["cases"].get(case.id) or {}
        if row.get("status") != "completed" or (case.id in results["matches"] and not rematch):
            continue
        llm = llm or LLMClient()
        results["matches"][case.id] = [m.to_dict() for m in match_questions(case, row.get("estimates") or [], llm)]
        save_results(path, results)


def write_scorecard(cases: list[BacktestCase], results: dict[str, Any], out: str) -> dict[str, Any]:
    from .scoring import build_scorecard, render_markdown

    scorecard = build_scorecard(cases, results)
    with open(os.path.join(out, "scorecard.json"), "w", encoding="utf-8") as f:
        json.dump(scorecard, f, ensure_ascii=False, indent=2)
    with open(os.path.join(out, "scorecard.md"), "w", encoding="utf-8") as f:
        f.write(render_markdown(scorecard))
    return scorecard


def _plan_for(owner_user_id: str, override: str | None) -> str:
    if override:
        return Config.normalize_plan(override)
    from ..supabase_client import SupabaseDB

    profile = SupabaseDB.get_profile(owner_user_id)
    return Config.normalize_plan((profile or {}).get("plan", "pro"))


def cmd_run(args: argparse.Namespace, cases: list[BacktestCase]) -> int:
    from .runner import load_results, run_case, save_results

    path = _results_path(args.out)
    results = load_results(path)
    plan = _plan_for(args.owner_user_id, args.plan)
    results["run"] = {
        "owner_user_id": args.owner_user_id,
        "plan": plan,
        "max_rounds": args.max_rounds,
        "llm_model": Config.LLM_MODEL_NAME,
        "cases_file": args.cases,
    }
    save_results(path, results)
    print(f"Backtest run: {len(cases)} cases, plan={plan}, results in {path}", flush=True)
    for case in cases:
        if (results["cases"].get(case.id) or {}).get("status") in DONE:
            print(f"[{case.id}] already done, skipping", flush=True)
            continue
        print(f"[{case.id}] running pipeline (as of {case.as_of})...", flush=True)
        row = run_case(case, args.owner_user_id, plan, args.max_rounds)
        results["cases"][case.id] = row
        results["matches"].pop(case.id, None)  # a new report needs a new mapping
        save_results(path, results)
        print(f"[{case.id}] {row['status']} {row.get('report_id') or row.get('error') or ''}", flush=True)

    if not args.skip_baseline:
        run_baselines(cases, results, path, args.baseline_model, force=False)
    run_matching(cases, results, path, rematch=False)
    scorecard = write_scorecard(cases, results, args.out)
    print(scorecard["summary"]["verdict"], flush=True)
    print(f"Scorecard: {os.path.join(args.out, 'scorecard.md')}", flush=True)
    return 0


def cmd_baseline(args: argparse.Namespace, cases: list[BacktestCase]) -> int:
    from .runner import load_results

    path = _results_path(args.out)
    results = load_results(path)
    run_baselines(cases, results, path, args.baseline_model, force=args.force)
    for case in cases:
        print(f"[{case.id}] {json.dumps(results['baseline'].get(case.id, {}).get('probabilities'))}")
    return 0


def cmd_score(args: argparse.Namespace, cases: list[BacktestCase]) -> int:
    from .runner import load_results

    path = _results_path(args.out)
    if not os.path.exists(path):
        print(f"No results file at {path}", file=sys.stderr)
        return 2
    results = load_results(path)
    run_matching(cases, results, path, rematch=args.rematch)
    scorecard = write_scorecard(cases, results, args.out)
    print(scorecard["summary"]["verdict"])
    print(f"Scorecard: {os.path.join(args.out, 'scorecard.md')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.services.backtest", description="Glas backtesting harness")
    parser.add_argument("--cases", default=DEFAULT_CASES_PATH, help="cases JSON file")
    parser.add_argument("--case", action="append", dest="only", help="run only this case id (repeatable)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate", help="check the case file and exit")

    p_run = sub.add_parser("run", help="run the pipeline, baseline and scoring")
    p_run.add_argument("--owner-user-id", required=True, help="Supabase user id that will own the projects")
    p_run.add_argument("--out", default=None, help="output folder (default uploads/backtests/<timestamp>)")
    p_run.add_argument("--plan", default=None, help="plan for agent/round limits (default: the owner's plan)")
    p_run.add_argument("--max-rounds", type=int, default=None, help="cap rounds (default: the plan's cap)")
    p_run.add_argument("--skip-baseline", action="store_true", help="do not run the chatbot baseline")
    p_run.add_argument("--baseline-model", default="", help="chatbot model (default deepseek-v4-pro on DeepSeek)")

    p_base = sub.add_parser("baseline", help="run only the plain chatbot baseline")
    p_base.add_argument("--out", default=None)
    p_base.add_argument("--baseline-model", default="")
    p_base.add_argument("--force", action="store_true", help="ask again even when an answer exists")

    p_score = sub.add_parser("score", help="match and score an existing results file")
    p_score.add_argument("--out", required=True)
    p_score.add_argument("--rematch", action="store_true", help="re-run the matcher for every case")

    args = parser.parse_args(argv)
    cases = load_cases(args.cases, only=args.only)
    if args.command == "validate":
        n_questions = sum(len(c.questions) for c in cases)
        print(f"OK: {len(cases)} cases, {n_questions} questions in {args.cases}")
        for c in cases:
            print(f"  {c.id} (as of {c.as_of}): {len(c.questions)} question(s)")
        return 0
    args.out = args.out or _default_out()
    os.makedirs(args.out, exist_ok=True)
    if args.command == "run":
        return cmd_run(args, cases)
    if args.command == "baseline":
        return cmd_baseline(args, cases)
    return cmd_score(args, cases)


if __name__ == "__main__":
    sys.exit(main())
