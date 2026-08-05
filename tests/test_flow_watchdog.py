"""Flow-end watchdog contracts: a dead day must not finish green.

A daily run whose every partition failed would otherwise still return
its result dict, so the Prefect flow run would land Completed and a day
with no data would look healthy. Pinned here: the zero-completed raise,
the >20%-lost WATCHDOG log line, quiet clean days (the token must stay
rare enough to mean something), and the stale-watermark guard that alerts
without failing the run that cures it.

The daily flow is exercised through its underlying function (.fn) with
every collaborator stubbed at module scope, so no Prefect engine, network
or database is involved except where a test says so.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from fmi.capture.apis.partition_planner import Partition
from fmi.db.connection import connect
from fmi.orchestration import prefect_flows
from fmi.orchestration.prefect_flows import (
    NothingCapturedError,
    WATCHDOG_TOKEN,
    check_watermark_age,
    grailed_daily_incremental,
)

LOGGER = logging.getLogger("test-flow-watchdog")


def _fn(obj):
    """The plain function behind a Prefect task/flow, or the object itself
    when prefect is not installed and the decorators were identities."""
    return getattr(obj, "fn", obj)


class _StubClient:
    def __init__(self, *args, **kwargs):
        pass

    def close(self):
        pass


def _partitions(n, *, truncated=()):
    return [
        Partition(
            partition_id=f"p{i}",
            filter_string=f"price_i:{i}",
            expected_count=10,
            status="truncated" if f"p{i}" in truncated else "planned",
        )
        for i in range(n)
    ]


def _fetch_factory(fail_ids=frozenset()):
    def fetch(partition, client, run_id, **kwargs):
        if partition.partition_id in fail_ids:
            raise RuntimeError(f"synthetic failure for {partition.partition_id}")
        return {"path": "unused", "hit_count": 7}

    return fetch


def _wire_daily(monkeypatch, tmp_path, partitions, fetch, watermark_age=None):
    """Stub every collaborator the daily flow touches.

    get_run_logger is replaced because outside a run context it refuses;
    the stub logger propagates to root so caplog sees every line. Manifest
    writes are pointed away from settings.data_dir so tests never touch
    the repo's data tree.
    """
    manifest = tmp_path / "partitions.json"
    manifest.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(prefect_flows, "get_run_logger", lambda: LOGGER)
    monkeypatch.setattr(prefect_flows, "discover_credentials", lambda: object())
    monkeypatch.setattr(prefect_flows, "load_manifest", lambda path: list(partitions))
    monkeypatch.setattr(prefect_flows, "save_manifest", lambda parts, path: path)
    monkeypatch.setattr(
        prefect_flows, "plan_partitions", lambda *args, **kwargs: list(partitions)
    )
    monkeypatch.setattr(
        prefect_flows, "check_watermark_age", lambda index, db_path: watermark_age
    )
    monkeypatch.setattr(prefect_flows, "_last_watermark", lambda index, db: None)
    monkeypatch.setattr(
        prefect_flows, "_run_manifest_path", lambda run_id: tmp_path / f"{run_id}.json"
    )
    monkeypatch.setattr(prefect_flows, "GrailedAlgoliaClient", _StubClient)
    monkeypatch.setattr(prefect_flows, "fetch_partition", fetch)
    monkeypatch.setattr(
        prefect_flows,
        "normalize_and_merge",
        lambda run_id, glob, db: {"records_seen": 7},
    )
    monkeypatch.setattr(prefect_flows, "validate", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        prefect_flows,
        "advance_watermark",
        lambda index, db: datetime(2026, 8, 5, tzinfo=timezone.utc),
    )
    return manifest


def _run_daily(manifest, tmp_path):
    return _fn(grailed_daily_incremental)(
        manifest_path=manifest,
        raw_dir=tmp_path / "raw",
        db_path=tmp_path / "f.duckdb",
    )


def _watchdog_lines(caplog):
    return [
        record
        for record in caplog.records
        if WATCHDOG_TOKEN in record.getMessage() and record.levelno >= logging.ERROR
    ]


# --------------------------------------------------------------------------
# flow-end enforcement, through the daily flow
# --------------------------------------------------------------------------


def test_fully_failed_day_raises_and_logs_watchdog(monkeypatch, tmp_path, caplog):
    manifest = _wire_daily(
        monkeypatch, tmp_path, _partitions(3), _fetch_factory({"p0", "p1", "p2"})
    )
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        with pytest.raises(NothingCapturedError) as excinfo:
            _run_daily(manifest, tmp_path)
    assert "0 of 3" in str(excinfo.value)
    # The token must land BEFORE the raise ends the run, so a log-matching
    # automation sees it whichever path fires.
    assert _watchdog_lines(caplog)


def test_losing_over_a_fifth_of_the_plan_logs_watchdog_but_completes(
    monkeypatch, tmp_path, caplog
):
    manifest = _wire_daily(
        monkeypatch, tmp_path, _partitions(5), _fetch_factory({"p1", "p3"})
    )
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        result = _run_daily(manifest, tmp_path)
    assert result["partitions_completed"] == 3
    assert len(result["partitions_failed"]) == 2
    assert result["watermark"] is None  # held: the day was not clean
    assert _watchdog_lines(caplog)  # 2 of 5 lost = 40% > 20%


def test_losing_exactly_the_threshold_stays_quiet(monkeypatch, tmp_path, caplog):
    # The comparison is strictly greater-than: 1 of 5 is 20%, not over it.
    # A boundary that alerts trains people to ignore the token.
    manifest = _wire_daily(monkeypatch, tmp_path, _partitions(5), _fetch_factory({"p2"}))
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        result = _run_daily(manifest, tmp_path)
    assert result["partitions_completed"] == 4
    assert not _watchdog_lines(caplog)


def test_clean_day_is_quiet_and_advances_watermark(monkeypatch, tmp_path, caplog):
    manifest = _wire_daily(
        monkeypatch, tmp_path, _partitions(4), _fetch_factory(), watermark_age=12.5
    )
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        result = _run_daily(manifest, tmp_path)
    assert result["partitions_completed"] == 4
    assert result["watermark"] is not None
    assert result["watermark_age_hours"] == 12.5  # guard result is surfaced
    assert not _watchdog_lines(caplog)


def test_empty_plan_neither_raises_nor_alerts(monkeypatch, tmp_path, caplog):
    # Zero planned partitions is a configuration state, not a failed day:
    # there was nothing to lose, so there is nothing to alert on.
    manifest = _wire_daily(monkeypatch, tmp_path, [], _fetch_factory())
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        result = _run_daily(manifest, tmp_path)
    assert result["partitions_completed"] == 0
    assert not _watchdog_lines(caplog)


def test_flow_invokes_the_watermark_guard_at_start(monkeypatch, tmp_path):
    calls = []
    manifest = _wire_daily(monkeypatch, tmp_path, _partitions(1), _fetch_factory())
    monkeypatch.setattr(
        prefect_flows,
        "check_watermark_age",
        lambda index, db_path: calls.append((index, db_path)) or 1.0,
    )
    _run_daily(manifest, tmp_path)
    assert calls == [("listings_active", tmp_path / "f.duckdb")]


# --------------------------------------------------------------------------
# the shared enforcement helper, exercised directly (the backfill flow
# calls the same function, so its policy is covered without standing the
# backfill up)
# --------------------------------------------------------------------------


def test_enforce_run_outcome_zero_completed_raises_after_logging(caplog):
    with caplog.at_level(logging.ERROR, logger=LOGGER.name):
        with pytest.raises(NothingCapturedError):
            prefect_flows._enforce_run_outcome(
                LOGGER, run_id="r", planned=10, completed=0, lost=10
            )
    assert _watchdog_lines(caplog)


def test_enforce_run_outcome_zero_planned_is_a_no_op(caplog):
    with caplog.at_level(logging.ERROR, logger=LOGGER.name):
        prefect_flows._enforce_run_outcome(
            LOGGER, run_id="r", planned=0, completed=0, lost=0
        )
    assert not _watchdog_lines(caplog)


def test_enforce_run_outcome_backfill_mode_logs_instead_of_raising(caplog):
    # The backfill's result dict is its resume artifact
    # (partitions_completed feeds the next attempt's skip_partition_ids),
    # so a dead backfill alerts through the log token and still returns.
    # test_grailed_engine pins the returning contract; this pins the alarm.
    with caplog.at_level(logging.ERROR, logger=LOGGER.name):
        prefect_flows._enforce_run_outcome(
            LOGGER,
            run_id="r",
            planned=10,
            completed=0,
            lost=0,  # fetches succeeded, every merge failed: lost is 0
            raise_on_nothing=False,
        )
    assert _watchdog_lines(caplog)


# --------------------------------------------------------------------------
# watermark-age guard
# --------------------------------------------------------------------------


def _write_watermark(db_path, index, observed_at):
    conn = connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watermarks (
                index_name VARCHAR PRIMARY KEY,
                observed_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ
            )
            """
        )
        conn.execute(
            "INSERT INTO watermarks VALUES (?, ?, ?)",
            [index, observed_at, observed_at],
        )
    finally:
        conn.close()


@pytest.fixture()
def _duckdb_only(monkeypatch):
    # Belt and braces: a DATABASE_URL in the environment would silently
    # repoint connect() at the live Postgres.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(prefect_flows, "get_run_logger", lambda: LOGGER)


def test_stale_watermark_logs_watchdog_but_returns(
    tmp_path, caplog, _duckdb_only
):
    db = tmp_path / "w.duckdb"
    _write_watermark(
        db, "listings_active", datetime.now(timezone.utc) - timedelta(hours=72)
    )
    with caplog.at_level(logging.ERROR, logger=LOGGER.name):
        age = _fn(check_watermark_age)("listings_active", db)
    assert age == pytest.approx(72.0, abs=0.5)
    assert _watchdog_lines(caplog)  # alerted, did NOT raise: the run is the cure


def test_fresh_watermark_is_quiet(tmp_path, caplog, _duckdb_only):
    db = tmp_path / "w.duckdb"
    _write_watermark(
        db, "listings_active", datetime.now(timezone.utc) - timedelta(hours=6)
    )
    with caplog.at_level(logging.ERROR, logger=LOGGER.name):
        age = _fn(check_watermark_age)("listings_active", db)
    assert age == pytest.approx(6.0, abs=0.5)
    assert not _watchdog_lines(caplog)


def test_missing_watermark_is_bootstrap_not_staleness(tmp_path, caplog, _duckdb_only):
    db = tmp_path / "w.duckdb"
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        age = _fn(check_watermark_age)("listings_active", db)
    assert age is None
    assert not _watchdog_lines(caplog)
