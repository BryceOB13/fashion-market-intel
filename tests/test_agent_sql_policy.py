"""Tests for fmi.agent.sql_policy (LLM + Exa sheet, step 5).

View names in these tests are the real allowlisted read views from
fmi.db.views.ALLOWLISTED_VIEWS: v_listings and v_entities (identity, not
event-time), v_listing_snapshots and v_sales (event-time facts) and
v_terms (graph vocabulary, not event-time).
"""

from __future__ import annotations

from fmi.agent.sql_policy import (
    DEFAULT_EVENT_TIME_VIEWS,
    DEFAULT_ROW_LIMIT,
    PolicyReport,
    validate_sql,
)
from fmi.db.views import ALLOWLISTED_VIEWS

OK_SQL = "SELECT brand, COUNT(*) AS n FROM v_listings GROUP BY brand LIMIT 50"


def test_simple_select_on_view_ok():
    report = validate_sql(OK_SQL)
    assert isinstance(report, PolicyReport)
    assert report.ok
    assert report.violations == []
    assert report.ast_sha256


def test_default_allowlist_is_the_views_module():
    # The contract: the default allowlist comes from fmi.db.views and has
    # the 14 read view names. Non-event-time views pass without a predicate.
    assert len(ALLOWLISTED_VIEWS) == 14
    assert DEFAULT_EVENT_TIME_VIEWS <= ALLOWLISTED_VIEWS
    for view in sorted(ALLOWLISTED_VIEWS - DEFAULT_EVENT_TIME_VIEWS):
        report = validate_sql(f"SELECT * FROM {view} LIMIT 5")
        assert report.ok, (view, report.violations)


def test_missing_limit_is_injected():
    report = validate_sql("SELECT brand FROM v_listings")
    assert report.ok
    assert report.injected_limit
    assert f"LIMIT {DEFAULT_ROW_LIMIT}" in report.final_sql
    assert any("LIMIT" in note for note in report.notes)


def test_explicit_limit_is_kept():
    report = validate_sql("SELECT brand FROM v_listings LIMIT 7")
    assert report.ok
    assert not report.injected_limit
    assert "LIMIT 7" in report.final_sql


def test_insert_rejected():
    report = validate_sql("INSERT INTO v_listings VALUES (1)")
    assert not report.ok
    assert any("SELECT" in v for v in report.violations)


def test_update_rejected():
    report = validate_sql("UPDATE resale_listings SET brand = 'x'")
    assert not report.ok


def test_delete_rejected():
    report = validate_sql("DELETE FROM resale_listings")
    assert not report.ok


def test_create_rejected():
    report = validate_sql("CREATE TABLE t AS SELECT 1")
    assert not report.ok


def test_drop_rejected():
    report = validate_sql("DROP TABLE resale_listings")
    assert not report.ok


def test_pragma_rejected():
    report = validate_sql("PRAGMA database_list")
    assert not report.ok


def test_set_rejected():
    report = validate_sql("SET threads = 4")
    assert not report.ok


def test_attach_rejected():
    report = validate_sql("ATTACH 'other.db' AS other")
    assert not report.ok


def test_copy_rejected():
    report = validate_sql("COPY resale_listings TO 'out.csv'")
    assert not report.ok


def test_multi_statement_rejected():
    report = validate_sql("SELECT 1; SELECT 2")
    assert not report.ok
    assert any("one statement" in v for v in report.violations)


def test_non_allowlisted_table_rejected():
    # sale_events is a base table; agent SQL may only read v_* views.
    report = validate_sql("SELECT * FROM sale_events LIMIT 5")
    assert not report.ok
    assert any("allowlist" in v for v in report.violations)


def test_allowlisted_view_with_cte_ok():
    sql = (
        "WITH recent AS ("
        "  SELECT listing_id FROM v_listing_snapshots "
        "  WHERE observed_at <= DATE '2025-06-30'"
        ") "
        "SELECT COUNT(*) FROM recent LIMIT 10"
    )
    report = validate_sql(sql)
    assert report.ok, report.violations
    # The CTE name itself must not be flagged as a non-allowlisted table.
    assert not any("recent" in v for v in report.violations)


def test_sneaky_write_in_cte_rejected():
    sql = "WITH t AS (SELECT 1 AS x) INSERT INTO sale_events SELECT * FROM t"
    report = validate_sql(sql)
    assert not report.ok


def test_read_csv_rejected():
    report = validate_sql("SELECT * FROM read_csv('secrets.csv') LIMIT 5")
    assert not report.ok
    assert any("read_csv" in v or "plain view" in v for v in report.violations)


def test_read_parquet_rejected():
    report = validate_sql("SELECT * FROM read_parquet('lake/*.parquet') LIMIT 5")
    assert not report.ok


def test_getenv_rejected():
    report = validate_sql("SELECT getenv('HOME'), brand FROM v_listings LIMIT 5")
    assert not report.ok
    assert any("getenv" in v for v in report.violations)


def test_current_setting_rejected():
    report = validate_sql(
        "SELECT current_setting('threads') FROM v_listings LIMIT 5"
    )
    assert not report.ok


def test_event_time_view_requires_time_predicate():
    report = validate_sql("SELECT * FROM v_sales LIMIT 5")
    assert not report.ok
    assert any("time" in v for v in report.violations)


def test_event_time_view_with_time_predicate_ok():
    report = validate_sql(
        "SELECT * FROM v_sales WHERE sold_at <= DATE '2025-06-01' LIMIT 5"
    )
    assert report.ok, report.violations


def test_event_time_view_between_bound_ok():
    report = validate_sql(
        "SELECT * FROM v_sales "
        "WHERE sold_at BETWEEN DATE '2025-01-01' AND DATE '2025-06-01' LIMIT 5"
    )
    assert report.ok, report.violations


def test_event_time_view_requires_upper_bound_not_mere_presence():
    # An event-time column that is only tested for non-null (or against
    # itself) does not bound the as-of cutoff, so it must be rejected.
    for predicate in ("sold_at IS NOT NULL", "sold_at = sold_at"):
        report = validate_sql(f"SELECT * FROM v_sales WHERE {predicate} LIMIT 5")
        assert not report.ok, predicate
        assert any("upper time bound" in v for v in report.violations)


def test_event_time_view_lower_bound_only_rejected():
    # A lower bound alone still reads everything after the cutoff, so it is
    # not point-in-time safe.
    report = validate_sql(
        "SELECT * FROM v_sales WHERE sold_at >= DATE '2025-01-01' LIMIT 5"
    )
    assert not report.ok
    assert any("upper time bound" in v for v in report.violations)


def test_snapshot_view_with_observed_at_predicate_ok():
    report = validate_sql(
        "SELECT * FROM v_listing_snapshots "
        "WHERE observed_at <= TIMESTAMP '2025-06-30 23:59:59' LIMIT 5"
    )
    assert report.ok, report.violations


def test_event_time_set_is_configurable():
    # v_terms is not event-time by default; a caller can declare it so.
    sql = "SELECT * FROM v_terms LIMIT 5"
    default_report = validate_sql(sql)
    assert default_report.ok
    strict_report = validate_sql(sql, event_time_views={"v_terms"})
    assert not strict_report.ok
    # And the default event-time set can be relaxed explicitly.
    relaxed = validate_sql("SELECT * FROM v_sales LIMIT 5", event_time_views=set())
    assert relaxed.ok


def test_ast_sha256_stable_across_whitespace():
    a = validate_sql("SELECT brand FROM v_listings LIMIT 5")
    b = validate_sql("select   brand\n  FROM    v_listings\n\tLIMIT 5")
    assert a.ast_sha256 == b.ast_sha256
    assert a.final_sql == b.final_sql


def test_ast_sha256_differs_for_different_queries():
    a = validate_sql("SELECT brand FROM v_listings LIMIT 5")
    b = validate_sql("SELECT item_name FROM v_listings LIMIT 5")
    assert a.ast_sha256 != b.ast_sha256


def test_explicit_allowlist_overrides_default():
    sql = "SELECT * FROM mart_sales LIMIT 5"
    assert not validate_sql(sql).ok
    assert validate_sql(sql, allowlist={"mart_sales"}).ok


def test_explicit_allowlist_excludes_other_views():
    report = validate_sql(
        "SELECT * FROM v_listings LIMIT 5", allowlist={"mart_sales"}
    )
    assert not report.ok


def test_unparseable_sql_rejected():
    report = validate_sql("SELEC brand FRM v_x")
    assert not report.ok
    assert report.ast_sha256


def test_subquery_tables_are_checked():
    report = validate_sql(
        "SELECT * FROM (SELECT * FROM raw_observations) t LIMIT 5"
    )
    assert not report.ok
    assert any("raw_observations" in v for v in report.violations)


def test_union_top_level_rejected():
    report = validate_sql(
        "SELECT brand FROM v_listings UNION SELECT brand FROM v_listings"
    )
    assert not report.ok
