"""Detect archive resurgence: real early attention, a lull, then a return.

Distinguishes three shapes, because a manufacturer should act on them
differently:

  RESURGENCE  had a genuine early peak, went quiet for a sustained stretch,
              and is now back up. This is the archive signal worth cutting
              a collection against.
  BREAKOUT    rising now with no meaningful history. New, not returning.
  FADING      was big, is down, has not come back.

All rates are mentions per million archive comments in that month, so
platform growth cannot masquerade as a trend.
"""
from __future__ import annotations

import os
import pathlib
import sys

import duckdb
from collections import Counter

HERE = pathlib.Path(__file__).parent
SW = pathlib.Path(os.environ.get(
    "FMI_STREETWEAR_DIR",
    pathlib.Path(__file__).resolve().parents[2] / "packages" / "streetwear-trend-detector",
))
sys.path.insert(0, str(SW))
from pipeline import LEXICON  # noqa: E402

TIERS = {k: v["tier"] for k, v in LEXICON.items()}

RECENT_MONTHS = 12   # the window we call "now"
LULL_MONTHS = 24     # dormancy window immediately before that
PCT = chr(37)

c = duckdb.connect()
c.execute(f"CREATE VIEW r AS SELECT * FROM read_parquet('{HERE/'resurgence_rates.parquet'}')")
months = [m[0] for m in c.execute("SELECT DISTINCT ym FROM r ORDER BY ym").fetchall()]
recent = months[-RECENT_MONTHS:]
lull = months[-(RECENT_MONTHS + LULL_MONTHS):-RECENT_MONTHS]
early = months[:-(RECENT_MONTHS + LULL_MONTHS)]
print(f"archive months {months[0]} .. {months[-1]}  (n={len(months)})")
print(f"  early : {early[0]}..{early[-1]}")
print(f"  lull  : {lull[0]}..{lull[-1]}")
print(f"  recent: {recent[0]}..{recent[-1]}\n")

def lit(xs):
    """SQL literal list from an iterable of month stamps."""
    return ", ".join(f"'{x}'" for x in xs)
c.execute(f"""
CREATE TABLE eras AS
SELECT term,
       max(CASE WHEN ym IN ({lit(early)})  THEN rate END) AS early_peak,
       avg(CASE WHEN ym IN ({lit(early)})  THEN rate END) AS early_avg,
       avg(CASE WHEN ym IN ({lit(lull)})   THEN rate END) AS lull_avg,
       avg(CASE WHEN ym IN ({lit(recent)}) THEN rate END) AS recent_avg,
       sum(hits) AS total_hits
FROM r GROUP BY term
""")

rows = c.execute("""
SELECT term, early_peak, early_avg, lull_avg, recent_avg, total_hits,
       CASE WHEN lull_avg > 0 THEN recent_avg / lull_avg END AS revival,
       CASE WHEN early_peak > 0 THEN lull_avg / early_peak END AS dormancy_depth
FROM eras
WHERE total_hits >= 400 AND recent_avg IS NOT NULL AND lull_avg IS NOT NULL
""").fetchall()

resurgence, breakout, fading = [], [], []
for term, peak, eavg, lavg, ravg, hits, revival, depth in rows:
    if revival is None or depth is None:
        continue
    had_history = (peak or 0) > 0 and (eavg or 0) > 0
    # A lull is only a lull if it sat well under the historical peak.
    was_dormant = depth < 0.60
    returning = revival >= 1.25
    tier = TIERS.get(term, "?")
    rec = (term, tier, peak, lavg, ravg, revival, depth, hits)
    if had_history and was_dormant and returning:
        resurgence.append(rec)
    elif returning and (eavg or 0) < (lavg or 0) * 0.75:
        breakout.append(rec)
    elif revival < 0.80:
        fading.append(rec)

def show(title, recs, n=12):
    print(f"=== {title} ({len(recs)}) ===")
    if not recs:
        print("  (none)\n")
        return
    print(f"  {'concept':26s} {'tier':13s} {'lull':>7} {'now':>7} {'revival':>8} {'dormancy':>9}")
    for t, tier, peak, lavg, ravg, rev, depth, hits in recs[:n]:
        print(f"  {t[:25]:26s} {tier[:12]:13s} {lavg:>7.1f} {ravg:>7.1f} "
              f"{rev:>7.2f}x {depth*100:>7.0f}{PCT}")
    print()

resurgence.sort(key=lambda x: -x[5])
breakout.sort(key=lambda x: -x[5])
fading.sort(key=lambda x: x[5])
show("ARCHIVE RESURGENCE: had history, went quiet, coming back", resurgence)
show("BREAKOUT: rising with no real history", breakout, 8)
show("FADING: was big, has not returned", fading, 8)

print("=== CLUSTER CONFIRMATION (resurgence concentrated by tier) ===")
tier_res = Counter(r[1] for r in resurgence)
tier_all = Counter(TIERS.get(r[0], "?") for r in rows)
print(f"  {'tier':14s} {'resurging':>10} {'tracked':>8} {'share':>7}")
for tier, n in tier_res.most_common():
    tot = tier_all.get(tier, 0)
    share = 100.0 * n / tot if tot else 0
    print(f"  {tier[:13]:14s} {n:>10} {tot:>8} {share:>6.0f}{PCT}")
