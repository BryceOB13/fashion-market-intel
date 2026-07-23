"""Question parsing into a typed intent.

Implements step 1 of the LLM + Exa sheet: "LLM produces a typed intent:
entities, terms, time range, region, market measures, evidence need and
comparison." The persisted output is query_intent JSON, stored on
query_traces.parsed_intent_json after schema validation.

The DSPy program is optional and strictly opt-in. Importing this module
never imports dspy, because importing dspy can block for minutes while it
probes the network. parse_question raises a clear error unless dspy is
explicitly enabled with the FMI_ENABLE_DSPY environment variable, and
parse_question_stub provides a cheap deterministic pure-python keyword
parser so the rest of the pipeline is testable offline.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from fmi import spec as fmi_spec


class TimeRange(BaseModel):
    """Inclusive date bounds for the question's analysis window."""

    start: date | None = None
    end: date | None = None


class Comparison(BaseModel):
    """Requested comparison; the planner selects the concrete baseline."""

    mode: Literal["none", "previous_period", "year_over_year", "entity"] = "none"
    against: str | None = None


class QueryIntent(BaseModel):
    """Typed intent for one research question (step 1 persisted output)."""

    question: str
    entities: list[str] = Field(default_factory=list)
    terms: list[str] = Field(default_factory=list)
    time_range: TimeRange | None = None
    regions: list[str] = Field(default_factory=list)
    market_measures: list[str] = Field(default_factory=list)
    evidence_need: list[str] = Field(default_factory=list)
    comparison: Comparison | None = None
    as_of: datetime | None = None


DSPY_ENV_FLAG = "FMI_ENABLE_DSPY"


def dspy_enabled() -> bool:
    """True when dspy use was explicitly enabled via FMI_ENABLE_DSPY.

    Importing dspy can block for a long time on network access, so the
    import never happens implicitly; it is gated behind this flag.
    """
    value = os.environ.get(DSPY_ENV_FLAG, "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _require_dspy() -> Any:
    if not dspy_enabled():
        raise RuntimeError(
            "dspy support is disabled; importing dspy can block for minutes "
            f"on network access. Set {DSPY_ENV_FLAG}=1 to enable LLM intent "
            "parsing, or use parse_question_stub for offline keyword parsing."
        )
    try:
        import dspy
    except ImportError as err:
        raise RuntimeError(
            "dspy is not installed; intent parsing with an LLM requires the "
            "'agent' extra (uv sync --extra agent). Use parse_question_stub "
            "for offline keyword parsing."
        ) from err
    return dspy


def dspy_signature() -> Any:
    """Build the DSPy Signature for step 1 lazily.

    Defined inside a function so importing fmi.agent.intent never imports
    dspy. Raises RuntimeError when dspy is unavailable.
    """
    dspy = _require_dspy()

    class ParseQuestion(dspy.Signature):
        """Parse a fashion market research question into a typed intent.

        Produce JSON with keys: entities, terms, time_range {start, end},
        regions, market_measures, evidence_need, comparison {mode, against}
        and as_of. Leave unknown values null; never guess.
        """

        question: str = dspy.InputField(desc="The user's research question, verbatim.")
        intent_json: str = dspy.OutputField(
            desc="JSON object matching the QueryIntent schema."
        )

    return ParseQuestion


def parse_question(question: str, lm: Any | None = None) -> QueryIntent:
    """Parse a question with the DSPy program (step 1).

    Requires explicit opt-in via FMI_ENABLE_DSPY, an installed dspy and a
    configured language model. Raises RuntimeError with a clear message when
    any of those is missing, so callers can fall back to parse_question_stub
    or surface the configuration problem.
    """
    dspy = _require_dspy()
    configured = lm or getattr(dspy.settings, "lm", None)
    if configured is None:
        raise RuntimeError(
            "no dspy language model is configured; call "
            "dspy.configure(lm=...) or pass lm= to parse_question."
        )
    signature = dspy_signature()
    predictor = dspy.Predict(signature)
    if lm is not None:
        with dspy.context(lm=lm):
            prediction = predictor(question=question)
    else:
        prediction = predictor(question=question)
    data = json.loads(prediction.intent_json)
    data["question"] = question
    return QueryIntent.model_validate(data)


_MEASURE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("sell-through", "Sell-through"),
    ("sell through", "Sell-through"),
    ("active supply", "Active supply"),
    ("supply", "Active supply"),
    ("inventory age", "Inventory age"),
    ("sold volume", "Sold volume"),
    ("volume acceleration", "Volume acceleration"),
    ("price acceleration", "Price acceleration"),
    ("price velocity", "Price velocity"),
    ("median sold price", "Median sold price"),
    ("median price", "Median sold price"),
    ("sold price", "Median sold price"),
    ("spread", "Ask-sale spread"),
    ("volatility", "Volatility"),
    ("term momentum", "Term momentum"),
    ("momentum", "Term momentum"),
    ("diffusion", "Term diffusion"),
    ("resurgence", "Resurgence score"),
    ("breakout", "Breakout score"),
    ("lead/lag", "Lead/lag"),
    ("controversy-to-adoption", "Controversy-to-adoption lag"),
    ("influence centrality", "Influence centrality"),
    ("price", "Median sold price"),
    ("sold", "Sold volume"),
)

_REGION_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("united states", "US"),
    ("usa", "US"),
    ("us", "US"),
    ("europe", "EU"),
    ("eu", "EU"),
    ("united kingdom", "UK"),
    ("uk", "UK"),
    ("japan", "JP"),
    ("jp", "JP"),
)

_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "by", "compare", "compared",
        "did", "do", "does", "for", "from", "has", "have", "how", "in",
        "is", "it", "many", "much", "of", "on", "or", "over", "show",
        "since", "the", "to", "versus", "vs", "was", "were", "what",
        "when", "which", "who", "why", "with",
    }
)

_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_QUOTED_RE = re.compile(r"\"([^\"]+)\"|'([^']+)'")
_AS_OF_RE = re.compile(r"as of (\d{4}-\d{2}-\d{2})")
_CAPITALIZED_RUN_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9&.'-]*(?:\s+[A-Z][A-Za-z0-9&.'-]*)*)"
)


def _canonical_metric_names() -> dict[str, str]:
    """Map a normalized spelling of each spec metric name to the exact name."""
    names: dict[str, str] = {}
    for row in fmi_spec.metrics():
        name = row["metric"]
        normalized = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
        names[normalized] = name
    return names


def _resolve_measure(candidate: str) -> str | None:
    """Return the exact spec metric name for a keyword hit, if any."""
    normalized = re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip()
    return _canonical_metric_names().get(normalized)


def parse_question_stub(question: str) -> QueryIntent:
    """Cheap deterministic keyword parser for offline use.

    A rule-based stand-in for the DSPy program: extracts quoted phrases as
    terms, capitalized runs as entity candidates, years as a time range,
    region keywords, measure keywords mapped to exact Metrics sheet names,
    an as-of date and a comparison mode. It never guesses beyond these
    surface signals; missing values stay unset.
    """
    lowered = question.lower()

    measures: list[str] = []
    for keyword, metric in _MEASURE_KEYWORDS:
        if keyword in lowered:
            resolved = _resolve_measure(metric) or metric
            if resolved not in measures:
                measures.append(resolved)

    regions: list[str] = []
    words = set(re.findall(r"[a-z]+", lowered))
    for keyword, region in _REGION_KEYWORDS:
        hit = keyword in lowered if " " in keyword else keyword in words
        if hit and region not in regions:
            regions.append(region)

    terms: list[str] = []
    for double, single in _QUOTED_RE.findall(question):
        phrase = (double or single).strip()
        if phrase and phrase not in terms:
            terms.append(phrase)

    entities: list[str] = []
    for run in _CAPITALIZED_RUN_RE.findall(question):
        cleaned = run.strip()
        if not cleaned or cleaned.lower() in _STOPWORDS:
            continue
        kept = [w for w in cleaned.split() if w.lower() not in _STOPWORDS]
        candidate = " ".join(kept)
        if candidate and candidate not in entities and candidate not in terms:
            entities.append(candidate)

    time_range: TimeRange | None = None
    years = sorted(int(y) for y in _YEAR_RE.findall(question))
    if years:
        time_range = TimeRange(
            start=date(years[0], 1, 1), end=date(years[-1], 12, 31)
        )

    as_of: datetime | None = None
    as_of_match = _AS_OF_RE.search(lowered)
    if as_of_match:
        as_of = datetime.fromisoformat(as_of_match.group(1))

    comparison: Comparison | None = None
    if "year over year" in lowered or re.search(r"\byoy\b", lowered):
        comparison = Comparison(mode="year_over_year")
    elif "previous period" in lowered or "last period" in lowered:
        comparison = Comparison(mode="previous_period")
    elif " vs " in lowered or "versus" in lowered or "compared to" in lowered:
        against = entities[1] if len(entities) > 1 else None
        comparison = Comparison(mode="entity", against=against)

    evidence_need: list[str] = []
    if measures:
        evidence_need.append("market")
    if any(
        k in lowered
        for k in ("why", "evidence", "review", "controversy", "inspired", "influence")
    ):
        evidence_need.append("cultural")

    return QueryIntent(
        question=question,
        entities=entities,
        terms=terms,
        time_range=time_range,
        regions=regions,
        market_measures=measures,
        evidence_need=evidence_need,
        comparison=comparison,
        as_of=as_of,
    )
