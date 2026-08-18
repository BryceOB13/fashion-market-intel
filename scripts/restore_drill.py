#!/usr/bin/env python
"""The backup you have never restored is a hope, not a backup.

Downloads the latest corpus-backup manifest plus one chunk's Parquet from
R2 (or a --local-dir stand-in), loads the file into a scratch DuckDB, and
holds it against the manifest: byte size, sha256, row count, event-time
bounds, and the Unified Schema column set. Every check prints its verdict;
any failure exits nonzero. Run it by hand -- the point of a drill is that
a human watches it pass.

Checks are deliberately against the MANIFEST, not against the live
database: the corpus keeps growing nightly, so "does the file match what
the database says now" is unanswerable, while "does the file match what
the export said it wrote" is exactly the restore contract.

Usage:
    python scripts/restore_drill.py                          # latest month of listing_snapshots from R2
    python scripts/restore_drill.py --table sale_events --chunk 2019-06
    python scripts/restore_drill.py --table resale_listings  # full-snapshot table
    python scripts/restore_drill.py --local-dir /tmp/backup-mirror
    python scripts/restore_drill.py --keep                   # keep the scratch DuckDB for inspection

Cadence: monthly, and after any change to backup_flows.py (docs/BACKUP.md).
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from dotenv import load_dotenv

from fmi import spec  # noqa: E402
from fmi.orchestration.backup_flows import (  # noqa: E402
    BACKUP_TABLES,
    FULL_CHUNK,
    MANIFEST_KEY,
    UNKNOWN_CHUNK,
    BackupError,
    LocalDirUploader,
    R2Uploader,
    extend_no_proxy,
)

PASS = "  PASS"
FAIL = "  FAIL"


def _check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"{PASS if ok else FAIL}  {label}" + (f"  ({detail})" if detail else ""))
    return ok


def _pick_chunk(table_entry: dict, requested: str | None) -> str:
    chunks = table_entry.get("chunks", {})
    if not chunks:
        raise BackupError("manifest lists no chunks for this table")
    if requested:
        if requested not in chunks:
            raise BackupError(
                f"chunk {requested!r} not in manifest; available: {sorted(chunks)}"
            )
        return requested
    if table_entry.get("chunking") == FULL_CHUNK:
        return FULL_CHUNK
    # Latest real month; the 'unknown' chunk only when it is all there is.
    months = sorted(c for c in chunks if c not in (UNKNOWN_CHUNK, FULL_CHUNK))
    return months[-1] if months else next(iter(chunks))


def main() -> int:
    # .env supplies the R2_* credentials; settings reads the environment
    # lazily, so run time is early enough. Module scope is too early:
    # importing a script must not publish .env into os.environ, or every
    # later test in the same pytest process inherits the production DSN.
    load_dotenv(REPO_ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--table", default="listing_snapshots",
                        choices=[t.table for t in BACKUP_TABLES])
    parser.add_argument("--chunk", default=None,
                        help="YYYY-MM month, 'unknown', or 'full'; default: latest month")
    parser.add_argument("--local-dir", default=None,
                        help="drill a LocalDirUploader export instead of R2")
    parser.add_argument("--keep", action="store_true",
                        help="keep the scratch DuckDB and downloaded parquet")
    args = parser.parse_args()

    extend_no_proxy()
    uploader = LocalDirUploader(args.local_dir) if args.local_dir else R2Uploader()
    print(f"restore drill against {uploader.describe()}")

    manifest = uploader.get_json(MANIFEST_KEY)
    if not _check("manifest.json downloads and parses", manifest is not None):
        return 1
    # A drill that passes against a partial manifest is worse than no drill:
    # the 2026-08-05 canonical manifest was a tables=["capture_runs"] smoke
    # test, and this script would have validated 409 rows as "the backup".
    # Manifests now record their scope; anything but a full one fails here.
    ok = _check(
        "manifest is from a FULL run, not a scoped one",
        manifest.get("scope") == "full",
        f"scope={manifest.get('scope')!r} "
        "(pre-scope manifests fail this too, deliberately)",
    )
    if not ok:
        return 1
    table_entry = manifest.get("tables", {}).get(args.table)
    if not _check(f"manifest covers {args.table}", table_entry is not None):
        return 1

    chunk = _pick_chunk(table_entry, args.chunk)
    record = table_entry["chunks"][chunk]
    print(
        f"drilling {args.table}/{chunk}: manifest says {record['rows']} rows, "
        f"{record['bytes']} bytes, exported {record['exported_at']}"
    )

    scratch_dir = Path(tempfile.mkdtemp(prefix="fmi-restore-drill-"))
    parquet_path = scratch_dir / Path(record["key"]).name
    uploader.get_file(record["key"], parquet_path)

    ok = True
    ok &= _check(
        "downloaded byte size matches manifest",
        parquet_path.stat().st_size == record["bytes"],
        f"{parquet_path.stat().st_size} vs {record['bytes']}",
    )
    digest = hashlib.sha256()
    with open(parquet_path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    ok &= _check("sha256 matches manifest", digest.hexdigest() == record["sha256"])

    import duckdb

    db_path = scratch_dir / "restore-drill.duckdb"
    conn = duckdb.connect(str(db_path))
    conn.execute("SET TimeZone='UTC'")
    conn.execute(
        f"CREATE TABLE restored AS SELECT * FROM read_parquet('{parquet_path}')"
    )
    (rows,) = conn.execute("SELECT count(*) FROM restored").fetchone()
    ok &= _check(
        "restored row count matches manifest", rows == record["rows"],
        f"{rows} vs {record['rows']}",
    )

    restored_cols = [
        r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'restored' ORDER BY ordinal_position"
        ).fetchall()
    ]
    expected_cols = [r["field"] for r in spec.tables().get(args.table, [])]
    ok &= _check(
        "columns match the Unified Schema", restored_cols == expected_cols,
        f"{len(restored_cols)} vs {len(expected_cols)} columns",
    )

    event_col = table_entry.get("event_time_column")
    if event_col and chunk not in (FULL_CHUNK, UNKNOWN_CHUNK) and rows > 0:
        lo, hi, nulls = conn.execute(
            f'SELECT min("{event_col}"), max("{event_col}"), '
            f'sum(CASE WHEN "{event_col}" IS NULL THEN 1 ELSE 0 END) FROM restored'
        ).fetchone()
        year, mon = int(chunk[:4]), int(chunk[5:7])
        start = datetime(year, mon, 1, tzinfo=timezone.utc)
        end = datetime(year + (mon == 12), mon % 12 + 1, 1, tzinfo=timezone.utc)
        in_bounds = (
            lo is not None
            and start <= lo.astimezone(timezone.utc)
            and hi.astimezone(timezone.utc) < end
            and int(nulls or 0) == 0
        )
        ok &= _check(
            f"{event_col} stays inside {chunk}", in_bounds, f"min={lo} max={hi}"
        )
    conn.close()

    if args.keep:
        print(f"scratch files kept in {scratch_dir}")
    else:
        import shutil

        shutil.rmtree(scratch_dir, ignore_errors=True)

    if ok:
        print(f"\nRESTORE DRILL PASSED: {args.table}/{chunk} restores exactly as manifested.")
        return 0
    print(f"\nRESTORE DRILL FAILED: {args.table}/{chunk} does not match its manifest.")
    print("A failed drill means the backup cannot be trusted -- investigate before the next nightly overwrite.")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BackupError as exc:
        print(f"{FAIL}  {exc}")
        sys.exit(1)
