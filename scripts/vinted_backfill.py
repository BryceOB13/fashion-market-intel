#!/usr/bin/env python3
"""Vinted backfill: catalog pages for enumeration, product pages for facts.

    THROUGHPUT SHAPE, AND WHY IT IS NOT POSHMARK'S

Poshmark hands back 48 fully detailed listings per GET because its brand
hub embeds the whole grid in the document. Vinted does not: the catalog
page is 7.1 MB and carries no per-item JSON at all -- no ld+json, no
__NEXT_DATA__, no items array. It carries only the /items/ URLs.

So the two stages are split:

    catalog?search_text=X&page=N   96 product URLs per GET, real
                                   server-side pagination (page 2 and 3
                                   returned 91 and 75 previously-unseen
                                   ids, so this is not a static grid)
    /items/<id>-<slug>             one product, one JSON-LD Product block
                                   holding every field the row needs

That is one request per listing, against Poshmark's one per 48. Vinted is
therefore the slower source per row and the deeper one per query, and it
is worth having because its womenswear density is the whole point.

    ACCESS

Plain HTTP GET, no proxy, no browser, no rotation. robots.txt
(User-agent: *, read 2026-08-05) disallows only /checkout, /util,
/apipie/, /admin_alert/new, /member/ and /inbox, and then states
`Allow: /`. Neither /catalog nor /items is restricted.

The same file carries `Content-Signal: ai-train=no, search=yes,
ai-input=yes`. This job trains nothing: it extracts stated market facts
-- price, brand, size, condition, availability -- into a corpus for
analysis, which is the `ai-input=yes` case, and it obeys `ai-train=no`
by never using the text as training data.

    THE FACTS THIS WRITES, AND THE ONE IT REFUSES TO

Status comes from schema.org `offers.availability`, not from the word
"sold" appearing somewhere in a 1.9 MB page -- see the adapter for what
that bug did. On a sold listing the displayed amount is the ASK; Vinted
supports offers and publishes no sale time, so `sold_price` and
`sold_at` stay NULL and the amount is kept raw. Vinted is an ASK-SIDE
source. Any query pooling it with Grailed sold prices is meaningless.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx
import psycopg
from dotenv import load_dotenv

from fmi.capture.adapters import get_adapter
from fmi.capture.adapters.base import find_json_ld
from fmi.capture.rate_limit import DomainRateLimiter, StopRoute
from fmi.capture.ingestion.observations import (
    close_capture_run,
    open_capture_run,
    record_observation,
)
from fmi.capture.scope_gate import classify_url
from fmi.vocab.controlled_values import CaptureMethod

SOURCE = "Vinted"
BASE = "https://www.vinted.com"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
RX_ITEM = re.compile(r'"(/items/\d+[^"?]*)"')

# Womenswear-weighted, for the same reason the Poshmark list is: the
# corpus's blind spot is the thing these sources exist to correct.
DEFAULT_TERMS = (
    "carhartt", "levis", "zara", "reformation", "ganni", "acne studios",
    "cos", "arket", "sezane", "rouje", "realisation par", "staud",
    "free people", "urban outfitters", "brandy melville", "aritzia",
    "lululemon", "nike", "adidas", "the north face", "patagonia",
    "maison margiela", "our legacy", "toteme", "khaite", "the row",
)


def _dec(v) -> Decimal | None:
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


LISTING_SQL = """
INSERT INTO resale_listings (source, listing_id, brand, brand_raw, item_name,
    description, department, category, subcategory, size_label, size_system,
    condition_raw, colors, seller_id, canonical_url)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (source, listing_id) DO UPDATE SET
    item_name = EXCLUDED.item_name,
    brand = COALESCE(EXCLUDED.brand, resale_listings.brand),
    description = COALESCE(EXCLUDED.description, resale_listings.description),
    department = COALESCE(EXCLUDED.department, resale_listings.department),
    category = COALESCE(EXCLUDED.category, resale_listings.category),
    condition_raw = COALESCE(EXCLUDED.condition_raw, resale_listings.condition_raw),
    canonical_url = EXCLUDED.canonical_url
"""

SNAPSHOT_SQL = """
INSERT INTO listing_snapshots (source, listing_id, observed_at, status,
    sold_at, sold_at_precision, asking_price, sold_price, currency)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (source, listing_id, observed_at) DO NOTHING
"""

RUN_SQL = """
INSERT INTO capture_runs (capture_id, source, capture_method, started_at,
    completed_at, query_manifest_json, access_basis, result_status)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
"""


def catalog_urls(client, limiter, term: str, pages: int) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for page in range(1, pages + 1):
        u = f"{BASE}/catalog?search_text={term.replace(' ', '+')}&page={page}"
        try:
            r = limiter.fetch(u, lambda x: client.get(x))
        except StopRoute:
            break
        if getattr(r, "status_code", None) != 200:
            break
        fresh = 0
        for path in RX_ITEM.findall(r.text):
            path = path.rstrip("\\")
            if path not in seen:
                seen.add(path)
                found.append(path)
                fresh += 1
        if not fresh:                 # page added nothing new: end of route
            break
    return found


def collect(conn, client, limiter, path: str, capture_id: str) -> int:
    u = BASE + path
    r = limiter.fetch(u, lambda x: client.get(x))
    if getattr(r, "status_code", None) != 200:
        return 0
    res = get_adapter(SOURCE).parse(r.text, u, datetime.now(timezone.utc))
    row = res.intake_row
    if not row.get("listing_id"):
        return 0
    # Vinted's own JSON-LD Product block is the record. Store it before
    # parsing it, so a better adapter can be re-run over these documents
    # instead of re-fetching a marketplace that will have moved on.
    product = find_json_ld(r.text, "Product")
    if product:
        record_observation(
            conn, capture_id, source_record_id=row["listing_id"],
            document=product, requested_url=u, final_url=u,
            observed_at=datetime.now(timezone.utc), http_status=200)
    with conn.cursor() as cur:
        cur.execute(LISTING_SQL, (
            SOURCE, row["listing_id"], row.get("brand"), row.get("brand_raw"),
            row.get("item_name") or "(untitled)", row.get("description"),
            row.get("department"), row.get("category"), row.get("subcategory"),
            row.get("size_label"), row.get("size_system"),
            row.get("condition_raw"),
            [row["colors"]] if isinstance(row.get("colors"), str) else row.get("colors"),
            row.get("seller_id"), u))
        cur.execute(SNAPSHOT_SQL, (
            SOURCE, row["listing_id"], datetime.now(timezone.utc),
            row.get("status") or "unknown",
            None, row.get("sold_at_precision"),      # sold_at: never written
            _dec(row.get("asking_price")), None,     # sold_price: never written
            row.get("currency")))
    conn.commit()
    return 1


def main() -> int:
    # Run time, not import time: importing a script must not publish .env
    # into os.environ (tests import scripts/; see tests/conftest.py).
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    ap = argparse.ArgumentParser()
    ap.add_argument("--terms", nargs="*", default=list(DEFAULT_TERMS))
    ap.add_argument("--pages", type=int, default=6)
    ap.add_argument("--max-per-term", type=int, default=200)
    args = ap.parse_args()

    print("scope gate: vinted.com ->", classify_url(BASE + "/catalog").value, flush=True)
    db = os.environ.get("DATABASE_URL")
    if not db:
        print("DATABASE_URL not set", file=sys.stderr)
        return 2

    limiter = DomainRateLimiter(delay_seconds=2.0)
    # trust_env=False: .env carries HTTPS_PROXY for the Grailed route and
    # httpx would honour it silently. See scripts/goat_variant_backfill.py.
    client = httpx.Client(headers={"User-Agent": UA}, timeout=45,
                          follow_redirects=True, trust_env=False)
    total = 0
    with psycopg.connect(db) as conn:
        capture_id = open_capture_run(
            conn, source=SOURCE, capture_method=CaptureMethod.HTTP_GET.value,
            manifest={"terms": args.terms, "pages": args.pages})
        for term in args.terms:
            paths = catalog_urls(client, limiter, term, args.pages)[: args.max_per_term]
            got = 0
            for p in paths:
                try:
                    got += collect(conn, client, limiter, p, capture_id)
                except StopRoute as exc:
                    print(f"  STOP {exc}"[:120], flush=True)
                    break
                except Exception:                              # noqa: BLE001
                    conn.rollback()
            total += got
            print(f"{term:22s} urls={len(paths):4d} rows={got:4d} total={total:6d}",
                  flush=True)
        close_capture_run(conn, capture_id,
                          result_status="success" if total else "partial",
                          manifest={"terms": args.terms, "pages": args.pages,
                                    "rows": total})
    client.close()
    print(f"\nDONE  rows={total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
