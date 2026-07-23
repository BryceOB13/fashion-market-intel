"""Import the published StockX resale transaction dataset.

WHAT THIS IS AND WHY IT IS LEGITIMATE

StockX released a sneaker resale transaction extract publicly for its 2019
data contest. It is redistributed on Hugging Face and is real sold-price
data, deliberately published rather than scraped. Loading it is the same
kind of act as querying the local Reddit archive: reading a corpus someone
published for analysis.

WHAT IT UNLOCKS

This is the project's first real sale_events data. Measured on the file:
99,956 transactions from 2017-09-01 to 2019-02-13, 50 products, 51 buyer
regions, with heavy repeat observation per product (the Zebra has 10,110
sales across 531 distinct days). Repeat observations of the same product
priced over time are exactly what price velocity and realized-value
metrics need and what neither a snapshot store nor the Wayback index could
supply.

WHAT IT IS NOT

- Two brands only, Yeezy and Off-White, so it is sneaker resale rather
  than archive designer menswear. Treat conclusions as scoped to that
  segment; it does not stand in for a curated menswear panel.
- Historical: it ends in February 2019 and will never advance.
- Sales only. There is no listing or supply side, so sell-through and
  inventory age are NOT computable from it. Only realized-price metrics
  are.
- Product grain, not listing grain: a row is a transaction against a
  product and size, with no individual listing identity, so listing_id
  stays NULL and product_id carries identity.

PRODUCT IDENTITY IS THE COLORWAY, NOT THE SILHOUETTE

The file carries two identity columns and they are not interchangeable.
"Sneaker Name" has 50 distinct values and names an actual product
("adidas-yeezy-boost-350-v2-zebra"). "ProductId" has 28 and names a
silhouette, merging up to 8 colorways into one token: ProductId
"boost-350-v2" covers Zebra, Butter, Blue Tint, Sesame, Static, Semi
Frozen Yellow and more, whose medians range from 285 to 450 dollars.

product_id is therefore mapped from "Sneaker Name". Using ProductId would
compute a single price velocity across eight products that move
independently, which is not a product signal but an average of unrelated
ones, and it silently looked like a much larger sample (58,501 rows under
one token) while being less meaningful. The silhouette grouping is still
useful, so it is preserved in the staging table and belongs in
fashion_entities as a coarser entity when a caller wants that rollup.

SOURCE-NATIVE COLUMNS ARE PRESERVED BESIDE THE CANONICAL ONES

Brand, RetailPrice, BuyerRegion, ProductId and DaysFromRelease have no
home in sale_events, whose columns are fixed by the Unified Schema. They
are real signal (retail-to-resale multiple, regional demand, release
decay), so the import also writes a stockx_transactions staging table
carrying the file's own columns verbatim. That follows Collection
Standard step 9: keep source-native labels beside normalized fields. The
staging table is operational, not part of the spec schema, so its DDL
lives here rather than in fmi.db.ddl.

TIME AND PRECISION

OrderDate is a calendar date with no time component, so sold_at_precision
is "date" for every row. That is a real limit, not a formatting detail:
intraday ordering within a day is unknowable here.

EVIDENCE LINEAGE

Every sale_events row requires evidence. One raw_observations row is
written per import, recording the file, its SHA-256 and the row count, and
every transaction points at it. The evidence is the published file itself.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fmi.vocab.controlled_values import CaptureMethod

__all__ = [
    "EXPECTED_COLUMNS",
    "SOURCE_NAME",
    "StockxImportReport",
    "import_stockx_contest_csv",
]

SOURCE_NAME = "StockX"

# Columns the published extract carries. Verified against the file.
EXPECTED_COLUMNS = (
    "OrderDate",
    "Brand",
    "Sneaker Name",
    "SalesPrice",
    "RetailPrice",
    "Size",
    "BuyerRegion",
    "ProductId",
)


@dataclass
class StockxImportReport:
    """What one import did, including everything it refused."""

    path: str
    content_sha256: str
    rows_read: int = 0
    sales_written: int = 0
    rows_skipped_no_price: int = 0
    rows_skipped_no_date: int = 0
    rows_skipped_bad_row: int = 0
    products: int = 0
    regions: int = 0
    first_sold_at: Any = None
    last_sold_at: Any = None
    observation_id: str | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        data = dict(self.__dict__)
        data["notes"] = list(self.notes)
        return data


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def import_stockx_contest_csv(
    conn: Any,
    path: str | Path,
    *,
    base_currency: str = "USD",
    max_rows: int | None = None,
) -> StockxImportReport:
    """Load the published StockX extract into sale_events.

    Uses DuckDB's own CSV reader so a 100k-row file loads as a set
    operation rather than a Python row loop. Rows without a usable price
    or date are counted and skipped rather than defaulted, because a sale
    with an invented price or time is worse than a missing sale.

    Idempotent per file: a re-import of the same content hash replaces the
    prior batch instead of duplicating it.
    """
    source_path = Path(path).expanduser()
    if not source_path.is_file():
        raise FileNotFoundError(f"StockX extract not found: {source_path}")

    content_hash = _sha256(source_path)
    report = StockxImportReport(path=str(source_path), content_sha256=content_hash)

    quoted = str(source_path).replace("'", "''")
    conn.execute(
        f"CREATE OR REPLACE TEMP VIEW _stockx_raw AS "
        f"SELECT * FROM read_csv_auto('{quoted}', header=true)"
    )

    available = {
        row[0] for row in conn.execute("DESCRIBE SELECT * FROM _stockx_raw").fetchall()
    }
    missing = [c for c in EXPECTED_COLUMNS if c not in available]
    if missing:
        raise ValueError(
            f"this file is not the published StockX extract; missing columns: {missing}. "
            f"Found: {sorted(available)}"
        )

    report.rows_read = conn.execute("SELECT count(*) FROM _stockx_raw").fetchone()[0]

    # Drop and re-add any prior batch for this exact file content.
    prior = conn.execute(
        "SELECT observation_id FROM raw_observations WHERE content_sha256 = ? "
        "AND source_record_type = 'sale'",
        [content_hash],
    ).fetchall()
    for (observation_id,) in prior:
        conn.execute(
            "DELETE FROM sale_events WHERE evidence_observation_id = ?", [observation_id]
        )
        conn.execute(
            "DELETE FROM raw_observations WHERE observation_id = ?", [observation_id]
        )
        report.notes.append(
            "replaced a previous import of this same file content rather than "
            "duplicating its transactions"
        )

    capture_id = str(uuid.uuid4())
    observation_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    conn.execute(
        "INSERT INTO capture_runs (capture_id, source, capture_method, started_at, "
        "completed_at, access_basis, result_status, query_manifest_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            capture_id,
            SOURCE_NAME,
            CaptureMethod.LOCAL_ARCHIVE.value,
            now,
            now,
            "local_owned",
            "success",
            (
                '{"dataset": "StockX 2019 data contest extract", '
                f'"file": "{source_path.name}", "sha256": "{content_hash}"}}'
            ),
        ],
    )
    conn.execute(
        "INSERT INTO raw_observations (observation_id, capture_id, source_record_id, "
        "source_record_type, observed_at, content_sha256) VALUES (?, ?, ?, ?, ?, ?)",
        [observation_id, capture_id, source_path.name, "sale", now, content_hash],
    )
    report.observation_id = observation_id

    limit_clause = f" LIMIT {int(max_rows)}" if max_rows else ""
    # TRY_CAST everywhere: a row that cannot yield a real price or date is
    # excluded below rather than silently defaulted to zero or today.
    conn.execute(
        f"""
        CREATE OR REPLACE TEMP VIEW _stockx_typed AS
        SELECT
            -- Colorway-level identity; see the docstring on why this is
            -- "Sneaker Name" and not the coarser "ProductId".
            TRY_CAST("Sneaker Name" AS VARCHAR)   AS product_id,
            TRY_CAST("ProductId" AS VARCHAR)      AS silhouette_id,
            trim(TRY_CAST("Brand" AS VARCHAR))    AS brand,
            TRY_CAST("OrderDate" AS DATE)         AS sold_date,
            TRY_CAST("SalesPrice" AS DECIMAL(18,2)) AS sold_price,
            TRY_CAST("RetailPrice" AS DECIMAL(18,2)) AS retail_price,
            TRY_CAST("Size" AS VARCHAR)           AS size_label,
            TRY_CAST("BuyerRegion" AS VARCHAR)    AS buyer_region,
            TRY_CAST("DaysFromRelease" AS BIGINT) AS days_from_release,
            TRY_CAST("ReleaseDate" AS DATE)       AS release_date
        FROM _stockx_raw{limit_clause}
        """
    )

    # Source-native staging beside the canonical rows (Collection Standard
    # step 9). Operational table, so its DDL lives here, not in fmi.db.ddl.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stockx_transactions (
            observation_id UUID,
            product_id VARCHAR,
            silhouette_id VARCHAR,
            brand VARCHAR,
            sold_date DATE,
            sold_price DECIMAL(18,2),
            retail_price DECIMAL(18,2),
            size_label VARCHAR,
            buyer_region VARCHAR,
            days_from_release BIGINT,
            release_date DATE
        )
        """
    )
    conn.execute(
        "DELETE FROM stockx_transactions WHERE observation_id = ?", [observation_id]
    )
    conn.execute(
        """
        INSERT INTO stockx_transactions
        SELECT ?, product_id, silhouette_id, brand, sold_date, sold_price,
               retail_price, size_label, buyer_region, days_from_release, release_date
        FROM _stockx_typed
        WHERE sold_date IS NOT NULL AND sold_price IS NOT NULL AND sold_price > 0
        """,
        [observation_id],
    )

    report.rows_skipped_no_date = conn.execute(
        "SELECT count(*) FROM _stockx_typed WHERE sold_date IS NULL"
    ).fetchone()[0]
    report.rows_skipped_no_price = conn.execute(
        "SELECT count(*) FROM _stockx_typed "
        "WHERE sold_date IS NOT NULL AND (sold_price IS NULL OR sold_price <= 0)"
    ).fetchone()[0]

    # sold_at is midnight UTC of the order date, and precision says "date"
    # so no consumer mistakes that for a real transaction time.
    conn.execute(
        """
        INSERT INTO sale_events (
            sale_event_id, source, listing_id, product_id, variant_id,
            sold_at, sold_at_precision, sold_price, currency, quantity,
            evidence_observation_id
        )
        SELECT
            uuid(),
            ?,
            NULL,
            product_id,
            size_label,
            CAST(sold_date AS TIMESTAMPTZ),
            'date',
            sold_price,
            ?,
            1,
            ?
        FROM _stockx_typed
        WHERE sold_date IS NOT NULL AND sold_price IS NOT NULL AND sold_price > 0
        """,
        [SOURCE_NAME, base_currency, observation_id],
    )

    stats = conn.execute(
        "SELECT count(*), count(DISTINCT product_id), min(sold_at), max(sold_at) "
        "FROM sale_events WHERE evidence_observation_id = ?",
        [observation_id],
    ).fetchone()
    report.sales_written = stats[0]
    report.products = stats[1]
    report.first_sold_at = stats[2]
    report.last_sold_at = stats[3]
    report.regions = conn.execute(
        "SELECT count(DISTINCT buyer_region) FROM _stockx_typed "
        "WHERE buyer_region IS NOT NULL"
    ).fetchone()[0]
    report.rows_skipped_bad_row = (
        report.rows_read - report.sales_written
        - report.rows_skipped_no_date - report.rows_skipped_no_price
    )

    report.notes.append(
        "sales only: this extract has no listing or supply side, so sell-through "
        "and inventory age are not computable from it"
    )
    report.notes.append(
        "sold_at_precision is 'date' for every row because OrderDate carries no "
        "time; intraday ordering is unknowable here"
    )
    report.notes.append(
        "segment is sneaker resale (Yeezy and Off-White only), not archive "
        "designer menswear"
    )
    return report
