"""The source-neutral merge core enforces one discipline for every source.

These tests drive merge_core through a deliberately minimal toy source --
no marketplace semantics, just documents with an id, a name, and a price --
so that what is being tested is the engine, not any adapter: the
content-hash change gate, the enrich-only identity upsert, the
content-keyed raw_observations evidence rows, and the refusal built into
simple_writer's canonical exit for sources nobody has mapped.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fmi.capture.ingestion.merge_core import MergeSource, merge_incremental
from fmi.capture.ingestion.simple_writer import merge_browser_parquet, write_browser_data
from fmi.db.connection import connect
from fmi.vocab.controlled_values import CaptureMethod


@pytest.fixture(autouse=True)
def _duckdb_only(monkeypatch):
    """Never let these tests reach a configured PostgreSQL endpoint."""
    monkeypatch.delenv("DATABASE_URL", raising=False)


def _normalize(raw: dict, path: Path) -> dict | None:
    if raw.get("skip"):
        return None
    price = raw.get("price")
    return {
        "listing_id": raw.get("id"),
        "item_name": raw.get("name"),
        "description": raw.get("desc"),
        "asking_price": Decimal(str(price)) if price is not None else None,
        "status": raw.get("status", "active"),
    }


CONFIG = MergeSource(
    source="UnitSource",
    capture_method=CaptureMethod.LOCAL_ARCHIVE.value,
    run_namespace="fmi:unitsource",
    normalize=_normalize,
    fallback_canonical_url=lambda row: f"https://unit.example/{row['listing_id']}",
    observation_namespace="UnitSource",
)


def _write_parquet(path: Path, docs: list[dict], observed_at: datetime) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = [
        json.dumps(doc, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        for doc in docs
    ]
    table = pa.table(
        {
            "raw_json": serialized,
            "observed_at": [observed_at] * len(docs),
        }
    )
    pq.write_table(table, str(path))
    return path


def test_change_gate_and_observation_dedup(tmp_path):
    db_path = tmp_path / "fmi.duckdb"
    moment = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
    doc = {"id": "u1", "name": "Widget", "price": 100, "status": "active"}

    first = _write_parquet(tmp_path / "raw" / "a.parquet", [doc], moment)
    counts = merge_incremental("run-1", first, db_path, config=CONFIG)
    assert counts == {
        "raw_observations": 1,
        "resale_listings": 1,
        "listing_snapshots": 1,
        "records_seen": 1,
    }

    # Byte-identical content, later observation: recorded nowhere, because
    # a re-observation of an unchanged document is neither evidence nor a
    # transition -- the capture_runs row is the record of the repeat.
    later = _write_parquet(
        tmp_path / "raw" / "b.parquet",
        [doc],
        datetime(2026, 8, 6, 12, 0, tzinfo=timezone.utc),
    )
    assert merge_incremental("run-2", later, db_path, config=CONFIG) == {
        "raw_observations": 0,
        "resale_listings": 0,
        "listing_snapshots": 0,
        "records_seen": 1,
    }

    # A price move passes the gate.
    moved = _write_parquet(
        tmp_path / "raw" / "c.parquet",
        [{**doc, "price": 80}],
        datetime(2026, 8, 7, 12, 0, tzinfo=timezone.utc),
    )
    counts3 = merge_incremental("run-3", moved, db_path, config=CONFIG)
    assert counts3["listing_snapshots"] == 1
    assert counts3["resale_listings"] == 0

    conn = connect(db_path)
    try:
        assert (
            conn.execute("SELECT count(*) FROM listing_snapshots").fetchone()[0]
            == 2
        )
        assert (
            conn.execute("SELECT count(*) FROM raw_observations").fetchone()[0]
            == 2
        )
        assert conn.execute(
            "SELECT capture_method FROM capture_runs LIMIT 1"
        ).fetchone()[0] == CaptureMethod.LOCAL_ARCHIVE.value
    finally:
        conn.close()


def test_identity_upsert_enriches_nulls_and_updates_fresh_values(tmp_path):
    db_path = tmp_path / "fmi.duckdb"
    moment = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)

    bare = {"id": "u2", "name": "Old Name", "price": 50}
    merge_incremental(
        "run-1",
        _write_parquet(tmp_path / "raw" / "a.parquet", [bare], moment),
        db_path,
        config=CONFIG,
    )

    # The re-capture carries a description the first pass lacked and a new
    # name; its own description-less follow-up must not erase anything.
    enriched = {"id": "u2", "name": "New Name", "desc": "found it", "price": 60}
    merge_incremental(
        "run-2",
        _write_parquet(
            tmp_path / "raw" / "b.parquet",
            [enriched],
            datetime(2026, 8, 6, 12, 0, tzinfo=timezone.utc),
        ),
        db_path,
        config=CONFIG,
    )
    nameless = {"id": "u2", "name": "New Name", "price": 70}
    merge_incremental(
        "run-3",
        _write_parquet(
            tmp_path / "raw" / "c.parquet",
            [nameless],
            datetime(2026, 8, 7, 12, 0, tzinfo=timezone.utc),
        ),
        db_path,
        config=CONFIG,
    )

    conn = connect(db_path)
    try:
        item_name, description = conn.execute(
            "SELECT item_name, description FROM resale_listings"
            " WHERE source = 'UnitSource' AND listing_id = 'u2'"
        ).fetchone()
        assert item_name == "New Name"
        assert description == "found it"  # NULL in run-3 filled from run-2
    finally:
        conn.close()


def test_observation_seed_is_namespaced_except_for_legacy_grailed():
    from fmi.capture.ingestion.grailed.merger import CONFIG as GRAILED_CONFIG

    # Grailed's 2.5M+ stored ids derive from the unprefixed seed; every
    # later source prefixes its own label so cross-source collisions on
    # (listing_id, content) are impossible.
    assert GRAILED_CONFIG.observation_seed("42", "abc") == "42:abc"
    assert CONFIG.observation_seed("42", "abc") == "UnitSource:42:abc"


def test_records_without_identity_or_skipped_by_normalize_are_dropped(tmp_path):
    db_path = tmp_path / "fmi.duckdb"
    moment = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
    docs = [
        {"id": "u3", "name": "Kept", "price": 10},
        {"id": None, "name": "No identity", "price": 10},
        {"id": "u4", "name": None, "price": 10},
        {"skip": True},
    ]
    counts = merge_incremental(
        "run-1",
        _write_parquet(tmp_path / "raw" / "a.parquet", docs, moment),
        db_path,
        config=CONFIG,
    )
    assert counts["records_seen"] == 1
    assert counts["resale_listings"] == 1


def test_simple_writer_route_refuses_unmapped_sources(tmp_path):
    with pytest.raises(LookupError, match="no merge normalizer registered"):
        merge_browser_parquet(
            "depop", "run-1", tmp_path / "nothing.parquet", tmp_path / "db.duckdb"
        )


def test_simple_writer_goat_route_lands_in_canonical_tables(tmp_path):
    data = {
        "url": "https://www.goat.com/sneakers/test-shoe-1",
        "product_template": {"id": "shoe-1", "name": "Shoe One", "brand": "Nike"},
        "variant_responses": [
            {"lowestPriceCents": {"amount": 12000, "currencyCode": "USD"}}
        ],
    }
    path, _metadata = write_browser_data(
        source="goat",
        data=data,
        run_id="browser-run-1",
        base_dir=tmp_path / "browser",
        write_to_r2=False,
    )
    db_path = tmp_path / "fmi.duckdb"
    counts = merge_browser_parquet("goat", "browser-run-1", path, db_path)
    assert counts == {
        "raw_observations": 1,
        "resale_listings": 1,
        "listing_snapshots": 1,
        "records_seen": 1,
    }

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT source, brand, item_name FROM resale_listings"
        ).fetchone()
        assert row == ("GOAT", "Nike", "Shoe One")
        asking_price = conn.execute(
            "SELECT asking_price FROM listing_snapshots"
        ).fetchone()[0]
        assert Decimal(str(asking_price)) == Decimal("120")
    finally:
        conn.close()
