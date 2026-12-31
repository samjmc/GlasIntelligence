"""
Backtesting harness: run the normal report pipeline on past events and score it.

Each case in ``cases.json`` is a past event written as of a date before its outcome.
The runner (``runner.py``) produces a report for it the normal way (research, graph,
simulation, report) with web research limited to sources dated on or before that
date. ``scoring.py`` compares the report's probabilities with what happened, against
a coin-flip baseline and a plain chatbot answer (``baseline.py``).

Run it with ``python -m app.services.backtest`` (see docs/backtesting.md).
"""
