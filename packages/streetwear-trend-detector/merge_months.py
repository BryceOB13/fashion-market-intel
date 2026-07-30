#!/usr/bin/env python3
"""Assemble complete subset comment months from gap parts.

A month is merged only when BOTH sources are present: the torrent parts
(37 large subs) and the API part for the small subs (api_small.parquet),
except months where the API part is expected to be empty. Writes
data/subset/comments/<ym>.parquet and removes the month's parts dir.

Usage: uv run python merge_months.py [--force]  (force = merge whatever exists)
"""
import os
import shutil
import sys

import pipeline as pl

PARTS = os.path.join(pl.BASE_DIR, "data", "gap_parts", "comments")
force = "--force" in sys.argv

if not force and not os.path.exists(os.path.join(PARTS, ".torrent_done")):
    sys.exit("torrent fill not finished; rerun later or use --force")
con = pl.connect(threads=4)
merged = 0
for ym in sorted(os.listdir(PARTS)) if os.path.isdir(PARTS) else []:
    d = os.path.join(PARTS, ym)
    if not os.path.isdir(d) or not ym[:4].isdigit():
        continue
    out = pl.subset_path("comments", ym)
    if os.path.exists(out):
        continue
    parts = [f for f in os.listdir(d) if f.endswith(".parquet")]
    if not parts:
        continue
    listing = os.listdir(d)
    if not force and "api_small.parquet" not in listing \
            and ".api_empty" not in listing:
        continue
    con.execute(f"""COPY (SELECT * FROM read_parquet('{d}/*.parquet')
                    ORDER BY created_at)
                    TO '{out}.tmp' (FORMAT PARQUET, COMPRESSION zstd)""")
    os.replace(f"{out}.tmp", out)
    n = con.sql(f"SELECT count(*) FROM read_parquet('{out}')").fetchone()[0]
    shutil.rmtree(d)
    print(f"[{ym}] merged {len(parts)} parts, {n:,} rows", flush=True)
    merged += 1
print(f"MERGE DONE: {merged} months", flush=True)
