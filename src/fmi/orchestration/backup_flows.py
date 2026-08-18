"""Nightly export of the realized-sales corpus from Neon to Cloudflare R2.

The 1.32M-realized-sales corpus exists in exactly one place: the Neon
database. Every other artifact in this repo (raw parquet, manifests, the
lake) is a *feed* into that corpus, not a copy of it -- the merge dedupes,
links and normalizes, so replaying raw captures does not reproduce the
tables. This module is the second copy: five tables exported to Parquet in
R2, chunked by month of event time, with a manifest that a restore drill
can hold the files against.

Design decisions worth knowing before you read the code
-------------------------------------------------------
Chunking is by month of the table's own event time (observed_at, sold_at,
started_at), and chunk keys are DETERMINISTIC -- the same month always
lands at the same object key. That is what makes the nightly run cheap:
re-uploading a month overwrites it in place, and the run only re-exports
months whose row count differs from the previous manifest (plus, always,
the current month). Count-diff detection is deliberately chosen over
"current month only": the Wayback harvests write rows with *historical*
observed_at values, so old months grow long after they stopped being
current, and a backup that only watched the calendar would silently miss
them. resale_listings carries no event time at all -- it is the catalog
dimension -- so it is exported whole every night as a single `full` chunk;
pretending it had a month axis would be a lie the restore could not check.

The manifest is the success marker and the restore contract. Chunk files
upload first, a dated manifest copy second, and `manifest.json` last --
the same order artifacts.py uses -- so a crashed run can leave orphaned
chunk files but never a manifest that points at data which is not there.
Per-chunk row counts are recorded from the staged rows actually written to
the file (not from a separate count query), so scripts/restore_drill.py
compares like with like even while capture runs insert underneath us.

Parquet is written exactly as the lake writes it (fmi/lake/writer.py): a typed DuckDB
staging table plus one COPY, no pyarrow. Column names and types come from
the Unified Schema sheet via lake.writer.table_columns, so the backup's
physical schema matches the lake's and a restored file reads back with the
same types the analytics layer expects.

No silent fallbacks. A missing DATABASE_URL means connect() would quietly
hand back a DuckDB file, and "backed up the empty local mirror" is worse
than failing -- so the flow refuses unless allow_duckdb_source is set
(which exists for tests and for drilling the machinery without cloud
credentials, via a LocalDirUploader). Likewise a missing R2 credential
raises instead of writing to a worker's disappearing disk.

Calibration (2026-08-05): corpus at 2.56M snapshots / 1.26M realized
sales across ~9 years of sold_at; monthly chunks of the largest table
(raw_observations, which carries raw_json) are expected in the low
hundreds of MB, within boto3's automatic multipart threshold.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

# Same shim as prefect_flows.py, for the same reason: a remote runner loads
# this file by path out of a fresh clone where `import fmi` is not yet
# importable. Must run before any fmi import below.
_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from fmi.config import settings
from fmi.db.connection import PostgresConnectionAdapter, connect
from fmi.lake.writer import quote_ident, quote_path, table_columns
from fmi.orchestration.prefect_flows import load_runtime_secrets

try:
    from prefect import flow, get_run_logger

    PREFECT_AVAILABLE = True
except ImportError:  # Importable in the core installation without orchestration extras.
    PREFECT_AVAILABLE = False

    def _identity_decorator(fn=None, **_kwargs):
        if fn is not None:
            return fn
        return lambda decorated: decorated

    flow = _identity_decorator

    def get_run_logger():
        return logging.getLogger(__name__)


logger = logging.getLogger(__name__)

MANIFEST_VERSION = 1
KEY_PREFIX = "backups/corpus"
MANIFEST_KEY = f"{KEY_PREFIX}/manifest.json"
# The label for rows whose event time is NULL. They still get backed up:
# an unknown timestamp is data, not a reason to drop the row (the lake's
# HIVE_NULL partition applies the same principle).
UNKNOWN_CHUNK = "unknown"
FULL_CHUNK = "full"

_INSERT_BATCH = 5000


class BackupError(RuntimeError):
    """Base class for backup failures. Every failure here is loud."""


class BackupConfigError(BackupError):
    """The environment cannot support a real backup (credentials, source)."""


class BackupExportError(BackupError):
    """A chunk could not be exported or uploaded."""


@dataclass(frozen=True)
class TableExport:
    """One table's export contract.

    event_time is the column the month axis runs on; None means the table
    has no event time and is exported whole ("full" chunk) every run.
    where restricts the export (listing_snapshots backs up only the
    sold-status rows -- the realized-sales evidence -- because the active
    ask-side rows are re-capturable from the live site while sold history
    is not).
    """

    table: str
    event_time: str | None
    where: str | None = None


BACKUP_TABLES: tuple[TableExport, ...] = (
    TableExport("sale_events", "sold_at"),
    TableExport("listing_snapshots", "observed_at", "lower(status) = 'sold'"),
    TableExport("resale_listings", None),
    TableExport("raw_observations", "observed_at"),
    TableExport("capture_runs", "started_at"),
)


# ---- uploaders ------------------------------------------------------


class R2Uploader:
    """Thin wrapper over the repo's existing R2 client.

    The boto3 client construction lives in fmi.capture.artifacts (endpoint,
    virtual addressing, sigv4) and is reused rather than duplicated, so a
    future R2 config change lands in one place. That helper returns None on
    any misconfiguration -- acceptable for artifacts, which have a local
    fallback, but fatal here: a backup with nowhere durable to go must not
    pretend to run.
    """

    def __init__(self) -> None:
        from fmi.capture.artifacts import _get_s3_client

        client = _get_s3_client()
        bucket = settings.s3_bucket
        if client is None or not bucket:
            missing = [
                name
                for name, value in (
                    ("R2_ENDPOINT_URL", settings.s3_endpoint),
                    ("R2_ACCESS_KEY_ID", settings.s3_access_key),
                    ("R2_SECRET_ACCESS_KEY", settings.s3_secret_key),
                    ("R2_BUCKET", settings.s3_bucket),
                )
                if not value
            ]
            raise BackupConfigError(
                "R2 is not configured; refusing to run a backup that cannot "
                f"be uploaded. Missing: {missing or 'boto3 client construction failed'}. "
                "For a credential-less dry run pass local_dir= instead."
            )
        self._client = client
        self._bucket = bucket

    def put_file(self, local: Path, key: str) -> None:
        # upload_file handles multipart automatically for large chunks.
        # Retried here because botocore does not retry every transport
        # fault (a single SSL bad_record_mac inside a multipart upload,
        # for example). One flaky TLS record must not kill a nightly
        # backup; three attempts with backoff, then the real error
        # propagates.
        last: Exception | None = None
        for attempt in range(3):
            if attempt:
                time.sleep(5 * attempt)
            try:
                self._client.upload_file(str(local), self._bucket, key)
                return
            except Exception as exc:  # noqa: BLE001 - re-raised after retries
                last = exc
        raise last  # type: ignore[misc]

    def put_bytes(self, data: bytes, key: str, content_type: str = "application/json") -> None:
        self._client.put_object(
            Bucket=self._bucket, Key=key, Body=data, ContentType=content_type
        )

    def get_file(self, key: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._client.download_file(self._bucket, key, str(dest))

    def get_json(self, key: str) -> dict | None:
        try:
            body = self._client.get_object(Bucket=self._bucket, Key=key)["Body"].read()
        except Exception as exc:  # noqa: BLE001 - absence vs failure decided below
            # botocore ClientError carries the code in exc.response; a missing
            # key is a normal first-run condition, anything else is a failure.
            response = getattr(exc, "response", None)
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if code in {"NoSuchKey", "404"}:
                return None
            raise BackupExportError(f"could not read {key} from R2: {exc}") from exc
        return json.loads(body.decode("utf-8"))

    def describe(self) -> str:
        return f"r2://{self._bucket}/{KEY_PREFIX}"


class LocalDirUploader:
    """Directory-backed stand-in for R2, byte-for-byte the same layout.

    Exists for two reasons: unit tests that must not need credentials, and
    a hand-run "export to this disk" escape hatch. It implements the same
    four methods as R2Uploader so restore_drill.py can drill either target.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.root / key

    def put_file(self, local: Path, key: str) -> None:
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, dest)

    def put_bytes(self, data: bytes, key: str, content_type: str = "application/json") -> None:
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    def get_file(self, key: str, dest: Path) -> None:
        src = self._path(key)
        if not src.is_file():
            raise BackupExportError(f"no such backup object: {src}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)

    def get_json(self, key: str) -> dict | None:
        src = self._path(key)
        if not src.is_file():
            return None
        return json.loads(src.read_text(encoding="utf-8"))

    def describe(self) -> str:
        return str(self.root / KEY_PREFIX)


# ---- environment ----------------------------------------------------


def extend_no_proxy() -> None:
    """Exempt R2/Neon/Prefect from any scraping proxy in the environment.

    prefect.yaml sets NO_PROXY for deployments, but a hand-run with .env
    loaded carries HTTPS_PROXY/ALL_PROXY with no exemption list -- and then
    boto3 would push every backup byte through the egress proxy.
    Mirrors the deployment's list; appends, never replaces.
    """
    needed = (
        "api.prefect.cloud",
        ".prefect.cloud",
        ".neon.tech",
        ".r2.cloudflarestorage.com",
        "localhost",
        "127.0.0.1",
    )
    for var in ("NO_PROXY", "no_proxy"):
        current = [p for p in os.environ.get(var, "").split(",") if p]
        for host in needed:
            if host not in current:
                current.append(host)
        os.environ[var] = ",".join(current)


def _load_dotenv_if_available() -> None:
    """Load .env when python-dotenv is present; optional by design.

    Locally, .env supplies DATABASE_URL and the R2_* variables; without it
    connect() silently falls back to DuckDB, which the flow then refuses
    (see nightly_corpus_export). On a Serverless runner python-dotenv is
    not in pip_packages and there is no .env in the clone -- secrets come
    from load_runtime_secrets() -- so an ImportError is expected there,
    not a degraded mode.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(settings.root / ".env")


# ---- source reading -------------------------------------------------


def _iter_rows(conn: Any, sql: str) -> Iterator[tuple]:
    """Stream a query's rows without materializing the result client-side.

    Postgres uses psycopg's row-by-row stream(): a full-table export of
    resale_listings (~1M+ rows) must not buffer the whole libpq result in
    a worker's memory. DuckDB (tests, drills) pages with fetchmany.
    """
    if isinstance(conn, PostgresConnectionAdapter):
        with conn.cursor() as cur:
            yield from cur.stream(sql)
        return
    result = conn.execute(sql)
    while True:
        batch = result.fetchmany(10_000)
        if not batch:
            return
        yield from batch


def _month_label(value: Any) -> str:
    if value is None:
        return UNKNOWN_CHUNK
    if isinstance(value, datetime):
        moment = value if value.tzinfo is None else value.astimezone(timezone.utc)
        return f"{moment.year:04d}-{moment.month:02d}"
    if isinstance(value, date_cls):
        return f"{value.year:04d}-{value.month:02d}"
    raise BackupExportError(f"unexpected month bucket value {value!r}")


def _month_bounds_sql(month: str) -> tuple[str, str]:
    """Half-open [start, end) instants for one YYYY-MM label, as SQL literals.

    Literal TIMESTAMPTZ instants rather than placeholders: the same SQL
    text then runs identically on Postgres and DuckDB, and the values are
    computed here from a validated label, never from user input.
    """
    year, mon = int(month[:4]), int(month[5:7])
    start = f"{year:04d}-{mon:02d}-01 00:00:00+00"
    if mon == 12:
        year, mon = year + 1, 1
    else:
        mon += 1
    end = f"{year:04d}-{mon:02d}-01 00:00:00+00"
    return f"TIMESTAMPTZ '{start}'", f"TIMESTAMPTZ '{end}'"


def _where_clause(t: TableExport, extra: str | None = None) -> str:
    clauses = [c for c in (t.where, extra) if c]
    return f" WHERE {' AND '.join(clauses)}" if clauses else ""


def table_month_counts(conn: Any, t: TableExport) -> dict[str, int]:
    """Row count per month bucket of the table's event time, in UTC.

    Requires the session TimeZone to be UTC (export_corpus sets it):
    date_trunc on TIMESTAMPTZ is session-zone-dependent on both engines,
    and a month computed in a worker's local zone would shuffle boundary
    rows between chunks per machine.
    """
    if t.event_time is None:
        raise BackupExportError(f"{t.table} has no event time; it exports as one full chunk")
    sql = (
        f"SELECT date_trunc('month', {quote_ident(t.event_time)}) AS bucket, count(*) "
        f"FROM {quote_ident(t.table)}{_where_clause(t)} GROUP BY 1"
    )
    return {_month_label(bucket): int(n) for bucket, n in conn.execute(sql).fetchall()}


def table_stats(conn: Any, t: TableExport) -> dict[str, Any]:
    """Total row count and min/max event time, straight from the source."""
    if t.event_time is None:
        sql = f"SELECT count(*) FROM {quote_ident(t.table)}{_where_clause(t)}"
        (count,) = conn.execute(sql).fetchone()
        return {"row_count": int(count), "min_event_time": None, "max_event_time": None}
    col = quote_ident(t.event_time)
    sql = (
        f"SELECT count(*), min({col}), max({col}) "
        f"FROM {quote_ident(t.table)}{_where_clause(t)}"
    )
    count, lo, hi = conn.execute(sql).fetchone()
    iso = lambda v: v.isoformat() if isinstance(v, (datetime, date_cls)) else v  # noqa: E731
    return {"row_count": int(count), "min_event_time": iso(lo), "max_event_time": iso(hi)}


# ---- parquet writing ------------------------------------------------


def chunk_key(table: str, chunk: str) -> str:
    """Deterministic object key for one chunk -- re-exports overwrite."""
    if chunk == FULL_CHUNK:
        return f"{KEY_PREFIX}/{table}/full/{table}.parquet"
    return f"{KEY_PREFIX}/{table}/month={chunk}/{table}-{chunk}.parquet"


def _chunk_sql(t: TableExport, chunk: str, columns: Iterable[str]) -> str:
    select = ", ".join(quote_ident(c) for c in columns)
    if chunk == FULL_CHUNK:
        return f"SELECT {select} FROM {quote_ident(t.table)}{_where_clause(t)}"
    col = quote_ident(t.event_time)
    if chunk == UNKNOWN_CHUNK:
        return (
            f"SELECT {select} FROM {quote_ident(t.table)}"
            f"{_where_clause(t, f'{col} IS NULL')}"
        )
    start, end = _month_bounds_sql(chunk)
    return (
        f"SELECT {select} FROM {quote_ident(t.table)}"
        f"{_where_clause(t, f'{col} >= {start} AND {col} < {end}')}"
    )


def _coerce_cell(value: Any, duckdb_type: str) -> Any:
    """Postgres-to-DuckDB impedance: jsonb dicts and UUID objects.

    Everything else (Decimal, datetime, arrays) round-trips through the
    ?::TYPE cast untouched; DuckDB's cast is stricter and better tested
    than anything reimplemented here (same argument as lake/writer.py).
    """
    if value is None:
        return None
    upper = duckdb_type.upper()
    if upper == "JSON" and not isinstance(value, str):
        return json.dumps(value, default=str)
    if upper == "UUID":
        return str(value)
    return value


def export_chunk(
    source_conn: Any,
    scratch_conn: Any,
    t: TableExport,
    chunk: str,
    out_dir: Path,
) -> dict[str, Any]:
    """Export one chunk to a local Parquet file; returns its manifest record.

    The recorded row count is the count of rows actually staged and copied
    into the file -- not a separate SELECT count(*) -- because capture runs
    insert underneath us and the restore drill must compare the file
    against what the file was written from.
    """
    columns = table_columns(t.table, (), ())
    if not columns:
        raise BackupExportError(f"{t.table} is not in the Unified Schema; refusing to guess")
    names = [name for name, _ in columns]
    stage = "_fmi_backup_stage"
    ddl = ", ".join(f"{quote_ident(n)} {typ}" for n, typ in columns)
    placeholders = ", ".join(f"?::{typ}" for _, typ in columns)
    scratch_conn.execute(f"CREATE OR REPLACE TABLE {stage} ({ddl})")

    staged = 0
    batch: list[tuple] = []

    def _flush() -> None:
        nonlocal staged
        if batch:
            scratch_conn.executemany(f"INSERT INTO {stage} SELECT {placeholders}", batch)
            staged += len(batch)
            batch.clear()

    types = [typ for _, typ in columns]
    for row in _iter_rows(source_conn, _chunk_sql(t, chunk, names)):
        batch.append(tuple(_coerce_cell(v, typ) for v, typ in zip(row, types)))
        if len(batch) >= _INSERT_BATCH:
            _flush()
    _flush()

    out_dir.mkdir(parents=True, exist_ok=True)
    local = out_dir / Path(chunk_key(t.table, chunk)).name
    try:
        scratch_conn.execute(
            f"COPY (SELECT * FROM {stage}) TO {quote_path(local)} "
            "(FORMAT PARQUET, COMPRESSION ZSTD)"
        )
    except Exception as exc:
        raise BackupExportError(f"parquet write for {t.table}/{chunk} failed: {exc}") from exc
    finally:
        scratch_conn.execute(f"DROP TABLE IF EXISTS {stage}")

    digest = hashlib.sha256()
    with open(local, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return {
        "rows": staged,
        "sha256": digest.hexdigest(),
        "bytes": local.stat().st_size,
        "key": chunk_key(t.table, chunk),
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "_local_path": str(local),  # stripped before the manifest is written
    }


# ---- planning and the engine ----------------------------------------


def months_to_export(
    db_months: dict[str, int],
    previous_chunks: dict[str, Any],
    current_month: str,
) -> list[str]:
    """Which month chunks tonight's run must rewrite.

    A month is re-exported when its DB count differs from the manifest's
    record (this is what catches Wayback rows landing in old months), when
    it has never been exported, and -- unconditionally -- when it is the
    current month, whose file is stale by construction every night.
    """
    out = [
        month
        for month, count in db_months.items()
        if month == current_month
        or month not in previous_chunks
        or int(previous_chunks[month].get("rows", -1)) != count
    ]
    if current_month in db_months and current_month not in out:
        out.append(current_month)
    return sorted(out)


def export_corpus(
    conn: Any,
    uploader: Any,
    *,
    tables: list[str] | None = None,
    months: list[str] | None = None,
    force_all: bool = False,
    work_dir: str | Path | None = None,
    source_label: str = "unknown",
    reconnect: Any = None,
) -> dict[str, Any]:
    """The engine: plan, export, upload, manifest. Prefect-free on purpose.

    Keeping the machinery out of the @flow wrapper means tests and the
    restore drill can run it against a scratch DuckDB and a tmp-dir
    uploader without touching Prefect Cloud or the network.
    """
    log = logger
    # Deterministic month buckets on both engines; see table_month_counts.
    conn.execute("SET TimeZone='UTC'")

    work_root = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="fmi-backup-"))
    owns_work_root = work_dir is None
    import duckdb

    # File-backed scratch database so an oversized month can spill to disk
    # instead of exhausting a worker's memory during the COPY.
    scratch_conn = duckdb.connect(str(work_root / "backup-stage.duckdb"))
    scratch_conn.execute("SET TimeZone='UTC'")

    previous = uploader.get_json(MANIFEST_KEY) or {}
    previous_tables = previous.get("tables", {})
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    selected = [
        t for t in BACKUP_TABLES if tables is None or t.table in set(tables)
    ]
    if tables is not None and len(selected) != len(set(tables)):
        known = {t.table for t in BACKUP_TABLES}
        raise BackupConfigError(f"unknown table(s): {sorted(set(tables) - known)}")

    manifest_tables: dict[str, Any] = dict(previous_tables)
    summary: dict[str, Any] = {}
    # Connections created by reconnect() are ours to close; the caller only
    # knows about the one it passed in.
    owns_conn = False
    try:
        for t in selected:
            prev_chunks = dict(previous_tables.get(t.table, {}).get("chunks", {}))
            if t.event_time is None:
                plan = [FULL_CHUNK]
            else:
                db_months = table_month_counts(conn, t)
                if force_all:
                    plan = sorted(db_months)
                elif months is not None:
                    plan = [m for m in months if m in db_months]
                else:
                    plan = months_to_export(db_months, prev_chunks, current_month)
            log.info("%s: exporting %d chunk(s): %s", t.table, len(plan), plan)

            chunks = prev_chunks
            exported = 0
            for chunk in plan:
                # A full export holds this loop open for an hour or more,
                # and the source read streams each chunk over whatever
                # connection we happen to hold. The second full-export
                # attempt (2026-08-14) failed mid-stream on the server closing the
                # connection. Chunks are idempotent -- staging is recreated,
                # uploads overwrite the same key -- so a dropped connection
                # costs one chunk retry on a fresh connection, not the run.
                for attempt in range(3):
                    try:
                        record = export_chunk(conn, scratch_conn, t, chunk, work_root)
                        break
                    except BackupExportError:
                        raise  # deterministic (schema, parquet write): no retry
                    except Exception:
                        if reconnect is None or attempt == 2:
                            raise
                        log.warning(
                            "%s/%s: source read failed (attempt %d), "
                            "reconnecting", t.table, chunk, attempt + 1,
                        )
                        time.sleep(5 * (attempt + 1))
                        try:
                            conn.close()
                        except Exception:  # noqa: BLE001 - old conn may be dead
                            pass
                        conn = reconnect()
                        owns_conn = True
                        conn.execute("SET TimeZone='UTC'")
                local = Path(record.pop("_local_path"))
                try:
                    uploader.put_file(local, record["key"])
                except Exception as exc:
                    raise BackupExportError(
                        f"upload of {record['key']} failed: {exc}"
                    ) from exc
                finally:
                    local.unlink(missing_ok=True)
                chunks[chunk] = record
                exported += 1
                log.info(
                    "%s/%s: %d rows, %d bytes -> %s",
                    t.table, chunk, record["rows"], record["bytes"], record["key"],
                )

            stats = table_stats(conn, t)
            manifest_tables[t.table] = {
                "chunking": FULL_CHUNK if t.event_time is None else "month",
                "event_time_column": t.event_time,
                "filter": t.where,
                # row_count is the source count at manifest time; per-chunk
                # rows are exact per file. Under live inserts the two can
                # differ by the rows that arrived mid-export -- honest, and
                # the drill checks chunks against chunk records only.
                **stats,
                "chunks": dict(sorted(chunks.items())),
            }
            summary[t.table] = {
                "chunks_exported": exported,
                "row_count": stats["row_count"],
            }
    finally:
        scratch_conn.close()
        if owns_conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        if owns_work_root:
            shutil.rmtree(work_root, ignore_errors=True)

    # An unscoped run is THE nightly backup and must cover every table.
    # The failure this guards: a tables=["capture_runs"] smoke test writes
    # the canonical manifest, and nothing distinguished that 409-row export
    # from a full backup -- a restore drill would have validated it. Two
    # defences: unscoped runs assert completeness, and every manifest
    # records its scope so the drill can refuse a partial one.
    if tables is None:
        missing = [
            t.table
            for t in selected
            if int(manifest_tables.get(t.table, {}).get("row_count", 0)) > 0
            and not manifest_tables.get(t.table, {}).get("chunks")
        ]
        if missing:
            raise BackupExportError(
                f"full run exported zero chunks for non-empty table(s) "
                f"{missing}; refusing to write a manifest that would "
                "validate as a complete backup"
            )

    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_database": source_label,
        "key_prefix": KEY_PREFIX,
        # "full" only when nothing narrowed the run: a months= repair pass
        # keeps prior chunks in the manifest but must not certify itself as
        # a complete backup either.
        "scope": (
            "full"
            if tables is None and months is None
            else {"tables": sorted(set(tables)) if tables else "all",
                  "months": sorted(set(months)) if months else "all"}
        ),
        "tables": manifest_tables,
    }
    body = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Dated copy first, canonical manifest last: the canonical key is the
    # success marker, and it must never point at chunks that failed to land.
    uploader.put_bytes(body, f"{KEY_PREFIX}/manifests/manifest-{stamp}.json")
    uploader.put_bytes(body, MANIFEST_KEY)
    return {
        "manifest_key": MANIFEST_KEY,
        "destination": uploader.describe(),
        "tables": summary,
    }


# ---- the flow -------------------------------------------------------


@flow(name="nightly-corpus-export")
def nightly_corpus_export(
    *,
    tables: list[str] | None = None,
    months: list[str] | None = None,
    force_all: bool = False,
    local_dir: str | None = None,
    allow_duckdb_source: bool = False,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Nightly export of the realized-sales corpus to R2.

    Scheduled at 07:30 UTC, after the 06:00 incremental has merged, so each
    night's file includes that morning's rows. Parameters exist for the
    manual cases: `tables`/`months` scope a targeted re-export, `force_all`
    rebuilds every month chunk (first run / disaster recovery), `local_dir`
    swaps R2 for a directory, and `allow_duckdb_source` + `db_path` let the
    machinery run against a scratch DuckDB -- without that flag the flow
    refuses to run when DATABASE_URL is absent, because connect() would
    otherwise quietly "back up" an empty local mirror instead of the corpus.
    """
    _load_dotenv_if_available()
    load_runtime_secrets()
    extend_no_proxy()
    log = get_run_logger()

    if not settings.use_postgres and not allow_duckdb_source:
        raise BackupConfigError(
            "DATABASE_URL is not set, so connect() would fall back to a local "
            "DuckDB file -- and a backup of the fallback is not a backup of "
            "the corpus. Set DATABASE_URL (or pass allow_duckdb_source=True "
            "for a deliberate local drill)."
        )

    uploader = LocalDirUploader(local_dir) if local_dir else R2Uploader()
    source_label = "postgres" if settings.use_postgres else f"duckdb:{db_path or settings.duckdb_path}"
    conn = connect(db_path or settings.duckdb_path)
    try:
        result = export_corpus(
            conn,
            uploader,
            tables=tables,
            months=months,
            force_all=force_all,
            source_label=source_label,
            # Fresh connection per dropped chunk; see the loop's comment.
            reconnect=lambda: connect(db_path or settings.duckdb_path),
        )
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - conn may have been replaced/dead
            pass
    log.info("corpus export complete: %s", json.dumps(result["tables"], sort_keys=True))
    return result


__all__ = [
    "BACKUP_TABLES",
    "BackupConfigError",
    "BackupError",
    "BackupExportError",
    "FULL_CHUNK",
    "KEY_PREFIX",
    "LocalDirUploader",
    "MANIFEST_KEY",
    "R2Uploader",
    "TableExport",
    "UNKNOWN_CHUNK",
    "chunk_key",
    "export_chunk",
    "export_corpus",
    "extend_no_proxy",
    "months_to_export",
    "nightly_corpus_export",
    "table_month_counts",
    "table_stats",
]
