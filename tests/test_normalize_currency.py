"""Tests for fmi.normalize.currency.

Covers the pricing rules of the Unified Schema sheet (ISO 4217 currency,
exact decimal amounts, no guessed currency) and the Metrics sheet
point-in-time rule for conversions: rates dated after as_of are rejected
with LookaheadError, never used.
"""

from datetime import date, datetime
from decimal import Decimal

import pytest

from fmi.normalize.currency import (
    FxRate,
    LookaheadError,
    convert,
    is_valid_currency,
    parse_money,
    validate_currency,
)


class TestValidateCurrency:
    def test_valid_code_passes_through(self):
        assert validate_currency("USD") == "USD"

    def test_lowercase_and_whitespace_normalized(self):
        assert validate_currency(" eur ") == "EUR"

    @pytest.mark.parametrize("bad", ["USDX", "XX", "dollars", "", None, 100])
    def test_invalid_raises(self, bad):
        with pytest.raises(ValueError):
            validate_currency(bad)

    def test_is_valid_currency(self):
        assert is_valid_currency("jpy")
        assert not is_valid_currency("nope")
        assert not is_valid_currency(None)


class TestParseMoney:
    @pytest.mark.parametrize(
        "raw, amount, currency",
        [
            ("$1,200", Decimal("1200"), "USD"),
            ("1.200,00 EUR", Decimal("1200.00"), "EUR"),
            ("US$95", Decimal("95"), "USD"),
            ("€1.299,99", Decimal("1299.99"), "EUR"),
            ("¥1,500,000", Decimal("1500000"), "JPY"),
            ("£450.50", Decimal("450.50"), "GBP"),
            ("CHF 1'200", Decimal("1200"), "CHF"),
            ("1 234,56 €", Decimal("1234.56"), "EUR"),
            ("$1 200", Decimal("1200"), "USD"),
            ("1200 usd", Decimal("1200"), "USD"),
            ("Buy It Now: US $85.00", Decimal("85.00"), "USD"),
        ],
    )
    def test_symbol_and_locale_parsing(self, raw, amount, currency):
        parsed = parse_money(raw)
        assert parsed.amount == amount
        assert parsed.currency == currency

    def test_raw_text_preserved_verbatim(self):
        parsed = parse_money("  $1,200 obo ")
        assert parsed.raw == "  $1,200 obo "

    def test_amount_without_currency_stays_none(self):
        parsed = parse_money("1200")
        assert parsed.amount == Decimal("1200")
        assert parsed.currency is None

    @pytest.mark.parametrize("raw", [None, "", "no price", "ask me"])
    def test_no_amount_returns_none(self, raw):
        assert parse_money(raw) is None

    @pytest.mark.parametrize(
        "raw", ["Try before you buy $30", "Top condition $50"]
    )
    def test_mixed_case_words_are_not_currency_codes(self, raw):
        parsed = parse_money(raw)
        assert parsed.currency == "USD"

    def test_newline_does_not_join_two_amounts(self):
        parsed = parse_money("100\n200")
        assert parsed.amount == Decimal("100")

    def test_amount_is_exact_decimal(self):
        parsed = parse_money("$19.99")
        assert isinstance(parsed.amount, Decimal)
        assert parsed.amount == Decimal("19.99")


class TestConvert:
    RATES = [
        FxRate("EUR", "USD", Decimal("1.05"), date(2026, 7, 1)),
        FxRate("EUR", "USD", Decimal("1.10"), date(2026, 7, 10)),
        FxRate("EUR", "USD", Decimal("1.20"), date(2026, 7, 20)),
    ]

    def test_uses_latest_rate_at_or_before_as_of(self):
        result = convert(Decimal("100"), "EUR", "USD", self.RATES, date(2026, 7, 15))
        assert result == Decimal("110.00")

    def test_rate_dated_exactly_as_of_is_allowed(self):
        result = convert(Decimal("100"), "EUR", "USD", self.RATES, date(2026, 7, 10))
        assert result == Decimal("110.00")

    def test_lookahead_rate_never_used(self):
        result = convert(Decimal("100"), "EUR", "USD", self.RATES, date(2026, 7, 19))
        assert result == Decimal("110.00")

    def test_all_rates_in_future_raises_lookahead_error(self):
        with pytest.raises(LookaheadError):
            convert(Decimal("100"), "EUR", "USD", self.RATES, date(2026, 6, 30))

    def test_lookahead_error_is_value_error(self):
        assert issubclass(LookaheadError, ValueError)

    def test_missing_pair_raises(self):
        with pytest.raises(ValueError):
            convert(Decimal("100"), "GBP", "USD", self.RATES, date(2026, 7, 15))

    def test_same_currency_is_identity(self):
        assert convert(Decimal("42.50"), "USD", "USD", [], date(2026, 7, 15)) == (
            Decimal("42.50")
        )

    def test_datetime_as_of_accepted(self):
        result = convert(
            Decimal("100"), "EUR", "USD", self.RATES, datetime(2026, 7, 10, 8, 30)
        )
        assert result == Decimal("110.00")

    def test_invalid_currency_rejected(self):
        with pytest.raises(ValueError):
            convert(Decimal("100"), "EURO", "USD", self.RATES, date(2026, 7, 15))

    def test_result_is_exact_decimal(self):
        result = convert("100", "EUR", "USD", self.RATES, date(2026, 7, 15))
        assert isinstance(result, Decimal)
