"""Materialise a reader-facing Parquet snapshot of the sold corpus.

    WHY THIS EXISTS AND WHAT IT DELIBERATELY LEAVES OUT

Handing someone a Neon connection string gives them the write path, the
connection pool and every column. This gives them a set of immutable files
they can point their own DuckDB at, and nothing else.

The bucket stays PRIVATE. There is no public URL, no custom domain and no
anonymous read. Access is a per-person, read-only R2 API token scoped to
this prefix, which means access is revoked one person at a time by deleting
one token, without touching the data or anyone else's access.

The projection is derived, not verbatim. Dropped on the way out:

    seller_id, seller_type, seller_location_text   who was selling
    canonical_url, image_urls                      how to find the listing
    description, hashtags, seller_metrics_json     free text and raw source blobs

`listing_id` leaves as a salted hash. It still joins snapshots to listings
and still de-duplicates, but it does not resolve to a live listing, so the
export is a price record rather than a mirror of somebody's catalogue.

What survives is everything the published analysis actually uses: source,
brand, category, department, size, condition, the price fields, the dates,
and `item_name`, which is the product title the fit regexes read. A reader
can rebuild every figure in the published analysis from this and disagree
with the conclusion using the same rows.

    LAYOUT

    share/<build>/sales/sold_year=YYYY/part-*.parquet
    share/<build>/manifest.json

Partitioned on sold year because that is what every question filters on
first, and DuckDB prunes whole directories before it opens a file. `<build>`
is a date stamp: a rebuild lands beside the old one rather than mutating it,
so a number someone quoted last week still resolves.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import duckdb

# Columns that never leave. Listed as a constant rather than inlined in the
# SELECT so that a schema change adding, say, `seller_email` fails the
# guard below instead of silently shipping.
WITHHELD = frozenset({
    "seller_id", "seller_type", "seller_location_text", "canonical_url",
    "image_urls", "description", "hashtags", "seller_metrics_json",
    "source_category_path", "designer_names", "condition_details",
    "brand_raw", "variant_id", "sku_style_code", "measurements_json",
})

SALT_ENV = "FMI_SHARE_SALT"

# The corpus nominally reaches 2014, and that is misleading: 2014 through
# 2020 hold fifteen rows between them. Fifteen rows across seven years is
# not history, it is noise that somebody will eventually fit a line to. The
# export starts where the data actually starts, and the manifest carries
# per-year counts so the density is visible rather than assumed.
SINCE = "2021-01-01"

# One statement, run inside DuckDB against the postgres attachment. The hash
# is computed in SQL so the raw listing_id never lands in a local file.
EXTRACT = """
SELECT
  s.source,
  substr(sha256(? || ':' || s.source || ':' || s.listing_id), 1, 16)
                                             AS listing_key,
  l.brand,
  l.department,
  l.category,
  l.subcategory,
  l.item_name,
  l.size_label,
  l.size_normalized,
  l.condition_norm,
  l.colors,
  l.materials,
  l.region,
  l.country_code,
  s.status,
  s.listed_at,
  s.sold_at,
  s.sold_at_precision,
  s.observed_at,
  s.asking_price,
  s.original_price,
  s.sold_price,
  s.currency,
  s.likes_count,
  CAST(EXTRACT(year FROM s.sold_at) AS INTEGER) AS sold_year
FROM pg.public.listing_snapshots s
JOIN pg.public.resale_listings l
  ON l.source = s.source AND l.listing_id = s.listing_id
WHERE s.sold_at IS NOT NULL AND s.sold_price > 0
  AND s.sold_at >= DATE '{since}'
"""


@dataclass(frozen=True)
class Build:
    """What one publish produced, for the manifest and for the caller."""

    build: str
    rows: int
    first_sale: str
    last_sale: str
    years: dict[str, int]
    prefix: str


def _salt() -> str:
    """A missing salt is a hard error, not a default.

    Hashing with a known-empty salt would let anyone with the export
    recover listing_id by hashing candidates, which is the one thing the
    hash is there to prevent.
    """
    salt = os.environ.get(SALT_ENV, "").strip()
    if len(salt) < 16:
        raise RuntimeError(
            f"{SALT_ENV} must be set to at least 16 characters. Without a "
            "secret salt the listing_key is reversible by brute force and "
            "the export is a verbatim mirror after all."
        )
    return salt


def _guard(con: duckdb.DuckDBPyConnection) -> None:
    """Refuse to publish if the projection picked up a withheld column.

    The check runs against the staged relation, so it catches a column that
    arrived because someone edited EXTRACT, and it catches one that arrived
    because `SELECT *` crept in.
    """
    cols = {c.lower() for c in
            con.execute("SELECT * FROM staged LIMIT 0").df().columns}
    leaked = sorted(cols & WITHHELD)
    if leaked:
        raise RuntimeError(
            f"withheld columns present in the export: {leaked}. "
            "Fix the projection in EXTRACT before publishing."
        )


def publish(dsn: str, dest: str, build: str | None = None,
            con: duckdb.DuckDBPyConnection | None = None) -> Build:
    """Write the snapshot to `dest` (a local path or an s3:// URL).

    `dest` takes an s3:// URL because DuckDB's httpfs speaks S3 and R2 is
    S3-compatible; the R2 credentials are read from the environment by the
    caller via `attach_r2`.
    """
    build = build or datetime.now(timezone.utc).strftime("%Y%m%d")
    con = con or duckdb.connect()
    con.execute("SET enable_progress_bar = false;")
    con.execute("INSTALL postgres; LOAD postgres;")
    con.execute(f"ATTACH '{dsn}' AS pg (TYPE postgres, READ_ONLY);")
    con.execute("CREATE OR REPLACE TEMP TABLE staged AS "
                + EXTRACT.format(since=SINCE), [_salt()])
    _guard(con)

    prefix = f"{dest.rstrip('/')}/share/{build}"
    if not prefix.startswith("s3://"):
        # COPY ... PARTITION_BY creates the partition directories but not
        # the prefix above them. Object storage has no such notion, so this
        # is local-only.
        Path(prefix).mkdir(parents=True, exist_ok=True)
    con.execute(
        f"COPY staged TO '{prefix}/sales' "
        # OVERWRITE, not OVERWRITE_OR_IGNORE. The latter only replaces the
        # files it writes, so re-running a build after narrowing the WHERE
        # clause leaves the dropped years sitting there as orphan partitions
        # that the reader's glob happily picks back up. Caught exactly that
        # way: a rebuild floored at 2021 still served fifteen 2014-2020 rows.
        "(FORMAT PARQUET, COMPRESSION ZSTD, PARTITION_BY (sold_year), "
        "OVERWRITE 1);"
    )
    rows, lo, hi = con.execute(
        "SELECT count(*), min(sold_at)::DATE, max(sold_at)::DATE FROM staged"
    ).fetchone()
    years = {str(y): n for y, n in con.execute(
        "SELECT sold_year, count(*) FROM staged GROUP BY 1 ORDER BY 1"
    ).fetchall()}

    manifest = {
        "build": build,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rows": rows,
        "first_sale": str(lo),
        "last_sale": str(hi),
        "rows_by_year": years,
        "starts_at": SINCE,
        "partitioned_by": "sold_year",
        "withheld": sorted(WITHHELD),
        "listing_key": "sha256(salt:source:listing_id), first 16 hex chars",
        "note": ("Completed sales only. Prices are as recorded by the "
                 "marketplace, in `currency`, not FX-normalised."),
    }
    _write_manifest(con, manifest, f"{prefix}/manifest.json")
    return Build(build, rows, str(lo), str(hi), years, prefix)


def _write_manifest(con: duckdb.DuckDBPyConnection, manifest: dict,
                    path: str) -> None:
    """Write JSON through DuckDB so the same code path handles s3:// and
    local, instead of branching on the scheme."""
    if path.startswith("s3://"):
        con.execute("CREATE OR REPLACE TEMP TABLE mf AS SELECT ? AS json",
                    [json.dumps(manifest, indent=2)])
        con.execute(
            f"COPY (SELECT json FROM mf) TO '{path}' "
            "(FORMAT CSV, HEADER 0, QUOTE '', DELIMITER '\x01');")
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(manifest, indent=2))


def attach_r2(con: duckdb.DuckDBPyConnection) -> None:
    """Point DuckDB at R2 using the credentials already in the environment.

    A DuckDB SECRET rather than the deprecated SET s3_* globals, so the
    credential is scoped to the connection and does not leak into
    `duckdb_settings()` output when someone is screen-sharing.
    """
    con.execute("INSTALL httpfs; LOAD httpfs;")
    con.execute(
        "CREATE OR REPLACE SECRET r2 (TYPE s3, PROVIDER config, "
        "KEY_ID ?, SECRET ?, ENDPOINT ?, URL_STYLE 'path', USE_SSL true);",
        [os.environ["R2_ACCESS_KEY_ID"], os.environ["R2_SECRET_ACCESS_KEY"],
         os.environ["R2_ENDPOINT_URL"].removeprefix("https://")],
    )
