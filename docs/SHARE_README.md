# The sold-corpus share: schema and usage

Completed resale sales, as Parquet. You query it with your own DuckDB. There
is no server to connect to and nothing to install beyond DuckDB itself.

This is the note that accompanies a share build produced by
`fmi.lake.publish` (flow: `fmi.orchestration.share_flow`). The code is public;
the data is not. The bucket has no public URL and no anonymous read. Each
reader gets a credential scoped to read this one prefix, revocable without
affecting anyone else. The files are not for redistribution.

## Setup

```sql
INSTALL httpfs; LOAD httpfs;

CREATE SECRET fmi (
  TYPE s3, PROVIDER config,
  KEY_ID     '<your key id>',
  SECRET     '<your secret>',
  ENDPOINT   '<account>.r2.cloudflarestorage.com',
  URL_STYLE  'path', USE_SSL true
);

CREATE VIEW sales AS
SELECT * FROM read_parquet(
  's3://<bucket>/share/*/sales/**/*.parquet', hive_partitioning = 1);
```

Point the glob at a specific build (`share/20260810/`) if you want a number
to stay fixed. Builds are immutable; the newest one wins the `*` glob only
because it sorts last.

`manifest.json` sits beside each build with row counts by year, the date
range, and what was withheld.

## What is in a row

One row per completed sale. Roughly 1.28M of them, 2021 to now, partitioned
on `sold_year`, so a query filtered on one year never opens the other files.

| | |
|---|---|
| identity | `source`, `listing_key`, `brand`, `item_name` |
| taxonomy | `department`, `category`, `subcategory` |
| fit | `size_label`, `size_normalized` |
| condition | `condition_norm` |
| make | `colors`, `materials` |
| geography | `region`, `country_code` |
| money | `asking_price`, `original_price`, `sold_price`, `currency` |
| time | `listed_at`, `sold_at`, `observed_at`, `sold_at_precision` |
| attention | `likes_count` |

Things worth knowing before you trust a number:

**`listing_key` is a salted hash.** It joins and de-duplicates. It does not
resolve to a live listing. That is deliberate.

**Prices are not FX-normalised.** They are what the marketplace recorded, in
`currency`. Filter on it or convert it yourself; do not average across it.

**The corpus starts in 2021.** There are fifteen rows scattered across 2014
to 2020 in the source database and they are excluded, because fifteen rows
over seven years is not history and somebody will eventually fit a line
to it.

**Fit is read off `item_name`.** There is no structured fit column. Every
"loose versus tight" number below is a regex over a seller-written product
title, which means it is a proxy, and a seller who writes "relaxed" gets
counted while one who does not gets missed.

**`sold_at_precision`** tells you whether the sale date is exact or inferred.
Check it before you do anything daily.

## Reproducing the figures

The published figures come from these queries. Run them and disagree.

```sql
-- The mix finding. Neither group moved, the blend fell 65%.
WITH loose AS (
  SELECT *, CASE
    WHEN brand IN ('Nike','Adidas','Supreme','Essentials','Champion',
                   'Under Armour','Puma','Carhartt','Uniqlo','H&M','Zara',
                   'Urban Outfitters','Streetwear','Vintage') THEN 'mass'
    WHEN brand IN ('Balenciaga','Off-White','Raf Simons','Gucci',
                   'Rick Owens','Comme des Garcons','Yohji Yamamoto','Prada',
                   'Bottega Veneta','Maison Margiela','Undercover',
                   'Junya Watanabe','Issey Miyake','Helmut Lang','Dior',
                   'Louis Vuitton','Saint Laurent','Acne Studios',
                   'Jil Sander','Lemaire','Vetements','Fear of God','Bape',
                   'Japanese Brand') THEN 'designer'
    ELSE 'other' END AS tier
  FROM sales
  WHERE regexp_matches(lower(item_name),
        '(baggy|wide.?leg|oversized|loose fit|relaxed fit)')
)
SELECT sold_year, tier, count(*) n,
       median(sold_price) med
FROM loose GROUP BY 1, 2 ORDER BY 1, 2;

-- Loose and tight against the whole market, per year.
SELECT sold_year,
       count(*) total,
       median(sold_price) market_med,
       median(sold_price) FILTER (WHERE regexp_matches(lower(item_name),
         '(baggy|wide.?leg|oversized|loose fit|relaxed fit)')) loose_med,
       median(sold_price) FILTER (WHERE regexp_matches(lower(item_name),
         '(skinny|slim fit|cigarette|skin.?tight)')) tight_med,
       100.0 * count(*) FILTER (WHERE regexp_matches(lower(item_name),
         '(baggy|wide.?leg|oversized|loose fit|relaxed fit)')) / count(*)
         AS loose_share_pct
FROM sales GROUP BY 1 ORDER BY 1;

-- What a category clears: the spread is the headroom.
SELECT CASE
         WHEN regexp_matches(lower(item_name), 'cargo') THEN 'cargo'
         WHEN regexp_matches(lower(item_name), '(denim jacket|trucker)')
           THEN 'denim jacket'
         WHEN regexp_matches(lower(item_name), 'hoodie') THEN 'hoodie'
         WHEN regexp_matches(lower(item_name), '(tee|t-shirt)') THEN 'tee'
         WHEN regexp_matches(lower(item_name), 'jean') THEN 'jeans'
         WHEN regexp_matches(lower(item_name), 'flannel') THEN 'flannel'
         WHEN regexp_matches(lower(item_name), 'bomber') THEN 'bomber'
         WHEN regexp_matches(lower(item_name), 'crewneck') THEN 'crewneck'
       END AS cat,
       count(*) n, median(sold_price) med,
       quantile_cont(sold_price, 0.9) p90
FROM sales GROUP BY 1 HAVING cat IS NOT NULL AND count(*) > 2000
ORDER BY med DESC;

-- Cheap does not sell faster.
SELECT CASE WHEN sold_price < 50 THEN '<$50'
            WHEN sold_price < 100 THEN '$50-100'
            WHEN sold_price < 200 THEN '$100-200'
            WHEN sold_price < 400 THEN '$200-400'
            ELSE '$400+' END AS band,
       count(*) n,
       median(epoch(sold_at - listed_at) / 86400.0) AS days_to_sell
FROM sales
WHERE listed_at IS NOT NULL AND sold_at > listed_at
GROUP BY 1 ORDER BY min(sold_price);
```

## Feedback that is useful

Whether the fit regex misses how these garments are actually described,
whether the category buckets match how a practitioner would group them, and
any number here that looks wrong, with the query that shows it.
