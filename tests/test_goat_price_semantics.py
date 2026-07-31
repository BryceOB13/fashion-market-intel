"""GOAT price semantics: the variant endpoint is the only ask.

Promoted 2026-08-05 from a root-level print-script of the same name that
narrated these rules without asserting any of them. The rules come from the
GOAT page adapter's live calibration (2026-07-23): productTemplate summary
prices are legacy and routinely 0, specialDisplayPriceCents is GOAT's
retail comparison benchmark, and the real asks live in the variant-grain
buy_bar_data responses as lowestPriceCents.amount. The scaffold this
replaced mapped the retail benchmark into asking_price -- fabricating a
$190 "ask" on a product trading at $285 -- which is exactly the mistake
these tests exist to make loud.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from fmi.capture.ingestion.goat.merger import normalize_record
from fmi.capture.ingestion.goat.writer import goat_product_id, write_goat_data
from fmi.capture.ingestion.goat import load_goat_to_postgres
from fmi.db.connection import connect


@pytest.fixture(autouse=True)
def _duckdb_only(monkeypatch):
    """These tests must never reach a configured PostgreSQL endpoint.

    connect() routes to Neon whenever DATABASE_URL is set, and a live
    capture may be writing there; the tmp-path DuckDB file is the only
    acceptable target here.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)


def _product(**overrides) -> dict:
    # The shape write_goat_data receives from the browser collector,
    # mirroring the Air Jordan 4 'Black Cat' example the original script
    # narrated: retail $190, template summaries 0, real variant ask $285.
    data = {
        "url": "https://www.goat.com/sneakers/air-jordan-4-black-cat-2020",
        "product_template": {
            "id": "air-jordan-4-black-cat-2020",
            "name": "Air Jordan 4 'Black Cat' 2020",
            "brand": "Jordan",
            "productCategory": "sneakers",
            "specialDisplayPriceCents": 19000,
            "newLowestPriceCents": 0,
            "usedLowestPriceCents": 0,
            "lowestPriceCents": 0,
        },
        "variant_responses": [
            {
                "lowestPriceCents": {"amount": 28500, "currencyCode": "USD"},
                "size": "10",
                "condition": "new",
            }
        ],
    }
    data.update(overrides)
    return data


def test_variant_ask_beats_every_template_summary(tmp_path):
    row = normalize_record(_product(), tmp_path / "x.parquet")
    assert row["asking_price"] == Decimal("285")
    assert row["status"] == "active"
    assert row["currency"] == "USD"
    assert row["listing_id"] == "air-jordan-4-black-cat-2020"


def test_retail_benchmark_never_becomes_an_ask(tmp_path):
    row = normalize_record(
        _product(variant_responses=[]), tmp_path / "x.parquet"
    )
    # specialDisplayPriceCents is present ($190) and must stay out of the
    # price columns entirely; the document itself survives in raw_json.
    assert row.get("asking_price") is None
    assert row["status"] == "unknown"


def test_zero_variant_amounts_are_absence_not_free_sneakers(tmp_path):
    data = _product(
        variant_responses=[
            {"lowestPriceCents": {"amount": 0, "currencyCode": "USD"}},
            {"lowestPriceCents": {"amount": 31000, "currencyCode": "USD"}},
            {"lowestPriceCents": {"amount": 29900, "currencyCode": "USD"}},
        ]
    )
    row = normalize_record(data, tmp_path / "x.parquet")
    assert row["asking_price"] == Decimal("299")
    assert row["status"] == "active"


def test_collector_error_envelopes_are_skipped(tmp_path):
    row = normalize_record(
        {"_error": {"type": "access_challenge"}, "url": "https://www.goat.com/x"},
        tmp_path / "x.parquet",
    )
    assert row is None


def test_identity_precedence_template_then_metadata_then_slug():
    assert goat_product_id(_product()) == "air-jordan-4-black-cat-2020"
    assert (
        goat_product_id({"metadata": {"product_id": "meta-id"}, "url": ""})
        == "meta-id"
    )
    assert (
        goat_product_id({"url": "https://www.goat.com/sneakers/slug-id"})
        == "slug-id"
    )
    assert goat_product_id({"url": "https://example.com/nope"}) is None


def test_canonical_load_is_change_gated_and_idempotent(tmp_path):
    db_path = tmp_path / "fmi.duckdb"
    raw_dir = tmp_path / "raw"

    path = write_goat_data("run-1", _product(), base_dir=raw_dir)
    counts = load_goat_to_postgres("run-1", path, db_path)
    assert counts == {
        "raw_observations": 1,
        "resale_listings": 1,
        "listing_snapshots": 1,
        "records_seen": 1,
    }

    # Re-merging the same immutable file inserts nothing.
    assert load_goat_to_postgres("run-1", path, db_path) == {
        "raw_observations": 0,
        "resale_listings": 0,
        "listing_snapshots": 0,
        "records_seen": 1,
    }

    conn = connect(db_path)
    try:
        snapshot = conn.execute(
            "SELECT asking_price, status, sold_price FROM listing_snapshots"
            " WHERE source = 'GOAT'"
        ).fetchall()
        assert len(snapshot) == 1
        asking_price, status, sold_price = snapshot[0]
        assert Decimal(str(asking_price)) == Decimal("285")
        assert status == "active"
        # GOAT pages state no verified sale events; none may be fabricated.
        assert sold_price is None

        # Evidence discipline: the stored document keeps the retail
        # benchmark we refused to promote into an ask.
        raw_json = conn.execute(
            "SELECT raw_json FROM raw_observations"
        ).fetchone()[0]
        assert "specialDisplayPriceCents" in str(raw_json)

        capture = conn.execute(
            "SELECT source, capture_method FROM capture_runs"
        ).fetchone()
        assert capture == ("GOAT", "playwright_page")
    finally:
        conn.close()

    # A genuine price move passes the change gate; the history grows by one.
    moved = _product(
        variant_responses=[
            {"lowestPriceCents": {"amount": 26000, "currencyCode": "USD"}}
        ]
    )
    path2 = write_goat_data("run-2", moved, base_dir=raw_dir)
    counts2 = load_goat_to_postgres("run-2", path2, db_path)
    assert counts2["listing_snapshots"] == 1
    assert counts2["resale_listings"] == 0  # same identity, no new listing

    conn = connect(db_path)
    try:
        assert (
            conn.execute(
                "SELECT count(*) FROM listing_snapshots WHERE listing_id = "
                "'air-jordan-4-black-cat-2020'"
            ).fetchone()[0]
            == 2
        )
    finally:
        conn.close()
