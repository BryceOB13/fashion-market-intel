#!/usr/bin/env python3
"""GOAT backfill at variant grain, via the buy-bar route.

    THE FINDING THIS SCRIPT IS BUILT ON

`docs/GOAT_PRICE_METADATA.md` recorded that GOAT product pages carry
`lowestPriceCents`, `newLowestPriceCents` and `usedLowestPriceCents` all
at zero while `specialDisplayPriceCents` holds a plausible amount, and
concluded the adapter had never produced a price. The first half is
true and is reproduced on every product checked. The conclusion was
wrong about WHY, and the difference matters:

  - `specialDisplayPriceCents` is the RETAIL / reference price. On the
    2020 Black Cat it is 19000 ($190), which is the original retail, not
    an ask. Mapping it to lowest_ask would have silently filled the
    corpus with retail prices labelled as market prices.
  - The three zeroed fields are template-level rollups that are only
    populated while the template has live inventory. `availableSizesNew`,
    `availableSizesNewV2` and `availableSizesUsed` are all `[]` on that
    product, so the zeros are literally true at template grain.
  - The live market lives one level down, at VARIANT grain, and GOAT
    serves it from /web-api/v1/product_variants/buy_bar_data. Measured
    2026-08-05 on productTemplateId 529535: HTTP 200, 160 variants, 77
    carrying a live ask and 158 carrying a last-sold price, split across
    used / new_no_defects / new_with_defects.

So the price was never missing. It was never on the page.

    ACCESS

A plain, direct HTTP GET (HTTP 200, measured 2026-08-05). No browser and
no proxy are involved: the client pins trust_env=False so ambient proxy
variables cannot change the route it was calibrated on.

robots.txt (read 2026-08-05) disallows /search, /new-search, /auctions
and every faceted query parameter. It does not disallow /sneakers/* or
the brand hubs, which are the only paths enumerated here.

    THE TWO PRICES, AND WHY THEY ARE NOT THE SAME COLUMN

  lowestPriceCents    a LIVE ASK for that size and condition -> lowest_ask
  lastSoldPriceCents  the most recent REALISED sale -> sold_price

`lastSoldPriceCents` carries no timestamp. GOAT publishes the amount and
not the moment. So sold_price is written and `sold_at` stays NULL, the
same discipline the Poshmark route applies for the same reason. A sold
price with an invented date is worse than no row at all, because it will
be indistinguishable from a real one at query time.

`stockStatus` decides listing status, never the presence of a price: a
variant can be `not_in_stock` and still report what it last traded for.
That is a historical fact about the variant, not a live offer.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx
import psycopg
from dotenv import load_dotenv

from fmi.capture.ingestion.observations import (
    close_capture_run,
    open_capture_run,
    record_observation,
)
from fmi.capture.scope_gate import classify_url
from fmi.capture.rate_limit import DomainRateLimiter, StopRoute
from fmi.vocab.controlled_values import CaptureMethod, ListingStatus

SOURCE = "GOAT"
BASE = "https://www.goat.com"
BUY_BAR = BASE + "/web-api/v1/product_variants/buy_bar_data"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

RX_NEXT = re.compile(r'__NEXT_DATA__"[^>]*>(\{.*?\})</script>', re.S)
RX_SLUG = re.compile(r'"/sneakers/([a-z0-9][a-z0-9-]{8,})"')

# Brand hubs AND silhouette hubs in one list, because breadth here is
# hub count (see brand_slugs). A slug that resolves as neither simply
# yields nothing and costs one request.
DEFAULT_BRANDS = (
    # brands
    "air-jordan", "nike", "adidas", "new-balance", "asics", "salomon",
    "converse", "vans", "reebok", "puma", "on", "hoka", "saucony",
    "mizuno", "brooks", "yeezy", "crocs", "birkenstock", "timberland",
    "dr-martens", "maison-margiela", "rick-owens", "common-projects",
    "golden-goose", "gucci", "prada", "balenciaga", "bottega-veneta",
    "loewe", "dior", "louis-vuitton", "alexander-mcqueen", "off-white",
    "fear-of-god-essentials", "stone-island", "arcteryx", "the-north-face",
    "carhartt", "supreme", "stussy", "palace", "kith", "aime-leon-dore",
    # silhouettes -- the deeper seam, one hub per model line
    "air-jordan-1", "air-jordan-2", "air-jordan-3", "air-jordan-4",
    "air-jordan-5", "air-jordan-6", "air-jordan-7", "air-jordan-8",
    "air-jordan-9", "air-jordan-10", "air-jordan-11", "air-jordan-12",
    "air-jordan-13", "air-force-1", "dunk", "blazer", "air-max-1",
    "air-max-90", "air-max-95", "air-max-97", "vapormax", "pegasus",
    "cortez", "gel-kayano", "gel-lyte", "gel-nyc", "gel-1130",
    "samba", "gazelle", "campus", "superstar", "stan-smith", "forum",
    "handball-spezial", "sl-72", "530", "550", "990", "991", "992",
    "993", "997", "1906", "2002r", "9060", "327", "chuck-taylor",
    "one-star", "old-skool", "sk8-hi", "authentic", "era", "club-c",
    "classic-leather", "suede", "speedcat", "palermo", "cloud",
    "cloudmonster", "speedgoat", "clifton", "bondi", "xt-6", "speedcross",
)


def next_data(client, url: str) -> dict | None:
    r = client.get(url)
    if r.status_code != 200:
        return None
    m = RX_NEXT.search(r.text)
    return json.loads(m.group(1)) if m else None


def brand_slugs(client, limiter, brand: str) -> list[str]:
    """Product slugs from every hub shape that resolves for this slug.

    ENUMERATION IS GOAT'S CEILING, NOT THE PRICE ROUTE. Measured
    2026-08-05: a hub embeds ~14-22 products in the served HTML and the
    rest of the grid is client-rendered, so `?page=2` returns the SAME
    22 slugs; product pages link no other products; there is no
    sitemap.xml (404); and /search plus every faceted query parameter is
    robots-disallowed. The plain GET is the calibrated route; a rendered
    grid is not collected.

    So breadth comes from the NUMBER OF HUBS, and a slug may name a
    brand hub, a silhouette hub, or both. Each shape is tried and the
    ones that resolve are unioned; a 404 shape simply contributes
    nothing.
    """
    out: list[str] = []
    for url in (f"{BASE}/sneakers/brand/{brand}",
                f"{BASE}/brand/{brand}",
                f"{BASE}/sneakers/silhouette/{brand}"):
        try:
            r = limiter.fetch(url, lambda u: client.get(u))
        except StopRoute:
            raise
        except Exception:                                      # noqa: BLE001
            continue
        if getattr(r, "status_code", None) == 200:
            out.extend(RX_SLUG.findall(r.text))
    seen, uniq = set(), []
    for s in out:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


def variant_rows(client, limiter, slug: str) -> tuple[dict, list[dict]]:
    """(product, variants) for one product slug, or ({}, [])."""
    url = f"{BASE}/sneakers/{slug}"
    r = limiter.fetch(url, lambda u: client.get(u))
    if getattr(r, "status_code", None) != 200:
        return {}, []
    m = RX_NEXT.search(r.text)
    if not m:
        return {}, []
    pt = json.loads(m.group(1)).get("props", {}).get("pageProps", {}).get("productTemplate") or {}
    tid = pt.get("id")
    if not tid:
        return {}, []
    vr = limiter.fetch(f"{BUY_BAR}?productTemplateId={tid}&countryCode=US",
                       lambda u: client.get(u, headers={"Accept": "application/json"}))
    if getattr(vr, "status_code", None) != 200:
        return pt, []
    try:
        variants = vr.json()
    except (json.JSONDecodeError, ValueError):
        return pt, []
    return pt, variants if isinstance(variants, list) else []


def _cents(obj) -> Decimal | None:
    if not isinstance(obj, dict):
        return None
    amt = obj.get("amount")
    return Decimal(amt) / 100 if isinstance(amt, int) and amt > 0 else None


LISTING_SQL = """
INSERT INTO resale_listings (source, listing_id, product_id, variant_id,
    brand, brand_raw, item_name, department, category, size_label,
    size_system, condition_raw, sku_style_code, canonical_url)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (source, listing_id) DO UPDATE SET
    item_name = EXCLUDED.item_name,
    brand = COALESCE(EXCLUDED.brand, resale_listings.brand),
    size_label = COALESCE(EXCLUDED.size_label, resale_listings.size_label),
    canonical_url = EXCLUDED.canonical_url
"""

SNAPSHOT_SQL = """
INSERT INTO listing_snapshots (source, listing_id, observed_at, status,
    sold_at, sold_at_precision, lowest_ask, asking_price, sold_price, currency)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (source, listing_id, observed_at) DO NOTHING
"""

RUN_SQL = """
INSERT INTO capture_runs (capture_id, source, capture_method, started_at,
    completed_at, query_manifest_json, access_basis, result_status)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
"""


def collect(conn, client, limiter, slug: str, observed: datetime,
            capture_id: str) -> int:
    pt, variants = variant_rows(client, limiter, slug)
    if not variants:
        return 0
    tid = pt.get("id")
    name = pt.get("name") or slug
    brand = pt.get("brandName")
    sku = pt.get("sku") or pt.get("styleId")
    listings, snaps = [], []
    for v in variants:
        size = (v.get("sizeOption") or {}).get("presentation")
        cond = v.get("shoeCondition") or "unknown"
        box = v.get("boxCondition") or ""
        if size is None:
            continue
        lid = f"{tid}:{size}:{cond}:{box}"
        ask = _cents(v.get("lowestPriceCents"))
        last_sold = _cents(v.get("lastSoldPriceCents"))
        stock = v.get("stockStatus")
        status = (ListingStatus.ACTIVE.value if stock and stock != "not_in_stock"
                  else ListingStatus.UNAVAILABLE.value)
        listings.append((SOURCE, lid, str(tid), lid, brand, brand, name,
                         None, "Sneakers", str(size), "US", cond, sku,
                         f"{BASE}/sneakers/{slug}"))
        # sold_at stays NULL: GOAT publishes the amount, never the moment.
        snaps.append((SOURCE, lid, observed, status, None, None,
                      ask, ask, last_sold, "USD"))
    with conn.cursor() as cur:
        cur.executemany(LISTING_SQL, listings)
        cur.executemany(SNAPSHOT_SQL, snaps)
    # One observation per VARIANT, because the variant is the record: the
    # buy_bar_data element carries stockStatus, boxCondition and
    # instantShipLowestPriceCents, none of which survive into the two
    # numeric columns this script maps. Flattening to one observation per
    # product would lose exactly the grain that makes GOAT worth having.
    for v in variants:
        size = (v.get("sizeOption") or {}).get("presentation")
        if size is None:
            continue
        lid = f"{tid}:{size}:{v.get('shoeCondition') or 'unknown'}:{v.get('boxCondition') or ''}"
        record_observation(
            conn, capture_id, source_record_id=lid, document=v,
            source_record_type="variant",
            requested_url=f"{BUY_BAR}?productTemplateId={tid}&countryCode=US",
            canonical_url=f"{BASE}/sneakers/{slug}",
            observed_at=observed, http_status=200)
    conn.commit()
    return len(snaps)


def main() -> int:
    # Run time, not import time: importing a script must not publish .env
    # into os.environ (tests import scripts/; see tests/conftest.py).
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    ap = argparse.ArgumentParser()
    ap.add_argument("--brands", nargs="*", default=list(DEFAULT_BRANDS))
    ap.add_argument("--max-products", type=int, default=25)
    args = ap.parse_args()

    print("scope gate: goat.com ->", classify_url(BASE + "/sneakers/x").value)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL not set", file=sys.stderr)
        return 2

    limiter = DomainRateLimiter(delay_seconds=3.0)
    # trust_env=False IS LOAD BEARING.
    #
    # httpx honours HTTPS_PROXY / ALL_PROXY from the environment by DEFAULT
    # (trust_env=True), so a client built after load_dotenv() can egress
    # through a proxy without one line of code saying so. This route is
    # calibrated as a plain direct GET, so the client pins trust_env=False
    # and says so here.
    client = httpx.Client(headers={"User-Agent": UA}, timeout=45,
                          follow_redirects=True, trust_env=False)
    total = 0
    with psycopg.connect(url) as conn:
        capture_id = open_capture_run(
            conn, source=SOURCE, capture_method=CaptureMethod.HTTP_GET.value,
            manifest={"brands": args.brands, "route": "buy_bar_data"})
        for brand in args.brands:
            slugs = brand_slugs(client, limiter, brand)[: args.max_products]
            got = 0
            for slug in slugs:
                observed = datetime.now(timezone.utc)
                try:
                    got += collect(conn, client, limiter, slug, observed, capture_id)
                except Exception as exc:                       # noqa: BLE001
                    conn.rollback()
                    print(f"    {slug[:44]:46s} ERROR {type(exc).__name__}: {exc}"[:150],
                          flush=True)
            total += got
            print(f"{brand:16s} products={len(slugs):3d} variants={got:5d} total={total:6d}",
                  flush=True)
        close_capture_run(conn, capture_id,
                          result_status="success" if total else "partial",
                          manifest={"brands": args.brands, "variants": total,
                                    "route": "buy_bar_data"})
    client.close()
    print(f"\nDONE  variant rows={total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
