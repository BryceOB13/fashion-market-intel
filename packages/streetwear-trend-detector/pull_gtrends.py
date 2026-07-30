#!/usr/bin/env python3
"""Pull Google Trends monthly interest for every lexicon entity, cached to
cache/gtrends/<entity>.parquet. pytrends rate-limits hard, so sleep between
pulls and retry with backoff. Safe to re-run; cached terms are skipped."""
import os
import time

import pandas as pd
from pytrends.request import TrendReq

import pipeline as pl

CACHE = os.path.join(pl.CACHE_DIR, "gtrends")
os.makedirs(CACHE, exist_ok=True)

TERM_OVERRIDES = pl.GT_TERM_OVERRIDES

TIMEFRAME = "2018-01-01 2026-06-01"

pt = TrendReq(hl="en-US", tz=0)
done, failed = 0, []
for entity in pl.LEXICON:
    path = os.path.join(CACHE, entity.replace(" ", "_") + ".parquet")
    if os.path.exists(path):
        done += 1
        continue
    term = TERM_OVERRIDES.get(entity, entity)
    ok = False
    for attempt in range(1, 5):
        try:
            pt.build_payload([term], timeframe=TIMEFRAME)
            d = pt.interest_over_time()
            if d.empty:
                d = pd.DataFrame(columns=["date", "search_interest"])
            else:
                d = (d.reset_index()[["date", term]]
                       .rename(columns={term: "search_interest"}))
            d["entity"] = entity
            d.to_parquet(path)
            print(f"ok  {entity} ({len(d)} rows)", flush=True)
            ok = True
            done += 1
            break
        except Exception as e:
            print(f"retry {attempt} {entity}: {str(e)[:120]}", flush=True)
            time.sleep(30 * attempt)
    if not ok:
        failed.append(entity)
    time.sleep(12)

print(f"DONE {done}/{len(pl.LEXICON)} cached; failed: {failed}", flush=True)
