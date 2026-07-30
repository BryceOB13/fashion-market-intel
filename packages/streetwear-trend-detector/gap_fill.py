#!/usr/bin/env python3
"""Fill the archive gap from the Arctic Shift API.

The Hugging Face mirror is missing 2021-05 onward for comments and
2021-05 to 2023-11 for submissions (upstream conversion still running).
The Arctic Shift project's own API serves the complete archive, so this
pulls exactly our subreddits for the missing months and writes them in
the same schema and location as seed.py output: every view, chart, and
trends.duckdb build picks them up with no further changes.

Usage:
  uv run python gap_fill.py submissions 2021-05 2023-11
  uv run python gap_fill.py comments    2021-05 2023-11

Polite pacing (~2 req/s, backoff on errors), resumable per month.
"""
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pandas as pd
import requests

import pipeline as pl

API = "https://arctic-shift.photon-reddit.com/api/{path}/search"
PATHS = {"submissions": "posts", "comments": "comments"}
FIELDS = {
    "submissions": "created_utc,subreddit,author,title,selftext,score,num_comments,id",
    "comments": "created_utc,subreddit,author,body,score,id,link_id",
}
SLEEP = 0.15
WORKERS = 16

import threading
_local = threading.local()


def get_session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers["User-Agent"] = \
            "trend-research:v1 (contact contact@example.com)"
    return _local.s


def month_epochs(ym):
    y, m = map(int, ym.split("-"))
    start = datetime(y, m, 1, tzinfo=timezone.utc)
    end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def fetch(kind, sub, lo, hi):
    """All rows for one sub in [lo, hi) epoch range, paginated by cursor."""
    rows, cursor, seen = [], lo - 1, set()
    while True:
        for attempt in range(1, 7):
            try:
                r = get_session().get(API.format(path=PATHS[kind]), params={
                    "subreddit": sub, "after": cursor, "before": hi,
                    "limit": 100, "sort": "asc", "fields": FIELDS[kind],
                }, timeout=60)
                if r.status_code == 429 or r.status_code >= 500:
                    raise RuntimeError(f"http {r.status_code}")
                page = (r.json() or {}).get("data")
                if page is None:
                    raise RuntimeError(
                        f"no data field: {r.status_code} {r.text[:120]}")
                break
            except Exception as e:
                if attempt == 6:
                    raise
                time.sleep(20 * attempt)
        for row in page:
            if row["id"] not in seen and row["created_utc"] < hi:
                seen.add(row["id"])
                rows.append(row)
        if len(page) < 100:
            return rows
        cursor = page[-1]["created_utc"]
        time.sleep(SLEEP)


def build_month(kind, ym):
    import os
    if PARTS_MODE:
        out = os.path.join(pl.BASE_DIR, "data", "gap_parts", kind, ym,
                           "api_small.parquet")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        if os.path.exists(out) or os.path.exists(pl.subset_path(kind, ym)):
            return None
    else:
        out = pl.subset_path(kind, ym)
        if os.path.exists(out):
            return None
    lo, hi = month_epochs(ym)
    all_rows, t0 = [], time.time()
    # weekly slices per sub so one giant sub cannot serialize the month
    step = (hi - lo) // 4
    subs = SUBS_OVERRIDE or pl.all_subs()
    tasks = [(sub, lo + k * step, hi if k == 3 else lo + (k + 1) * step)
             for sub in subs for k in range(4)]

    def one_task(t):
        sub, a, b = t
        try:
            return fetch(kind, sub, a, b)
        except Exception as e:
            print(f"  [{ym}] {sub} slice FAILED: {str(e)[:100]}", flush=True)
            return []

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for rows in ex.map(one_task, tasks):
            all_rows.extend(rows)
    df = pd.DataFrame(all_rows)
    if len(df) == 0:
        if PARTS_MODE:
            pd.DataFrame(columns=["created_utc"]).to_parquet  # noop
            open(out.replace("api_small.parquet", ".api_empty"), "w").write("")
        print(f"[{ym}] EMPTY month for this sub set", flush=True)
        return 0
    df["created_at"] = pd.to_datetime(df.created_utc, unit="s")
    cols = {
        "submissions": ["created_at", "subreddit", "author", "title",
                        "selftext", "score", "num_comments", "id"],
        "comments": ["created_at", "subreddit", "author", "body", "score",
                     "id", "link_id"],
    }[kind]
    for c in cols:
        if c not in df.columns:
            df[c] = None
    df = df[cols]
    con = pl.connect(threads=4)
    con.register("gap_df", df)
    con.execute(f"COPY (SELECT * FROM gap_df ORDER BY created_at) TO "
                f"'{out}.tmp' (FORMAT PARQUET, COMPRESSION zstd)")
    con.close()
    os.replace(f"{out}.tmp", out)
    print(f"[{ym}] {len(df):,} rows in {(time.time()-t0)/60:.1f} min",
          flush=True)
    return len(df)


SUBS_OVERRIDE = None
PARTS_MODE = False


if __name__ == "__main__":
    kind, start, end = sys.argv[1], sys.argv[2], sys.argv[3]
    if "--subs" in sys.argv:
        SUBS_OVERRIDE = sys.argv[sys.argv.index("--subs") + 1].split(",")
    PARTS_MODE = "--parts" in sys.argv
    months = pl.month_range(start, end)
    total = 0
    for i, ym in enumerate(months, 1):
        n = build_month(kind, ym)
        if n is None:
            print(f"[{i}/{len(months)}] {ym} cached", flush=True)
        else:
            total += n or 0
    print(f"GAP FILL DONE: {kind} {start}..{end}, {total:,} rows", flush=True)
