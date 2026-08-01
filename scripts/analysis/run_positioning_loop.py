"""The full loop on real data: Reddit attention x StockX realized sales.

Attention comes from the 13-year Reddit rate series. Demand comes from
99,956 real StockX transactions, which are REALIZED SALES rather than asks,
so the demand side here is the strong kind of evidence.

The concept join is by term matching against the product name, which is
what limits this demonstration: StockX is 50 sneaker colorways, so only
footwear concepts can match. The same code lights up across all of fashion
once the Grailed archive harvest lands, because that supplies titles and
descriptions spanning every category.
"""
from __future__ import annotations

import pathlib

import duckdb

from fmi.analytics.positioning import DemandBasis, Position, cross_attention_and_demand

HERE = pathlib.Path(__file__).parent
USD = chr(36)

# Concept -> substrings that identify it in a StockX product name.
CONCEPT_MATCH = {
    "chunky sneakers": ("boost-350", "yeezy"),
    "low profile sneakers": ("air-force-1", "blazer"),
    "foam runners": ("foam",),
    "slides": ("slide",),
    "air max": ("air-max",),
    "retro basketball": ("jordan", "dunk"),
    "knit sneakers": ("primeknit", "flyknit", "sock-dart"),
    "off white collab": ("off-white",),
}

stockx = duckdb.connect(str(HERE / "stockx_analysis.duckdb"), read_only=True)
reddit = duckdb.connect()
reddit.execute(
    f"CREATE VIEW rates AS SELECT * FROM read_parquet('{HERE/'resurgence_rates.parquet'}')"
)

months = [m[0] for m in reddit.execute("SELECT DISTINCT ym FROM rates ORDER BY ym").fetchall()]
# StockX runs 2017-09 .. 2019-02, so the windows must sit inside that range
# for the two sides to describe the same period.
recent = [m for m in months if "2018-09" <= m <= "2019-02"]
prior = [m for m in months if "2018-03" <= m <= "2018-08"]
print(f"windows (equal length {len(recent)}): recent {recent[0]}..{recent[-1]} | "
      f"prior {prior[0]}..{prior[-1]}\n")

attention = [
    (c, ym, rate)
    for c, ym, rate in reddit.execute(
        "SELECT term, ym, rate FROM rates WHERE ym >= '2018-03' AND ym <= '2019-02'"
    ).fetchall()
    if c in CONCEPT_MATCH
]

demand = []
rows = stockx.execute(
    "SELECT product_id, strftime(sold_date,'%Y-%m') ym, CAST(sold_price AS DOUBLE) "
    "FROM stockx_transactions WHERE sold_date >= DATE '2018-03-01'"
).fetchall()
for product, ym, price in rows:
    p = (product or "").lower()
    for concept, needles in CONCEPT_MATCH.items():
        if any(n in p for n in needles):
            demand.append((concept, ym, price))

print(f"attention rows: {len(attention):,}   demand rows (realized sales): {len(demand):,}\n")

results = cross_attention_and_demand(
    attention, demand, recent, prior, demand_basis=DemandBasis.REALIZED_SALE
)

order = {
    Position.PREMIUM_HEATING: 0, Position.QUIET_PREMIUM: 1,
    Position.MAINSTREAMING: 2, Position.DECLINING: 3,
    Position.STABLE: 4, Position.UNKNOWN: 5,
}
results.sort(key=lambda r: (order[r.position], r.concept))

print(f"{'concept':22s} {'position':17s} {'attn':>7} {'price':>7} {'items':>7}")
print("-" * 72)
for r in results:
    a = f"{r.attention_ratio:.2f}x" if r.attention_ratio else "-"
    p = f"{r.price_ratio:.2f}x" if r.price_ratio else "-"
    n = f"{r.matched_items_recent}/{r.matched_items_prior}"
    print(f"{r.concept[:21]:22s} {r.position.value:17s} {a:>7} {p:>7} {n:>7}")

print("\nreasons:")
for r in results:
    if r.position not in (Position.UNKNOWN, Position.STABLE):
        print(f"  {r.concept}: {r.reason}")
        if r.price_recent and r.price_prior:
            print(f"      median sale {USD}{r.price_prior:.0f} -> {USD}{r.price_recent:.0f}")
