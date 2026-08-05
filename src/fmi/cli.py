"""Command-line interface for the Fashion Market Intelligence System.

One entry point (fmi) over the pipeline: initialize the database, refresh
the extracted spec and generated vocabulary, validate an intake CSV, build
daily signals, run the spec fidelity check, ask an offline question and
serve the API or analyst UI. Heavy servers (uvicorn, streamlit) are
imported lazily inside their commands, so importing this module and
running the read-only commands never requires the optional extras.

The second half of this module is the human-in-the-loop capture surface
(queue-*, hitl-*, clusters-build, pricing-*): the commands that decide
which pages to open and in which order, ingest the HTML the operator saved
from their own browser, and run the analytics that follow. Those commands
import their modules lazily too, so a checkout that is missing one of them
still gets a working "fmi --help" and an actionable message instead of a
traceback.
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import json
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, List, Optional

import typer

app = typer.Typer(
    add_completion=False,
    help="Fashion Market Intelligence System command line.",
    no_args_is_help=True,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


@app.command("init-db")
def init_db(
    path: Optional[Path] = typer.Option(
        None, help="DuckDB file to create; defaults to the configured path."
    ),
) -> None:
    """Create the DuckDB file with the full schema and print a summary."""
    from fmi.config import settings
    from fmi.db.connection import connect

    target = path or settings.duckdb_path
    conn = connect(target, apply_schema=True)
    tables = conn.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema='main' "
        "AND table_type='BASE TABLE'"
    ).fetchone()[0]
    columns = conn.execute(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema='main'"
    ).fetchone()[0]
    views = conn.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema='main' "
        "AND table_type='VIEW'"
    ).fetchone()[0]
    conn.close()
    typer.echo(
        f"initialized {target}: {tables} tables, {columns} columns, {views} views"
    )


@app.command("detector-status")
def detector_status_command(
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit the machine-readable integration status.",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit nonzero unless the embedded code and Reddit archive are ready.",
    ),
) -> None:
    """Check the unified streetwear detector code and cultural data sources."""
    from fmi.integrations.streetwear_detector import detector_status

    status = detector_status()
    body = status.as_dict()
    if json_output:
        typer.echo(json.dumps(body, indent=2, sort_keys=True))
    else:
        typer.echo(f"unified detector ready: {'yes' if status.ready else 'no'}")
        typer.echo(f"  embedded code: {status.package_dir}")
        typer.echo(
            f"    available: {'yes' if status.package_available else 'no'}"
        )
        runtime_label = "external data root" if status.runtime_is_external else "colocated"
        typer.echo(f"  runtime data: {status.runtime_dir} ({runtime_label})")
        typer.echo(
            f"  Reddit archive: {status.reddit_archive_dir} "
            f"({status.reddit_materialized_files}/{status.reddit_parquet_files} "
            "files materialized)"
        )
        typer.echo(
            "  Google Trends: "
            f"{status.google_trends_materialized_files}/{status.google_trends_files} "
            "global + "
            f"{status.google_trends_region_materialized_files}/"
            f"{status.google_trends_region_files} regional files materialized"
        )
        typer.echo(
            "  full runtime coverage: "
            f"{'yes' if status.runtime_fully_materialized else 'no'}"
        )
        typer.echo(f"  Grailed policy: {status.grailed_acquisition_mode}")
    if strict and not status.ready:
        raise typer.Exit(code=1)


@app.command("extract-spec")
def extract_spec() -> None:
    """Re-extract the workbook into spec/*.json (runs scripts/extract_spec.py)."""
    _run_script("extract_spec.py")


@app.command("gen-vocab")
def gen_vocab() -> None:
    """Regenerate the controlled-value enums (runs scripts/gen_vocab.py)."""
    _run_script("gen_vocab.py")


@app.command("intake-validate")
def intake_validate(
    csv_path: Path = typer.Argument(..., help="Intake CSV to validate."),
) -> None:
    """Validate an intake CSV against the Data Intake contract."""
    from fmi.capture.imports.intake_csv import read_csv, validate_rows

    rows = read_csv(csv_path)
    report = validate_rows(rows)
    typer.echo(f"rows: {len(rows)}  ok: {report.ok}  errors: {len(report.errors)}")
    for err in report.errors:
        typer.echo(f"  row {err.row_index} [{err.column}]: {err.message}")
    if not report.ok:
        raise typer.Exit(code=1)


@app.command("signals-build")
def signals_build(
    signal_date: str = typer.Argument(..., help="Signal date, YYYY-MM-DD."),
    grain: str = typer.Option("entity", help="Signal grain."),
    region: str = typer.Option("global", help="Region id, or 'global'."),
    path: Optional[Path] = typer.Option(None, help="DuckDB file to write."),
) -> None:
    """Build signals_daily feature rows for one date, grain and region."""
    from fmi.config import settings
    from fmi.db.connection import connect
    from fmi.metrics import build_signals_daily

    target = path or settings.duckdb_path
    conn = connect(target, apply_schema=True)
    written = build_signals_daily(
        conn, date.fromisoformat(signal_date), grain, region_id=region
    )
    conn.close()
    typer.echo(f"wrote {written} signals_daily rows for {signal_date} ({grain})")


@app.command("fidelity-check")
def fidelity_check() -> None:
    """Run the deterministic spec-versus-code fidelity check."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import fidelity_check as checker

    report = checker.main()
    for check in report["checks"]:
        mark = "PASS" if check["ok"] else "FAIL"
        typer.echo(f"[{mark}] {check['name']}")
        for detail in check["details"]:
            typer.echo(f"       - {detail}")
    total = len(report["checks"])
    typer.echo(f"{total - report['failures']}/{total} checks passed")
    if not report["ok"]:
        raise typer.Exit(code=1)


@app.command("ask")
def ask(
    question: str = typer.Argument(..., help="Natural-language question."),
    as_of: Optional[str] = typer.Option(
        None, help="Point-in-time cutoff, ISO timestamp."
    ),
    path: Optional[Path] = typer.Option(
        None, help="DuckDB file to query; omit to only prepare SQL."
    ),
) -> None:
    """Answer offline: print the plan, the policy-validated SQL and result."""
    from fmi.api.ask import run_ask

    conn = None
    if path is not None:
        from fmi.db.connection import connect

        conn = connect(path, apply_schema=True)
    now = datetime.fromisoformat(as_of) if as_of else None
    outcome = run_ask(question, conn=conn.cursor() if conn else None, now=now,
                      persist=False)
    typer.echo(json.dumps(
        {
            "intent": outcome.intent.model_dump(mode="json"),
            "plan": outcome.plan.model_dump(mode="json"),
            "policy_ok": outcome.report.ok,
            "sql": outcome.report.final_sql,
            "answer": outcome.bundle.answer_text,
            "confidence": outcome.bundle.confidence,
            "caveats": list(outcome.bundle.caveats),
        },
        indent=2,
        default=str,
    ))
    if conn is not None:
        conn.close()


@app.command("serve")
def serve(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8000),
    path: Optional[Path] = typer.Option(None, help="DuckDB file to serve."),
) -> None:
    """Serve the FastAPI app (requires the 'service' extra)."""
    try:
        import uvicorn
    except ImportError as err:
        raise typer.BadParameter(
            "uvicorn is required to serve; install the 'service' extra."
        ) from err
    from fmi.api.main import create_app

    uvicorn.run(create_app(db_path=path), host=host, port=port)


@app.command("ui")
def ui() -> None:
    """Launch the Streamlit analyst UI (requires the 'service' extra)."""
    app_path = Path(__file__).resolve().parent / "ui" / "app.py"
    try:
        subprocess.run(
            ["streamlit", "run", str(app_path)], check=True
        )
    except FileNotFoundError as err:
        raise typer.BadParameter(
            "streamlit is not installed; install the 'service' extra, then "
            f"run: streamlit run {app_path}"
        ) from err


# --- Human-in-the-loop capture surface --------------------------------------
#
# In this workflow listing pages are loaded by a person and are never
# fetched automatically. The capture surface is the operator's own real
# browser, with the operator present. These commands
# therefore decide WHAT to open and in WHAT ORDER, and ingest the HTML the
# human's browser produced. No command below fetches a source page, and none
# of them retries a challenge page: it is a stop condition for that queue
# row, recorded as a failed observation
# (docs/CAPTURE_STANDARD.md, Collection Standard steps 1, 5 and 12).

QUEUE_MODULE = "fmi.capture.queue"
HITL_MODULE = "fmi.capture.hitl"
CLUSTERS_MODULE = "fmi.analytics.clusters"
PRICING_MODULE = "fmi.analytics.pricing"

MODULE_HINTS: dict[str, str] = {
    QUEUE_MODULE: (
        "The fetch queue ships with the capture package as "
        "fmi/capture/queue.py (FetchQueue). It is missing from this checkout, "
        "so update the working tree and retry. No extra dependency is needed."
    ),
    HITL_MODULE: (
        "The saved-page ingest ships with the capture package as "
        "fmi/capture/hitl.py (ingest_page, ingest_html_file, "
        "ingest_directory, next_targets). It is missing from this checkout, "
        "so update the working tree and retry."
    ),
    CLUSTERS_MODULE: (
        "Cluster assignment ships as fmi/analytics/clusters.py "
        "(assign_clusters). It is missing from this checkout, so update the "
        "working tree and retry."
    ),
    PRICING_MODULE: (
        "Pricing analytics ship as fmi/analytics/pricing.py (price_tiers, "
        "tier_migration, archive_premium). They are missing from this "
        "checkout, so update the working tree and retry."
    ),
}

URL_KINDS = ("hub", "item")
GRAILED_HUB_TEMPLATE = "https://www.grailed.com/designers/{slug}"
HUB_PRIORITY = 100.0
DISCOVERED_ITEM_PRIORITY = 10.0
DEFAULT_INBOX = Path("data/inbox")

NO_FETCH_NOTE = (
    "This tool never fetches these pages. Open each one in your own normal "
    "browser session, save the page, then ingest the saved file."
)
STOP_ROUTE_NOTE = (
    "Challenge or blocked page: that route stops here. It is recorded as a "
    "failed observation. Do not retry it and do not try to work around the "
    "control; capture a different target instead."
)

INGESTED_OUTCOMES = frozenset(
    {"ingested", "ingest", "stored", "success", "ok", "parsed", "content", "new"}
)
UNCHANGED_OUTCOMES = frozenset(
    {"unchanged", "not_modified", "notmodified", "duplicate", "same"}
)
BLOCKED_OUTCOMES = frozenset(
    {"challenge", "blocked", "forbidden", "captcha", "denied", "stop_route"}
)


def load_optional(module_name: str) -> Any:
    """Import a lazily wired module, or exit with one actionable message."""
    try:
        return importlib.import_module(module_name)
    except ImportError as err:
        typer.echo(f"{module_name} is not available ({err})")
        typer.echo(MODULE_HINTS.get(module_name, "Update the working tree and retry."))
        raise typer.Exit(code=1) from None


def load_attr(module_name: str, attr: str) -> Any:
    """Fetch one callable from a lazily wired module, or exit cleanly."""
    module = load_optional(module_name)
    value = getattr(module, attr, None)
    if value is None:
        typer.echo(f"{module_name}.{attr} is not available in this build")
        typer.echo(MODULE_HINTS.get(module_name, "Update the working tree and retry."))
        raise typer.Exit(code=1)
    return value


@contextlib.contextmanager
def step(action: str):
    """Run a block so a failure prints one line instead of a traceback."""
    try:
        yield
    except (typer.Exit, typer.Abort, typer.BadParameter):
        raise
    except Exception as err:
        typer.echo(f"{action} failed: {type(err).__name__}: {err}")
        raise typer.Exit(code=1) from None


def open_db(path: Optional[Path]):
    """Open the DuckDB file with the schema applied."""
    from fmi.config import settings
    from fmi.db.connection import connect

    return connect(path or settings.duckdb_path, apply_schema=True)


def parse_as_of(value: Optional[str]) -> date:
    """Parse an --as-of value, defaulting to today."""
    if not value:
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError:
        try:
            return datetime.fromisoformat(value).date()
        except ValueError as err:
            raise typer.BadParameter(
                f"--as-of must be YYYY-MM-DD (got {value!r})"
            ) from err


def stringify_keys(row: dict[Any, Any]) -> dict[str, Any]:
    return {str(key): value for key, value in row.items()}


def row_of(item: Any) -> dict[str, Any]:
    """Coerce one analytics result item into a flat dict."""
    if isinstance(item, dict):
        return stringify_keys(item)
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        try:
            return stringify_keys(dump(mode="json"))
        except TypeError:
            return stringify_keys(dump())
    if dataclasses.is_dataclass(item) and not isinstance(item, type):
        return stringify_keys(dataclasses.asdict(item))
    as_dict = getattr(item, "_asdict", None)
    if callable(as_dict):
        return stringify_keys(as_dict())
    if isinstance(item, (list, tuple)):
        return {f"c{index}": value for index, value in enumerate(item)}
    return {"value": item}


def normalize_rows(result: Any) -> list[dict[str, Any]]:
    """Coerce any analytics return value into a list of flat dicts.

    The analytics helpers are free to return counts, dicts, model objects,
    row tuples, a DuckDB relation or a DataFrame; the operator surface only
    needs something printable, so every shape funnels through here.
    """
    if result is None:
        return []
    if isinstance(result, (str, bytes, int, float, bool)):
        return [{"value": result}]
    if isinstance(result, dict):
        first = next(iter(result.values()), None)
        if isinstance(first, dict):
            rows = []
            for key, value in result.items():
                row: dict[str, Any] = {"key": str(key)}
                row.update(stringify_keys(value))
                rows.append(row)
            return rows
        return [stringify_keys(result)]
    columns = getattr(result, "columns", None)
    if hasattr(result, "fetchall") and isinstance(columns, (list, tuple)):
        names = [str(name) for name in columns]
        return [dict(zip(names, record)) for record in result.fetchall()]
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        try:
            records = to_dict("records")
        except (TypeError, ValueError):
            records = None
        if isinstance(records, list):
            return [row_of(record) for record in records]
    try:
        items = list(result)
    except TypeError:
        return [{"value": result}]
    return [row_of(item) for item in items]


def render_table(
    rows: list[dict[str, Any]], max_rows: int = 25, max_width: int = 44
) -> list[str]:
    """Render dict rows as an aligned text table."""
    if not rows:
        return ["(no rows)"]
    columns: list[str] = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    shown = rows[:max_rows]
    cells = [[_cell(row.get(name), max_width) for name in columns] for row in shown]
    widths = [len(name) for name in columns]
    for record in cells:
        for index, text in enumerate(record):
            widths[index] = max(widths[index], len(text))
    lines = [
        "  ".join(name.ljust(widths[index]) for index, name in enumerate(columns)).rstrip()
    ]
    lines.append("  ".join("-" * width for width in widths))
    for record in cells:
        lines.append(
            "  ".join(
                text.ljust(widths[index]) for index, text in enumerate(record)
            ).rstrip()
        )
    if len(rows) > len(shown):
        lines.append(f"... {len(rows) - len(shown)} more row(s); raise --limit to see them")
    return lines


def _cell(value: Any, max_width: int) -> str:
    text = "" if value is None else str(value).replace("\n", " ")
    if len(text) > max_width:
        text = text[: max_width - 3] + "..."
    return text


def echo_table(result: Any, max_rows: int = 25) -> int:
    """Print any analytics result as a table; return the row count."""
    rows = normalize_rows(result)
    for line in render_table(rows, max_rows=max_rows):
        typer.echo(line)
    return len(rows)


def queue_url_rows(conn) -> list[tuple[str, Any]]:
    """Best-effort (url, row id) pairs read straight from the queue table.

    The queue owns its own DDL, so this discovers the table rather than
    hardcoding a name, and stays silent when nothing queue-shaped exists.
    """
    pairs: list[tuple[str, Any]] = []
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='main' AND lower(table_name) LIKE '%queue%'"
            ).fetchall()
        ]
    except Exception:
        return pairs
    for table in tables:
        try:
            columns = [
                str(row[0]).lower()
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='main' AND table_name = ?",
                    [table],
                ).fetchall()
            ]
            url_column = next(
                (name for name in columns if name in ("url", "target_url", "page_url")),
                None,
            )
            id_column = next(
                (
                    name
                    for name in columns
                    if name in ("queue_id", "id", "fetch_queue_id", "row_id")
                ),
                None,
            )
            if url_column is None or id_column is None:
                continue
            records = conn.execute(
                f'SELECT "{url_column}", "{id_column}" FROM "{table}"'
            ).fetchall()
        except Exception:
            continue
        for url, row_id in records:
            if url:
                pairs.append((str(url), row_id))
    return pairs


def queue_known_urls(conn) -> set[str]:
    """Every URL already in the queue, in any state, for dedupe reporting."""
    known = {url for url, _ in queue_url_rows(conn)}
    if known:
        return known
    try:
        hitl = importlib.import_module(HITL_MODULE)
        for row in hitl.next_targets(conn, limit=1000):
            url = row.get("url") if isinstance(row, dict) else None
            if url:
                known.add(str(url))
    except Exception:
        pass
    return known


def queue_id_map(conn, source: Optional[str] = None, limit: int = 500) -> dict[str, Any]:
    """URL to queue id, so an ingest outcome can close the row it came from."""
    mapping: dict[str, Any] = {}
    try:
        hitl = importlib.import_module(HITL_MODULE)
        for row in hitl.next_targets(conn, source=source, limit=limit):
            if not isinstance(row, dict):
                continue
            url, queue_id = row.get("url"), row.get("queue_id")
            if url and queue_id is not None:
                mapping.setdefault(str(url), queue_id)
    except Exception:
        pass
    for url, queue_id in queue_url_rows(conn):
        if queue_id is not None:
            mapping.setdefault(url, queue_id)
    return mapping


def worklist_rows(
    conn, source: Optional[str] = None, limit: int = 10
) -> list[dict[str, Any]]:
    """The next targets, read-only, from whichever planner surface exists.

    FetchQueue.candidates is the queue's own read-only frontier view, so it
    is preferred; fmi.capture.hitl.next_targets is the fallback. Neither
    fetches anything, and neither claims a row.
    """
    try:
        queue_module = importlib.import_module(QUEUE_MODULE)
        queue = queue_module.FetchQueue(conn)
        candidates = getattr(queue, "candidates", None)
        if callable(candidates):
            return [row_of(item) for item in candidates(source=source, limit=limit)]
    except Exception:
        pass
    try:
        hitl = importlib.import_module(HITL_MODULE)
        return [
            row_of(item) for item in hitl.next_targets(conn, source=source, limit=limit)
        ]
    except Exception:
        return []


def queue_row_id(queue: Any, url: str, id_map: Optional[dict[str, Any]] = None) -> Any:
    """The queue id for one URL: exact lookup first, discovered map second."""
    getter = getattr(queue, "get_by_url", None)
    if callable(getter):
        try:
            row = getter(url)
        except Exception:
            row = None
        if row is not None:
            value = (
                row.get("queue_id")
                if isinstance(row, dict)
                else getattr(row, "queue_id", None)
            )
            if value is not None:
                return value
    return (id_map or {}).get(str(url))


def queue_state_matrix(conn) -> list[dict[str, Any]]:
    """Queue counts by state per source, read straight from capture_queue."""
    try:
        records = conn.execute(
            "SELECT source, state, COUNT(*) FROM capture_queue GROUP BY 1, 2 "
            "ORDER BY 1, 2"
        ).fetchall()
    except Exception:
        return []
    matrix: dict[str, dict[str, Any]] = {}
    states: list[str] = []
    for source, state, count in records:
        row = matrix.setdefault(str(source), {"source": str(source)})
        if str(state) not in states:
            states.append(str(state))
        row[str(state)] = int(count)
        row["total"] = int(row.get("total", 0)) + int(count)
    for row in matrix.values():
        for state in states:
            row.setdefault(state, 0)
    return [matrix[key] for key in sorted(matrix)]


def classify_outcome(outcome: Any) -> str:
    """Map an ingest outcome onto ingested, unchanged, blocked or failed."""
    text = str(outcome or "").strip().lower()
    if text in INGESTED_OUTCOMES:
        return "ingested"
    if text in UNCHANGED_OUTCOMES:
        return "unchanged"
    if text in BLOCKED_OUTCOMES:
        return "blocked"
    for marker in ("challenge", "block", "captcha", "403"):
        if marker in text:
            return "blocked"
    if "unchanged" in text or "not_modified" in text:
        return "unchanged"
    if not text:
        return "failed"
    return "ingested" if text.startswith(("ingest", "success")) else "failed"


def result_field(result: Any, name: str, default: Any = None) -> Any:
    if isinstance(result, dict):
        return result.get(name, default)
    return getattr(result, name, default)


def mark_queue_row(queue: Any, queue_id: Any, result: Any, state: str) -> str:
    """Close the queue row for one ingested page. Never raises."""
    try:
        if state in ("ingested", "unchanged"):
            queue.complete(
                queue_id,
                content_sha256=result_field(result, "content_sha256"),
                unchanged=(state == "unchanged"),
            )
            return f"queue row {queue_id} completed"
        outcome = str(result_field(result, "outcome") or state)
        message = str(result_field(result, "message") or "").split(". ")[0].strip()
        reason = f"{outcome}: {message}" if message else outcome
        if len(reason) > 160:
            reason = reason[:157] + "..."
        queue.fail(queue_id, reason, blocked=(state == "blocked"))
        return f"queue row {queue_id} failed ({reason})"
    except Exception as err:
        return f"queue row {queue_id} not updated ({type(err).__name__}: {err})"


def worklist_reason(row: dict[str, Any]) -> str:
    """Explain why this target is on the worklist and what to do with it."""
    given = row.get("reason") or row.get("why")
    if given:
        return str(given)
    kind = str(row.get("url_kind") or row.get("kind") or "").lower()
    if kind == "hub":
        return (
            "hub page: save it, then run 'fmi hitl-discover' on the saved file "
            "to enqueue the item URLs it already shows"
        )
    if kind == "item":
        return (
            "item page: save it, then run 'fmi hitl-ingest' to parse it into a "
            "listing observation"
        )
    return "save it, then run 'fmi hitl-ingest' on the saved file"


def echo_worklist(rows: Iterable[dict[str, Any]], inbox: Path = DEFAULT_INBOX) -> int:
    """Print the human worklist: what to open, in order, and why."""
    count = 0
    for index, row in enumerate(rows, start=1):
        count = index
        url = row.get("url", "(no url)")
        kind = row.get("url_kind") or row.get("kind") or "unknown"
        priority = row.get("priority", 0.0)
        entity = row.get("entity_hint") or row.get("entity") or "-"
        typer.echo(f"{index}. {url}")
        typer.echo(f"   kind {kind}  priority {priority}  entity {entity}")
        last_success = row.get("last_success_at")
        if last_success:
            typer.echo(f"   last captured {last_success}")
        typer.echo(f"   why: {worklist_reason(row)}")
    if count == 0:
        typer.echo("(queue is empty for this filter)")
        typer.echo("Seed it with 'fmi queue-seed-grailed --designer <slug>'.")
        return 0
    typer.echo("")
    typer.echo("Do this, in this order:")
    typer.echo("  1. Open each URL above in your own normal, logged-in browser.")
    typer.echo(f"  2. Save each page as HTML into {inbox}/ (Save As, Web Page Complete).")
    typer.echo(f"  3. Run: fmi hitl-ingest --path {inbox}")
    typer.echo(NO_FETCH_NOTE)
    return count


@app.command("queue-add")
def queue_add(
    source: str = typer.Option(
        ..., "--source", help="Source name from the adapter registry, e.g. Grailed."
    ),
    url: Optional[List[str]] = typer.Option(
        None, "--url", help="URL to enqueue; repeat the option for several."
    ),
    file: Optional[Path] = typer.Option(
        None, "--file", help="Text file with one URL per line; '#' lines are ignored."
    ),
    kind: str = typer.Option(
        "item", "--kind", help="URL kind: 'hub' for a grid page, 'item' for one listing."
    ),
    entity: Optional[str] = typer.Option(
        None, "--entity", help="Entity hint stored with the row, e.g. a designer slug."
    ),
    priority: float = typer.Option(
        0.0, "--priority", help="Higher priority is offered to the operator first."
    ),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Add URLs to the fetch queue. Queues work only; fetches nothing."""
    kind_value = kind.strip().lower()
    if kind_value not in URL_KINDS:
        raise typer.BadParameter(f"--kind must be one of {', '.join(URL_KINDS)}")
    urls = list(url or [])
    if file is not None:
        if not file.exists():
            typer.echo(f"no such file: {file}")
            raise typer.Exit(code=1)
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            candidate = line.strip()
            if candidate and not candidate.startswith("#"):
                urls.append(candidate)
    if not urls:
        typer.echo("nothing to enqueue: pass --url (repeatable) or --file")
        raise typer.Exit(code=1)

    queue_module = load_optional(QUEUE_MODULE)
    conn = open_db(path)
    try:
        with step("queue-add"):
            queue = queue_module.FetchQueue(conn)
            for target in urls:
                queue.enqueue(
                    source,
                    target,
                    kind_value,
                    entity_hint=entity,
                    priority=priority,
                )
                typer.echo(f"queued {kind_value} {target}")
        typer.echo(
            f"enqueued {len(urls)} url(s) for {source} "
            f"(kind={kind_value}, priority={priority})"
        )
    finally:
        conn.close()


@app.command("queue-seed-grailed")
def queue_seed_grailed(
    designer: Optional[List[str]] = typer.Option(
        None, "--designer", help="Grailed designer slug, e.g. rick-owens; repeatable."
    ),
    priority: float = typer.Option(
        HUB_PRIORITY, "--priority", help="Hub priority; hubs run before items."
    ),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Seed Grailed designer HUB pages only, at high priority.

    Item URLs are deliberately not generated here. A listing URL enters the
    queue only after it appeared on a hub page the operator actually
    captured, read back by 'fmi hitl-discover'. That keeps discovery to
    links the site itself rendered, with no guessed IDs and no calls to
    Grailed's internal search API.
    """
    slugs = [slug.strip().strip("/") for slug in (designer or []) if slug.strip()]
    if not slugs:
        typer.echo("nothing to seed: pass --designer <slug> (repeatable)")
        raise typer.Exit(code=1)

    queue_module = load_optional(QUEUE_MODULE)
    conn = open_db(path)
    try:
        with step("queue-seed-grailed"):
            queue = queue_module.FetchQueue(conn)
            for slug in slugs:
                hub_url = GRAILED_HUB_TEMPLATE.format(slug=slug)
                queue.enqueue(
                    "Grailed",
                    hub_url,
                    "hub",
                    entity_hint=slug,
                    priority=priority,
                )
                typer.echo(f"queued hub {hub_url}")
        typer.echo(f"seeded {len(slugs)} Grailed hub page(s) at priority {priority}")
        typer.echo(
            "Next: capture each hub in your browser, then run "
            "'fmi hitl-discover --path <saved-hub.html>' to enqueue its items."
        )
    finally:
        conn.close()


@app.command("queue-next")
def queue_next(
    source: Optional[str] = typer.Option(None, "--source", help="Limit to one source."),
    limit: int = typer.Option(10, "--limit", help="How many targets to list."),
    claim: bool = typer.Option(
        False,
        "--claim/--no-claim",
        help="Also mark the listed rows claimed so a second run skips them.",
    ),
    inbox: Path = typer.Option(
        DEFAULT_INBOX, "--inbox", help="Folder the saved pages should land in."
    ),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Print the human worklist: what to open in your browser, in order, why."""
    conn = open_db(path)
    try:
        rows: list[dict[str, Any]] = []
        queue = None
        try:
            queue_module = importlib.import_module(QUEUE_MODULE)
            queue = queue_module.FetchQueue(conn)
        except Exception:
            queue = None

        if claim:
            if queue is None:
                load_optional(QUEUE_MODULE)
            with step("queue-next"):
                rows = [row_of(item) for item in queue.claim(source=source, limit=limit)]
            typer.echo(
                f"claimed {len(rows)} row(s); they stay in flight until ingested"
            )
        else:
            with step("queue-next"):
                rows = worklist_rows(conn, source=source, limit=limit)
            if not rows and queue is None:
                # No planner surface at all: say why instead of reporting an
                # empty queue that was never actually read.
                load_optional(QUEUE_MODULE)
        label = source or "all sources"
        typer.echo(f"next {len(rows)} target(s) for {label}:")
        echo_worklist(rows, inbox=inbox)
    finally:
        conn.close()


@app.command("queue-stats")
def queue_stats(
    source: Optional[str] = typer.Option(
        None, "--source", help="Also check this source's circuit breaker."
    ),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Show queue counts by state per source, and any open circuit breaker."""
    queue_module = load_optional(QUEUE_MODULE)
    conn = open_db(path)
    try:
        with step("queue-stats"):
            queue = queue_module.FetchQueue(conn)
            stats = queue.stats()
        typer.echo("totals by state:")
        echo_table(stats, max_rows=100)
        per_source = queue_state_matrix(conn)
        if per_source:
            typer.echo("")
            typer.echo("by source:")
            echo_table(per_source, max_rows=100)

        sources = [str(row["source"]) for row in per_source] or stats_sources(stats)
        if source and source not in sources:
            sources.append(source)
        if not sources:
            typer.echo("")
            typer.echo("circuit breakers: no sources in the queue yet")
            return
        open_set: set[str] = set()
        open_circuits = getattr(queue, "open_circuits", None)
        if callable(open_circuits):
            try:
                open_set = {str(name) for name in open_circuits()}
            except Exception:
                open_set = set()
        typer.echo("")
        typer.echo("circuit breakers:")
        for name in sources:
            if name in open_set:
                typer.echo(f"  {name}: OPEN (stop capturing this source for now)")
                continue
            try:
                is_open = bool(queue.circuit_open(name))
            except Exception as err:
                typer.echo(f"  {name}: unknown ({type(err).__name__}: {err})")
                continue
            state = "OPEN (stop capturing this source for now)" if is_open else "closed"
            typer.echo(f"  {name}: {state}")
    finally:
        conn.close()


def stats_sources(stats: Any) -> list[str]:
    """Pull source names out of whatever shape stats() returned."""
    if not isinstance(stats, dict):
        return []
    for key in ("by_source", "sources", "per_source"):
        inner = stats.get(key)
        if isinstance(inner, dict):
            return sorted(str(name) for name in inner)
    nested = {str(key) for key, value in stats.items() if isinstance(value, dict)}
    if not nested:
        return []
    try:
        from fmi.capture.adapters import ADAPTERS

        known = nested & set(ADAPTERS)
        if known:
            return sorted(known)
    except Exception:
        pass
    return sorted(nested)


@app.command("queue-requeue-due")
def queue_requeue_due(
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Promote captured rows whose refresh time has arrived back to pending."""
    queue_module = load_optional(QUEUE_MODULE)
    conn = open_db(path)
    try:
        with step("queue-requeue-due"):
            queue = queue_module.FetchQueue(conn)
            promoted = queue.requeue_due()
        typer.echo(f"{promoted} row(s) are due again and back on the worklist")
    finally:
        conn.close()


@app.command("queue-unblock")
def queue_unblock(
    reason: str = typer.Option(
        ..., "--reason", help="Why this route is being reopened; recorded on the row."
    ),
    url: Optional[str] = typer.Option(None, "--url", help="Blocked URL to reopen."),
    queue_id: Optional[str] = typer.Option(
        None, "--queue-id", help="Queue id to reopen, if you have it."
    ),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Reopen one blocked route. Deliberately a human decision, never automatic.

    A challenge or 403 stops that route. Nothing in this system reopens it on
    its own, and reopening changes nothing about how the page is fetched: the
    operator still opens it in their own browser. This command only records
    that a human judged the situation changed, with their stated reason.
    """
    if not url and not queue_id:
        typer.echo("pass --url or --queue-id to say which route to reopen")
        raise typer.Exit(code=1)
    queue_module = load_optional(QUEUE_MODULE)
    conn = open_db(path)
    try:
        with step("queue-unblock"):
            queue = queue_module.FetchQueue(conn)
            target = queue_id or queue_row_id(queue, str(url))
            if target is None:
                typer.echo(f"no queue row for {url}")
                raise typer.Exit(code=1)
            queue.unblock(target, reason)
        typer.echo(f"reopened queue row {target}: {reason}")
        typer.echo(
            "Capture it in your own browser as usual; nothing here retried it."
        )
    finally:
        conn.close()


@app.command("hitl-ingest")
def hitl_ingest(
    path: Path = typer.Option(
        ..., "--path", help="Saved HTML file, or a directory of saved pages."
    ),
    url: Optional[str] = typer.Option(
        None, "--url", help="Source URL of the page (single file; recorded as observed)."
    ),
    profile: Optional[str] = typer.Option(
        None, "--profile", help="Browser profile name you captured with."
    ),
    authenticated: Optional[bool] = typer.Option(
        None,
        "--authenticated/--no-authenticated",
        help="Whether you were logged in; omit to keep any sidecar value.",
    ),
    pattern: str = typer.Option(
        "*.html", "--pattern", help="Glob used when --path is a directory."
    ),
    source: Optional[str] = typer.Option(
        None, "--source", help="Force an adapter source; omit to infer from the URL."
    ),
    strict: bool = typer.Option(
        False, "--strict/--no-strict", help="Exit 1 if any page did not ingest."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Ingest pages your own browser saved, and close their queue rows."""
    if not path.exists():
        typer.echo(f"no such path: {path}")
        typer.echo(
            "Save the page from your browser first (Save As, Web Page Complete), "
            f"then point --path at the file or at {DEFAULT_INBOX}/."
        )
        raise typer.Exit(code=1)

    hitl = load_optional(HITL_MODULE)
    conn = open_db(db)
    try:
        extra: dict[str, Any] = {}
        if authenticated is not None:
            extra["authenticated"] = authenticated
        if profile:
            extra["profile_name"] = profile
        if source:
            extra["source"] = source

        with step("hitl-ingest"):
            if path.is_dir():
                results = list(
                    hitl.ingest_directory(conn, path, pattern=pattern, **extra)
                )
                paths = sorted(p for p in path.glob(pattern))
            else:
                results = [hitl.ingest_html_file(conn, path, url=url, **extra)]
                paths = [path]

        if not results:
            typer.echo(f"no files matching {pattern} in {path}")
            return

        queue = None
        try:
            queue_module = importlib.import_module(QUEUE_MODULE)
            queue = queue_module.FetchQueue(conn)
        except Exception as err:
            typer.echo(f"note: queue rows were not closed ({type(err).__name__}: {err})")
        id_map = queue_id_map(conn, source=source) if queue is not None else {}

        tally: dict[str, int] = {}
        blocked_seen = False
        for index, result in enumerate(results):
            outcome = result_field(result, "outcome")
            state = classify_outcome(outcome)
            tally[state] = tally.get(state, 0) + 1
            page_url = result_field(result, "url")
            if not page_url and len(results) == 1:
                page_url = url
            if not page_url:
                page_url = str(paths[index]) if index < len(paths) else "(unknown page)"
            typer.echo(f"{page_url}")
            typer.echo(
                f"   outcome {outcome} ({state})"
                f"  listing {result_field(result, 'listing_id') or '-'}"
                f"  sha256 {str(result_field(result, 'content_sha256') or '-')[:12]}"
            )
            message = result_field(result, "message")
            if message:
                typer.echo(f"   {message}")
            if state == "blocked":
                blocked_seen = True
                typer.echo(f"   {STOP_ROUTE_NOTE}")
            queue_id = (
                queue_row_id(queue, str(page_url), id_map) if queue is not None else None
            )
            if queue is not None and queue_id is not None:
                typer.echo(f"   {mark_queue_row(queue, queue_id, result, state)}")

        summary = "  ".join(f"{name}={count}" for name, count in sorted(tally.items()))
        typer.echo("")
        typer.echo(f"{len(results)} page(s): {summary}")
        if blocked_seen:
            typer.echo(STOP_ROUTE_NOTE)
        failures = tally.get("failed", 0) + tally.get("blocked", 0)
        if strict and failures:
            raise typer.Exit(code=1)
    finally:
        conn.close()


@app.command("hitl-discover")
def hitl_discover(
    path: Path = typer.Option(
        ..., "--path", help="Saved HUB page HTML (a Grailed designer or browse page)."
    ),
    source: str = typer.Option("Grailed", "--source", help="Adapter source of the hub."),
    entity: Optional[str] = typer.Option(
        None, "--entity", help="Entity hint to store on the discovered rows."
    ),
    priority: float = typer.Option(
        DISCOVERED_ITEM_PRIORITY, "--priority", help="Priority for discovered items."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Enqueue the item URLs a captured hub page already showed.

    Reads only anchors present in the saved HTML, which is exactly what the
    operator's browser rendered. It issues no request of its own and never
    touches a site's internal search API.
    """
    if not path.is_file():
        typer.echo(f"no such file: {path}")
        raise typer.Exit(code=1)

    with step("hitl-discover"):
        from fmi.capture.adapters import ADAPTERS

        adapter_cls = ADAPTERS.get(source)
    if adapter_cls is None:
        typer.echo(f"unknown source {source!r}")
        typer.echo(f"known sources: {', '.join(sorted(ADAPTERS))}")
        raise typer.Exit(code=1)
    discover = getattr(adapter_cls, "discover_listing_urls", None)
    if discover is None:
        typer.echo(f"{source} has no hub discovery, so its item URLs cannot be read")
        typer.echo(
            "Use 'fmi queue-add --kind item --url ...' with the listing URLs you "
            "can see on the saved page instead."
        )
        raise typer.Exit(code=1)

    html = path.read_text(encoding="utf-8", errors="replace")
    with step("hitl-discover"):
        urls = list(discover(html))
    typer.echo(f"discovered {len(urls)} item url(s) in {path.name}")
    if not urls:
        typer.echo(
            "Nothing found. Save the hub page after its grid has rendered "
            "(scroll it first), using Save As, Web Page Complete."
        )
        return

    queue_module = load_optional(QUEUE_MODULE)
    conn = open_db(db)
    try:
        known = queue_known_urls(conn)
        fresh = [target for target in urls if target not in known]
        with step("hitl-discover"):
            queue = queue_module.FetchQueue(conn)
            for target in fresh:
                queue.enqueue(
                    source,
                    target,
                    "item",
                    entity_hint=entity,
                    priority=priority,
                )
        typer.echo(
            f"enqueued {len(fresh)} new item url(s); "
            f"{len(urls) - len(fresh)} were already queued"
        )
        typer.echo("Next: 'fmi queue-next' for the updated worklist.")
    finally:
        conn.close()


@app.command("clusters-build")
def clusters_build(
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Point-in-time date, YYYY-MM-DD; defaults to today."
    ),
    min_members: int = typer.Option(
        2, "--min-members", help="Smallest cluster size kept."
    ),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Assign entity clusters as of a date."""
    assign_clusters = load_attr(CLUSTERS_MODULE, "assign_clusters")
    as_of_date = parse_as_of(as_of)
    conn = open_db(path)
    try:
        with step("clusters-build"):
            written = assign_clusters(conn, as_of=as_of_date, min_members=min_members)
        typer.echo(
            f"assigned {written} cluster membership(s) as of {as_of_date} "
            f"(min members {min_members})"
        )
    finally:
        conn.close()


@app.command("pricing-tiers")
def pricing_tiers(
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Point-in-time date, YYYY-MM-DD; defaults to today."
    ),
    limit: int = typer.Option(25, "--limit", help="Rows to print."),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Print the price tiers as of a date."""
    price_tiers_fn = load_attr(PRICING_MODULE, "price_tiers")
    as_of_date = parse_as_of(as_of)
    conn = open_db(path)
    try:
        with step("pricing-tiers"):
            result = price_tiers_fn(conn, as_of_date)
        typer.echo(f"price tiers as of {as_of_date}:")
        count = echo_table(result, max_rows=limit)
        typer.echo(f"{count} tier row(s)")
        echo_tier_coverage(conn, as_of_date)
    finally:
        conn.close()


def echo_tier_coverage(conn: Any, as_of_date: date) -> None:
    """Say how many priced listings the tier grouping could not place.

    A tier is category relative (a cohort is premium against comparable
    garments, not against the whole market), so a listing whose category
    is unknown is excluded rather than filed under a guessed category.
    Grid-card captures in particular carry no category, so a small tier
    table over a large corpus is expected rather than wrong. Reporting the
    excluded count keeps the printed table from reading as the whole
    market when most of it was never eligible.
    """
    try:
        missing, total = conn.execute(
            "SELECT count(*) FILTER (WHERE l.category IS NULL), count(*) "
            "FROM listing_snapshots AS s "
            "JOIN resale_listings AS l "
            "  ON l.source = s.source AND l.listing_id = s.listing_id "
            "WHERE s.observed_at <= CAST(? AS TIMESTAMPTZ) "
            "  AND s.status = 'active' AND s.asking_price IS NOT NULL",
            [f"{as_of_date} 23:59:59+00:00"],
        ).fetchone()
    except Exception:
        return
    if not missing:
        return
    typer.echo(
        f"note: {missing} of {total} priced listing(s) have no category, so they "
        "are not placed in a tier. Tiers are category relative and a category "
        "is never guessed. Grid-card captures carry no category; ingest the "
        "item page to fill it in."
    )


@app.command("pricing-migration")
def pricing_migration(
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Point-in-time date, YYYY-MM-DD; defaults to today."
    ),
    lookback_days: int = typer.Option(
        90, "--lookback-days", help="Window compared against as-of."
    ),
    limit: int = typer.Option(25, "--limit", help="Rows to print."),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Print which entities moved between price tiers over a window."""
    tier_migration = load_attr(PRICING_MODULE, "tier_migration")
    as_of_date = parse_as_of(as_of)
    conn = open_db(path)
    try:
        with step("pricing-migration"):
            result = tier_migration(conn, as_of_date, lookback_days=lookback_days)
        typer.echo(
            f"tier migration as of {as_of_date} over the last {lookback_days} day(s):"
        )
        count = echo_table(result, max_rows=limit)
        typer.echo(f"{count} migration row(s)")
    finally:
        conn.close()


@app.command("pricing-archive")
def pricing_archive(
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="Point-in-time date, YYYY-MM-DD; defaults to today."
    ),
    archive_before_year: int = typer.Option(
        2010, "--archive-before-year", help="Production year that counts as archive."
    ),
    limit: int = typer.Option(25, "--limit", help="Rows to print."),
    path: Optional[Path] = typer.Option(
        None, "--path", "--db", help="DuckDB file; defaults to the configured path."
    ),
) -> None:
    """Print the archive premium: older production against current pricing."""
    archive_premium = load_attr(PRICING_MODULE, "archive_premium")
    as_of_date = parse_as_of(as_of)
    conn = open_db(path)
    try:
        with step("pricing-archive"):
            result = archive_premium(
                conn, as_of_date, archive_before_year=archive_before_year
            )
        typer.echo(
            f"archive premium as of {as_of_date} "
            f"(archive means before {archive_before_year}):"
        )
        count = echo_table(result, max_rows=limit)
        typer.echo(f"{count} archive row(s)")
    finally:
        conn.close()


@app.command("hitl-session")
def hitl_session_command(
    limit: int = typer.Option(10, "--limit", help="Targets to offer per pass."),
    inbox: Path = typer.Option(
        DEFAULT_INBOX, "--inbox", help="Folder watched for saved pages."
    ),
    source: Optional[str] = typer.Option(None, "--source", help="Limit to one source."),
    once: bool = typer.Option(
        True, "--once/--watch", help="One pass (default) or keep watching the inbox."
    ),
) -> None:
    """Run the guided session in scripts/hitl_session.py."""
    script = REPO_ROOT / "scripts" / "hitl_session.py"
    if not script.is_file():
        typer.echo(f"missing script: {script}")
        raise typer.Exit(code=1)
    args = [
        sys.executable,
        str(script),
        "--limit",
        str(limit),
        "--inbox",
        str(inbox),
    ]
    if source:
        args += ["--source", source]
    args.append("--once" if once else "--watch")
    result = subprocess.run(args)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)


def _run_script(name: str) -> None:
    script = REPO_ROOT / "scripts" / name
    result = subprocess.run([sys.executable, str(script)])
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)


@app.command("grailed-harvest")
def grailed_harvest(
    index: str = typer.Option(
        "listings_active",
        "--index",
        help="Index to harvest: 'listings_active' or 'listings_sold'.",
    ),
    incremental: bool = typer.Option(
        True,
        "--incremental/--full",
        help="Incremental harvest (since last watermark) or full backfill.",
    ),
    single_partition: bool = typer.Option(
        False,
        "--single-partition",
        help="Process only the first partition (for testing).",
    ),
    manifest_path: Optional[Path] = typer.Option(
        None,
        "--manifest-path",
        help="Path to partition manifest JSON file.",
    ),
    raw_dir: Optional[Path] = typer.Option(
        None,
        "--raw-dir", 
        help="Directory for raw Parquet output.",
    ),
    db_path: Optional[Path] = typer.Option(
        None,
        "--db-path",
        help="Path to DuckDB database.",
    ),
) -> None:
    """Run the Grailed Algolia harvest (incremental or full backfill)."""
    from fmi.config import settings
    from fmi.orchestration.prefect_flows import (
        grailed_daily_incremental,
        grailed_full_backfill,
    )
    
    # Resolve default paths
    if manifest_path is None:
        manifest_path = settings.data_dir / "manifests" / "grailed" / "partitions.json"
    if raw_dir is None:
        raw_dir = settings.data_dir / "raw" / "grailed"
    if db_path is None:
        db_path = settings.duckdb_path
    
    # Create necessary directories
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    
    typer.echo(f"Starting Grailed {index} harvest ({'incremental' if incremental else 'full backfill'})")
    typer.echo(f"  Manifest: {manifest_path}")
    typer.echo(f"  Raw data: {raw_dir}")
    typer.echo(f"  Database: {db_path}")
    
    try:
        if incremental:
            result = grailed_daily_incremental(
                index=index,
                manifest_path=manifest_path,
                raw_dir=raw_dir,
                db_path=db_path,
                single_partition=single_partition,
            )
        else:
            result = grailed_full_backfill(
                index=index,
                manifest_path=manifest_path,
                raw_dir=raw_dir,
                db_path=db_path,
                single_partition=single_partition,
            )
        
        typer.echo("✓ Harvest completed successfully")
        typer.echo(f"  Run ID: {result['run_id']}")
        typer.echo(f"  Raw observations: {result['merge_counts'].get('raw_observations', 0)}")
        typer.echo(f"  Listings updated: {result['merge_counts'].get('resale_listings', 0)}")
        typer.echo(f"  Snapshots added: {result['merge_counts'].get('listing_snapshots', 0)}")
        if 'watermark' in result and result['watermark']:
            typer.echo(f"  Watermark advanced to: {result['watermark'].isoformat()}")
        
    except Exception as e:
        typer.echo(f"✗ Harvest failed: {e}", err=True)
        raise typer.Exit(code=1)


# The guard must stay the LAST statement in this module: under
# `python -m fmi.cli` it runs at its position in the file, so any command
# registered after it would be invisible to exactly the invocation the
# incident runbooks use (grailed-harvest was once defined below a
# mid-file guard and `python -m fmi.cli grailed-harvest` did not exist).
if __name__ == "__main__":
    app()