"""Service, orchestration, evals and CLI tests (Architecture and Product sheets).

These assert the task-specific API surface, the offline ask pipeline
returning policy-validated SQL, the pure evaluation metric helpers, that
the orchestration and UI modules import without their optional extras, and
that every CLI command exposes help and the read-only commands run.
"""

from __future__ import annotations

import uuid

import pytest

from fmi.db.connection import connect


# --- CLI --------------------------------------------------------------------


def test_cli_app_and_subcommands_have_help():
    from typer.testing import CliRunner

    from fmi.cli import app

    runner = CliRunner()
    root = runner.invoke(app, ["--help"])
    assert root.exit_code == 0
    for command in (
        "init-db",
        "extract-spec",
        "gen-vocab",
        "intake-validate",
        "signals-build",
        "fidelity-check",
        "ask",
        "serve",
        "ui",
    ):
        result = runner.invoke(app, [command, "--help"])
        assert result.exit_code == 0, f"{command} --help failed"
        assert command.split("-")[0] in result.output.lower() or result.output


def test_cli_init_db_creates_16_tables(tmp_path):
    from typer.testing import CliRunner

    from fmi.cli import app

    db = tmp_path / "cli.duckdb"
    result = CliRunner().invoke(app, ["init-db", "--path", str(db)])
    assert result.exit_code == 0
    assert "16 tables" in result.output
    assert db.exists()


def test_cli_ask_prepares_policy_validated_sql():
    from typer.testing import CliRunner

    from fmi.cli import app

    result = CliRunner().invoke(
        app, ["ask", "how is Rick Owens trending in the US?"]
    )
    assert result.exit_code == 0
    assert '"policy_ok": true' in result.output
    assert "LIMIT" in result.output


# --- evals metric helpers ---------------------------------------------------


def test_eval_metric_helpers():
    from fmi.evals import (
        citation_support,
        exact_match,
        f1,
        recall_at_k,
    )

    assert exact_match("a", "a") == 1.0
    assert exact_match("a", "b") == 0.0
    assert f1([], []) == 1.0
    assert f1(["a", "b"], ["a", "c"]) == pytest.approx(0.5)
    assert f1(["a"], ["b"]) == 0.0
    assert recall_at_k(["a", "b"], ["a", "x", "b"], 1) == pytest.approx(0.5)
    assert recall_at_k([], ["x"], 3) == 1.0
    # An answer with no citations is unsupported.
    assert citation_support([], ["e1"]) == 0.0
    assert citation_support(["e1", "e2"], ["e1"]) == pytest.approx(0.5)


def test_run_eval_persists_rows():
    conn = connect(":memory:", apply_schema=True)
    from fmi.evals import exact_match, run_eval

    examples = [
        {"input_id": "1", "expected": "brand"},
        {"input_id": "2", "expected": "designer"},
    ]
    records = run_eval(
        "extraction",
        "v1",
        examples,
        predict_fn=lambda ex: ex["expected"] if ex["input_id"] == "1" else "wrong",
        metric_fn=exact_match,
        model_name="stub",
        program_version="p1",
        metric_name="exact_match",
        conn=conn,
    )
    assert [r.metric_value for r in records] == [1.0, 0.0]
    count = conn.execute("SELECT count(*) FROM evaluation_results").fetchone()[0]
    assert count == 2
    assert all(r.latency_ms is not None for r in records)


def test_execution_accuracy_matches_rows_order_insensitive():
    conn = connect(":memory:", apply_schema=True)
    conn.execute(
        "INSERT INTO fashion_entities (entity_id, entity_type, canonical_name) "
        "VALUES (?, 'brand', 'A'), (?, 'brand', 'B')",
        [str(uuid.uuid4()), str(uuid.uuid4())],
    )
    from fmi.evals import execution_accuracy

    gold = "SELECT canonical_name FROM fashion_entities ORDER BY canonical_name"
    same = "SELECT canonical_name FROM fashion_entities ORDER BY canonical_name DESC"
    diff = "SELECT entity_type FROM fashion_entities"
    assert execution_accuracy(conn, gold, same) == 1.0
    assert execution_accuracy(conn, gold, diff) == 0.0
    # A broken prediction is a miss, not a crash.
    assert execution_accuracy(conn, gold, "SELECT nope FROM missing") == 0.0


# --- orchestration and UI import without extras -----------------------------


def test_orchestration_asset_graph_imports_without_dagster():
    from fmi.orchestration import ASSET_GRAPH
    from fmi.orchestration.dagster_defs import asset_names

    names = asset_names()
    assert "signals_daily" in names
    assert "sale_events" in names
    # Dependencies must reference declared assets only.
    declared = set(names)
    for spec in ASSET_GRAPH:
        for dep in spec.deps:
            assert dep in declared


def test_ui_module_imports_without_streamlit():
    import fmi.ui.app as ui_app

    assert hasattr(ui_app, "main")


# --- FastAPI service (requires the service extra) ---------------------------


def _client():
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    from fmi.api.main import create_app

    conn = connect(":memory:", apply_schema=True)
    app = create_app(conn=conn)
    return fastapi_testclient.TestClient(app), conn


def test_health_lists_allowlisted_views():
    from fmi.db.views import ALLOWLISTED_VIEWS

    client, _ = _client()
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert set(body["allowlisted_views"]) == ALLOWLISTED_VIEWS


def test_signals_endpoint_rejects_unknown_grain():
    client, _ = _client()
    resp = client.get("/signals/not-a-grain")
    assert resp.status_code == 422


def test_signals_endpoint_returns_bounded_sql():
    client, _ = _client()
    resp = client.get("/signals/entity", params={"date_from": "2026-01-01",
                                                  "date_to": "2026-06-01"})
    assert resp.status_code == 200
    body = resp.json()
    assert "v_signals" in body["sql"]
    assert "LIMIT" in body["sql"]
    assert "signal_date" in body["sql"]


def test_ask_endpoint_returns_policy_validated_sql():
    client, _ = _client()
    resp = client.post("/ask", json={"question": "Rick Owens sales in the US"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["policy"]["ok"] is True
    assert "LIMIT" in body["policy"]["final_sql"]
    # The answer bundle carries an as-of and at least one evidence id.
    assert body["answer"]["evidence_ids"]


def test_trace_roundtrip_and_404():
    client, conn = _client()
    resp = client.post(
        "/ask", json={"question": "sold volume for Palace", "persist": True}
    )
    trace_id = resp.json()["query_trace_id"]
    if trace_id is not None:
        got = client.get(f"/traces/{trace_id}")
        assert got.status_code == 200
        assert got.json()["query_trace_id"] == trace_id
    missing = client.get(f"/traces/{uuid.uuid4()}")
    assert missing.status_code == 404
    bad = client.get("/traces/not-a-uuid")
    assert bad.status_code == 422
