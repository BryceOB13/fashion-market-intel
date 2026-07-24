"""Depop public-page boundary and hermetic HITL routing regressions."""

import json
from datetime import datetime, timezone

import duckdb
import pytest

from fmi.capture.adapters import AdapterContractError
from fmi.capture.adapters.depop import DepopAdapter
from fmi.capture.hitl import ingest_html_file

OBS = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
DEPOP_URL = "https://www.depop.com/products/seller-vintage-skirt/"


def depop_html(*, sold: bool = False) -> str:
    sold_marker = '<div class="sold-marker">Sold</div>' if sold else ""
    return f"""
    <html><head><title>Vintage skirt | Depop</title></head><body>
      <div class="product-description">Vintage skirt #archive</div>
      <div class="product-price">$42.00</div>
      <div class="shop-username">@seller</div>
      <div>Size: US 6</div><div>Condition: Excellent</div>
      <div>Category: Skirts</div>{sold_marker}
    </body></html>
    """


@pytest.mark.parametrize("forbidden", ["sold_price", "sold_at"])
def test_depop_page_row_can_never_carry_sold_price_or_sold_at(forbidden):
    adapter = DepopAdapter()
    row = adapter.blank_intake_row(DEPOP_URL, OBS)
    row["status"] = "sold"
    row[forbidden] = "42.00" if forbidden == "sold_price" else OBS.isoformat()

    with pytest.raises(AdapterContractError, match="authorized seller CSV"):
        adapter.finalize(row, [])


def test_sold_depop_page_keeps_displayed_amount_out_of_sale_fields():
    parsed = DepopAdapter().parse(depop_html(sold=True), DEPOP_URL, OBS)

    assert parsed.intake_row["status"] == "sold"
    assert parsed.intake_row["asking_price"] is None
    assert parsed.intake_row["sold_price"] is None
    assert parsed.intake_row["sold_at"] is None
    assert "sold_page_price_unmapped" in parsed.qa_flags


def _minimal_hitl_connection(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE capture_runs (
            capture_id VARCHAR, source VARCHAR, capture_method VARCHAR,
            started_at TIMESTAMPTZ, completed_at TIMESTAMPTZ,
            playwright_version VARCHAR, browser_engine VARCHAR,
            browser_version VARCHAR, locale VARCHAR, timezone_id VARCHAR,
            viewport_width INTEGER, viewport_height INTEGER,
            query_manifest_json VARCHAR, access_basis VARCHAR,
            result_status VARCHAR
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE raw_observations (
            observation_id VARCHAR, capture_id VARCHAR,
            source_record_id VARCHAR, source_record_type VARCHAR,
            requested_url VARCHAR, final_url VARCHAR, canonical_url VARCHAR,
            observed_at TIMESTAMPTZ, http_status INTEGER,
            content_sha256 VARCHAR, raw_json VARCHAR, raw_html_path VARCHAR,
            visible_text_path VARCHAR, screenshot_path VARCHAR
        )
        """
    )
    return conn


def test_saved_depop_page_routes_through_depop_adapter(monkeypatch, tmp_path):
    conn = _minimal_hitl_connection(monkeypatch)
    page_path = tmp_path / "depop-page.html"
    page_path.write_text(depop_html(), encoding="utf-8")

    try:
        result = ingest_html_file(
            conn,
            page_path,
            url=DEPOP_URL,
            observed_at=OBS,
            artifacts_root=tmp_path / "artifacts",
        )
        manifest_raw = conn.execute("SELECT query_manifest_json FROM capture_runs").fetchone()[0]
        observation_count = conn.execute("SELECT count(*) FROM raw_observations").fetchone()[0]
    finally:
        conn.close()

    assert result.outcome == "success", result.message
    assert result.source == "Depop"
    assert result.listing_id == "seller-vintage-skirt"
    assert "listing_rows_skipped_missing_key_or_name" in result.qa_flags
    assert json.loads(manifest_raw)["adapter"].startswith("Depop:")
    assert observation_count == 1
