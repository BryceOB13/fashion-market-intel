-- Metrics sheet: Lead/lag.
-- The lag maximizing cross-correlation (predictive lift) between two
-- point-in-time signal series, signal_a and signal_b, from
-- signals_daily. Reports the sample count and, for the best lag, the
-- correlation; multiple-testing control and a confidence interval are the
-- caller's responsibility and are carried in features_json downstream.
-- The signal names are matched as literals against an unpivoted long form,
-- so the two series are chosen without interpolating a column name.
-- Point-in-time: only rows with signal_date <= as_of AND as_of_at
-- <= as_of contribute, and lag k aligns a_t with b_(t-k) using only
-- past b values, so no future observation informs the score.
--
-- LATERAL (VALUES ...) rather than UNPIVOT, ROW_NUMBER in a subquery
-- rather than QUALIFY, and DATE - integer rather than to_days(), so the
-- same statement runs on DuckDB in tests and PostgreSQL in production
-- (merger.py precedent). The VALUES list must name every flat signal
-- column exactly once, like the UNPIVOT column list it replaces.
WITH long AS (
    SELECT
        s.entity_id,
        s.region_id,
        s.signal_date,
        v.signal_name,
        v.signal_value
    FROM signals_daily AS s
    CROSS JOIN LATERAL (
        VALUES
            ('active_supply', CAST(s.active_supply AS DOUBLE PRECISION)),
            ('sold_volume', CAST(s.sold_volume AS DOUBLE PRECISION)),
            ('sell_through', CAST(s.sell_through AS DOUBLE PRECISION)),
            ('price_velocity', CAST(s.price_velocity AS DOUBLE PRECISION)),
            ('ask_sale_spread', CAST(s.ask_sale_spread AS DOUBLE PRECISION)),
            ('volatility', CAST(s.volatility AS DOUBLE PRECISION)),
            ('term_momentum', CAST(s.term_momentum AS DOUBLE PRECISION)),
            ('chatter_momentum', CAST(s.chatter_momentum AS DOUBLE PRECISION)),
            ('breakout_score', CAST(s.breakout_score AS DOUBLE PRECISION)),
            ('resurgence_score', CAST(s.resurgence_score AS DOUBLE PRECISION))
    ) AS v(signal_name, signal_value)
    WHERE s.signal_date <= CAST(? /*as_of*/ AS DATE)
      AND s.as_of_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
      AND v.signal_value IS NOT NULL
),
series_a AS (
    SELECT entity_id, region_id, signal_date, signal_value AS a
    FROM long
    WHERE signal_name = ? /*signal_a*/
),
series_b AS (
    SELECT entity_id, region_id, signal_date, signal_value AS b
    FROM long
    WHERE signal_name = ? /*signal_b*/
),
lags AS (
    SELECT CAST(g AS INTEGER) AS lag_days
    FROM generate_series(0, CAST(? /*max_lag_days*/ AS INTEGER)) AS t(g)
),
aligned AS (
    SELECT
        a.entity_id,
        a.region_id,
        l.lag_days,
        a.a,
        b.b
    FROM series_a AS a
    CROSS JOIN lags AS l
    JOIN series_b AS b
        ON b.entity_id = a.entity_id
       AND b.region_id = a.region_id
       AND b.signal_date = a.signal_date - l.lag_days
),
per_lag AS (
    SELECT
        entity_id,
        region_id,
        lag_days,
        corr(a, b) AS cross_correlation,
        COUNT(*) AS sample_count
    FROM aligned
    GROUP BY entity_id, region_id, lag_days
    HAVING COUNT(*) >= CAST(? /*min_overlap*/ AS INTEGER)
       AND corr(a, b) IS NOT NULL
)
SELECT entity_id, region_id, lag_days, cross_correlation, sample_count
FROM (
    SELECT
        entity_id,
        region_id,
        lag_days,
        cross_correlation,
        sample_count,
        row_number() OVER (
            PARTITION BY entity_id, region_id
            ORDER BY abs(cross_correlation) DESC, lag_days
        ) AS rank_desc
    FROM per_lag
) AS ranked
WHERE rank_desc = 1
ORDER BY entity_id, region_id;
