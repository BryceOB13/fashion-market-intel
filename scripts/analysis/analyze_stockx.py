"""Trend analysis over the imported StockX transactions."""
import duckdb
import os
import pathlib
# DB and CSV paths come from the environment so these scripts are runnable
# from anywhere; the analysis database is a working artifact, not repo data.
DB = pathlib.Path(os.environ.get("FMI_STOCKX_DB", "data/stockx_analysis.duckdb"))
c = duckdb.connect(str(DB))
USD = chr(36)

print("=== 1. BRAND: resale multiple over retail ===")
for r in c.execute("""
  SELECT brand, count(*) n, median(sold_price) med_resale, median(retail_price) med_retail,
         round(median(sold_price)/median(retail_price),2) AS multiple
  FROM stockx_transactions GROUP BY 1 ORDER BY n DESC""").fetchall():
    print(f"  {r[0]:11s} n={r[1]:>6} resale={USD}{r[2]:>7} retail={USD}{r[3]:>6} multiple={r[4]}x")

print("\n=== 2. RELEASE DECAY: price vs days from release ===")
for r in c.execute("""
  SELECT CASE WHEN days_from_release<0 THEN 'pre-release'
              WHEN days_from_release<30 THEN '0-30d' WHEN days_from_release<90 THEN '30-90d'
              WHEN days_from_release<180 THEN '90-180d' WHEN days_from_release<365 THEN '180-365d'
              ELSE '365d+' END AS bucket,
         count(*) n, median(sold_price) med, round(median(sold_price/retail_price),2) mult
  FROM stockx_transactions WHERE retail_price>0 GROUP BY 1
  ORDER BY min(days_from_release)""").fetchall():
    print(f"  {r[0]:12s} n={r[1]:>6} median={USD}{r[2]:>7} mult={r[3]}x")

print("\n=== 3. SIZE CURVE (Yeezy 350 V2 silhouette only) ===")
for r in c.execute("""
  SELECT size_label, count(*) n, median(sold_price) med
  FROM stockx_transactions WHERE silhouette_id='boost-350-v2'
  GROUP BY 1 HAVING count(*)>200 ORDER BY CAST(size_label AS DOUBLE)""").fetchall():
    print(f"  size {r[0]:>5} n={r[1]:>5} median={USD}{r[2]}")

print("\n=== 4. REGIONS by realized value (n>=500) ===")
rows = c.execute("""
  SELECT buyer_region, count(*) n, median(sold_price) med FROM stockx_transactions
  GROUP BY 1 HAVING count(*)>=500 ORDER BY med DESC""").fetchall()
for r in rows[:4]:
    print(f"  HIGH {r[0]:16s} n={r[1]:>6} median={USD}{r[2]}")
for r in rows[-3:]:
    print(f"  LOW  {r[0]:16s} n={r[1]:>6} median={USD}{r[2]}")

print("\n=== 5. MARKET TREND by quarter ===")
for r in c.execute("""
  SELECT date_trunc('quarter', sold_date)::DATE q, count(*) n, median(sold_price) med,
         round(median(sold_price/retail_price),2) mult
  FROM stockx_transactions WHERE retail_price>0 GROUP BY 1 ORDER BY 1""").fetchall():
    print(f"  {r[0]} n={r[1]:>6} median={USD}{r[2]:>7} mult={r[3]}x")

print("\n=== 6. PRICE VELOCITY per COLORWAY (180d to 2019-02-13, min 100 sales) ===")
rows = c.execute("""
  WITH s AS (SELECT product_id, ln(CAST(sold_price AS DOUBLE)) lp, epoch(sold_date)/86400.0 t
             FROM stockx_transactions
             WHERE sold_date <= DATE '2019-02-13' AND sold_date > DATE '2019-02-13' - 180)
  SELECT product_id, regr_slope(lp,t) slope, count(*) n,
         round((exp(regr_slope(lp,t)*30)-1)*100,2) pct30
  FROM s GROUP BY 1 HAVING count(*)>=100 ORDER BY slope DESC""").fetchall()
for r in rows[:5]:
    print(f"  UP   {r[0][:40]:42s} n={r[2]:>5} {r[3]:+6.2f}%/30d")
for r in rows[-5:]:
    print(f"  DOWN {r[0][:40]:42s} n={r[2]:>5} {r[3]:+6.2f}%/30d")
