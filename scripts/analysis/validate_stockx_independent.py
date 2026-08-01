"""Independent validation: original CSV -> pure Python -> compare to DuckDB.

This deliberately shares no code with the import path. It reads the raw
file with the csv module, computes with statistics.median and a hand
written least squares slope, and only then asks DuckDB what it thinks. A
match means the import, the type casts and the metric SQL all preserved
the arithmetic, checked from the source file rather than from the database
the import produced.
"""
from __future__ import annotations

import csv
import datetime as dt
import math
import os
import pathlib
import statistics

import duckdb

HERE = pathlib.Path(__file__).parent
CSV = pathlib.Path(os.environ.get("FMI_STOCKX_CSV", "data/stockx.csv"))
# DB and CSV paths come from the environment so these scripts are runnable
# from anywhere; the analysis database is a working artifact, not repo data.
DB = pathlib.Path(os.environ.get("FMI_STOCKX_DB", "data/stockx_analysis.duckdb"))
AS_OF = dt.date(2019, 2, 13)
WINDOW = 180
EPOCH = dt.date(1970, 1, 1)


def least_squares_slope(xs: list[float], ys: list[float]) -> float:
    """Ordinary least squares slope of y on x, written out explicitly."""
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    return num / den


# ---- read the ORIGINAL file with the stdlib only ----------------------
rows: list[dict] = []
with open(CSV, newline="", encoding="utf-8") as fh:
    for rec in csv.DictReader(fh):
        try:
            price = float(rec["SalesPrice"])
            date = dt.date.fromisoformat(rec["OrderDate"].strip())
        except (ValueError, KeyError):
            continue
        rows.append({
            "product": rec["Sneaker Name"].strip(),
            "date": date,
            "price": price,
            "retail": float(rec["RetailPrice"]) if rec.get("RetailPrice") else None,
            "brand": rec["Brand"].strip(),
        })

print(f"python read {len(rows):,} usable rows from the original CSV")
con = duckdb.connect(str(DB), read_only=True)
results: list[tuple[str, str, float, float]] = []

# 1. total row count
results.append((
    "row count", "all",
    float(len(rows)),
    float(con.execute("SELECT count(*) FROM sale_events").fetchone()[0]),
))

# 2. sum of prices
results.append((
    "sum of sold_price", "all",
    round(sum(r["price"] for r in rows), 2),
    float(con.execute("SELECT round(sum(sold_price),2) FROM sale_events").fetchone()[0]),
))

# 3. distinct products
results.append((
    "distinct products", "all",
    float(len({r["product"] for r in rows})),
    float(con.execute("SELECT count(DISTINCT product_id) FROM sale_events").fetchone()[0]),
))

# 4. overall median
results.append((
    "median sold_price", "all",
    round(statistics.median([r["price"] for r in rows]), 2),
    float(con.execute("SELECT round(median(sold_price),2) FROM sale_events").fetchone()[0]),
))

# 5. brand medians
for brand in sorted({r["brand"] for r in rows}):
    vals = [r["price"] for r in rows if r["brand"] == brand]
    results.append((
        "brand median", brand,
        round(statistics.median(vals), 2),
        float(con.execute(
            "SELECT round(median(sold_price),2) FROM stockx_transactions WHERE brand=?",
            [brand]).fetchone()[0]),
    ))

# 6. per-product median and price velocity in the 180 day window
window = [r for r in rows if AS_OF - dt.timedelta(days=WINDOW) < r["date"] <= AS_OF]
counts: dict[str, int] = {}
for r in window:
    counts[r["product"]] = counts.get(r["product"], 0) + 1
top = sorted(counts, key=counts.get, reverse=True)[:5]

for product in top:
    vals = [r["price"] for r in window if r["product"] == product]
    results.append((
        "median (180d)", product[:34],
        round(statistics.median(vals), 2),
        float(con.execute(
            "SELECT round(median(sold_price),2) FROM stockx_transactions "
            "WHERE product_id=? AND sold_date <= ? AND sold_date > ?",
            [product, AS_OF, AS_OF - dt.timedelta(days=WINDOW)]).fetchone()[0]),
    ))

for product in top:
    pts = [r for r in window if r["product"] == product]
    xs = [float((r["date"] - EPOCH).days) for r in pts]
    ys = [math.log(r["price"]) for r in pts]
    results.append((
        "velocity ln slope/day", product[:34],
        round(least_squares_slope(xs, ys), 8),
        float(con.execute(
            "SELECT round(regr_slope(ln(CAST(sold_price AS DOUBLE)), "
            "epoch(sold_date)/86400.0), 8) FROM stockx_transactions "
            "WHERE product_id=? AND sold_date <= ? AND sold_date > ?",
            [product, AS_OF, AS_OF - dt.timedelta(days=WINDOW)]).fetchone()[0]),
    ))

TOL = 1e-6
print()
print(f"{'check':24s} {'scope':36s} {'python':>16s} {'duckdb':>16s}  verdict")
print("-" * 100)
failures = 0
for name, scope, py, duck in results:
    ok = abs(py - duck) <= max(TOL, abs(duck) * 1e-9)
    if not ok:
        failures += 1
    print(f"{name:24s} {scope:36s} {py:>16,.8g} {duck:>16,.8g}  {'PASS' if ok else 'FAIL'}")
print("-" * 100)
print(f"{len(results) - failures} of {len(results)} independent checks agree"
      + ("" if failures == 0 else f"; {failures} DISAGREE"))
