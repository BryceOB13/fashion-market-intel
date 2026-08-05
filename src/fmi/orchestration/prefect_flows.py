"""Prefect flows for Grailed incremental collection and full backfills."""

from __future__ import annotations

import json
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

# A remote runner loads this file by path out of a fresh clone, where the
# project is not installed and only the script's own directory lands on
# sys.path -- so `import fmi` fails before any of the imports below run.
# PYTHONPATH is not a dependable fix there: it is read at interpreter
# startup, and the runner's interpreter is already up by the time the
# deployment's environment applies. Deriving src/ from this file's own
# location works regardless of cwd, environment, or who launched it.
# conftest.py does the same thing for the same underlying reason.
_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from fmi.capture.apis import AccessBlockedError
from fmi.capture.apis.grailed_algolia import (
    AggregateRateLimiter,
    CredentialResolver,
    GrailedAlgoliaClient,
)
from fmi.capture.apis.partition_planner import (
    GrailedPartitionPlanner,
    Partition,
    load_manifest,
    save_manifest,
)
from fmi.capture.fallback.grailed_browser import BrowserFallbackCollector
from fmi.capture.ingestion.grailed.merger import merge_incremental
from fmi.capture.ingestion.grailed.validator import validate_run
from fmi.capture.ingestion.grailed.writer import write_partition
from fmi.config import settings
from fmi.db.connection import connect

try:
    from prefect import flow, get_run_logger, task

    PREFECT_AVAILABLE = True
except ImportError:  # Importable in the core installation without orchestration extras.
    PREFECT_AVAILABLE = False

    def _identity_decorator(fn=None, **_kwargs):
        if fn is not None:
            return fn
        return lambda decorated: decorated

    flow = _identity_decorator
    task = _identity_decorator

    def get_run_logger():
        return logging.getLogger(__name__)


GRAILED_DAILY_CRON = "0 6 * * *"
DEFAULT_MANIFEST = settings.data_dir / "manifests" / "grailed" / "partitions.json"
# Partitions are planned at <=900 hits, so one 1000-hit page covers a whole
# partition where 48-hit pages needed 21 requests. Verified on real residual
# partitions by the only test that means anything: len(unique_ids) == nbHits,
# 6/6 exact.
#
# A page size does NOT change what is retrievable. Algolia caps pagination at
# PAGINATION_CEILING results per filter however the pages are sliced, and a
# larger page hides that better: a 20,359-hit filter reports nbPages=1 at
# hits_per_page=1000, so the paging loop exits after one page having silently
# taken 1,000 rows. At 48 it reported 21 pages. Hence the overflow guard below
# -- an oversized partition must fail loudly and be replanned, never be
# recorded as completed while holding truncated data.
DEFAULT_HITS_PER_PAGE = 1000
PAGINATION_CEILING = 1000


class PartitionOverflowError(RuntimeError):
    """A partition holds more rows than the search API will ever page through."""


# Distinctive, greppable marker for degraded-run ERROR lines. External
# alerting matches this literal token (a log drain, or a scheduled
# `prefect flow-run logs ... | grep WATCHDOG:` sweep) instead of parsing
# sentence structure that drifts whenever a message is reworded.
WATCHDOG_TOKEN = "WATCHDOG:"

# Fraction of the planned partitions a run may lose before the day logs a
# WATCHDOG line. Set 2026-08-05 as an alerting default, not a measured
# boundary: a degraded day compounds into the next
# (uncaptured rows push later partitions past the pagination ceiling), so a
# fifth of the plan lost warrants a human look before the compounding starts.
WATCHDOG_FAILURE_RATIO = 0.20

# Two missed daily runs. One miss can be a transient (worker restart, a
# Prefect Cloud hiccup); two consecutive misses is a stall, and a stale
# watermark is the earliest signal of one, so it is checked at flow start
# rather than left for a downstream consumer to notice.
STALE_WATERMARK_MAX_AGE_HOURS = 48.0


class NothingCapturedError(RuntimeError):
    """A run that planned partitions completed none of them.

    Raised at flow END rather than mid-run, so the bookkeeping that makes
    the failure diagnosable (run manifest, replan of drifted partitions,
    the WATCHDOG log line) has already landed. The raise exists purely to
    move the Prefect flow-run state to Failed: a fully failed day that
    returns a result dict finishes green, and green days are invisible to
    any state-change automation.
    """


DEFAULT_RAW_DIR = settings.data_dir / "raw" / "grailed"


def _combined_filter(*filters: str) -> str:
    present = [value.strip() for value in filters if value and value.strip()]
    if not present:
        return ""
    return " AND ".join(f"({value})" for value in present)


# Secret block name per environment variable. Templating these into
# prefect.yaml's job_variables resolves them at DEPLOY time, which writes the
# literal values into the deployment record -- `prefect deployment inspect`
# then prints the database and proxy passwords in clear text. Loading the
# blocks here instead resolves them per run, so the deployment stores only
# block names and rotating a credential needs no redeploy.
RUNTIME_SECRETS: dict[str, str] = {
    "DATABASE_URL": "fmi-postgres-dsn",
    "R2_ACCESS_KEY_ID": "fmi-r2-access-key-id",
    "R2_SECRET_ACCESS_KEY": "fmi-r2-secret-access-key",
    "R2_ENDPOINT_URL": "fmi-r2-endpoint",
    "R2_BUCKET": "fmi-r2-bucket",
    "FMI_PROXY_URL": "fmi-proxy-url",
    # One entry per configured egress address, so each worker is bound to
    # one address instead of all sharing the same one.
    "FMI_PROXY_LIST": "fmi-proxy-list",
    # Exa bills per request, so the key lives in a block like every other
    # credential and the flows that spend it stay manually triggered. Without
    # this entry a stored key would never reach a Serverless run: the flow
    # would raise MissingCredentialsError with the key sitting right there.
    "EXA_API_KEY": "fmi-exa-api-key",
}


def load_runtime_secrets(mapping: dict[str, str] | None = None) -> list[str]:
    """Populate the environment from Prefect Secret blocks. Returns names set.

    An already-set variable wins, so local runs and tests keep using their own
    environment and never reach for Prefect. A missing block is not fatal: the
    pipeline has working local fallbacks (DuckDB, on-disk artifacts) and should
    degrade to them rather than refuse to start.
    """
    resolved: list[str] = []
    # Opt-in, and deliberately so. Without this gate any local run or test that
    # calls a flow would pull the production blocks from Prefect Cloud -- an
    # authenticated CLI is enough -- silently repointing connect() from a
    # throwaway DuckDB file at the live database. Deployments set the flag in
    # prefect.yaml, where it is not itself a secret.
    if os.environ.get("FMI_LOAD_RUNTIME_SECRETS", "").strip().lower() not in {
        "1",
        "true",
        "yes",
    }:
        return resolved
    try:
        from prefect.blocks.system import Secret
    except ImportError:
        return resolved

    for variable, block_name in (mapping or RUNTIME_SECRETS).items():
        if os.environ.get(variable):
            continue
        try:
            value = Secret.load(block_name).get()
        except Exception as exc:  # noqa: BLE001 - absence is recoverable
            logging.getLogger(__name__).debug(
                "secret block %s unavailable: %s", block_name, exc
            )
            continue
        if value:
            os.environ[variable] = str(value)
            resolved.append(variable)
    # The proxy is the one value two variables share; httpx reads HTTPS_PROXY
    # from the environment while the Grailed client reads FMI_PROXY_URL.
    proxy = os.environ.get("FMI_PROXY_URL")
    if proxy and not os.environ.get("HTTPS_PROXY"):
        os.environ["HTTPS_PROXY"] = proxy
    return resolved


def _hit_time(hit: dict, index: str) -> datetime | None:
    from fmi.capture.ingestion.grailed.normalize import normalize_hit

    return normalize_hit(hit, index).get("observed_at")


def _fallback_hub_url(partition: Partition) -> str:
    query = urlencode({"filters": partition.filter_string}) if partition.filter_string else ""
    return f"https://www.grailed.com/shop?{query}" if query else "https://www.grailed.com/shop"


def _run_manifest_path(run_id: str) -> Path:
    return settings.data_dir / "manifests" / "grailed" / "runs" / f"{run_id}.json"


def _run_parquet_glob(base_dir: str | Path, run_id: str) -> str:
    return str(
        Path(base_dir)
        / "index=*"
        / "scrape_date=*"
        / f"run_id={run_id}"
        / "*.parquet"
    )


def proxy_pool() -> list[str | None]:
    """Proxies to spread fetches across, widest configuration first.

    FMI_PROXY_LIST is a comma-separated list of dedicated egress IPs;
    FMI_PROXY_URL is the single-proxy fallback. A pool of [None] means direct
    egress, which is correct for local runs and tests.
    """
    listed = [
        entry.strip()
        for entry in os.environ.get("FMI_PROXY_LIST", "").split(",")
        if entry.strip()
    ]
    if listed:
        return list(listed)
    single = (os.environ.get("FMI_PROXY_URL") or "").strip()
    return [single] if single else [None]


def per_task_delay(concurrency: int, aggregate_rps: float = 6.0) -> float:
    """Per-task throttle that holds the WHOLE run to aggregate_rps.

    A throttle is per client, so N workers each pausing 0.5s issue 2N req/s,
    not 2. Scaling the delay by the worker count is what keeps the aggregate
    honest: 6 workers at 6 req/s total pause 1.0s each, not 0.5s.
    """
    workers = max(1, int(concurrency))
    if aggregate_rps <= 0:
        return 0.0
    return workers / float(aggregate_rps)


@task
def discover_credentials() -> CredentialResolver:
    resolver = CredentialResolver()
    resolver.fetch_config()
    return resolver


@task
def plan_partitions(
    resolver: CredentialResolver,
    manifest_path: str | Path = DEFAULT_MANIFEST,
    *,
    index: str = "listings_active",
    base_filter: str = "",
) -> list[Partition]:
    client = GrailedAlgoliaClient(resolver, index=index)
    try:
        # allow_truncation: a single price point can hold more rows than
        # the API will ever page (observed 2026-08-05: 2,132 active
        # listings at $3), and no price split can divide one price. The
        # planner records such a partition with status="truncated" so
        # completeness checks read the shortfall honestly; refusing to
        # plan at all would trade a visible 1,132-row gap in one junk
        # cluster for a silent gap of the entire day.
        partitions = GrailedPartitionPlanner(client, allow_truncation=True).plan(
            base_filter
        )
        save_manifest(partitions, manifest_path)
        return partitions
    finally:
        client.close()


@task
def fetch_partition_on_proxy(
    partition: Partition,
    resolver: CredentialResolver,
    run_id: str,
    *,
    index: str = "listings_active",
    base_dir: str | Path = DEFAULT_RAW_DIR,
    watermark: datetime | None = None,
    proxy_url: str | None = None,
    rate_limit_delay: float | None = None,
    hits_per_page: int = DEFAULT_HITS_PER_PAGE,
    limiter: AggregateRateLimiter | None = None,
) -> dict[str, Any]:
    """Fetch one partition on its own client, for concurrent submission.

    Each worker owns its client rather than sharing one: the rate-limit floor
    is per client, so a shared client would serialise every worker behind the
    same throttle and the concurrency would buy nothing.
    """
    client = GrailedAlgoliaClient(
        resolver,
        index=index,
        proxy=proxy_url,
        rate_limit_delay=rate_limit_delay,
        limiter=limiter,
    )
    try:
        return fetch_partition.fn(
            partition,
            client,
            run_id,
            index=index,
            base_dir=base_dir,
            watermark=watermark,
            hits_per_page=hits_per_page,
        )
    finally:
        client.close()


@task
def fetch_partition(
    partition: Partition,
    client: GrailedAlgoliaClient,
    run_id: str,
    *,
    index: str = "listings_active",
    base_dir: str | Path = DEFAULT_RAW_DIR,
    watermark: datetime | None = None,
    hits_per_page: int = DEFAULT_HITS_PER_PAGE,
) -> dict[str, Any]:
    """Fetch every page for a partition by the search route, or the browser route."""
    overlap_filter = ""
    if watermark is not None:
        threshold = int(watermark.timestamp())
        # The _i suffixed attributes are the numeric (epoch seconds) forms.
        # price_updated_at / sold_at are ISO-8601 STRINGS in the live index,
        # and Algolia silently matches nothing when a numeric comparison is
        # applied to a string attribute -- which zeroed out every incremental
        # run rather than failing loudly. Verified live 2026-07-30:
        # price_updated_at >= <epoch> -> 0 hits, price_updated_at_i -> 9.08M.
        field = "sold_at_i" if "sold" in index else "price_updated_at_i"
        overlap_filter = f"{field} > {threshold}"
    filter_string = _combined_filter(partition.filter_string, overlap_filter)
    page = 0
    hits: list[dict] = []

    while True:
        try:
            response = client.search(
                filters=filter_string, page=page, hits_per_page=hits_per_page
            )
        except AccessBlockedError:
            get_run_logger().warning(
                "Search route unavailable for partition %s; using the browser route",
                partition.partition_id,
            )
            # Second route to the same public pages: a Playwright browser
            # with optional proxy egress. Documented in
            # docs/GRAILED_ENGINE.md ("Browser route").
            proxy_url = settings.proxy_url if hasattr(settings, 'proxy_url') else None
            with BrowserFallbackCollector(
                proxy=proxy_url,
                proxy_rotation_threshold=50,
                enable_stealth=True
            ) as collector:
                urls = collector.collect_listing_urls_from_hub(_fallback_hub_url(partition))
                hits.extend(
                    hit for hit in collector.bulk_collect(urls) if not hit.get("_error")
                )
            break

        # nbHits is what the filter matches; the ceiling is what can actually
        # be paged. Exceeding it means this partition can never be captured
        # completely, so stop rather than record a truncated success.
        matched = int(response.get("nbHits") or 0)
        if matched > PAGINATION_CEILING:
            raise PartitionOverflowError(
                f"partition {partition.partition_id} matches {matched} rows but the "
                f"search API pages at most {PAGINATION_CEILING}; replan it into "
                "smaller partitions rather than storing a truncated capture"
            )

        page_hits = response.get("hits") or []
        if not isinstance(page_hits, list) or not page_hits:
            break
        if watermark is not None:
            recent = [
                hit
                for hit in page_hits
                if (moment := _hit_time(hit, index)) is None or moment > watermark
            ]
            hits.extend(recent)
            if not recent:
                break
        else:
            hits.extend(page_hits)
        page += 1
        if page >= int(response.get("nbPages") or 1):
            break

    parquet_path = write_partition(
        run_id,
        index,
        partition.partition_id,
        hits,
        base_dir=base_dir,
    )
    return {"path": str(parquet_path), "hit_count": len(hits)}


@task
def normalize_and_merge(
    run_id: str,
    parquet_dir: str | Path,
    db_path: str | Path = settings.duckdb_path,
) -> dict[str, int]:
    return merge_incremental(run_id, parquet_dir, db_path)


@task
def validate(
    run_id: str,
    manifest_path: str | Path,
    db_path: str | Path = settings.duckdb_path,
    records_seen: int | None = None,
    check_watermark: bool = True,
) -> bool:
    return validate_run(
        run_id,
        manifest_path,
        db_path,
        records_seen=records_seen,
        check_watermark=check_watermark,
    )


@task
def advance_watermark(
    index: str,
    db_path: str | Path = settings.duckdb_path,
) -> datetime | None:
    status = "sold" if "sold" in index else "active"
    conn = connect(db_path, apply_schema=True)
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
        latest = conn.execute(
            "SELECT max(observed_at) FROM listing_snapshots "
            "WHERE source = 'Grailed' AND status = ?",
            [status],
        ).fetchone()[0]
        if latest is not None:
            conn.execute(
                """
                INSERT INTO watermarks VALUES (?, ?, ?)
                ON CONFLICT (index_name) DO UPDATE SET
                    observed_at = GREATEST(watermarks.observed_at, excluded.observed_at),
                    updated_at = excluded.updated_at
                """,
                [index, latest, datetime.now(timezone.utc)],
            )
        return latest
    finally:
        conn.close()


def _last_watermark(index: str, db_path: str | Path) -> datetime | None:
    conn = connect(db_path, apply_schema=True)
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
        row = conn.execute(
            "SELECT observed_at FROM watermarks WHERE index_name = ?",
            [index],
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


@task
def check_watermark_age(
    index: str,
    db_path: str | Path = settings.duckdb_path,
    max_age_hours: float = STALE_WATERMARK_MAX_AGE_HOURS,
) -> float | None:
    """Age of the stored watermark in hours, logging WATCHDOG: when stale.

    A guard, deliberately never a gate: a stale watermark means capture has
    not landed for max_age_hours, and the run this task opens is itself the
    cure -- failing here would hold the watermark stale forever. The ERROR
    line carrying WATCHDOG_TOKEN is the alerting hook (see the daily flow's
    docstring for attaching an automation).

    Returns None when no watermark exists at all: that is a bootstrap
    condition (first run, fresh database), not staleness, and alerting on
    it would train people to ignore the token.
    """
    log = get_run_logger()
    watermark = _last_watermark(index, db_path)
    if watermark is None:
        log.info("no stored watermark for %s yet; nothing to age-check", index)
        return None
    if watermark.tzinfo is None:
        # Stored watermarks are UTC; a naive value is a driver round-trip
        # artifact, not a different timezone.
        watermark = watermark.replace(tzinfo=timezone.utc)
    age_hours = (datetime.now(timezone.utc) - watermark).total_seconds() / 3600.0
    if age_hours > max_age_hours:
        log.error(
            "%s watermark for %s is %.1fh old (limit %.0fh); capture has been "
            "stalled since %s",
            WATCHDOG_TOKEN,
            index,
            age_hours,
            max_age_hours,
            watermark.isoformat(),
        )
    return age_hours


def _enforce_run_outcome(
    log: Any,
    *,
    run_id: str,
    planned: int,
    completed: int,
    lost: int,
    raise_on_nothing: bool = True,
) -> None:
    """Flow-end verdict shared by both flows: log the watchdog, fail the zero.

    One helper rather than two inline copies so the daily and backfill
    flows cannot drift apart on policy, and so the policy is testable
    without standing either flow up. Order matters: the WATCHDOG line must
    land before the raise, because the raise ends the flow run and a
    log-matching automation should see the token whichever path fires.

    `lost` counts partitions the run planned but did not capture -- hard
    failures plus overflows the plan did not predict. Expected truncations
    are excluded by the callers: they recur by construction and alerting on
    them every day would bury the signal.

    raise_on_nothing exists because the two flows carry different return
    contracts. The daily flow's result dict is read by nothing that a
    Failed state would break, so it raises. The backfill's result dict IS
    its resume artifact (skip_partition_ids comes from partitions_completed
    of the previous attempt), and test_grailed_engine pins that a
    zero-merge run still returns it -- so the backfill logs the token at
    ERROR instead of raising, and the alert rides the log match rather
    than the state change.
    """
    if planned <= 0:
        return
    if lost > WATCHDOG_FAILURE_RATIO * planned:
        log.error(
            "%s run %s lost %d of %d planned partitions "
            "(failed, or overflowed beyond the plan)",
            WATCHDOG_TOKEN,
            run_id,
            lost,
            planned,
        )
    if completed == 0:
        if raise_on_nothing:
            raise NothingCapturedError(
                f"run {run_id}: 0 of {planned} planned partitions completed; "
                "raising so the flow run lands Failed instead of green"
            )
        log.error(
            "%s run %s completed 0 of %d planned partitions",
            WATCHDOG_TOKEN,
            run_id,
            planned,
        )


@flow(name="grailed-daily-incremental")
def grailed_daily_incremental(
    *,
    index: str = "listings_active",
    manifest_path: str | Path = DEFAULT_MANIFEST,
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    db_path: str | Path = settings.duckdb_path,
    single_partition: bool = False,
) -> dict[str, Any]:
    """Run the daily incremental capture with a one-day overlap.

    Failure surfacing (a run that captured nothing must never finish
    green):

    - Flow start: check_watermark_age logs an ERROR carrying
      ``WATCHDOG:`` when the stored watermark is older than 48h. It never
      fails the run, because this run is itself the cure for a stale
      watermark.
    - Flow end: losing more than WATCHDOG_FAILURE_RATIO of the planned
      partitions (hard failures, or overflows the plan did not predict)
      logs the same ``WATCHDOG:`` token at ERROR; completing ZERO planned
      partitions raises NothingCapturedError so the flow-run state is
      Failed rather than Completed.

    Attaching an alert (this code creates no cloud-side resource; the
    automation is a one-time step in the Prefect UI):

    1. Prefect Cloud -> Automations -> Add automation.
    2. Trigger: "Flow run state" entering Failed or Crashed, scoped to the
       deployments of this flow AND of grailed-full-backfill so both
       deployments report through one automation.
    3. Action: "Send a notification", pointed at a Slack-webhook or email
       block.

    The state-change automation catches the NothingCapturedError raise and
    any crash. The ``WATCHDOG:`` token exists for the degraded-but-green
    runs a state trigger cannot see: match the literal token in whatever
    reads the logs (a log drain, or a scheduled
    ``prefect flow-run logs`` sweep).
    """
    load_runtime_secrets()
    watermark_age_hours = check_watermark_age(index, db_path)
    run_id = str(uuid.uuid4())
    resolver = discover_credentials()
    if Path(manifest_path).is_file():
        partitions = load_manifest(manifest_path)
    else:
        partitions = plan_partitions(resolver, manifest_path, index=index)
    if single_partition:
        partitions = partitions[:1]

    watermark = _last_watermark(index, db_path)
    overlap = watermark - timedelta(days=1) if watermark else None
    completed: list[Partition] = []
    # One hot partition must not abort the day. The backfill learned this
    # first (its chunk loop records overflow for replanning and keeps
    # going); the daily path needs the same rule, because backlog pushes
    # partitions past the pagination ceiling, and a run that aborts on the
    # FIRST oversized partition captures nothing, which adds backlog --
    # which is how a stall compounds itself. Overflow
    # here means the PLAN is stale, not that the data is unreachable.
    overflowed: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    log = get_run_logger()
    for partition in partitions:
        client = GrailedAlgoliaClient(resolver, index=index)
        try:
            result = fetch_partition(
                partition,
                client,
                run_id,
                index=index,
                base_dir=raw_dir,
                watermark=overlap,
            )
            completed.append(
                partition.model_copy(
                    update={"status": "completed", "expected_count": result["hit_count"]}
                )
            )
        except PartitionOverflowError as exc:
            overflowed.append(
                {"partition_id": partition.partition_id, "reason": str(exc)}
            )
            log.error("partition %s overflowed: %s", partition.partition_id, exc)
        except Exception as exc:  # noqa: BLE001 - one partition is not the day
            failures.append(
                {"partition_id": partition.partition_id, "reason": str(exc)}
            )
            log.warning("partition %s failed: %s", partition.partition_id, exc)
        finally:
            client.close()

    run_manifest = _run_manifest_path(run_id)
    save_manifest(completed, run_manifest)
    # A partition the PLANNER already recorded as truncated sits over the
    # ceiling by construction -- its overflow at fetch time is expected
    # every day and replanning cannot shrink one price point. Only an
    # UNEXPECTED overflow means the manifest has drifted from reality.
    truncated_ids = {p.partition_id for p in partitions if p.status == "truncated"}
    drifted = [o for o in overflowed if o["partition_id"] not in truncated_ids]
    merge_counts: dict[str, Any] = {}
    watermark_result = None
    if completed:
        merge_counts = normalize_and_merge(
            run_id, _run_parquet_glob(raw_dir, run_id), db_path
        )
        # records_seen, not the raw-observation count: the 1-day overlap
        # deliberately refetches stored rows, and byte-identical hits keep
        # their ORIGINAL capture_id -- so a capture-scoped count undercounts
        # and validate false-fails on any high-overlap day. The validator's
        # own docstring documents this failure live; the backfill already
        # passes it, and the daily flow must pass it for the same reason.
        validate(
            run_id,
            run_manifest,
            db_path,
            records_seen=merge_counts.get("records_seen"),
        )
        if not failures and not drifted:
            watermark_result = advance_watermark(index, db_path)
        else:
            # The backfill's rule, applied here: data still merges, but the
            # watermark only moves when the run is genuinely clean. During
            # backlog recovery a failed partition's rows can sit more than
            # the 1-day overlap behind -- advancing past them is silent,
            # permanent data loss. Expected truncations do
            # not hold the watermark; they recur by construction.
            log.warning(
                "watermark held: %d failed partitions, %d drifted overflows",
                len(failures),
                len(drifted),
            )
    if drifted:
        # The stored manifest no longer matches reality: replan it from
        # live counts so tomorrow's partitions are sized to what the API
        # can actually page. Today's completed partitions are already
        # merged above -- the replan only changes the next run's plan.
        log.warning(
            "%d partitions overflowed beyond the plan; replanning manifest "
            "from live counts",
            len(drifted),
        )
        plan_partitions(resolver, manifest_path, index=index)
    # Last, after every piece of bookkeeping above, so a raise here loses
    # nothing but the green checkmark it exists to take away. Expected
    # truncations (overflowed but not drifted) are not "lost": they recur
    # by construction and cannot be fixed by replanning.
    _enforce_run_outcome(
        log,
        run_id=run_id,
        planned=len(partitions),
        completed=len(completed),
        lost=len(failures) + len(drifted),
    )
    return {
        "run_id": run_id,
        "manifest_path": str(run_manifest),
        "merge_counts": merge_counts,
        "watermark": watermark_result,
        "watermark_age_hours": watermark_age_hours,
        "partitions_completed": len(completed),
        "partitions_overflowed": overflowed,
        "partitions_failed": failures,
    }


@flow(name="grailed-full-backfill")
def grailed_full_backfill(
    *,
    index: str = "listings_active",
    manifest_path: str | Path = DEFAULT_MANIFEST,
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    db_path: str | Path = settings.duckdb_path,
    single_partition: bool = False,
    merge_chunk_size: int = 100,
    concurrency: int = 6,
    aggregate_rps: float = 9.0,
    skip_partition_ids: list[str] | None = None,
    hits_per_page: int = DEFAULT_HITS_PER_PAGE,
) -> dict[str, Any]:
    """Fetch every partition, merging to the database every chunk.

    Shares the daily flow's failure surfacing at flow end: more than
    WATCHDOG_FAILURE_RATIO of the planned partitions lost logs a
    ``WATCHDOG:`` ERROR line, and so does zero partitions merged. Unlike
    the daily flow this one never raises for a dead run: its result dict
    is the resume artifact (partitions_completed feeds the next attempt's
    skip_partition_ids), so the alert for a fully failed backfill rides
    the log token, not the flow-run state. See grailed_daily_incremental's
    docstring for attaching the Prefect Automation; scope its trigger to
    both deployments so a crash in either still notifies. No start-of-flow
    watermark guard here on purpose -- a backfill typically runs BECAUSE
    things are stale, and alerting on the condition it exists to repair
    would be noise.
    """
    load_runtime_secrets()
    run_id = str(uuid.uuid4())
    resolver = discover_credentials()
    if Path(manifest_path).is_file():
        partitions = load_manifest(manifest_path)
    else:
        partitions = plan_partitions(resolver, manifest_path, index=index)
    if single_partition:
        partitions = partitions[:1]

    # Resume: a relaunch must not re-fetch what a previous run already merged.
    if skip_partition_ids:
        already = set(skip_partition_ids)
        before = len(partitions)
        partitions = [p for p in partitions if p.partition_id not in already]
        get_run_logger().info(
            "resuming: skipped %d of %d partitions already merged",
            before - len(partitions),
            before,
        )

    # Fetch and merge in chunks rather than fetching everything and merging
    # once. The container's disk is ephemeral, so an all-or-nothing run that
    # dies at partition 6,000 loses every hour of rate-limited fetching with
    # it and leaves the database untouched. Merging per chunk means a crash
    # costs at most one chunk, and the watermark only moves for chunks that
    # actually passed validation.
    completed: list[Partition] = []
    totals: dict[str, int] = {}
    chunks_merged = 0
    chunks_failed = 0
    log = get_run_logger()

    overflowed: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    limiter = AggregateRateLimiter(aggregate_rps)

    proxies = proxy_pool()
    # The floor is per client, so N workers each pausing d seconds issue N/d
    # requests a second, not 1/d. Scale the delay by the worker count so the
    # aggregate stays at the stated rate however many workers are running.
    task_delay = per_task_delay(concurrency, aggregate_rps)
    log.info(
        "fetching with %d workers across %d proxies, %.2fs per-task delay "
        "(~%.1f req/s aggregate)",
        concurrency,
        len(proxies),
        task_delay,
        aggregate_rps,
    )

    for start in range(0, len(partitions), merge_chunk_size):
        chunk = partitions[start : start + merge_chunk_size]
        chunk_id = f"{run_id}-c{start // merge_chunk_size:04d}"
        chunk_done: list[Partition] = []

        # Submit the chunk's partitions concurrently, each on its own client
        # bound to one proxy, then wait for all of them before merging. Keeping
        # the barrier at the chunk boundary preserves the atomic chunk commit:
        # parallelism speeds up fetching WITHIN a chunk, it does not let one
        # chunk's merge overlap the next chunk's fetches.
        # Rolling window: keep exactly `concurrency` fetches in flight and
        # start a replacement the moment one finishes. Fixed waves stalled the
        # whole group behind the slowest member of each wave, leaving workers
        # idle; the shared limiter -- not the wave boundary -- is what bounds
        # the request rate.
        queue = list(enumerate(chunk))
        in_flight: dict[Any, Partition] = {}

        def _launch() -> None:
            while queue and len(in_flight) < max(1, concurrency):
                offset, partition = queue.pop(0)
                future = fetch_partition_on_proxy.submit(
                    partition,
                    resolver,
                    chunk_id,
                    index=index,
                    base_dir=raw_dir,
                    proxy_url=proxies[offset % len(proxies)],
                    rate_limit_delay=task_delay,
                    hits_per_page=hits_per_page,
                    limiter=limiter,
                )
                in_flight[future] = partition

        _launch()
        while in_flight:
            future, partition = next(iter(in_flight.items()))
            del in_flight[future]
            try:
                result = future.result()
            except PartitionOverflowError as exc:
                # Not an ordinary failure: the partition can never be captured
                # completely at this filter width, so record it for replanning
                # and make sure the run cannot be called clean.
                overflowed.append(
                    {
                        "partition_id": partition.partition_id,
                        "filter_string": partition.filter_string,
                        "expected_count": partition.expected_count,
                        "reason": str(exc),
                    }
                )
                log.error("partition %s overflowed: %s", partition.partition_id, exc)
            except Exception as exc:  # noqa: BLE001 - one partition is not the chunk
                failures.append(
                    {"partition_id": partition.partition_id, "reason": str(exc)}
                )
                log.warning("partition %s failed: %s", partition.partition_id, exc)
            else:
                chunk_done.append(
                    partition.model_copy(
                        update={
                            "status": "completed",
                            "expected_count": result["hit_count"],
                        }
                    )
                )
            _launch()

        if not chunk_done:
            continue

        # A failed chunk must not abort the run: the partitions already merged
        # are real data, and the remaining chunks are independent of this one.
        try:
            counts = normalize_and_merge(
                chunk_id, _run_parquet_glob(raw_dir, chunk_id), db_path
            )
            chunk_manifest = _run_manifest_path(chunk_id)
            save_manifest(chunk_done, chunk_manifest)
            # Compare against what the merge processed, not what it inserted:
            # dedup means an overlapping partition's listings insert nothing
            # while still being fully stored.
            validate(
                chunk_id,
                chunk_manifest,
                db_path,
                records_seen=counts.get("records_seen"),
                # Backfill chunks are ordered by manifest, not by time.
                check_watermark=False,
            )
        except Exception as exc:  # noqa: BLE001 - one chunk is not the run
            chunks_failed += 1
            log.warning(
                "chunk %s failed to merge (%s); %d partitions already committed",
                chunk_id,
                exc,
                len(completed),
            )
            continue

        for table, value in counts.items():
            totals[table] = totals.get(table, 0) + int(value)
        completed.extend(chunk_done)
        chunks_merged += 1
        log.info(
            "chunk %d/%d merged: %d partitions, %s cumulative",
            chunks_merged + chunks_failed,
            (len(partitions) + merge_chunk_size - 1) // merge_chunk_size,
            len(chunk_done),
            totals,
        )

    run_manifest = _run_manifest_path(run_id)
    save_manifest(completed, run_manifest)

    # A partition that overflowed was never captured completely, and a
    # partition that failed was not captured at all. Advancing past either
    # would permanently skip the window they cover, so the watermark only
    # moves when the run is genuinely clean.
    if overflowed:
        replan_path = _run_manifest_path(f"{run_id}-overflow")
        Path(replan_path).parent.mkdir(parents=True, exist_ok=True)
        Path(replan_path).write_text(
            json.dumps(overflowed, indent=2, sort_keys=True), encoding="utf-8"
        )
        log.error(
            "%d partitions overflowed the pagination ceiling; replan manifest: %s",
            len(overflowed),
            replan_path,
        )
    clean = not overflowed and not failures and chunks_failed == 0
    if chunks_merged and clean:
        advance_watermark(index, db_path)
    elif chunks_merged:
        log.warning(
            "watermark held: %d overflow(s), %d partition failure(s), %d chunk failure(s)",
            len(overflowed),
            len(failures),
            chunks_failed,
        )
    # The backfill has no expected-truncation carve-out: it fetches from
    # its own manifest, so every overflow means the plan and reality have
    # already diverged. `completed` counts partitions actually MERGED --
    # a run whose every chunk failed to merge captured nothing durable
    # however many fetches succeeded. raise_on_nothing=False because the
    # result dict below is the resume artifact; the WATCHDOG ERROR line is
    # the alarm instead of the flow-run state.
    _enforce_run_outcome(
        log,
        run_id=run_id,
        planned=len(partitions),
        completed=len(completed),
        lost=len(failures) + len(overflowed),
        raise_on_nothing=False,
    )
    return {
        "run_id": run_id,
        "manifest_path": str(run_manifest),
        "merge_counts": totals,
        "partitions_completed": len(completed),
        "chunks_merged": chunks_merged,
        "overflowed": overflowed,
        "partition_failures": failures,
        "watermark_advanced": bool(chunks_merged and clean),
        "measured_rps": limiter.measured_rps(),
        "chunks_failed": chunks_failed,
    }


def grailed_daily_deployment():
    """Build a Prefect deployment carrying the daily cron schedule."""
    if not PREFECT_AVAILABLE:
        raise ImportError("prefect is required to build the daily deployment")
    return grailed_daily_incremental.to_deployment(
        name="grailed-daily-incremental",
        cron=GRAILED_DAILY_CRON,
    )


__all__ = [
    "GRAILED_DAILY_CRON",
    "NothingCapturedError",
    "STALE_WATERMARK_MAX_AGE_HOURS",
    "WATCHDOG_FAILURE_RATIO",
    "WATCHDOG_TOKEN",
    "advance_watermark",
    "check_watermark_age",
    "discover_credentials",
    "fetch_partition",
    "grailed_daily_deployment",
    "grailed_daily_incremental",
    "grailed_full_backfill",
    "normalize_and_merge",
    "plan_partitions",
    "validate",
]
