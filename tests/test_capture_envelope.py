"""Tests for the capture run envelope (Collection Standard steps 1 and 2)."""

import json
import uuid
from dataclasses import fields
from datetime import timezone

import duckdb
import pytest

from fmi import spec
from fmi.capture.envelope import (
    CaptureRunRecord,
    EnvelopeError,
    capture_run_fields,
    new_run,
    playwright_required_fields,
)

PLAYWRIGHT_KWARGS = dict(
    playwright_version="1.45.0",
    browser_engine="chromium",
    browser_version="126.0.6478.61",
    locale="en-US",
    timezone_id="America/New_York",
    viewport_width=1440,
    viewport_height=1200,
)


def _create_capture_runs_table(conn):
    rows = [r for r in spec.unified_schema() if r["table"] == "capture_runs"]
    columns = ", ".join(f"{r['field']} {r['duckdb_type']}" for r in rows)
    conn.execute(f"CREATE TABLE capture_runs ({columns})")


def test_record_mirrors_unified_schema_exactly():
    assert tuple(f.name for f in fields(CaptureRunRecord)) == capture_run_fields()


def test_playwright_required_fields_come_from_spec():
    required = set(playwright_required_fields())
    assert "playwright_version" in required
    assert "browser_engine" in required
    assert "browser_version" in required


def test_new_run_generates_uuid_and_utc_start():
    run = new_run("ebay", "official_api", "official_api")
    uuid.UUID(run.capture_id)
    assert run.started_at.tzinfo is not None
    assert run.started_at.utcoffset().total_seconds() == 0
    assert run.completed_at is None
    assert run.result_status is None
    assert run.access_basis == "official_api"


def test_two_runs_get_distinct_ids():
    a = new_run("ebay", "official_api", "official_api")
    b = new_run("ebay", "official_api", "official_api")
    assert a.capture_id != b.capture_id


def test_playwright_page_requires_runtime_metadata():
    with pytest.raises(EnvelopeError) as excinfo:
        new_run("grailed", "playwright_page", "public_page_permitted")
    message = str(excinfo.value)
    for name in playwright_required_fields():
        assert name in message


def test_playwright_page_partial_metadata_still_rejected():
    with pytest.raises(EnvelopeError) as excinfo:
        new_run(
            "grailed",
            "playwright_page",
            "public_page_permitted",
            playwright_version="1.45.0",
            browser_engine="chromium",
        )
    assert "browser_version" in str(excinfo.value)


def test_playwright_page_with_full_metadata_ok():
    run = new_run("grailed", "playwright_page", "public_page_permitted", **PLAYWRIGHT_KWARGS)
    assert run.browser_version == "126.0.6478.61"
    assert run.viewport_width == 1440


def test_non_playwright_methods_do_not_require_browser_fields():
    for method, basis in [
        ("official_api", "official_api"),
        ("authorized_export", "account_export"),
        ("manual_entry", "public_page_permitted"),
        ("local_archive", "local_owned"),
    ]:
        run = new_run("depop", method, basis)
        assert run.playwright_version is None


def test_invalid_capture_method_rejected():
    with pytest.raises(EnvelopeError):
        new_run("grailed", "curl_scrape", "public_page_permitted")


def test_invalid_access_basis_rejected():
    with pytest.raises(EnvelopeError):
        new_run("grailed", "official_api", "because_i_want_to")


def test_complete_sets_status_and_utc_completion():
    run = new_run("ebay", "official_api", "official_api")
    run.complete("success")
    assert run.result_status == "success"
    assert run.completed_at is not None
    assert run.completed_at.tzinfo is not None


def test_complete_rejects_uncontrolled_status():
    run = new_run("ebay", "official_api", "official_api")
    with pytest.raises(ValueError):
        run.complete("great_success")


def test_persist_requires_completion():
    conn = duckdb.connect(":memory:")
    _create_capture_runs_table(conn)
    run = new_run("ebay", "official_api", "official_api")
    with pytest.raises(EnvelopeError):
        run.persist(conn)


def test_persist_roundtrip():
    conn = duckdb.connect(":memory:")
    _create_capture_runs_table(conn)
    manifest = {"queries": ["rick owens"], "domains": ["grailed.com"]}
    run = new_run(
        "grailed",
        "playwright_page",
        "public_page_permitted",
        query_manifest=manifest,
        **PLAYWRIGHT_KWARGS,
    )
    run.complete("success")
    capture_id = run.persist(conn)
    assert capture_id == run.capture_id

    columns = ", ".join(capture_run_fields())
    row = conn.execute(f"SELECT {columns} FROM capture_runs").fetchone()
    stored = dict(zip(capture_run_fields(), row))
    assert str(stored["capture_id"]) == run.capture_id
    assert stored["source"] == "grailed"
    assert stored["capture_method"] == "playwright_page"
    assert stored["access_basis"] == "public_page_permitted"
    assert stored["result_status"] == "success"
    assert stored["browser_version"] == "126.0.6478.61"
    assert stored["viewport_width"] == 1440
    assert stored["viewport_height"] == 1200
    assert json.loads(stored["query_manifest_json"]) == manifest
    assert stored["started_at"].astimezone(timezone.utc) == run.started_at
    assert stored["completed_at"] is not None


def test_persist_validates_hand_built_records():
    conn = duckdb.connect(":memory:")
    _create_capture_runs_table(conn)
    run = new_run("grailed", "official_api", "public_page_permitted")
    # Simulate someone flipping the method after construction without
    # supplying the mandatory playwright fields (step 2 acceptance).
    run.capture_method = "playwright_page"
    run.result_status = "success"
    with pytest.raises(EnvelopeError):
        run.persist(conn)
