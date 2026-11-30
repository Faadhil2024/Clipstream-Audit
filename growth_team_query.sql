-- Synthetic reconstruction of the growth team's baseline query.
-- The original query was not supplied with the synthetic dataset instructions.
-- This version deliberately uses raw account IDs, UTC days and uncapped
-- watch time without removing duplicates, bots or deleted video views.

WITH user_daily AS (
    SELECT
        x.variant,
        e.user_id,
        DATE(e.client_ts) AS active_day,
        SUM(
            CASE
                WHEN e.event_type = 'video_view'
                THEN CAST(
                    JSON_EXTRACT(e.payload_json, '$.watch_ms') AS REAL
                )
                ELSE 0
            END
        ) / 60000.0 AS watch_minutes

    FROM events e

    JOIN experiments x
        ON e.user_id = x.user_id

    WHERE x.experiment = 'feed_ranker_v2'
      AND DATE(e.client_ts) >= '2026-03-08'
      AND DATE(e.client_ts) < '2026-03-29'
      AND UNIXEPOCH(e.client_ts) >= UNIXEPOCH(x.assigned_ts)

    GROUP BY
        x.variant,
        e.user_id,
        DATE(e.client_ts)
),

variant_summary AS (
    SELECT
        variant,
        COUNT(DISTINCT user_id) AS users,
        COUNT(*) AS active_user_days,
        AVG(watch_minutes) AS mean_watch_minutes

    FROM user_daily
    GROUP BY variant
),

comparison AS (
    SELECT
        MAX(
            CASE WHEN variant = 'control'
            THEN mean_watch_minutes END
        ) AS control_mean,

        MAX(
            CASE WHEN variant = 'treatment'
            THEN mean_watch_minutes END
        ) AS treatment_mean

    FROM variant_summary
)

SELECT
    ROUND(control_mean, 6) AS control_mean,
    ROUND(treatment_mean, 6) AS treatment_mean,
    ROUND(
        100.0 * (treatment_mean - control_mean)
        / NULLIF(control_mean, 0),
        4
    ) AS lift_pct

FROM comparison;