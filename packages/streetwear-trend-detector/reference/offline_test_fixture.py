#!/usr/bin/env python3
"""
==============================================================================
 OFFLINE TEST FIXTURE ONLY  —  THIS IS NOT THE PROJECT'S DATA SOURCE.
==============================================================================
The real project runs on REAL data: the Arctic Shift Reddit archive
(hf://datasets/open-index/arctic  — 12.1B real posts/comments as Parquet on
Hugging Face), plus Google Trends as the mainstream-adoption label.

This script only exists so the notebook's detector logic can be unit-tested in
seconds on a laptop with the SAME schema and SAME kinds of trend shapes BEFORE
pointing DuckDB at the 1.1 TB real archive. Delete it once the real pipeline
runs. Do not ship any synthetic numbers as findings.
==============================================================================

Generate a small, realistically-planted streetwear "consumer signal" dataset.

Each row = one consumer signal event (a search / post / mention) carrying free
text, a source platform, a city, and a timestamp. We plant known trend
trajectories so the notebook's early-signal detector has ground truth to be
validated against:

  kind = 'winner'   -> broke out to the mainstream inside the window (S-curve)
  kind = 'fad'      -> spiked then died (Gaussian bump)
  kind = 'staple'   -> always-on baseline (flat)
  kind = 'emerging' -> only on the early ramp at the END of the window
                       (accelerating, NOT yet mainstream) -> the prediction target

Output: hive-partitioned Parquet under events/ (PARTITION BY year, month)
plus ground_truth_entities.parquet.
"""
import sys, duckdb, pandas as pd

SCALE = float(sys.argv[1]) if len(sys.argv) > 1 else 1.0     # global count multiplier
NOISE = int(sys.argv[2]) if len(sys.argv) > 2 else 12_000_000  # irrelevant background rows
OUT   = sys.argv[3] if len(sys.argv) > 3 else "events"

# month index 0..83  ==  2018-01 .. 2024-12
N_MONTHS = 84

# entity, display, kind, category, base, peak, b_month, width, home_city
E = [
 # ---- winners: past breakouts we can backtest against ----
 ("carhartt",           "Carhartt",             "winner","brand",    220, 26000, 40, 5, "Detroit"),
 ("chrome hearts",      "Chrome Hearts",        "winner","accessory",120, 22000, 50, 4, "Los Angeles"),
 ("blokecore",          "Blokecore",            "winner","aesthetic", 60, 18000, 58, 4, "London"),
 ("gorpcore",           "Gorpcore",             "winner","aesthetic", 80, 24000, 54, 5, "Portland"),
 ("salomon xt-6",       "Salomon XT-6",         "winner","footwear",  90, 21000, 56, 4, "Seoul"),
 ("arcteryx",           "Arc'teryx",            "winner","outerwear",150, 20000, 60, 5, "Vancouver"),
 ("cargo pants",        "Cargo Pants",          "winner","pants",    260, 30000, 57, 5, "New York"),
 ("rick owens",         "Rick Owens / opium",   "winner","aesthetic",130, 19000, 62, 4, "Paris"),
 ("birkenstock boston", "Birkenstock Boston",   "winner","footwear",  70, 23000, 63, 4, "Berlin"),
 ("adidas samba",       "adidas Samba",         "winner","footwear", 180, 42000, 66, 4, "London"),
 ("quiet luxury",       "Quiet Luxury",         "winner","aesthetic", 50, 20000, 68, 4, "New York"),
 ("leopard print",      "Leopard Print",        "winner","pattern",  240, 22000, 70, 4, "Milan"),
 ("barrel jeans",       "Barrel-Leg Jeans",     "winner","denim",     60, 24000, 72, 4, "Copenhagen"),
 # ---- fads: spike then collapse (false-positive stress test) ----
 ("nft hoodie",         "NFT Hoodie",           "fad",   "brand",     40, 12000, 44, 2, "Miami"),
 ("squid game tracksuit","Squid Game Tracksuit","fad",   "brand",     40, 15000, 46, 2, "Seoul"),
 ("yeezy slides",       "Yeezy Slides",         "fad",   "footwear",  90, 14000, 52, 3, "Los Angeles"),
 ("barbie pink",        "Barbiecore Pink",      "fad",   "pattern",   70, 16000, 66, 2, "Los Angeles"),
 # ---- staples: flat baseline ----
 ("black hoodie",       "Black Hoodie",         "staple","staple",  11000, 11000, 0, 1, "New York"),
 ("white tee",          "White Tee",            "staple","staple",   9000,  9000, 0, 1, "New York"),
 ("nike dunk",          "Nike Dunk",            "staple","footwear",10000, 10000, 0, 1, "Portland"),
 ("levis 501",          "Levi's 501",           "staple","denim",    7000,  7000, 0, 1, "San Francisco"),
 ("denim jacket",       "Denim Jacket",         "staple","staple",   8000,  8000, 0, 1, "Austin"),
 # ---- emerging: still on the early ramp at window end (prediction target) ----
 ("adidas taekwondo",   "adidas Taekwondo",     "emerging","footwear", 70, 30000, 89, 4, "Tokyo"),
 ("boat shoes",         "Boat Shoes",           "emerging","footwear",110, 22000, 90, 5, "New York"),
 ("mod coat",           "Mod Coat",             "emerging","outerwear",60, 20000, 90, 4, "London"),
 ("suede blazer",       "Suede Blazer",         "emerging","outerwear",80, 18000, 91, 4, "Florence"),
 ("micro shorts",       "Micro Shorts",         "emerging","pants",    90, 17000, 90, 4, "Los Angeles"),
]
cols = ["entity","display","kind","category","base","peak","b_month","width","home_city"]
ent = pd.DataFrame(E, columns=cols)

con = duckdb.connect()
con.execute("SELECT setseed(0.42)")
con.register("ent", ent)
con.execute(f"SET threads TO 4")

sources_niche   = "['r/streetwear','r/streetwearstartup','r/japanesestreetwear','r/rawdenim','r/techwearclothing']"
sources_general = "['r/malefashionadvice','r/femalefashionadvice','tiktok_search','instagram_tag','google_trends','pinterest_pin']"
cities = "['New York','Los Angeles','London','Tokyo','Paris','Seoul','Berlin','Chicago','Toronto','Miami','Atlanta','Melbourne']"
templates = ("['where to cop {}','{} fit check','is {} still in','{} outfit ideas','how to style {}',"
             "'{} vs alternatives','best {} dupes','{} restock alert','thoughts on {}','{} sizing help',"
             "'copping {} today','{} street style']")
noise_q = ("['summer outfit ideas','how to wash raw denim','thrift haul today','minimalist wardrobe',"
           "'what shoes with this fit','ootd help','fall lookbook','capsule wardrobe basics',"
           "'how to fold tees','best everyday basics','laundry tips denim','closet cleanout']")

# per (entity, month) expected level and integer event count
con.execute(f"""
CREATE OR REPLACE TABLE cells AS
WITH months AS (SELECT m FROM range(0,{N_MONTHS}) t(m)),
grid AS (
  SELECT e.*, m.m AS mo,
    CASE
      WHEN kind='staple' THEN base * (0.9 + 0.2*random())
      WHEN kind='fad'    THEN base + (peak-base)*exp(-((m.m-b_month)*(m.m-b_month))/(2.0*width*width))
      ELSE base + (peak-base)/(1+exp(-((m.m-b_month)/CAST(width AS DOUBLE))))   -- winner & emerging S-curve
    END AS level
  FROM ent e CROSS JOIN months m
)
SELECT *,
  GREATEST(0, CAST(round(level * (0.8 + 0.4*random()) * {SCALE}) AS BIGINT)) AS n,
  1.0/(1+exp(-((mo-b_month)/CAST(width AS DOUBLE)))) AS p_general  -- diffusion: niche -> general over time
FROM grid
""")

# expand to one row per event, then draw per-event random attributes
con.execute(f"""
CREATE OR REPLACE TABLE signal AS
SELECT
  (DATE '2018-01-01' + INTERVAL (mo) MONTH
     + INTERVAL (CAST(floor(random()*27) AS INT)) DAY
     + INTERVAL (CAST(floor(random()*24) AS INT)) HOUR) AS ts,
  entity, category, kind,
  CASE WHEN random() < (CASE WHEN kind='staple' THEN 0.5 ELSE p_general END)
       THEN list_element({sources_general}, 1+CAST(floor(random()*len({sources_general})) AS INT))
       ELSE list_element({sources_niche},   1+CAST(floor(random()*len({sources_niche}))   AS INT))
  END AS source,
  CASE WHEN random() < (0.55*(1 - mo/83.0) + 0.10) THEN home_city
       ELSE list_element({cities}, 1+CAST(floor(random()*len({cities})) AS INT)) END AS city,
  replace(list_element({templates}, 1+CAST(floor(random()*len({templates})) AS INT)), '{{}}', entity) AS query,
  CAST(pow(random(),2)*400 AS INT) AS engagement
FROM cells, unnest(range(0, n)) AS g(i)
""")

# irrelevant background chatter DuckDB still has to scan past
con.execute(f"""
CREATE OR REPLACE TABLE noise AS
SELECT
  (DATE '2018-01-01' + INTERVAL (CAST(floor(random()*{N_MONTHS}) AS INT)) MONTH
     + INTERVAL (CAST(floor(random()*27) AS INT)) DAY
     + INTERVAL (CAST(floor(random()*24) AS INT)) HOUR) AS ts,
  NULL AS entity, 'none' AS category, 'noise' AS kind,
  list_element({sources_general}||{sources_niche}, 1+CAST(floor(random()*(len({sources_general})+len({sources_niche}))) AS INT)) AS source,
  list_element({cities}, 1+CAST(floor(random()*len({cities})) AS INT)) AS city,
  list_element({noise_q}, 1+CAST(floor(random()*len({noise_q})) AS INT)) AS query,
  CAST(pow(random(),2)*400 AS INT) AS engagement
FROM unnest(range(0,{NOISE})) AS g(i)
""")

con.execute("""
CREATE OR REPLACE TABLE events AS
SELECT ts, query, source, city, engagement,
       CAST(year(ts) AS INT) AS year, CAST(month(ts) AS INT) AS month
FROM (SELECT ts,query,source,city,engagement FROM signal
      UNION ALL SELECT ts,query,source,city,engagement FROM noise)
""")

n_sig = con.execute("SELECT count(*) FROM signal").fetchone()[0]
n_tot = con.execute("SELECT count(*) FROM events").fetchone()[0]
print(f"SCALE={SCALE} signal={n_sig:,} noise={NOISE:,} total={n_tot:,}")

con.execute(f"""COPY events TO '{OUT}'
  (FORMAT PARQUET, PARTITION_BY (year, month), OVERWRITE_OR_IGNORE, COMPRESSION zstd)""")

# ground truth for the notebook
con.execute("COPY (SELECT * FROM ent) TO 'ground_truth_entities.parquet' (FORMAT PARQUET)")

# quick trajectory eyeball: yearly totals for a few entities
print("\n-- yearly signal counts (sanity) --")
print(con.execute("""
SELECT entity, kind,
  sum(CASE WHEN year(ts)=2019 THEN 1 ELSE 0 END) AS y19,
  sum(CASE WHEN year(ts)=2021 THEN 1 ELSE 0 END) AS y21,
  sum(CASE WHEN year(ts)=2023 THEN 1 ELSE 0 END) AS y23,
  sum(CASE WHEN year(ts)=2024 THEN 1 ELSE 0 END) AS y24
FROM signal
WHERE entity IN ('adidas samba','carhartt','gorpcore','barrel jeans','yeezy slides','black hoodie','adidas taekwondo','boat shoes')
GROUP BY entity, kind ORDER BY kind, entity
""").df().to_string(index=False))
