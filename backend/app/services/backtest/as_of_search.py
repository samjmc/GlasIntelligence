"""Web search limited to sources published on or before a backtest's as-of date.

Two layers, so no single one has to be trusted:
1. Tavily is asked for results published before the date (``end_date``) with their
   published dates (``include_published_date``), and to drop undated results
   (``filter_by_published_date``).
2. Every result is then checked here: a result is kept only if it has a published
   date that parses and is on or before ``as_of``. Undated results are dropped.

What this cannot stop: a page dated before ``as_of`` whose text was updated later.
Tavily's date is its best estimate and may be a "last updated" date.
"""

from __future__ import annotations

from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import requests  # type: ignore[import-untyped]

from ...utils.logger import get_logger

logger = get_logger("glas.backtest.search")

_TAVILY_URL = "https://api.tavily.com/search"


def parse_published_date(value: Any) -> date | None:
    """A date from Tavily's ``published_date`` (ISO 8601 or RFC 2822); None if missing or unreadable."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError, IndexError):
        return None


def filter_results_as_of(results: list[dict[str, Any]], as_of: date) -> tuple[list[dict[str, Any]], int, int]:
    """Keep results dated on or before ``as_of``. Returns (kept, dropped_after, dropped_undated)."""
    kept: list[dict[str, Any]] = []
    after = undated = 0
    for r in results:
        published = parse_published_date(r.get("published_date"))
        if published is None:
            undated += 1
        elif published > as_of:
            after += 1
        else:
            kept.append({**r, "published": published.isoformat()})
    return kept, after, undated


class AsOfTavilyClient:
    """Drop-in for ``TavilyClient`` in ``SearchResearchAgent``: same ``search`` signature and result keys."""

    def __init__(self, api_key: str, as_of: date) -> None:
        self._api_key = api_key
        self.as_of = as_of
        self.kept = 0
        self.dropped_after = 0
        self.dropped_undated = 0
        self.queries: list[str] = []

    def search(self, query: str, max_results: int = 5) -> list[dict]:
        """Search Tavily; returns {title, url, content, published} dicts, all dated on or before as_of."""
        self.queries.append(query)
        try:
            resp = requests.post(
                _TAVILY_URL,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={
                    "query": query,
                    "max_results": max_results,
                    "search_depth": "advanced",
                    "include_raw_content": False,
                    "include_published_date": True,
                    "filter_by_published_date": True,
                    # Tavily's end_date returns results published before it, so add a day to keep as_of itself.
                    "end_date": (self.as_of + timedelta(days=1)).isoformat(),
                },
                timeout=15,
            )
            resp.raise_for_status()
            raw = resp.json().get("results", [])
        except Exception as exc:
            logger.warning("Tavily search failed for query %r: %s", query, exc)
            return []

        kept, after, undated = filter_results_as_of([r for r in raw if isinstance(r, dict)], self.as_of)
        self.kept += len(kept)
        self.dropped_after += after
        self.dropped_undated += undated
        if after or undated:
            logger.info(
                "as_of %s: dropped %d dated after and %d undated results for %r", self.as_of, after, undated, query
            )
        return [
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                # The date goes into the text the briefing writer reads, so it can see how old each source is.
                "content": f"[Published {r['published']}] {r.get('content', '')}",
                "published": r["published"],
            }
            for r in kept
        ]

    def stats(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "queries": len(self.queries),
            "results_kept": self.kept,
            "dropped_dated_after_as_of": self.dropped_after,
            "dropped_undated": self.dropped_undated,
        }
