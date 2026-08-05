"""The retail ladder read -- where a collection's prices stand, and against whom.

Answers three questions in one report: which reference
brands sit at each style's price point, what the corpus at that price
point says about itself (materials and marketing language), and the
ladder of rungs per macro-category so "do we hit the $X rung with A/B
or the $Y rung with C/D" is a lookup rather than a debate.

The ladder itself is the product feature
(fmi.analytics.price_ladder.place_collection): it takes bare
(name, price, category) tuples, so this script is only a collection
loader plus a renderer. The collection is supplied with --collection.

References are LIVE FIRST. The default read is
fmi.analytics.price_ladder.DEFAULT_TIERS = live_retail (the brand's own
storefront price, read live) + seller_declared (a resale seller's typed
original_price -- wide, noisy, and falsified by the module's admission
filter). The third tier, archived_msrp (SSENSE MSRP read off Internet
Archive captures), is EXCLUDED by default and only appears when asked
for with --tiers, because those rows are a median 378 days old (measured
2026-08-05, N=556) and are not refreshed from a live source. Archived
references are an explicit choice, never a default.

No median blends the tiers without its composition printed beside it,
and every blended rung also prints one median PER TIER, because a number
that forgets its provenance becomes a fact.

Two reads at each occupied rung, held against each other: what the
garments ARE (fiber blends, country of manufacture) and what the sellers
SAY (distinctive marketing language). Only live_retail rows state
composition and origin, so the manufacturing read prints its coverage
first -- a rung with no live rows says so instead of describing nothing.

Usage:
    python scripts/price_ladder.py --collection my_line.json
    python scripts/price_ladder.py --collection my_line.json --db my.duckdb
    python scripts/price_ladder.py --collection my_line.json --tiers live_retail,archived_msrp

--collection points at a JSON list of {"name", "price", "category"}
objects (price null for a not-yet-priced style; category one of the
seven macro buckets). --db points at a local DuckDB file and requires
DATABASE_URL to be unset: a cloud DSN silently overriding an explicit
local file is exactly the kind of fallback this repo refuses.
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import pathlib
import sys
from collections import defaultdict

sys.path.insert(0, "src")


def _load_collection(path: str) -> list[tuple[str, float | None, str]]:
    """Read a user collection: JSON list of {name, price, category}.

    Exactly those three keys per entry -- a misspelled or extra key is
    refused loudly rather than ignored, because an ignored "price_usd"
    key would silently report every style as unpriced. price may be null
    for a not-yet-priced style; category validity is enforced by
    place_collection, which names the seven buckets in its refusal.
    """
    raw = json.loads(pathlib.Path(path).read_text())
    if not isinstance(raw, list) or not raw:
        raise SystemExit(
            f"--collection {path}: expected a non-empty JSON list of "
            '{"name", "price", "category"} objects'
        )
    styles = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict) or set(entry) != {
            "name", "price", "category",
        }:
            raise SystemExit(
                f"--collection {path}: entry {i} must have exactly the keys "
                f'"name", "price", "category"; got {entry!r}'
            )
        styles.append((entry["name"], entry["price"], entry["category"]))
    return styles


def _fmt_brands(brands, top=6):
    if not brands:
        return "(no brand clears the 5-row cohort bar)"
    return ", ".join(f"{b['brand']} ({b['n']})" for b in brands[:top])


def _fmt_tiers(tiers: dict) -> str:
    return ", ".join(f"{t}={n}" for t, n in sorted(tiers.items()))


def _fmt_tier_medians(medians: dict) -> str:
    return ", ".join(f"{t} ${v:.0f}" for t, v in sorted(medians.items()))


def _pin_search_path(conn) -> None:
    """Make unqualified table names mean the corpus, on Neon's pooler.

    On a pooled endpoint (PgBouncer) a backend can carry another
    session's TEMP TABLE with the same name as a corpus table, and
    PostgreSQL searches the temp schema BEFORE search_path for unqualified
    names, so `SELECT ... FROM resale_listings` can silently read the temp
    table instead of the corpus. Listing pg_temp explicitly at the END of
    search_path demotes it below public.

    Harmless and skipped on DuckDB, which has no pg_temp.
    """
    try:
        conn.execute("SET search_path TO public, pg_temp")
    except Exception:  # noqa: BLE001 - DuckDB and any non-PG engine
        return


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Retail price ladder report for a collection."
    )
    parser.add_argument(
        "--collection",
        required=True,
        help='path to a JSON list of {"name", "price", "category"}',
    )
    parser.add_argument(
        "--db",
        help="path to a local DuckDB file holding the reference corpus; "
             "requires DATABASE_URL to be unset",
    )
    parser.add_argument(
        "--tiers",
        help="comma-separated quality tiers to read (default: "
             "live_retail,seller_declared). Naming archived_msrp opts "
             "into archived SSENSE rows that are a median 378 days old "
             "-- an explicit choice, never a default",
    )
    args = parser.parse_args()

    if args.db:
        # An explicit local file and a configured cloud DSN cannot both
        # win; connect() would silently prefer the DSN, so refuse first.
        if os.environ.get("DATABASE_URL"):
            raise SystemExit(
                "--db names a local DuckDB file but DATABASE_URL is set "
                "and would silently win; unset it to read the local file"
            )
    else:
        from dotenv import load_dotenv

        load_dotenv(".env")

    # The module logs its exclusion counts; surface them in the report
    # so no filtered row disappears silently.
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    from fmi.analytics.price_ladder import (
        DEFAULT_TIERS,
        QUALITY_TIERS,
        place_collection,
        retail_references,
        rung_manufacturing,
        rung_references,
    )
    from fmi.db.connection import connect

    if args.tiers:
        tiers = tuple(t.strip() for t in args.tiers.split(",") if t.strip())
    else:
        tiers = DEFAULT_TIERS

    label = pathlib.Path(args.collection).stem.upper()
    styles = _load_collection(args.collection)

    conn = connect(args.db) if args.db else connect()
    try:
        _pin_search_path(conn)
        rows = retail_references(conn, tiers=tiers)
    finally:
        conn.close()
    if not rows:
        raise SystemExit(
            f"no reference rows for tiers {list(tiers)}: the ladder has "
            "nothing to stand on. Check the corpus before reading any "
            "number below as a market fact."
        )
    report = place_collection(rows, styles)
    by_macro: dict[str, list] = defaultdict(list)
    for row in rows:
        by_macro[row["macro_category"]].append(row)

    today = datetime.date.today().isoformat()
    print()
    print(f"{label} RETAIL PRICE LADDER")
    print(
        f"references: {report['references']} admitted "
        f"(measured {today}, house method)"
    )
    print(f"TIERS READ: {', '.join(tiers)}")
    print(f"QUALITY TIERS: {_fmt_tiers(report['tier_counts'])}")
    for tier in tiers:
        spec = QUALITY_TIERS.get(tier)
        if spec:
            print(f"  {tier}: {spec['what']}")
    skipped = [t for t in QUALITY_TIERS if t not in tiers]
    if skipped:
        print(
            "  NOT READ (excluded by default; --tiers to include): "
            + ", ".join(skipped)
        )
    print(
        "  Rungs print their own tier mix AND a median per tier wherever "
        "the mix is not pure; no median blends tiers without that label."
    )

    from fmi.analytics.price_ladder import parse_composition, parse_made_in

    composition_by_tier = {
        tier: sum(
            1
            for r in rows
            if r["quality_tier"] == tier and parse_composition(r)
        )
        for tier in report["tier_counts"]
    }
    origin_by_tier = {
        tier: sum(
            1
            for r in rows
            if r["quality_tier"] == tier and parse_made_in(r)[0]
        )
        for tier in report["tier_counts"]
    }
    print(
        f"MANUFACTURING coverage by tier (measured {today}) -- "
        "composition: "
        + ", ".join(
            f"{tier} {composition_by_tier[tier]}/{n}"
            for tier, n in sorted(report["tier_counts"].items())
        )
        + " | country of origin: "
        + ", ".join(
            f"{tier} {origin_by_tier[tier]}/{n}"
            for tier, n in sorted(report["tier_counts"].items())
        )
    )
    print(
        "  Coverage at 0 for a tier means that source states neither, and "
        "the rung reads below will say so rather than describe nothing."
    )
    print()

    for macro, reason in report["not_built"].items():
        print(f"  {macro}: {reason}")

    ladder = report["ladder"]
    print()
    print("## THE LADDERS")
    for macro in sorted(ladder):
        rungs = ladder[macro]
        print(f"\n{macro}  ({len(by_macro[macro])} refs, k={rungs[0]['k']})")
        print(f"  {'rung':6s} {'band p10-p90':>16s} {'median':>8s} {'n':>6s}  brands")
        for rung in rungs:
            band = f"${rung['band_low']:.0f}-${rung['band_high']:.0f}"
            print(
                f"  {rung['name']:6s} {band:>16s} "
                f"${rung['median']:>7.0f} {rung['n']:>6d}  "
                f"{_fmt_brands(rung['brands'])}"
            )
            if len(rung["quality_tiers"]) > 1:
                print(
                    f"  {'':6s} tier mix: {_fmt_tiers(rung['quality_tiers'])}"
                    f"  |  median per tier: "
                    f"{_fmt_tier_medians(rung['tier_medians'])}"
                )

    print()
    print(f"## THE COLLECTION, PLACED  ({len(report['placements'])} styles)")
    placed_rungs: dict[tuple[str, int], dict] = {}
    for entry in report["placements"]:
        name, price, macro = entry["name"], entry["price"], entry["macro_category"]
        print(f"\n{name}  [{macro}]")
        if entry["placement"] is None:
            print(f"  {entry['reason']}")
            if entry["rung_menu"]:
                menu = "; ".join(
                    f"{r['name']} median ${r['median']:.0f} "
                    f"({_fmt_brands(r['brands'], top=2)})"
                    for r in entry["rung_menu"]
                )
                print(f"  rung menu for pricing it: {menu}")
            continue
        placement = entry["placement"]
        rung = placement["rung"]
        placed_rungs[(macro, rung["index"])] = rung
        print(
            f"  ${price:.0f} -> {rung['name']} "
            f"(band ${rung['band_low']:.0f}-${rung['band_high']:.0f}, "
            f"median ${rung['median']:.0f}, n={rung['n']}, "
            f"{placement['band_position']})"
        )
        if len(rung["quality_tiers"]) > 1:
            print(
                f"  rung tier mix: {_fmt_tiers(rung['quality_tiers'])}"
                f"  |  median per tier: "
                f"{_fmt_tier_medians(rung['tier_medians'])}"
            )
        print(f"  cohort: {_fmt_brands(placement['cohort'])}")
        below, above = placement["below"], placement["above"]
        down = (
            f"down: {below['name']} median ${below['median']:.0f}"
            if below else "down: (floor of the ladder)"
        )
        up = (
            f"up: {above['name']} median ${above['median']:.0f} "
            f"(headroom ${placement['headroom_to_next']:.0f})"
            if above else "up: (top of the ladder)"
        )
        print(f"  {down}   {up}")

    print()
    print(
        "## THE OCCUPIED RUNGS: MANUFACTURING AGAINST MARKETING"
    )
    print(
        "   what the garment IS (composition, origin -- stated only by "
        "live_retail) held against what the seller SAYS (distinctive "
        "marketing language, house method v2: brand-template suppression)"
    )
    for (macro, _), rung in sorted(placed_rungs.items()):
        # Rows were fetched once above; every rung reads the same corpus
        # instant instead of re-querying per rung.
        refs = rung_references(by_macro[macro], rung, limit=12)
        made = rung_manufacturing(by_macro[macro], rung, limit=6)
        coverage = made["composition_coverage"]
        print(f"\n{rung['label']}  (in-band refs: {refs['n_in_band']})")
        print(f"  in-band tier mix: {_fmt_tiers(coverage['in_band_by_tier'])}")

        # MANUFACTURING -- coverage before any claim.
        n_comp = coverage["rows_with_composition"]
        print(
            f"  MANUFACTURING coverage: composition on {n_comp}/"
            f"{coverage['rows_in_band']} in-band rows "
            f"({_fmt_tiers(coverage['by_tier']) or 'no tier states it'}); "
            f"origin on {made['made_in']['rows_with_origin']}/"
            f"{coverage['rows_in_band']}"
        )
        if made["top_blends"]:
            print(
                "  blends: "
                + "; ".join(
                    f"{b['blend']} ({b['n']})" for b in made["top_blends"][:4]
                )
            )
            print(
                "  fibers: "
                + ", ".join(
                    f"{f['fiber']} ({f['n']})" for f in made["top_fibers"][:6]
                )
            )
        else:
            print(
                "  blends: none stated at this rung -- no live_retail row "
                "lands in this band, so this rung has NO manufacturing read"
            )
        if made["made_in"]["distribution"]:
            print(
                "  made in: "
                + ", ".join(
                    f"{c['country']} ({c['n']})"
                    for c in made["made_in"]["distribution"]
                )
                + f"  [read from {_fmt_tiers(made['made_in']['read_from'])}]"
            )
        else:
            print("  made in: unstated at this rung")
        if made["unrecognized_terms"]:
            print(
                "  percent-terms not read as fibers (vocabulary audit): "
                + ", ".join(
                    f"{t['term']} ({t['n']})"
                    for t in made["unrecognized_terms"][:6]
                )
            )

        # MARKETING -- the same rung, the other direction.
        terms = ", ".join(t["term"] for t in refs["distinctive_terms"][:8])
        print(f"  MARKETING language: {terms or '(no term clears the 3-doc bar)'}")
        if refs["template_suppressed"]:
            print(
                "  suppressed as one brand's listing template: "
                + ", ".join(refs["template_suppressed"][:8])
            )
        for ex in refs["examples"][:3]:
            materials = (
                ", ".join(ex["materials"]) if ex["materials"] else "unstated"
            )
            print(
                f"  e.g. {ex['brand']}: {ex['item_name']} -- "
                f"${ex['retail_price']:.0f} ({ex['quality_tier']}), "
                f"materials: {materials}"
            )


if __name__ == "__main__":
    main()
