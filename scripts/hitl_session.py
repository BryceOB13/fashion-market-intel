"""Guided human-in-the-loop capture session (Collection Standard sheet).

Why this script exists: Grailed and Depop do not serve their listing pages
to automated clients, so this system never fetches them automatically. The
capture surface is the operator's own real browser, with the operator
present as an ordinary visitor of the site.

So the division of labor is: this script decides WHAT to open and in WHAT
ORDER, the human's browser produces the page HTML into an inbox folder, and
this script ingests, classifies, stores and analyzes it. It performs no
network request of any kind. It imports no HTTP client, no Playwright, and
it never retries a challenge page: a challenge page ends that
route and is recorded as a failed observation (steps 1, 5 and 12).

Interactive use:

    python scripts/hitl_session.py --watch

Scheduled or cron use (no prompts, one pass, then exit):

    python scripts/hitl_session.py --once --inbox data/inbox --limit 10

Exit code is 0 for a completed session, including one where pages came back
blocked, because a recorded block is a successful observation about the
route. It is 1 only when the session could not run at all.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fmi.cli import (  # noqa: E402  (path bootstrap must run first)
    CLUSTERS_MODULE,
    HITL_MODULE,
    NO_FETCH_NOTE,
    PRICING_MODULE,
    QUEUE_MODULE,
    STOP_ROUTE_NOTE,
    classify_outcome,
    echo_worklist,
    mark_queue_row,
    normalize_rows,
    queue_id_map,
    queue_row_id,
    render_table,
    result_field,
    worklist_rows,
)

# This script never fetches. The only hosts it names are the ones it tells a
# human to open themselves; no host is ever contacted from here.
BLOCKED_NOTE = (
    "Grailed and Depop listing pages are not fetched automatically. This "
    "script never fetches them; you do, in your own browser."
)
DEFAULT_INBOX = Path("data/inbox")
DEFAULT_PATTERN = "*.html"
SIDECAR_SUFFIXES = (".url", ".json", ".txt")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hitl_session.py",
        description=(
            "Guided capture session: print the worklist, ingest the pages you "
            "saved from your own browser, close their queue rows, then run "
            "clusters and a pricing summary. Fetches nothing."
        ),
    )
    parser.add_argument(
        "--inbox",
        type=Path,
        default=DEFAULT_INBOX,
        help=f"Folder watched for saved pages (default {DEFAULT_INBOX}).",
    )
    parser.add_argument(
        "--pattern",
        default=DEFAULT_PATTERN,
        help=f"Glob for saved pages (default {DEFAULT_PATTERN}).",
    )
    parser.add_argument(
        "--limit", type=int, default=10, help="Targets to offer per pass."
    )
    parser.add_argument("--source", default=None, help="Limit the worklist to one source.")
    parser.add_argument("--db", type=Path, default=None, help="DuckDB file to use.")
    parser.add_argument(
        "--profile",
        default=None,
        help="Browser profile name you captured with, recorded on the run.",
    )
    parser.add_argument(
        "--authenticated",
        action="store_true",
        help="Record that you were signed in to the site while capturing.",
    )
    parser.add_argument(
        "--once",
        dest="once",
        action="store_true",
        default=True,
        help="One pass, no prompts (default; safe for cron).",
    )
    parser.add_argument(
        "--watch",
        dest="once",
        action="store_false",
        help="Keep going: ingest, reprint the worklist, wait, repeat.",
    )
    parser.add_argument(
        "--passes",
        type=int,
        default=5,
        help="Maximum passes in --watch mode (default 5).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="Seconds between inbox polls in --watch mode without a terminal.",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Analytics date, YYYY-MM-DD (default today).",
    )
    parser.add_argument(
        "--keep-files",
        action="store_true",
        help="Leave ingested pages in the inbox instead of archiving them.",
    )
    parser.add_argument(
        "--no-analytics",
        dest="analytics",
        action="store_false",
        default=True,
        help="Skip the closing clusters and pricing summary.",
    )
    return parser


def try_import(module_name: str) -> Any:
    """Import an optional module, printing one actionable line if absent."""
    try:
        __import__(module_name)
    except ImportError as err:
        print(f"  {module_name} is not available ({err}); that step is skipped.")
        return None
    return sys.modules[module_name]


def parse_as_of(value: Optional[str]) -> date:
    if not value:
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError:
        print(f"  --as-of {value!r} is not YYYY-MM-DD; using today instead.")
        return date.today()


def open_db(path: Optional[Path]):
    from fmi.config import settings
    from fmi.db.connection import connect

    return connect(path or settings.duckdb_path, apply_schema=True)


def show_worklist(conn, source: Optional[str], limit: int, inbox: Path) -> int:
    """Print what to open next, in order, and why. Read-only, claims nothing."""
    try:
        rows = worklist_rows(conn, source=source, limit=limit)
    except Exception as err:
        print(f"  worklist unavailable ({type(err).__name__}: {err})")
        return 0
    if not rows and try_import(QUEUE_MODULE) is None:
        print("  Without the fetch queue there is no worklist to show.")
        return 0
    label = source or "all sources"
    print(f"Next {len(rows)} target(s) for {label}:")
    return echo_worklist(rows, inbox=inbox)


def saved_pages(inbox: Path, pattern: str) -> list[Path]:
    if not inbox.is_dir():
        return []
    return sorted(path for path in inbox.glob(pattern) if path.is_file())


def archive_file(path: Path, archive_root: Path) -> None:
    """Move an ingested page and its sidecars out of the inbox."""
    archive_root.mkdir(parents=True, exist_ok=True)
    for candidate in [path] + [path.with_suffix(sfx) for sfx in SIDECAR_SUFFIXES]:
        if candidate.exists() and candidate.is_file():
            target = archive_root / candidate.name
            if target.exists():
                stamp = datetime.now(timezone.utc).strftime("%H%M%S")
                target = archive_root / f"{candidate.stem}.{stamp}{candidate.suffix}"
            shutil.move(str(candidate), str(target))


def ingest_inbox(conn, args: argparse.Namespace) -> dict[str, int]:
    """Ingest everything currently in the inbox and close its queue rows."""
    tally: dict[str, int] = {}
    hitl = try_import(HITL_MODULE)
    if hitl is None:
        return tally
    pages = saved_pages(args.inbox, args.pattern)
    if not pages:
        print(f"  nothing to ingest: no {args.pattern} files in {args.inbox}")
        return tally

    extra: dict[str, Any] = {}
    if args.authenticated:
        extra["authenticated"] = True
    if args.profile:
        extra["profile_name"] = args.profile
    if args.source:
        extra["source"] = args.source

    queue = None
    queue_module = try_import(QUEUE_MODULE)
    if queue_module is not None:
        try:
            queue = queue_module.FetchQueue(conn)
        except Exception as err:
            print(f"  queue not updated this pass ({type(err).__name__}: {err})")
    id_map = queue_id_map(conn, source=args.source) if queue is not None else {}

    archive_root = args.inbox / "processed" / date.today().isoformat()
    for path in pages:
        try:
            result = hitl.ingest_html_file(conn, path, **extra)
        except Exception as err:
            print(f"  {path.name}: ingest failed ({type(err).__name__}: {err})")
            tally["failed"] = tally.get("failed", 0) + 1
            continue
        outcome = result_field(result, "outcome")
        state = classify_outcome(outcome)
        tally[state] = tally.get(state, 0) + 1
        url = result_field(result, "url") or path.name
        print(f"  {path.name}: {outcome} ({state})  {url}")
        message = result_field(result, "message")
        if message:
            print(f"      {message}")
        if state == "blocked":
            print(f"      {STOP_ROUTE_NOTE}")
        queue_id = queue_row_id(queue, str(url), id_map) if queue is not None else None
        if queue is not None and queue_id is not None:
            print(f"      {mark_queue_row(queue, queue_id, result, state)}")
        # An ingested, unchanged or blocked page is finished with: its
        # evidence bundle is already stored, so archiving it keeps the next
        # pass from re-observing the same file. A 'failed' page stays put,
        # because that is usually a missing source URL the operator can fix
        # with a sidecar and then ingest again.
        if not args.keep_files and state in ("ingested", "unchanged", "blocked"):
            try:
                archive_file(path, archive_root)
            except Exception as err:
                print(f"      not archived ({type(err).__name__}: {err})")
    summary = "  ".join(f"{name}={count}" for name, count in sorted(tally.items()))
    print(f"  {len(pages)} page(s) ingested: {summary}")
    return tally


def run_analytics(conn, as_of: date, limit: int = 10) -> None:
    """Close the session with cluster assignment and a pricing summary."""
    clusters = try_import(CLUSTERS_MODULE)
    if clusters is not None:
        try:
            written = clusters.assign_clusters(conn, as_of=as_of)
            print(f"  clusters: {written} membership(s) assigned as of {as_of}")
        except Exception as err:
            print(f"  clusters: skipped ({type(err).__name__}: {err})")

    pricing = try_import(PRICING_MODULE)
    if pricing is None:
        return
    for label, call in (
        ("price tiers", lambda: pricing.price_tiers(conn, as_of)),
        ("tier migration", lambda: pricing.tier_migration(conn, as_of)),
    ):
        try:
            rows = normalize_rows(call())
        except Exception as err:
            print(f"  {label}: skipped ({type(err).__name__}: {err})")
            continue
        print(f"  {label} ({len(rows)} row(s)):")
        for line in render_table(rows, max_rows=limit):
            print(f"    {line}")


def wait_for_operator(inbox: Path, interval: float) -> str:
    """Pause between passes; returns continue, final or stop.

    At a terminal this is a prompt. Without a terminal (a scheduled run
    left in watch mode) it becomes a bounded sleep, so the inbox is polled
    rather than a prompt being written to a log nobody reads. 'final' means
    ingest what is already in the inbox, then finish, so a scheduled watch
    run never discards pages the operator had already saved.
    """
    if not sys.stdin.isatty():
        if interval <= 0:
            return "final"
        print(f"  no terminal attached; polling {inbox} again in {interval:g}s")
        time.sleep(interval)
        return "continue"
    print("")
    try:
        answer = input(
            f"Save the pages into {inbox}/ then press Enter to ingest, or q to finish: "
        )
    except (EOFError, KeyboardInterrupt):
        print("")
        return "stop"
    if answer.strip().lower() in ("q", "quit", "exit", "n", "no"):
        return "stop"
    return "continue"


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.inbox = args.inbox.expanduser()
    try:
        args.inbox.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        print(f"cannot use inbox {args.inbox}: {err}")
        return 1

    as_of = parse_as_of(args.as_of)
    print("=== Human-in-the-loop capture session")
    print(f"    inbox {args.inbox}   worklist limit {args.limit}   as-of {as_of}")
    print(f"    {BLOCKED_NOTE}")
    print(f"    {NO_FETCH_NOTE}")
    print("")

    try:
        conn = open_db(args.db)
    except Exception as err:
        print(f"cannot open the database: {type(err).__name__}: {err}")
        return 1

    try:
        passes = 1 if args.once else max(int(args.passes), 1)
        for number in range(1, passes + 1):
            print(f"--- pass {number} of {passes}: worklist")
            show_worklist(conn, args.source, args.limit, args.inbox)
            decision = "continue"
            if not args.once:
                decision = wait_for_operator(args.inbox, args.interval)
                if decision == "stop":
                    break
            print("")
            print(f"--- pass {number}: ingest {args.inbox}")
            ingest_inbox(conn, args)
            print("")
            if args.once or decision == "final":
                break
        if args.analytics:
            print("--- analytics")
            run_analytics(conn, as_of)
        print("")
        print("--- remaining worklist")
        show_worklist(conn, args.source, args.limit, args.inbox)
    except KeyboardInterrupt:
        print("")
        print("session ended by operator; nothing was left half written.")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
