#!/usr/bin/env python3
"""
DuckDB efficiency demo (mechanism illustration on a laptop-scale SAMPLE).
Shows WHY DuckDB is the efficient engine for the streetwear-trend workload:
  1) partition/row-group pruning + predicate pushdown
  2) projection pushdown (read only the columns you need)
  3) head-to-head vs SQLite on the identical GROUP BY
Same mechanisms that turn 1.1 TB of real Reddit Parquet into a few-second query.
Numbers here are performance illustration, NOT trend findings.
"""
import duckdb, sqlite3, time, os, glob

os.chdir(os.path.dirname(os.path.abspath(__file__)))
con = duckdb.connect()
con.execute("SET threads TO 4; SELECT setseed(0.1)")

N = 5_000_000
files = glob.glob('bench/**/*.parquet', recursive=True)
if not files:
    print(f"Generating a wide, {N:,}-row Reddit-like Parquet (partitioned by month)...")
    con.execute(f"""
    CREATE OR REPLACE TABLE raw AS
    SELECT
      CAST(epoch(TIMESTAMP '2018-01-01' + INTERVAL (CAST(floor(random()*2555) AS INT)) DAY) AS BIGINT) AS created_utc,
      list_element(['streetwear','malefashionadvice','femalefashionadvice','rawdenim','sneakers',
                    'AskReddit','news','gaming','movies','food','pics','worldnews'],
                   1+CAST(floor(random()*12) AS INT)) AS subreddit,
      'user_' || CAST(floor(random()*80000) AS INT) AS author,
      CASE WHEN random()<0.04 THEN 'adidas samba fit check where to cop'
           WHEN random()<0.08 THEN 'gorpcore salomon vibes'
           WHEN random()<0.12 THEN 'cargo pants are back'
           ELSE list_element(['summer outfit ideas','how to wash denim','thrift haul',
                              'ootd help','need advice','capsule wardrobe','laundry tips'],
                             1+CAST(floor(random()*7) AS INT)) END AS body,
      CAST(pow(random(),2)*500 AS INT) AS score,
      't3_' || CAST(floor(random()*1e6) AS INT) AS link_id,
      't1_' || CAST(floor(random()*1e6) AS INT) AS parent_id,
      '/r/x/comments/' || CAST(floor(random()*1e6) AS INT) AS permalink,
      CAST(random()<0.01 AS INT) AS gilded,
      random()<0.05 AS edited,
      CAST(random()*3 AS INT) AS controversiality
    FROM range({N})
    """)
    con.execute("""COPY (SELECT *, year(to_timestamp(created_utc)) AS year, month(to_timestamp(created_utc)) AS month FROM raw)
      TO 'bench' (FORMAT PARQUET, PARTITION_BY (year, month), OVERWRITE_OR_IGNORE, COMPRESSION zstd)""")
    files = glob.glob('bench/**/*.parquet', recursive=True)
else:
    print("Reusing existing bench/ parquet.")
size_mb = sum(os.path.getsize(f) for f in files)/1e6
print(f"  {len(files)} monthly Parquet files, {size_mb:.0f} MB on disk, {N:,} rows\n")

P = "read_parquet('bench/**/*.parquet', hive_partitioning=1)"
def t(label, sql):
    s=time.time(); con.execute(sql).fetchall(); return 1000*(time.time()-s)

print("== 1) The real analytic query: filter 3 subreddits + 1 year + text match ==")
ms = t("q", f"""SELECT subreddit, month, count(*) n, count(DISTINCT author) a
      FROM {P}
      WHERE year=2023 AND subreddit IN ('streetwear','malefashionadvice','rawdenim')
        AND lower(body) LIKE '%samba%'
      GROUP BY subreddit, month""")
print(f"   monthly per-subreddit aggregate over {N/1e6:.0f}M rows: {ms:.0f} ms")

print("\n== 2) EXPLAIN ANALYZE: how little was actually read ==")
plan = con.execute(f"""EXPLAIN ANALYZE
   SELECT count(*) FROM {P}
   WHERE year=2023 AND subreddit IN ('streetwear','malefashionadvice','rawdenim')
     AND lower(body) LIKE '%samba%'""").fetchall()[0][1]
for line in plan.splitlines():
    s=line.strip()
    if any(k in s for k in ("PARQUET","Files","Rows","Filter","Scan","scanned")) and len(s)<110:
        print("   " + s)

print("\n== 3) Projection pushdown: read 1 column vs 3 wide columns ==")
a = t("a", f"SELECT sum(score) FROM {P}")
b = t("b", f"SELECT sum(length(body)+length(permalink)+length(parent_id)) FROM {P}")
print(f"   sum(score)            1 column : {a:7.0f} ms")
print(f"   body+permalink+parent 3 columns: {b:7.0f} ms   ({b/max(a,0.001):.1f}x more work)")

print("\n== 4) Same rows, same GROUP BY: DuckDB vs SQLite (0.25M-row sample) ==")
print("   NB: SQLite can't read Parquet or hf:// at all; DuckDB had to PRODUCE this input.")
con.execute(f"CREATE OR REPLACE TABLE m AS SELECT subreddit, body, score FROM {P} USING SAMPLE 250000 ROWS")
sample = con.execute("SELECT subreddit, body, score FROM m").fetchall()
q = "SELECT subreddit, count(*) FROM m WHERE body LIKE '%samba%' GROUP BY subreddit"
sq = sqlite3.connect(':memory:'); sq.execute("CREATE TABLE m(subreddit TEXT, body TEXT, score INT)")
sq.executemany("INSERT INTO m VALUES (?,?,?)", sample)
s=time.time(); sq.execute(q).fetchall(); print(f"   SQLite (row store)  : {1000*(time.time()-s):7.1f} ms")
s=time.time(); con.execute(q).fetchall(); print(f"   DuckDB (vectorized) : {1000*(time.time()-s):7.1f} ms")
print("\nDone. (bench/ is throwaway perf data, not findings.)")
