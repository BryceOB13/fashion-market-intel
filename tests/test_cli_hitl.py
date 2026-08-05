"""Operator surface tests: the human-in-the-loop CLI, session runner, runbook.

These cover the contract an operator actually depends on: every command
exposes help without importing an optional extra, the queue round-trips
through a temporary database, a saved challenge page is reported as a
challenge and never treated as content, a missing optional module produces
one actionable line instead of a traceback, and the runbook only documents
commands that exist.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from fmi.cli import app

REPO_ROOT = Path(__file__).resolve().parent.parent
SESSION_SCRIPT = REPO_ROOT / "scripts" / "hitl_session.py"
RUNBOOK = REPO_ROOT / "docs" / "HARVEST_RUNBOOK.md"

NEW_COMMANDS = (
    "queue-add",
    "queue-seed-grailed",
    "queue-next",
    "queue-stats",
    "queue-requeue-due",
    "queue-unblock",
    "hitl-ingest",
    "hitl-discover",
    "hitl-session",
    "clusters-build",
    "pricing-tiers",
    "pricing-migration",
    "pricing-archive",
)
EXISTING_COMMANDS = (
    "init-db",
    "extract-spec",
    "gen-vocab",
    "intake-validate",
    "signals-build",
    "fidelity-check",
    "ask",
    "serve",
    "ui",
)

CHALLENGE_HTML = (
    "<html><head><title>Just a moment...</title></head>"
    "<body><div class='cf-chl-widget'>Verify you are human</div></body></html>"
)
HUB_HTML = (
    "<html><body><div class='feed'>"
    '<a href="/listings/111-alpha-tee">alpha</a>'
    '<a href="/listings/222-beta-pant?from=grid">beta</a>'
    '<a href="/listings/111-alpha-tee">alpha again</a>'
    "</div></body></html>"
)


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    """Keep every artifact, database and lake write inside tmp_path."""
    monkeypatch.setenv("FMI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FMI_ARTIFACTS_DIR", str(tmp_path / "data" / "artifacts"))
    return tmp_path


def command_names() -> set[str]:
    return set(typer.main.get_command(app).commands)


def no_traceback(result) -> None:
    """A command may exit non-zero, but never with an unhandled exception."""
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        f"unhandled {type(result.exception).__name__}: {result.exception}\n"
        f"{result.output}"
    )
    assert "Traceback" not in result.output


# --- help -------------------------------------------------------------------


def test_root_help_lists_new_and_existing_commands(runner):
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    registered = command_names()
    for name in EXISTING_COMMANDS + NEW_COMMANDS:
        assert name in registered, f"{name} is not registered on the app"


@pytest.mark.parametrize("command", NEW_COMMANDS)
def test_every_new_command_has_help(runner, command):
    result = runner.invoke(app, [command, "--help"])
    assert result.exit_code == 0, result.output
    no_traceback(result)
    assert result.output.strip()


# --- queue round trip -------------------------------------------------------


def test_queue_add_then_queue_next_round_trips(runner, tmp_path):
    import fmi.capture.queue  # noqa: F401
    db = tmp_path / "queue.duckdb"
    url = "https://www.grailed.com/listings/94381164-palace-posh-knit-navy"

    added = runner.invoke(
        app,
        [
            "queue-add",
            "--source",
            "Grailed",
            "--url",
            url,
            "--kind",
            "item",
            "--entity",
            "palace",
            "--priority",
            "7",
            "--path",
            str(db),
        ],
    )
    no_traceback(added)
    assert added.exit_code == 0, added.output
    assert url in added.output

    listed = runner.invoke(app, ["queue-next", "--limit", "5", "--path", str(db)])
    no_traceback(listed)
    assert listed.exit_code == 0, listed.output
    assert url in listed.output
    assert "why:" in listed.output
    # The worklist must say the tool does not fetch, every time.
    assert "never fetches" in listed.output


def test_queue_add_from_file_and_rejects_bad_kind(runner, tmp_path):
    import fmi.capture.queue  # noqa: F401
    db = tmp_path / "queue.duckdb"
    url_file = tmp_path / "urls.txt"
    url_file.write_text(
        "# a comment\nhttps://www.goat.com/sneakers/air-jordan-1\n\n", encoding="utf-8"
    )

    added = runner.invoke(
        app,
        ["queue-add", "--source", "GOAT", "--file", str(url_file), "--path", str(db)],
    )
    no_traceback(added)
    assert added.exit_code == 0, added.output
    assert "air-jordan-1" in added.output

    bad = runner.invoke(
        app,
        [
            "queue-add",
            "--source",
            "GOAT",
            "--url",
            "https://www.goat.com/x",
            "--kind",
            "sitemap",
            "--path",
            str(db),
        ],
    )
    no_traceback(bad)
    assert bad.exit_code != 0
    assert "hub" in bad.output and "item" in bad.output


def test_queue_add_without_urls_is_actionable(runner, tmp_path):
    result = runner.invoke(
        app, ["queue-add", "--source", "Grailed", "--path", str(tmp_path / "q.duckdb")]
    )
    no_traceback(result)
    assert result.exit_code == 1
    assert "--url" in result.output and "--file" in result.output


def test_queue_seed_grailed_enqueues_hub_pages_only(runner, tmp_path):
    import fmi.capture.queue  # noqa: F401
    db = tmp_path / "seed.duckdb"
    result = runner.invoke(
        app,
        ["queue-seed-grailed", "--designer", "rick-owens", "--path", str(db)],
    )
    no_traceback(result)
    assert result.exit_code == 0, result.output
    assert "https://www.grailed.com/designers/rick-owens" in result.output
    assert "/listings/" not in result.output

    from fmi.capture.queue import FetchQueue
    from fmi.db.connection import connect

    conn = connect(db, apply_schema=True)
    try:
        row = FetchQueue(conn).get_by_url("https://www.grailed.com/designers/rick-owens")
    finally:
        conn.close()
    assert row is not None
    assert row["url_kind"] == "hub"
    assert row["priority"] >= 100.0


def test_queue_stats_reports_state_counts_and_breakers(runner, tmp_path):
    import fmi.capture.queue  # noqa: F401
    db = tmp_path / "stats.duckdb"
    runner.invoke(
        app,
        ["queue-seed-grailed", "--designer", "palace", "--path", str(db)],
    )
    result = runner.invoke(app, ["queue-stats", "--path", str(db)])
    no_traceback(result)
    assert result.exit_code == 0, result.output
    assert "pending" in result.output
    assert "Grailed" in result.output
    assert "circuit breakers:" in result.output


def test_queue_unblock_requires_a_target(runner, tmp_path):
    result = runner.invoke(
        app,
        ["queue-unblock", "--reason", "operator will browse it", "--path",
         str(tmp_path / "q.duckdb")],
    )
    no_traceback(result)
    assert result.exit_code == 1
    assert "--url" in result.output


# --- saved-page ingest ------------------------------------------------------


def test_hitl_ingest_reports_a_challenge_page_without_failing(runner, isolated):
    import fmi.capture.hitl  # noqa: F401
    db = isolated / "ingest.duckdb"
    page = isolated / "blocked.html"
    page.write_text(CHALLENGE_HTML, encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "hitl-ingest",
            "--path",
            str(page),
            "--url",
            "https://www.grailed.com/listings/94381164-palace-posh-knit-navy",
            "--profile",
            "baseline-v1",
            "--db",
            str(db),
        ],
    )
    no_traceback(result)
    assert result.exit_code == 0, result.output
    lowered = result.output.lower()
    assert "challenge" in lowered or "blocked" in lowered
    # The stop rule has to be stated in the operator's output, not just docs.
    assert "route stops here" in lowered
    assert "1 page(s)" in result.output


def test_hitl_ingest_strict_exits_nonzero_on_a_challenge(runner, isolated):
    import fmi.capture.hitl  # noqa: F401
    page = isolated / "blocked.html"
    page.write_text(CHALLENGE_HTML, encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "hitl-ingest",
            "--path",
            str(page),
            "--url",
            "https://www.grailed.com/listings/94381164-palace-posh-knit-navy",
            "--strict",
            "--db",
            str(isolated / "strict.duckdb"),
        ],
    )
    no_traceback(result)
    assert result.exit_code == 1
    assert "challenge" in result.output.lower()


def test_hitl_ingest_missing_path_is_actionable(runner, isolated):
    result = runner.invoke(
        app, ["hitl-ingest", "--path", str(isolated / "nope.html")]
    )
    no_traceback(result)
    assert result.exit_code == 1
    assert "no such path" in result.output.lower()
    assert "save the page" in result.output.lower()


def test_hitl_ingest_directory_reports_every_page(runner, isolated):
    import fmi.capture.hitl  # noqa: F401
    inbox = isolated / "inbox"
    inbox.mkdir()
    (inbox / "one.html").write_text(CHALLENGE_HTML, encoding="utf-8")
    (inbox / "one.url").write_text(
        "https://www.grailed.com/listings/111-alpha-tee\n", encoding="utf-8"
    )
    (inbox / "two.html").write_text(CHALLENGE_HTML.replace("moment", "moment "), encoding="utf-8")
    (inbox / "two.url").write_text(
        "https://www.grailed.com/listings/222-beta-pant\n", encoding="utf-8"
    )

    result = runner.invoke(
        app, ["hitl-ingest", "--path", str(inbox), "--db", str(isolated / "dir.duckdb")]
    )
    no_traceback(result)
    assert result.exit_code == 0, result.output
    assert "2 page(s)" in result.output
    assert "111-alpha-tee" in result.output and "222-beta-pant" in result.output


def test_hitl_discover_enqueues_the_hub_pages_own_links(runner, isolated):
    import fmi.capture.queue  # noqa: F401
    db = isolated / "discover.duckdb"
    hub = isolated / "hub.html"
    hub.write_text(HUB_HTML, encoding="utf-8")

    first = runner.invoke(
        app, ["hitl-discover", "--path", str(hub), "--entity", "palace", "--db", str(db)]
    )
    no_traceback(first)
    assert first.exit_code == 0, first.output
    assert "discovered 2 item url(s)" in first.output
    assert "enqueued 2 new item url(s)" in first.output

    second = runner.invoke(app, ["hitl-discover", "--path", str(hub), "--db", str(db)])
    no_traceback(second)
    assert second.exit_code == 0, second.output
    assert "enqueued 0 new item url(s)" in second.output
    assert "2 were already queued" in second.output


def test_hitl_discover_rejects_an_unknown_source(runner, isolated):
    hub = isolated / "hub.html"
    hub.write_text(HUB_HTML, encoding="utf-8")
    result = runner.invoke(
        app, ["hitl-discover", "--path", str(hub), "--source", "Etsy"]
    )
    no_traceback(result)
    assert result.exit_code == 1
    assert "unknown source" in result.output.lower()
    assert "Grailed" in result.output


# --- degradation when an optional module is absent --------------------------


@pytest.mark.parametrize(
    ("module_name", "args"),
    [
        ("fmi.capture.queue", ["queue-add", "--source", "Grailed", "--url", "https://x/y"]),
        ("fmi.capture.queue", ["queue-seed-grailed", "--designer", "palace"]),
        ("fmi.capture.queue", ["queue-stats"]),
        ("fmi.capture.queue", ["queue-requeue-due"]),
        ("fmi.analytics.clusters", ["clusters-build"]),
        ("fmi.analytics.pricing", ["pricing-tiers"]),
        ("fmi.analytics.pricing", ["pricing-migration"]),
        ("fmi.analytics.pricing", ["pricing-archive"]),
    ],
)
def test_missing_module_prints_one_actionable_line(
    runner, isolated, monkeypatch, module_name, args
):
    monkeypatch.setitem(sys.modules, module_name, None)
    result = runner.invoke(app, args + ["--path", str(isolated / "gone.duckdb")])
    no_traceback(result)
    assert result.exit_code == 1
    assert module_name in result.output
    assert "not available" in result.output
    assert "retry" in result.output


def test_missing_hitl_module_degrades_on_ingest(runner, isolated, monkeypatch):
    page = isolated / "page.html"
    page.write_text(CHALLENGE_HTML, encoding="utf-8")
    monkeypatch.setitem(sys.modules, "fmi.capture.hitl", None)
    result = runner.invoke(
        app, ["hitl-ingest", "--path", str(page), "--db", str(isolated / "x.duckdb")]
    )
    no_traceback(result)
    assert result.exit_code == 1
    assert "fmi.capture.hitl" in result.output


def test_queue_next_without_any_planner_module(runner, isolated, monkeypatch):
    monkeypatch.setitem(sys.modules, "fmi.capture.queue", None)
    monkeypatch.setitem(sys.modules, "fmi.capture.hitl", None)
    result = runner.invoke(app, ["queue-next", "--path", str(isolated / "x.duckdb")])
    no_traceback(result)
    assert result.exit_code == 1
    assert "fmi.capture.queue" in result.output


# --- analytics commands -----------------------------------------------------


def test_clusters_build_runs_on_an_empty_database(runner, isolated):
    import fmi.analytics.clusters  # noqa: F401
    result = runner.invoke(
        app,
        ["clusters-build", "--as-of", "2026-07-26", "--path", str(isolated / "c.duckdb")],
    )
    no_traceback(result)
    assert result.exit_code == 0, result.output
    assert "2026-07-26" in result.output


def test_pricing_commands_print_readable_output(runner, isolated):
    import fmi.analytics.pricing  # noqa: F401
    db = isolated / "p.duckdb"
    for args in (
        ["pricing-tiers", "--as-of", "2026-07-26"],
        ["pricing-migration", "--as-of", "2026-07-26", "--lookback-days", "30"],
        ["pricing-archive", "--as-of", "2026-07-26", "--archive-before-year", "2005"],
    ):
        result = runner.invoke(app, args + ["--path", str(db)])
        no_traceback(result)
        assert result.exit_code == 0, result.output
        assert "2026-07-26" in result.output


def test_bad_as_of_is_reported_not_raised(runner, isolated):
    result = runner.invoke(
        app, ["clusters-build", "--as-of", "last-tuesday", "--path", str(isolated / "x.duckdb")]
    )
    no_traceback(result)
    assert result.exit_code != 0
    assert "YYYY-MM-DD" in result.output


# --- rendering helpers ------------------------------------------------------


def test_normalize_rows_handles_every_shape():
    from fmi.cli import normalize_rows

    assert normalize_rows(None) == []
    assert normalize_rows(7) == [{"value": 7}]
    assert normalize_rows({"pending": 2}) == [{"pending": 2}]
    assert normalize_rows({"Grailed": {"pending": 2}}) == [
        {"key": "Grailed", "pending": 2}
    ]
    assert normalize_rows([{"tier": "high"}]) == [{"tier": "high"}]
    assert normalize_rows([("a", 1)]) == [{"c0": "a", "c1": 1}]


def test_render_table_aligns_and_truncates():
    from fmi.cli import render_table

    lines = render_table([{"a": "x" * 80, "b": 1}], max_rows=1, max_width=10)
    assert lines[0].startswith("a")
    assert "..." in lines[2]
    assert render_table([]) == ["(no rows)"]


def test_classify_outcome_maps_the_real_hitl_vocabulary():
    from fmi.cli import classify_outcome

    assert classify_outcome("success") == "ingested"
    assert classify_outcome("unchanged") == "unchanged"
    assert classify_outcome("challenge") == "blocked"
    assert classify_outcome("error") == "failed"
    assert classify_outcome("validation_failed") == "failed"
    assert classify_outcome(None) == "failed"


# --- the guided session script ----------------------------------------------


def test_session_script_help_exits_zero():
    result = subprocess.run(
        [sys.executable, str(SESSION_SCRIPT), "--help"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "--once" in result.stdout
    assert "--inbox" in result.stdout
    assert "--limit" in result.stdout


def test_session_script_runs_once_non_interactively(tmp_path):
    import os

    inbox = tmp_path / "inbox"
    env = dict(os.environ)
    env["FMI_DATA_DIR"] = str(tmp_path / "data")
    env["FMI_ARTIFACTS_DIR"] = str(tmp_path / "data" / "artifacts")
    result = subprocess.run(
        [
            sys.executable,
            str(SESSION_SCRIPT),
            "--once",
            "--inbox",
            str(inbox),
            "--limit",
            "3",
            "--db",
            str(tmp_path / "session.duckdb"),
        ],
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, result.stderr
    assert "never fetches" in result.stdout
    assert "nothing to ingest" in result.stdout
    assert inbox.is_dir()
    assert "Traceback" not in result.stderr


def test_session_script_ingests_a_saved_page_and_archives_it(tmp_path):
    import os

    import fmi.capture.hitl  # noqa: F401
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "blocked.html").write_text(CHALLENGE_HTML, encoding="utf-8")
    (inbox / "blocked.url").write_text(
        "https://www.grailed.com/listings/111-alpha-tee\n", encoding="utf-8"
    )
    env = dict(os.environ)
    env["FMI_DATA_DIR"] = str(tmp_path / "data")
    env["FMI_ARTIFACTS_DIR"] = str(tmp_path / "data" / "artifacts")
    result = subprocess.run(
        [
            sys.executable,
            str(SESSION_SCRIPT),
            "--once",
            "--inbox",
            str(inbox),
            "--db",
            str(tmp_path / "session.duckdb"),
            "--no-analytics",
        ],
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, result.stderr
    assert "challenge" in result.stdout.lower()
    assert "route stops here" in result.stdout.lower()
    # A blocked page is finished with, so it leaves the inbox.
    assert not (inbox / "blocked.html").exists()
    assert list((inbox / "processed").rglob("blocked.html"))


def test_session_script_watch_mode_without_a_terminal_still_ingests(tmp_path):
    import os

    import fmi.capture.hitl  # noqa: F401
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "blocked.html").write_text(CHALLENGE_HTML, encoding="utf-8")
    (inbox / "blocked.url").write_text(
        "https://www.grailed.com/listings/333-gamma-coat\n", encoding="utf-8"
    )
    env = dict(os.environ)
    env["FMI_DATA_DIR"] = str(tmp_path / "data")
    env["FMI_ARTIFACTS_DIR"] = str(tmp_path / "data" / "artifacts")
    result = subprocess.run(
        [
            sys.executable,
            str(SESSION_SCRIPT),
            "--watch",
            "--interval",
            "0",
            "--inbox",
            str(inbox),
            "--db",
            str(tmp_path / "watch.duckdb"),
            "--no-analytics",
        ],
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, result.stderr
    assert "1 page(s) ingested" in result.stdout


# --- the runbook ------------------------------------------------------------


def test_runbook_exists_and_states_the_current_reality():
    assert RUNBOOK.is_file(), "docs/HARVEST_RUNBOOK.md is missing"
    text = RUNBOOK.read_text(encoding="utf-8")
    for phrase in (
        "2026-07-24",
        "robots.txt",
        "403",
        "Access policy",
        "Algolia",
        "data/inbox",
    ):
        assert phrase in text, f"the runbook must mention {phrase}"


def test_runbook_only_documents_commands_that_exist():
    import re

    text = RUNBOOK.read_text(encoding="utf-8")
    registered = command_names()
    referenced = {
        match
        for match in re.findall(r"\bfmi ([a-z][a-z0-9-]+)", text)
        if not match.startswith("-")
    }
    unknown = referenced - registered
    assert not unknown, f"the runbook documents commands that do not exist: {unknown}"


def test_no_em_dashes_or_emoji_in_the_operator_surface():
    targets = [
        RUNBOOK,
        SESSION_SCRIPT,
        REPO_ROOT / "src" / "fmi" / "cli.py",
        Path(__file__),
    ]
    # Built from code points so this file itself stays free of them.
    em_dash, en_dash = chr(0x2014), chr(0x2013)
    for target in targets:
        text = target.read_text(encoding="utf-8")
        assert em_dash not in text, f"em dash in {target.name}"
        assert en_dash not in text, f"en dash in {target.name}"
        for char in text:
            assert not (0x1F300 <= ord(char) <= 0x1FAFF), f"emoji in {target.name}"
            assert ord(char) not in (0x2705, 0x274C, 0x26A0), f"emoji in {target.name}"
