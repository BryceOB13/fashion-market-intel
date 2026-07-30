#!/usr/bin/env python3
"""Convert the Academic Torrents subreddit comment dumps into month parts.

Each <Sub>_comments.zst is full-history newline-delimited JSON (zstd long
window). Streams each file through the zstd CLI, keeps rows falling in the
target months (comment months missing from the subset), and writes per-month
per-sub parquet parts under data/gap_parts/comments/<ym>/<sub>.parquet.
merge_months.py assembles complete subset months once the API parts for the
14 subs the torrent lacks are in too.

Processes and DELETES each .zst afterwards to bound disk usage.
"""
import json
import os
import subprocess
import sys
import time

import pandas as pd

import pipeline as pl

TOR_DIR = os.path.join(pl.BASE_DIR, "data", "torrent", "reddit")
PARTS = os.path.join(pl.BASE_DIR, "data", "gap_parts", "comments")
COLS = ["created_at", "subreddit", "author", "body", "score", "id", "link_id"]
FLUSH_EVERY = 400_000


def target_months():
    have = {f[:7] for f in os.listdir(os.path.join(pl.SUBSET_DIR, "comments"))
            if f.endswith(".parquet")}
    months = [ym for ym in pl.month_range("2021-05", "2025-12")
              if ym not in have]
    return set(months)


def flush(buckets, sub, con):
    for ym, rows in buckets.items():
        if not rows:
            continue
        df = pd.DataFrame(rows)
        df["created_at"] = pd.to_datetime(df.pop("created_utc"), unit="s")
        for c in COLS:
            if c not in df.columns:
                df[c] = None
        df = df[COLS]
        d = os.path.join(PARTS, ym)
        os.makedirs(d, exist_ok=True)
        out = os.path.join(d, f"{sub}.parquet")
        con.register("part_df", df)
        if os.path.exists(out):
            con.execute(f"""COPY (SELECT * FROM read_parquet('{out}')
                            UNION ALL SELECT * FROM part_df)
                            TO '{out}.new' (FORMAT PARQUET, COMPRESSION zstd)""")
            os.replace(f"{out}.new", out)
        else:
            con.execute(f"COPY (SELECT * FROM part_df) TO '{out}' "
                        "(FORMAT PARQUET, COMPRESSION zstd)")
        rows.clear()


def process_file(path, months, con):
    sub = os.path.basename(path)[:-len("_comments.zst")].lower()
    done_marker = os.path.join(PARTS, f".done_{sub}")
    if os.path.exists(done_marker):
        return
    t0, kept, total = time.time(), 0, 0
    buckets = {ym: [] for ym in months}
    proc = subprocess.Popen(
        ["zstd", "-dc", "--long=31", "--memory=2048MB", path],
        stdout=subprocess.PIPE, bufsize=1 << 22)
    pending = 0
    for line in proc.stdout:
        total += 1
        # cheap prefilter: rows before 2021-05 dominate; check epoch range
        # 1619827200 = 2021-05-01, 1767225600 = 2026-01-01
        try:
            row = json.loads(line)
            ts = int(row.get("created_utc") or 0)
        except Exception:
            continue
        if ts < 1619827200 or ts >= 1767225600:
            continue
        ym = time.strftime("%Y-%m", time.gmtime(ts))
        if ym not in buckets:
            continue
        buckets[ym].append({
            "created_utc": ts, "subreddit": row.get("subreddit"),
            "author": row.get("author"), "body": row.get("body"),
            "score": row.get("score"), "id": row.get("id"),
            "link_id": row.get("link_id")})
        kept += 1
        pending += 1
        if pending >= FLUSH_EVERY:
            flush(buckets, sub, con)
            pending = 0
    proc.wait()
    flush(buckets, sub, con)
    open(done_marker, "w").write(str(kept))
    os.remove(path)
    print(f"[{sub}] kept {kept:,} of {total:,} in {(time.time()-t0)/60:.1f} "
          f"min; zst deleted", flush=True)


def main():
    months = target_months()
    print(f"{len(months)} target months", flush=True)
    os.makedirs(PARTS, exist_ok=True)
    con = pl.connect(threads=4)
    # BitTorrent keeps one control file for the whole download, so per-file
    # completion is not observable: wait for aria2 to exit (seed-time=0).
    while subprocess.run(["pgrep", "-f", "aria2c"],
                         capture_output=True).returncode == 0:
        time.sleep(60)
    zsts = []
    for root, _, files in os.walk(TOR_DIR):
        for f in files:
            if f.endswith("_comments.zst"):
                name = f[:-len("_comments.zst")].lower()
                if name in set(pl.all_subs()):
                    p = os.path.join(root, f)
                    if os.path.getsize(p) > 0:
                        zsts.append(p)
    print(f"{len(zsts)} downloaded sub files to process", flush=True)
    for p in sorted(zsts, key=os.path.getsize):
        process_file(p, months, con)
    # clear piece-boundary spillover junk
    subprocess.run(["rm", "-rf", TOR_DIR])
    open(os.path.join(PARTS, ".torrent_done"), "w").write("done")
    print("TORRENT FILL DONE", flush=True)


if __name__ == "__main__":
    main()
