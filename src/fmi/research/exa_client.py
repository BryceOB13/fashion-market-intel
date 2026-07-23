"""Exa search, scoped to the two things this project needs from the web.

The corpora answer what the market paid and what people said. Neither
holds runway precedent or the trade press, and both go stale the moment a
collection shows. That is the gap this fills, and the only gap -- Exa
bills per request, so it is never the first place to look for something
Postgres or the Reddit archive already knows.

Two entry points:

``search``    raw results plus highlights, for reading
``synthesize`` grounded structured output against a JSON schema, for
              anything that has to come back as data

Contract notes that cost time to rediscover, so they are written down:
text, highlights and summary must be nested inside ``contents`` on
/search (they are top-level only on /contents); the Python SDK is
snake_case all the way down, including inside nested dicts; and
``use_autoprompt``, ``num_sentences``, ``highlights_per_url``,
``tokens_num`` and ``livecrawl`` are all deprecated -- cache freshness is
``contents.max_age_hours`` now.

Verified against the live reference 2026-08-01. Two drifts from the
setup guide were found and are recorded in STALENESS.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

REFERENCE = "https://exa.ai/docs/reference/search-api-guide-for-coding-agents"

# What the shipped setup guide says versus what is actually true, checked
# 2026-08-01. Recorded rather than silently worked around, so the next
# person does not re-derive it.
STALENESS = {
    "canonical_url": "the guide cites docs.exa.ai, which 307-redirects to "
                     "exa.ai/docs. Both resolve; the second is canonical.",
    "sdk_version": "the guide pins exa-py==2.14.0. This project runs 2.16.0, "
                   "which accepts the same call shape. The pin is behind, "
                   "not wrong.",
}

SEARCH_TYPES = ("auto", "fast", "instant", "deep-lite", "deep",
                "deep-reasoning")


class MissingKey(RuntimeError):
    """Raised instead of calling out with no credential."""


@dataclass
class Hit:
    title: str
    url: str
    published: str | None = None
    author: str | None = None
    highlights: tuple[str, ...] = field(default_factory=tuple)

    @property
    def excerpt(self) -> str:
        return " … ".join(self.highlights)[:600]


def _client():
    from exa_py import Exa

    key = (os.environ.get("EXA_API_KEY") or "").strip()
    if not key:
        raise MissingKey(
            "EXA_API_KEY is not set. Paste it into .env, or store it as the "
            "Prefect Secret block fmi-exa-api-key for Serverless runs."
        )
    return Exa(api_key=key)


def available() -> bool:
    return bool((os.environ.get("EXA_API_KEY") or "").strip())


def search(query: str, *, num_results: int = 10, type: str = "auto",
           include_domains: list[str] | None = None,
           exclude_domains: list[str] | None = None,
           start_published: str | None = None) -> dict:
    """Raw results with query-relevant highlights.

    Highlights rather than full text: they keep token cost predictable and
    are almost always what a reading pass actually needs. Reach for text
    only when downstream reasoning needs whole-page context.
    """
    if type not in SEARCH_TYPES:
        raise ValueError(f"unknown search type {type!r}; use one of {SEARCH_TYPES}")
    kwargs: dict[str, Any] = {
        "type": type,
        "num_results": num_results,
        "contents": {"highlights": True},
    }
    if include_domains:
        kwargs["include_domains"] = include_domains
    if exclude_domains:
        kwargs["exclude_domains"] = exclude_domains
    if start_published:
        kwargs["start_published_date"] = start_published

    res = _client().search(query, **kwargs)
    hits = [
        Hit(title=r.title or "", url=r.url,
            published=getattr(r, "published_date", None),
            author=getattr(r, "author", None),
            highlights=tuple(getattr(r, "highlights", None) or ()))
        for r in res.results
    ]
    return {
        "query": query,
        "search_type": getattr(res, "search_type", type),
        "hits": [{"title": h.title, "url": h.url, "published": h.published,
                  "excerpt": h.excerpt} for h in hits],
        "cost": _cost(res),
    }


def synthesize(query: str, schema: dict, *, system_prompt: str = "",
               type: str = "deep", additional_queries: list[str] | None = None,
               num_results: int = 20) -> dict:
    """Grounded structured output, with field-level citations.

    ``grounding`` is returned alongside the content and should be kept:
    a synthesized claim without its citation is indistinguishable from a
    generated one, and this pipeline's whole argument is that the
    difference matters.
    """
    kwargs: dict[str, Any] = {
        "type": type,
        "num_results": num_results,
        "output_schema": schema,
        "contents": {"highlights": True},
    }
    if system_prompt:
        kwargs["system_prompt"] = system_prompt
    # additional_queries is honoured only on the deep variants.
    if additional_queries and type.startswith("deep"):
        kwargs["additional_queries"] = additional_queries

    res = _client().search(query, **kwargs)
    out = getattr(res, "output", None)
    return {
        "query": query,
        "content": getattr(out, "content", None) if out else None,
        "grounding": getattr(out, "grounding", None) if out else None,
        "sources": [{"title": r.title or "", "url": r.url} for r in res.results],
        "cost": _cost(res),
    }


def _cost(res) -> float | None:
    c = getattr(res, "cost_dollars", None)
    return getattr(c, "total", None) if c else None


__all__ = ["REFERENCE", "STALENESS", "SEARCH_TYPES", "MissingKey", "Hit",
           "available", "search", "synthesize"]
