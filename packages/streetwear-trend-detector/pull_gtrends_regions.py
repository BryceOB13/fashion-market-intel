#!/usr/bin/env python3
"""Cache Google Trends BY-REGION interest for each lexicon entity.

Two granularities, both cached under cache/gtrends_regions/:
  <entity>__country.parquet  country-level interest_by_region snapshot
  <entity>__geo_<CC>.parquet monthly time series scoped to one country,
                             for the key markets below (lets you see where
                             a trend broke first, not just where it is now)

pytrends rate-limits hard; safe to re-run, cached files are skipped.
"""
import os
import time

import pandas as pd
from pytrends.request import TrendReq

import pipeline as pl

CACHE = os.path.join(pl.CACHE_DIR, "gtrends_regions")
os.makedirs(CACHE, exist_ok=True)

KEY_MARKETS = ["US", "GB", "JP", "KR", "PH", "DE", "FR", "AU", "CA", "IN"]
TIMEFRAME = "2018-01-01 2026-06-01"
TERM_OVERRIDES = pl.GT_TERM_OVERRIDES

pt = TrendReq(hl="en-US", tz=0)


def cached_pull(path, fn):
    if os.path.exists(path):
        return True
    for attempt in range(1, 5):
        try:
            d = fn()
            d.to_parquet(path)
            return True
        except Exception as e:
            print(f"retry {attempt} {os.path.basename(path)}: {str(e)[:100]}",
                  flush=True)
            time.sleep(30 * attempt)
    return False


failed = []

# Pass 1: country-level snapshot per entity (36 requests, cheap, do all).
for entity in pl.LEXICON:
    term = TERM_OVERRIDES.get(entity, entity)
    slug = entity.replace(" ", "_")

    def country_snapshot():
        pt.build_payload([term], timeframe=TIMEFRAME)
        d = pt.interest_by_region(resolution="COUNTRY", inc_low_vol=True)
        d = d[d[term] > 0].reset_index().rename(columns={term: "interest",
                                                          "geoName": "country"})
        d["entity"] = entity
        return d

    path = os.path.join(CACHE, f"{slug}__country.parquet")
    if not os.path.exists(path):
        if not cached_pull(path, country_snapshot):
            failed.append(f"{entity}:country")
        time.sleep(12)
    print(f"snapshot {entity}", flush=True)

# Pass 2: monthly series per key market (many requests; runs after all
# snapshots so an interrupted run still leaves complete pass-1 coverage).
for entity in pl.LEXICON:
    term = TERM_OVERRIDES.get(entity, entity)
    slug = entity.replace(" ", "_")
    for cc in KEY_MARKETS:
        def geo_series(cc=cc):
            pt.build_payload([term], timeframe=TIMEFRAME, geo=cc)
            d = pt.interest_over_time()
            if d.empty:
                return pd.DataFrame(columns=["date", "search_interest",
                                             "entity", "geo"])
            d = (d.reset_index()[["date", term]]
                   .rename(columns={term: "search_interest"}))
            d["entity"], d["geo"] = entity, cc
            return d

        path = os.path.join(CACHE, f"{slug}__geo_{cc}.parquet")
        if not os.path.exists(path):
            if not cached_pull(path, geo_series):
                failed.append(f"{entity}:{cc}")
            time.sleep(12)
    print(f"geo series {entity}", flush=True)

print(f"DONE; failed: {failed}", flush=True)
