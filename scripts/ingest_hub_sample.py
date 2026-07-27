"""Ingest a captured Grailed hub sample into DuckDB via the real grid parser.

Reads a live-captured hub sample from data/live_samples/*.json, rebuilds the
per-card HTML around the real captured values, runs it through
fmi.capture.adapters.grailed_grid.parse_hub_grid (the same parser the live
pipeline uses), validates every row against the Data Intake contract, and
writes capture_runs, raw_observations, resale_listings and listing_snapshots.

Provenance is recorded honestly on every run: the sample's own provenance
string is stored in the capture run's query manifest, and capture_method is
'manual_entry' because a human's browser produced the page (Collection
Standard step 4, record the profile and whether authentication was used).

Run: python scripts/ingest_hub_sample.py data/live_samples/<file>.json
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fmi.capture.adapters.grailed_grid import parse_hub_grid
from fmi.capture.artifacts import ArtifactBundle
from fmi.capture.envelope import new_run
from fmi.capture.imports.intake_csv import validate_rows
from fmi.config import settings
from fmi.db.connection import connect
from fmi.vocab.controlled_values import CaptureMethod

CARD_TEMPLATE = (
    '<div class="UserItem_root__8Q2R_">'
    '<a href="{href}" class="UserItem_link__kgEWg">'
    '<div class="UserItem_badge__vf4mL"></div>'
    '<div class="Timestamp_root__C2SIx">'
    '<p class="Text Timestamp_date__IQzy_">{ts}</p>{bumped}</div>'
    '<div class="UserItem_details__MEt5D">'
    '<div class="UserItem_designerAndSize__RrMsg">'
    '<p class="Text UserItem_designer__N8CxZ">{designer}</p>'
    '<p class="Text UserItem_size__QTA9F">{size}</p></div>'
    '<span class="Text UserItem_title__riOTf">{title}</span></div></a>'
    '<div class="UserItem_priceAndHeart___6rww">'
    '<div class="Price_root__5H7zK">{prices}</div>'
    '<button type="button" id="fr{listing_id}"></button>'
    "</div></div>"
)


def _escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def build_page(sample: dict) -> str:
    """Rebuild hub HTML around the real captured per-card values."""
    cards = []
    for row in sample["rows"]:
        listing_id = row["h"].split("/listings/", 1)[1].split("-", 1)[0]
        prices = f'<span class="Money_root__uOwWV" data-testid="Current">{_escape(row["p"])}</span>'
        if row.get("o"):
            prices += (
                '<span class="Money_root__uOwWV" data-testid="Original">'
                f'{_escape(row["o"])}</span>'
            )
        if row.get("po"):
            prices += (
                '<span class="Price_percentOff__DxYgt" data-testid="PercentOff">'
                f'{_escape(row["po"])}</span>'
            )
        bumped = (
            f'<p class="Text Timestamp_date__IQzy_">(<span class="Timestamp_bumped__uwSn1">'
            f'{_escape(row["bu"])}</span>)</p>'
            if row.get("bu")
            else ""
        )
        cards.append(
            CARD_TEMPLATE.format(
                href=_escape(row["h"]),
                ts=_escape(row["ts"]),
                bumped=bumped,
                designer=_escape(row["d"]),
                size=_escape(row["s"]),
                title=_escape(row["ti"]),
                prices=prices,
                listing_id=listing_id,
            )
        )
    count_html = (
        f'<p data-testid="ListingsCount">{_escape(sample["listingsCount"])}</p>'
        if sample.get("listingsCount")
        else ""
    )
    return f"<html><body>{count_html}{''.join(cards)}</body></html>"


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if path is None or not path.exists():
        print("usage: python scripts/ingest_hub_sample.py <sample.json>")
        raise SystemExit(2)

    sample = json.loads(path.read_text())
    observed_at = datetime.fromisoformat(sample["captured_at"].replace("Z", "+00:00"))
    html = build_page(sample)
    hub_url = sample["url"]

    result = parse_hub_grid(html, hub_url, observed_at)
    print(f"parsed {len(result.rows)} listing rows from one hub page")
    print(f"hub active-supply census: {result.listings_count} ({result.listings_count_raw})")

    report = validate_rows(result.intake_rows)
    if not report.ok:
        print(f"INTAKE VALIDATION FAILED: {[e.message for e in report.errors][:5]}")
        raise SystemExit(1)
    print(f"intake validation: OK for all {len(result.intake_rows)} rows")

    conn = connect(settings.duckdb_path, apply_schema=True)
    run = new_run(
        "Grailed",
        CaptureMethod.MANUAL_ENTRY,
        "public_page_permitted",
        query_manifest={
            "hub_url": hub_url,
            "sample_file": str(path),
            "provenance": sample.get("provenance"),
            "listings_count_raw": sample.get("listings_count_raw")
            or sample.get("listingsCount"),
            "profile_name": "user-browser-session",
            "authenticated": False,
        },
    )
    run.complete("success")
    run.persist(conn)

    inserted = 0
    for grid_row in result.rows:
        row = grid_row.intake_row
        listing_id = row["listing_id"]
        observation_id = str(uuid.uuid4())
        bundle = ArtifactBundle(
            "Grailed", observation_id, observed_date=observed_at.date()
        )
        artifact = bundle.write(structured=row)
        cols = artifact.observation_columns()

        conn.execute(
            "INSERT INTO raw_observations (observation_id, capture_id, "
            "source_record_id, source_record_type, requested_url, final_url, "
            "observed_at, content_sha256, raw_html_path, visible_text_path, "
            "screenshot_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                observation_id, run.capture_id, listing_id, "listing",
                hub_url, row["final_url"], observed_at, cols["content_sha256"],
                cols["raw_html_path"], cols["visible_text_path"],
                cols["screenshot_path"],
            ],
        )
        conn.execute(
            "INSERT INTO resale_listings (source, listing_id, brand, brand_raw, "
            "item_name, size_label, size_system, canonical_url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            [
                "Grailed", listing_id, row["brand"], row["brand_raw"],
                row["item_name"], row["size_label"], row["size_system"],
                row["final_url"],
            ],
        )
        conn.execute(
            "INSERT INTO listing_snapshots (source, listing_id, observed_at, "
            "status, listed_at_precision, asking_price, "
            "original_price, sold_price, sold_at_precision, currency) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                "Grailed", listing_id, observed_at, row["status"],
                row["listed_at_precision"],
                row["asking_price"], row["original_price"], row["sold_price"],
                row["sold_at_precision"], row["currency"],
            ],
        )
        inserted += 1

    print(f"ingested {inserted} listing observations into {settings.duckdb_path}")
    total = conn.execute("SELECT count(*) FROM resale_listings").fetchone()[0]
    print(f"resale_listings now holds {total} rows")


if __name__ == "__main__":
    main()
