-- Metrics sheet: Breakout score.
-- Weighted price acceleration + volume acceleration + sell-through shift
-- + chatter acceleration. Weights are chosen on a training window and
-- passed as parameters (w_price, w_volume, w_sell_through, w_chatter)
-- with a weights_version tag; evaluation is forward-only.
-- Reads the point-in-time feature store signals_daily: the latest feature
-- row per entity and region with signal_date <= as_of AND its own
-- as_of_at <= as_of, so a row computed with a later cutoff never leaks
-- into an earlier breakout score. Component accelerations are read from
-- features_json, which signals.py writes alongside the flat columns.
--
-- ROW_NUMBER in a subquery rather than QUALIFY (merger.py precedent),
-- and a SIMILAR TO guard + CAST rather than TRY_CAST: both engines parse
-- the guard, and it preserves TRY_CAST's read-junk-as-NULL semantics
-- (JSON numbers, including the NaN/Infinity Python's json module emits,
-- match the pattern; anything else coalesces to 0.0).
WITH latest AS (
    SELECT entity_id, region_id, signal_date, features_json
    FROM (
        SELECT
            entity_id,
            region_id,
            signal_date,
            features_json,
            row_number() OVER (
                PARTITION BY entity_id, region_id
                ORDER BY signal_date DESC
            ) AS rank_desc
        FROM signals_daily
        WHERE signal_date <= CAST(? /*as_of*/ AS DATE)
          AND as_of_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
    ) AS ranked
    WHERE rank_desc = 1
),
components AS (
    SELECT
        entity_id,
        region_id,
        signal_date,
        COALESCE(CASE WHEN (features_json ->> 'price_acceleration')
                     SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                THEN CAST(features_json ->> 'price_acceleration' AS DOUBLE PRECISION)
            END, 0.0) AS price_acceleration,
        COALESCE(CASE WHEN (features_json ->> 'volume_acceleration')
                     SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                THEN CAST(features_json ->> 'volume_acceleration' AS DOUBLE PRECISION)
            END, 0.0) AS volume_acceleration,
        COALESCE(CASE WHEN (features_json ->> 'sell_through_delta')
                     SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                THEN CAST(features_json ->> 'sell_through_delta' AS DOUBLE PRECISION)
            END, 0.0) AS sell_through_delta,
        COALESCE(CASE WHEN (features_json ->> 'chatter_acceleration')
                     SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                THEN CAST(features_json ->> 'chatter_acceleration' AS DOUBLE PRECISION)
            END, 0.0) AS chatter_acceleration
    FROM latest
)
SELECT
    entity_id,
    region_id,
    signal_date,
    CAST(? /*w_price*/ AS DOUBLE PRECISION) * price_acceleration
        + CAST(? /*w_volume*/ AS DOUBLE PRECISION) * volume_acceleration
        + CAST(? /*w_sell_through*/ AS DOUBLE PRECISION) * sell_through_delta
        + CAST(? /*w_chatter*/ AS DOUBLE PRECISION) * chatter_acceleration
        AS breakout_score,
    price_acceleration,
    volume_acceleration,
    sell_through_delta,
    chatter_acceleration,
    CAST(? /*weights_version*/ AS VARCHAR) AS weights_version
FROM components
ORDER BY breakout_score DESC, entity_id;
