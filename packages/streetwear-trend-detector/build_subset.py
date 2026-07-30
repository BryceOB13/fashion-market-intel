#!/usr/bin/env python3
"""One-time subset build: stream the fashion-sub slice from hf:// to local
parquet, one file per month, resumable (existing months are skipped).

Usage:
  uv run python build_subset.py submissions 2023-12 2026-02
  uv run python build_subset.py comments    2018-01 2021-04
"""
import sys
import time

import pipeline as pl

kind, start, end = sys.argv[1], sys.argv[2], sys.argv[3]
months = pl.month_range(start, end)
# 4 threads, not 8: HF 429s a full-rate scan mid-month, and a failed COPY
# restarts from scratch, so a slower clean scan beats a fast dying one.
con = pl.connect(threads=4)

total_rows, t0 = 0, time.time()
for i, ym in enumerate(months, 1):
    for attempt in range(1, 8):
        try:
            n, secs = pl.build_month(con, kind, ym)
            break
        except Exception as e:
            print(f"[{ym}] attempt {attempt} failed: {str(e)[:200]}", flush=True)
            if attempt == 7:
                raise
            # 429s need patience; also reconnect in case the session is sour
            time.sleep(60 * attempt)
            con = pl.connect(threads=4)
    total_rows += n
    tag = "cached" if secs == 0 else f"{secs:.0f}s"
    print(f"[{i}/{len(months)}] {kind} {ym}: {n:,} rows ({tag})", flush=True)
    if secs > 0:
        time.sleep(15)  # let the HF rate-limit window drain between months

print(f"DONE {kind} {start}..{end}: {total_rows:,} rows in "
      f"{(time.time()-t0)/60:.1f} min", flush=True)
