from __future__ import annotations

from typer.testing import CliRunner

from fmi.analytics import cli
from fmi.db.connection import connect

runner = CliRunner()


def _database(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    conn = connect(tmp_path / "cli.duckdb")
    conn.execute(
        """
        CREATE TABLE resale_listings (
            source VARCHAR, listing_id VARCHAR, brand VARCHAR, brand_raw VARCHAR,
            condition_raw VARCHAR, category_path VARCHAR, seller_id VARCHAR
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE listing_snapshots (
            source VARCHAR, listing_id VARCHAR, observed_at TIMESTAMPTZ,
            status VARCHAR, asking_price DECIMAL(18,2), sold_price DECIMAL(18,2)
        )
        """
    )
    conn.execute(
        "INSERT INTO resale_listings VALUES "
        "('Grailed', 'one', 'Gucci', 'Gucci', 'used', 'tops', 'seller')"
    )
    conn.execute(
        "INSERT INTO listing_snapshots VALUES "
        "('Grailed', 'one', '2026-01-01T00:00:00+00:00', 'active', 125, NULL)"
    )
    return conn


def test_brands_command_outputs_plain_text_table(tmp_path, monkeypatch):
    conn = _database(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_open_connection", lambda: conn)
    result = runner.invoke(cli.app, ["brands", "--limit", "1", "--as-of", "2026-01-02"])
    assert result.exit_code == 0
    assert "brand" in result.stdout
    assert "Gucci" in result.stdout
    assert "125.00" in result.stdout


def test_distribution_command_accepts_brand_filter(tmp_path, monkeypatch):
    conn = _database(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_open_connection", lambda: conn)
    result = runner.invoke(
        cli.app,
        ["distribution", "--brand", "Gucci", "--as-of", "2026-01-02"],
    )
    assert result.exit_code == 0
    assert "count" in result.stdout
    assert "median" in result.stdout
    assert "125.00" in result.stdout
