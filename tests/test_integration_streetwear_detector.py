"""The embedded detector and FMI share one explicit source boundary."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from fmi.cli import app
from fmi.config import Settings
from fmi.integrations.streetwear_detector import detector_status
from fmi.orchestration.dagster_defs import (
    ASSET_GRAPH,
    integration_asset_payload,
)


def _fixture(monkeypatch, tmp_path):
    package = tmp_path / "packages" / "streetwear-trend-detector"
    runtime = tmp_path / "detector-runtime"
    (package / "pipeline.py").parent.mkdir(parents=True)
    (package / "pipeline.py").write_text("# detector\n", encoding="utf-8")
    for kind in ("comments", "submissions"):
        directory = runtime / "data" / "subset" / kind
        directory.mkdir(parents=True)
        (directory / f"{kind}.parquet").write_bytes(b"fixture")
    trends = runtime / "cache" / "gtrends"
    regions = runtime / "cache" / "gtrends_regions"
    trends.mkdir(parents=True)
    regions.mkdir(parents=True)
    (trends / "one.parquet").write_bytes(b"fixture")
    (regions / "one.parquet").write_bytes(b"fixture")
    monkeypatch.setenv("FMI_STREETWEAR_PACKAGE_DIR", str(package))
    monkeypatch.setenv("FMI_STREETWEAR_RUNTIME_DIR", str(runtime))
    return package, runtime


def test_status_unifies_embedded_code_and_external_runtime(monkeypatch, tmp_path):
    package, runtime = _fixture(monkeypatch, tmp_path)
    status = detector_status(Settings(root=tmp_path))

    assert status.ready
    assert status.package_dir == package
    assert status.runtime_dir == runtime
    assert status.runtime_is_external
    assert status.reddit_parquet_files == 2
    assert status.reddit_materialized_files == 2
    assert status.google_trends_files == 1
    assert status.google_trends_materialized_files == 1
    assert status.google_trends_region_files == 1
    assert status.google_trends_region_materialized_files == 1
    assert status.runtime_fully_materialized
    assert status.grailed_acquisition_mode == "fmi_authorized_or_hitl_only"


def test_cli_reports_machine_readable_shared_status(monkeypatch, tmp_path):
    package, runtime = _fixture(monkeypatch, tmp_path)
    result = CliRunner().invoke(app, ["detector-status", "--json", "--strict"])

    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["ready"] is True
    assert body["package_dir"] == str(package)
    assert body["runtime_dir"] == str(runtime)
    assert body["reddit_parquet_files"] == 2
    assert body["reddit_materialized_files"] == 2


def test_orchestration_declares_detector_inputs_and_real_metadata(monkeypatch, tmp_path):
    _fixture(monkeypatch, tmp_path)
    by_name = {spec.name: spec for spec in ASSET_GRAPH}

    assert by_name["reddit_archive_observations"].deps == (
        "streetwear_detector_source",
    )
    assert by_name["google_trends_observations"].deps == (
        "streetwear_detector_source",
    )
    assert "reddit_archive_observations" in by_name["raw_observations"].deps
    assert "google_trends_observations" in by_name["raw_observations"].deps

    reddit = integration_asset_payload("reddit_archive_observations")
    trends = integration_asset_payload("google_trends_observations")
    assert reddit == {
        "available": True,
        "path": str(tmp_path / "detector-runtime" / "data" / "subset"),
        "parquet_files": 2,
        "materialized_files": 2,
    }
    assert trends is not None
    assert trends["available"] is True
    assert trends["global_files"] == 1
    assert trends["global_materialized_files"] == 1
    assert trends["regional_files"] == 1
    assert trends["regional_materialized_files"] == 1
