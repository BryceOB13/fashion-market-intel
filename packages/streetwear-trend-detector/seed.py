#!/usr/bin/env python3
"""Incremental seeder: grow the local fashion-sub subset over time.

Reads the archive's own manifest (stats.csv) to see which months exist
upstream, compares against data/subset/<kind>/<YYYY-MM>.parquet, and pulls
whatever is missing, in priority order. Safe to re-run whenever: cached
months are skipped, so as the archive's upload pipeline commits new months
(comments 2021-05+, submissions 2022+), re-running this picks them up.

Usage: uv run python seed.py [--plan]   (--plan prints the todo list and exits)
"""
import os
import sys
import time

import pipeline as pl

STATS_URL = "https://huggingface.co/datasets/open-index/arctic/raw/main/stats.csv"

# (kind, start, end) in priority order; end=None means latest available.
# Overlaps are fine, months are deduped and cached months skipped.
PRIORITIES = [
    ("submissions", "2023-12", None),        # live watchlist window
    ("comments",    "2018-01", None),        # backtest core + future uploads
    ("comments",    "2013-01", "2017-12"),   # deep history
    ("submissions", "2013-01", "2021-12"),   # era submissions signal
]

con = pl.connect(threads=8)


def fetch_manifest():
    import csv
    import io
    import requests  # ships with pytrends; carries certifi CA bundle
    for attempt in range(1, 6):
        try:
            r = requests.get(STATS_URL, timeout=60)
            r.raise_for_status()
            rows = list(csv.DictReader(io.StringIO(r.text)))
            return {(row["type"], f"{int(row['year']):04d}-{int(row['month']):02d}")
                    for row in rows}
        except Exception as e:
            print(f"manifest attempt {attempt} failed: {str(e)[:120]}", flush=True)
            time.sleep(45 * attempt)
    raise RuntimeError("could not fetch stats.csv")


avail = fetch_manifest()

todo, seen = [], set()
for kind, start, end in PRIORITIES:
    kind_months = sorted(ym for k, ym in avail if k == kind)
    if not kind_months:
        continue
    end = end or kind_months[-1]
    for ym in pl.month_range(start, end):
        key = (kind, ym)
        if key in seen or key not in avail:
            continue
        seen.add(key)
        if not os.path.exists(pl.subset_path(kind, ym)):
            todo.append(key)

print(f"archive has {len(avail)} (kind, month) pairs; "
      f"{len(seen) - len(todo)} already local; {len(todo)} to pull", flush=True)
if "--plan" in sys.argv:
    for kind, ym in todo:
        print(f"  {kind} {ym}")
    sys.exit(0)

t0, pulled = time.time(), 0
for i, (kind, ym) in enumerate(todo, 1):
    for attempt in range(1, 8):
        try:
            n, secs = pl.build_month(con, kind, ym)
            break
        except Exception as e:
            print(f"[{kind} {ym}] attempt {attempt} failed: {str(e)[:180]}",
                  flush=True)
            if attempt == 7:
                raise
            time.sleep(60 * attempt)
            con = pl.connect(threads=8)
    pulled += 1
    print(f"[{i}/{len(todo)}] {kind} {ym}: {n:,} rows ({secs:.0f}s)", flush=True)
    time.sleep(6)  # brief drain of the HF rate-limit window

print(f"DONE: pulled {pulled} months in {(time.time()-t0)/60:.1f} min", flush=True)
