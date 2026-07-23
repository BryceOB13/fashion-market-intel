"""Tests for fmi.agent.intent (LLM + Exa sheet, step 1)."""

from __future__ import annotations

from datetime import date

import pytest

from fmi.agent.intent import QueryIntent, parse_question_stub


def test_stub_returns_query_intent():
    intent = parse_question_stub("How did prices move?")
    assert isinstance(intent, QueryIntent)
    assert intent.question == "How did prices move?"


def test_stub_extracts_years_into_time_range():
    intent = parse_question_stub(
        "How did sold volume change between 2019 and 2024?"
    )
    assert intent.time_range is not None
    assert intent.time_range.start == date(2019, 1, 1)
    assert intent.time_range.end == date(2024, 12, 31)


def test_stub_extracts_quoted_terms():
    intent = parse_question_stub('Is "bondage strap" language resurging?')
    assert "bondage strap" in intent.terms


def test_stub_extracts_measures_with_exact_metric_names():
    intent = parse_question_stub(
        "What is the sell-through and median sold price in the US?"
    )
    assert "Sell-through" in intent.market_measures
    assert "Median sold price" in intent.market_measures


def test_stub_measures_match_spec_metric_names():
    from fmi import spec as fmi_spec

    metric_names = {row["metric"] for row in fmi_spec.metrics()}
    intent = parse_question_stub(
        "Show supply, sold volume, volatility and resurgence since 2020"
    )
    assert intent.market_measures
    assert set(intent.market_measures) <= metric_names


def test_stub_extracts_regions():
    intent = parse_question_stub("Compare sold prices in the US and Japan")
    assert "US" in intent.regions
    assert "JP" in intent.regions


def test_stub_detects_comparison_mode():
    intent = parse_question_stub("Sold volume year over year for 2024")
    assert intent.comparison is not None
    assert intent.comparison.mode == "year_over_year"


def test_stub_extracts_as_of():
    intent = parse_question_stub("Active supply as of 2025-06-30")
    assert intent.as_of is not None
    assert intent.as_of.date().isoformat() == "2025-06-30"


def test_stub_never_guesses_missing_fields():
    intent = parse_question_stub("hello")
    assert intent.time_range is None
    assert intent.as_of is None
    assert intent.comparison is None


def test_stub_is_deterministic():
    question = 'Is "grunge" resurging for Ann Demeulemeester since 2023?'
    assert parse_question_stub(question) == parse_question_stub(question)


def test_parse_question_requires_explicit_dspy_opt_in(monkeypatch):
    # Importing dspy can block for minutes on network access, so the module
    # must refuse fast, without importing it, unless explicitly enabled.
    from fmi.agent.intent import DSPY_ENV_FLAG, parse_question

    monkeypatch.delenv(DSPY_ENV_FLAG, raising=False)
    with pytest.raises(RuntimeError, match=DSPY_ENV_FLAG):
        parse_question("Any question")


def test_dspy_signature_requires_explicit_dspy_opt_in(monkeypatch):
    from fmi.agent.intent import DSPY_ENV_FLAG, dspy_signature

    monkeypatch.delenv(DSPY_ENV_FLAG, raising=False)
    with pytest.raises(RuntimeError, match=DSPY_ENV_FLAG):
        dspy_signature()


def test_dspy_enabled_reads_the_flag(monkeypatch):
    from fmi.agent.intent import DSPY_ENV_FLAG, dspy_enabled

    monkeypatch.delenv(DSPY_ENV_FLAG, raising=False)
    assert not dspy_enabled()
    monkeypatch.setenv(DSPY_ENV_FLAG, "1")
    assert dspy_enabled()
    monkeypatch.setenv(DSPY_ENV_FLAG, "0")
    assert not dspy_enabled()


def test_dspy_is_never_imported_by_this_test_file():
    import sys

    assert "dspy" not in sys.modules
