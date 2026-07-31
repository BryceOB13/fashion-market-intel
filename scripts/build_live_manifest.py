"""Build the targeted live-collection manifest (Workstream A).

Attribute names are verified against the live index rather than assumed,
because Algolia fails silently on both of the plausible mistakes here:

- ``brand_name`` does not exist. The brand attribute is ``designers.name``.
  A filter on a non-existent attribute returns 0 hits, not an error.
- ``price_updated_at`` is an ISO-8601 STRING. Numeric comparison against a
  string attribute also returns 0 hits. The numeric form is
  ``price_updated_at_i`` (epoch seconds).

Both were measured live 2026-07-30: brand_name:"Supreme" -> 0,
designers.name:"Supreme" -> 69,829.

Partitions that cannot be split below the pagination cap are emitted with
status="truncated" rather than aborting the build, so the manifest records
what is reachable instead of failing closed.

Run:
    python scripts/build_live_manifest.py
    python scripts/build_live_manifest.py --max-hits 900 --out data/manifests/...
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fmi.capture.apis.grailed_algolia import CredentialResolver, GrailedAlgoliaClient
from fmi.capture.apis.partition_planner import PartitionPlanner, save_manifest

BRANDS = [
    "Supreme", "Nike", "Jordan Brand", "Adidas", "Yeezy", "Palace",
    "Off-White", "Balenciaga", "Gucci", "Louis Vuitton", "Fear Of God",
    "Stone Island", "Rolex", "Patek Philippe", "Audemars Piguet",
]

PRICE_BANDS = [
    "price >= 500 AND price < 1000",
    "price >= 1000 AND price < 5000",
    "price >= 5000 AND price < 1000000000",
]

DEFAULT_OUT = "data/manifests/grailed/partitions_live.json"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-hits", type=int, default=900)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--recent-days", type=int, default=7)
    # Planning costs ~2 requests per emitted partition, so an unbounded group
    # silently turns into hours of queries. Groups above this are reported and
    # skipped rather than stalling the build -- measured live, the 7-day
    # recency window covers 9.08M listings (93% of the index), which alone
    # would need ~10k partitions and ~3 hours to plan.
    ap.add_argument("--max-plan-hits", type=int, default=250_000)
    args = ap.parse_args()

    resolver = CredentialResolver()
    client = GrailedAlgoliaClient(resolver, index="listings_active")
    planner = PartitionPlanner(client, max_hits=args.max_hits, allow_truncation=True)

    cutoff = int((datetime.now(timezone.utc) - timedelta(days=args.recent_days)).timestamp())
    groups: list[tuple[str, str]] = [
        ("recent", f"price_updated_at_i >= {cutoff}"),
    ]
    groups += [("brand", f'designers.name:"{brand}"') for brand in BRANDS]
    groups += [("price_band", band) for band in PRICE_BANDS]

    partitions = []
    seen: set[str] = set()
    for label, base_filter in groups:
        total = int(client.search(filters=base_filter, hits_per_page=0).get("nbHits") or 0)
        if total == 0:
            print(f"  {label:10s} {base_filter[:52]:54s} EMPTY - skipped")
            continue
        if total > args.max_plan_hits:
            print(f"  {label:10s} {base_filter[:52]:54s} {total:>9,} hits "
                  f"-> SKIPPED (over --max-plan-hits={args.max_plan_hits:,}; "
                  f"~{total // args.max_hits * 2:,} queries to plan)")
            continue
        planned = planner.plan(base_filter)
        fresh = [p for p in planned if p.partition_id not in seen]
        seen.update(p.partition_id for p in fresh)
        truncated = sum(1 for p in fresh if p.status == "truncated")
        partitions.extend(fresh)
        print(f"  {label:10s} {base_filter[:52]:54s} {total:>9,} hits "
              f"-> {len(fresh):>4} partitions ({truncated} truncated)")

    destination = save_manifest(partitions, args.out)
    reachable = sum(p.expected_count for p in partitions)
    n_trunc = sum(1 for p in partitions if p.status == "truncated")
    print(f"\nmanifest        : {destination}")
    print(f"partitions      : {len(partitions):,} ({n_trunc} truncated)")
    print(f"reachable rows  : {reachable:,}")
    client.close()


if __name__ == "__main__":
    main()
