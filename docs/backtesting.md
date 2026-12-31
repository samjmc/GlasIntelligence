# Backtesting: how accurate are Glas reports on past events?

The backtest runs the normal report pipeline on past events whose outcome is known, then
scores the report's probabilities against what happened. It compares the report with two
baselines: a coin flip (always 50%) and a plain chatbot (one `deepseek-v4-pro` call with the
same scenario and date, no research, no simulation). That comparison is the sales question:
does the simulation beat "just ask a chatbot"?

Code: `backend/app/services/backtest/`. Cases: `backend/app/services/backtest/cases.json`.
Tests: `backend/tests/test_backtest.py`.

## What it reuses

| Existing code | Used for |
|---|---|
| `forecast_scoring.brier_score`, `brier_score_batch` | every Brier score |
| `case_predictions.predictions_from_payload` | reading the scenario-ladder probabilities from a report (Monte Carlo mean when present, as the calibration ledger records it) |
| `SearchResearchAgent` | the research step, unchanged except that it now accepts a search client |
| `ProjectManager`, `OntologyGenerator`, `GraphBuilderService`, `GraphEnrichmentService`, `SimulationManager`, `SimulationRunner`, `ReportAgent` | the pipeline, called the same way the API routes call them |
| `Config.agent_check_model` | picks `deepseek-v4-pro` on DeepSeek for the chatbot baseline |

It does **not** write to the live calibration ledger (`case_predictions`, `case_outcomes`,
`calibration_runs` in Supabase), so backtest cases never mix with real customer forecasts.

## The cases

8 past events, 17 yes/no questions, Irish, UK and EU business and policy. Each case has an
`as_of` date, a scenario written as of that date with no hindsight, and for each question the
known outcome, the outcome date and a public source. Outcomes run from December 2024 to May
2026; the newest allowed outcome date is 31 October 2026 (`MAX_OUTCOME_DATE`).

`python -m app.services.backtest validate` checks the file: every outcome date is after
`as_of` and not after the cut-off, every question has an `https` source, ids are unique.
`test_shipped_case_file_is_valid` runs the same check in CI.

To add a case, copy one in `cases.json`, check the outcome yourself from a public source, and
write the scenario using only what was known on `as_of`. Do not name private individuals.

## How the "as of" date is enforced

1. **The date is in every prompt.** The scenario text the pipeline gets starts with "Today's
   date is <as_of>. Treat anything after this date as unknown", then lists the questions to
   estimate. It flows into research, ontology, agent profiles, simulation config and the
   report. The project's `knowledge_as_of` is set to the date too.
2. **Web research only sees older sources.** `AsOfTavilyClient` asks Tavily for results
   published before the day after `as_of` (`end_date`), with published dates
   (`include_published_date`), and with undated results removed (`filter_by_published_date`).
   It then checks every result again itself: a result is kept only if its date parses and is
   on or before `as_of`; undated results are dropped. The count of kept and dropped results is
   saved per case (`research` in `results.json`).
3. **No other research agent is used.** OpenAI deep research cannot be date-limited, and the
   training-knowledge-only agent would not be a fair test, so the backtest calls
   `SearchResearchAgent` directly and fails the case if it fails.

What this cannot stop, and why the scorecard says so:

- **The language model may already know the outcome** from its training data. This flatters
  both the simulation and the chatbot. Cases with 2026 outcomes are the least exposed.
- **A page dated before `as_of` may have been updated later.** Tavily's date is its best
  estimate and can be a "last updated" date.

## Running it on the server

Do this at a quiet time: each case runs a full simulation on the same server users use. The
backtest runs in its own process, so the web app's limit on simultaneous simulations does not
count it.

```sh
ssh <server>
cd /opt/glas/deploy

# 1. Check the case file (free, no API calls)
docker exec -w /app/backend glas-app-1 .venv/bin/python -m app.services.backtest validate

# 2. Run every case, the chatbot baseline and the scoring, in the background.
#    OWNER = the Supabase user id that will own the 8 projects (the reports open in the app for that user).
#    No credits are taken from that user.
OWNER=<supabase-user-uuid>
OUT=/app/backend/uploads/backtests/$(date +%Y%m%d)
docker exec -d -w /app/backend glas-app-1 sh -c \
  ".venv/bin/python -m app.services.backtest run --owner-user-id $OWNER --out $OUT > $OUT.log 2>&1"

# 3. Follow progress
docker exec glas-app-1 tail -f $OUT.log

# 4. Read the scorecard when it says "Scorecard: ..."
docker exec glas-app-1 cat $OUT/scorecard.md
```

`uploads/` is a Docker volume, so results survive a container restart. A restart or deploy
**does** kill a run in progress. `run` is resumable: run the same command with the same
`--out` and it skips cases that already finished.

Useful options:

| Option | Effect |
|---|---|
| `--case <id>` (before `run`, repeatable) | run only these cases, e.g. `... backtest --case ofgem-cap-q3-2026 run ...` |
| `--plan pro` | agent and round limits from this plan (default: the owner's plan) |
| `--max-rounds 10` | cap simulation rounds (default: the plan's cap) |
| `--skip-baseline` | do not run the chatbot baseline |
| `--baseline-model <name>` | chatbot model (default `deepseek-v4-pro` on DeepSeek) |

Other commands:

```sh
# Score again from an existing results file (re-matches only cases with no mapping yet)
docker exec -w /app/backend glas-app-1 .venv/bin/python -m app.services.backtest score --out $OUT
# ... with --rematch to re-run the matcher for every case

# Only the chatbot baseline (cheap: one call per case)
docker exec -w /app/backend glas-app-1 .venv/bin/python -m app.services.backtest baseline --out $OUT
```

## Cost and time

Per case, about the same as one customer run:

- **Time:** about 15 minutes for the simulation, plus research (a few minutes; up to 3 search
  rounds), graph build and report. Plan on 20-30 minutes a case, so **3-4 hours for all 8**.
- **Tavily:** up to about 18 advanced searches a case (6 queries a round, up to 3 rounds).
- **DeepSeek:** one full research, graph, persona, simulation and report run per case, plus one
  matcher call. The chatbot baseline adds one `deepseek-v4-pro` call per case with reasoning on
  (small).

## Reading the scorecard

`scorecard.md` (for people) and `scorecard.json` (for code) are written next to `results.json`.

- **Brier score** = (forecast - outcome)², where outcome is 1 if it happened, else 0. Lower is
  better. 0 is perfect; a coin flip always scores 0.25; always saying 100% for something that
  did not happen scores 1.
- **Right side of 50%**: a forecast above 50% for something that happened, or below 50% for
  something that did not, counts 1; the wrong side 0; exactly 50% counts 0.5.
- **Skill vs coin** = 1 - Brier / 0.25. Above 0 beats the coin; below 0 is worse than guessing.
- **Head to head**: on how many questions the simulation's Brier was lower than the chatbot's.

How a report's numbers become a forecast per question: the report states its own outcomes in
its own words. An LLM matcher picks, for each question, the one report estimate that answers it,
and whether that estimate means YES ("same") or NO ("opposite"; the forecast is then 1 - p).
The matcher never sees the probabilities or the known outcomes. Every mapping is in the
scorecard's "Report estimate used" column, logged, and saved under `matches` in
`results.json`. **Read that column**: a wrong mapping is the most likely error in the number.

A missing forecast (the pipeline failed, the report had no estimates, or nothing matched) is
scored as 50%, so it can never look better than the coin. The "Questions answered" column shows
how many were real forecasts.

**Be honest about what it shows.** 17 questions from 8 events is a small sample: a difference
of a few hundredths in Brier score is noise, and one surprising event can swing the result. It
shows how the tool did on these events, not a guarantee of future accuracy, and the model may
have seen some outcomes in training. A stronger claim needs many more cases, ideally with
outcomes after the model's training cut-off.
