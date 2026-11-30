-- A6: Rank creators using valid capped watch time and investigate
-- the week 3 payout discrepancy down to individual event records.

CREATE UNIQUE INDEX IF NOT EXISTS idx_prepared_event_id
ON prepared_events(event_id);


DROP TABLE IF EXISTS creator_weekly;

CREATE TABLE creator_weekly AS

WITH valid_views AS (
    SELECT
        v.creator_id,
        e.final_user_id,

        CASE
            WHEN e.local_day < '2026-03-15' THEN 2
            ELSE 3
        END AS week,

        -- R5 allows replaying a video, but limits watch time
        -- to three times its original duration.
        MIN(e.watch_ms, 3 * v.duration_ms) AS capped_watch_ms

    FROM prepared_events e

    JOIN videos v
        ON e.video_id = v.video_id

    LEFT JOIN bot_users b
        ON e.final_user_id = b.final_user_id

    WHERE e.event_type = 'video_view'
      AND e.local_day >= '2026-03-08'
      AND e.local_day < '2026-03-22'
      AND e.final_user_id IS NOT NULL
      AND b.final_user_id IS NULL
      AND (
          v.deleted_ts IS NULL
          OR UNIXEPOCH(v.deleted_ts) >= e.client_epoch
      )
),

weekly_totals AS (
    SELECT
        creator_id,
        week,
        SUM(capped_watch_ms) AS total_watch_ms,
        COUNT(DISTINCT final_user_id) AS distinct_viewers,
        COUNT(*) AS valid_views

    FROM valid_views

    GROUP BY creator_id, week
)

SELECT
    w.creator_id,
    w.week,
    w.total_watch_ms,
    w.total_watch_ms / 60000.0 AS watch_minutes,
    w.distinct_viewers,
    w.valid_views,
    c.tier,
    c.payout_rate_usd_per_1k_min,

    -- Convert milliseconds to minutes, then to thousands of minutes.
    w.total_watch_ms * c.payout_rate_usd_per_1k_min
        / 60000000.0 AS payout_usd,

    ROW_NUMBER() OVER (
        PARTITION BY w.week
        ORDER BY
            w.total_watch_ms DESC,
            w.distinct_viewers DESC,
            w.creator_id ASC
    ) AS creator_rank

FROM weekly_totals w

JOIN creators c
    ON c.creator_id = w.creator_id;


DROP TABLE IF EXISTS a6_creator_payouts;

CREATE TABLE a6_creator_payouts AS

SELECT
    w3.creator_id,
    w3.tier,
    w3.creator_rank AS week3_rank,
    w2.creator_rank AS week2_rank,

    -- Positive rank change means the creator moved up.
    -- NULL means the creator had no valid views in week 2.
    w2.creator_rank - w3.creator_rank AS rank_change,

    ROUND(w3.watch_minutes, 4) AS week3_watch_minutes,
    w3.distinct_viewers,
    w3.valid_views,
    w3.payout_rate_usd_per_1k_min,
    ROUND(w3.payout_usd, 6) AS week3_payout_usd

FROM creator_weekly w3

LEFT JOIN creator_weekly w2
    ON w2.creator_id = w3.creator_id
    AND w2.week = 2

WHERE w3.week = 3
  AND w3.creator_rank <= 25

ORDER BY w3.creator_rank;


-- Investigate every raw week 3 view, including records that were
-- removed during event preparation. Each correction is measured
-- sequentially to avoid counting the same overpayment twice.

DROP TABLE IF EXISTS week3_payout_audit;

CREATE TABLE week3_payout_audit AS

WITH raw_views AS (
    SELECT
        e.event_id,
        e.device_id,
        e.user_id AS raw_user_id,
        e.video_id,
        v.creator_id,
        p.final_user_id,

        DATE(
            DATETIME(e.client_ts),
            PRINTF('%+d minutes', e.tz_offset_min)
        ) AS local_day,

        UNIXEPOCH(e.client_ts) AS client_epoch,
        v.deleted_ts,
        v.duration_ms,

        CAST(
            JSON_EXTRACT(e.payload_json, '$.watch_ms')
            AS INTEGER
        ) AS raw_watch_ms,

        c.payout_rate_usd_per_1k_min AS rate,

        CASE WHEN p.event_id IS NULL
            THEN 1 ELSE 0
        END AS is_duplicate,

        CASE WHEN b.final_user_id IS NOT NULL
            THEN 1 ELSE 0
        END AS is_bot

    FROM events e

    JOIN videos v
        ON v.video_id = e.video_id

    JOIN creators c
        ON c.creator_id = v.creator_id

    LEFT JOIN prepared_events p
        ON p.event_id = +e.event_id

    LEFT JOIN bot_users b
        ON b.final_user_id = p.final_user_id

    WHERE e.event_type = 'video_view'

      -- Narrow the candidate range before performing timezone conversion.
      AND e.client_ts >= '2026-03-14'
      AND e.client_ts < '2026-03-23'

      AND DATE(
          e.client_ts,
          PRINTF('%+d minutes', e.tz_offset_min)
      ) BETWEEN '2026-03-15' AND '2026-03-21'
),

deduplicated AS (
    SELECT
        *,

        CASE
            WHEN is_duplicate = 1 THEN 0
            ELSE raw_watch_ms
        END AS dedup_watch_ms

    FROM raw_views
),

capped AS (
    SELECT
        *,
        MIN(
            dedup_watch_ms,
            3 * duration_ms
        ) AS capped_watch_ms

    FROM deduplicated
),

deletion_filtered AS (
    SELECT
        *,

        CASE
            WHEN deleted_ts IS NOT NULL
             AND UNIXEPOCH(deleted_ts) < client_epoch
            THEN 0
            ELSE capped_watch_ms
        END AS valid_watch_ms

    FROM capped
),

human_filtered AS (
    SELECT
        *,

        CASE
            WHEN is_bot = 1 THEN 0
            ELSE valid_watch_ms
        END AS human_watch_ms

    FROM deletion_filtered
),

resolved AS (
    SELECT
        *,

        CASE
            WHEN final_user_id IS NULL THEN 0
            ELSE human_watch_ms
        END AS corrected_watch_ms

    FROM human_filtered
)

SELECT
    event_id,
    device_id,
    raw_user_id,
    final_user_id,
    video_id,
    creator_id,
    local_day,
    client_epoch,
    duration_ms,
    deleted_ts,
    is_duplicate,
    is_bot,
    raw_watch_ms,
    corrected_watch_ms,
    rate,

    raw_watch_ms * rate
        / 60000000.0 AS raw_payout_usd,

    (raw_watch_ms - dedup_watch_ms) * rate
        / 60000000.0 AS duplicate_impact_usd,

    (dedup_watch_ms - capped_watch_ms) * rate
        / 60000000.0 AS cap_impact_usd,

    (capped_watch_ms - valid_watch_ms) * rate
        / 60000000.0 AS deleted_impact_usd,

    (valid_watch_ms - human_watch_ms) * rate
        / 60000000.0 AS bot_impact_usd,

    (human_watch_ms - corrected_watch_ms) * rate
        / 60000000.0 AS unresolved_impact_usd,

    corrected_watch_ms * rate
        / 60000000.0 AS corrected_payout_usd

FROM resolved;


-- Preserve the exact event IDs responsible for the overpayment.
DROP TABLE IF EXISTS payout_affected_rows;

CREATE TABLE payout_affected_rows AS

SELECT
    *,

    raw_payout_usd - corrected_payout_usd
        AS overpayment_usd

FROM week3_payout_audit

WHERE raw_watch_ms <> corrected_watch_ms;


DROP TABLE IF EXISTS week3_payout_summary;

CREATE TABLE week3_payout_summary AS

WITH totals AS (
    SELECT
        SUM(raw_payout_usd) AS raw_payout,
        SUM(duplicate_impact_usd) AS duplicate_impact,
        SUM(cap_impact_usd) AS cap_impact,
        SUM(deleted_impact_usd) AS deleted_impact,
        SUM(bot_impact_usd) AS bot_impact,
        SUM(unresolved_impact_usd) AS unresolved_impact,
        SUM(corrected_payout_usd) AS corrected_payout

    FROM week3_payout_audit
)

SELECT
    raw_payout,
    duplicate_impact,
    cap_impact,
    deleted_impact,
    bot_impact,
    unresolved_impact,
    corrected_payout,

    raw_payout - corrected_payout
        AS total_overpayment,

    100.0 * (raw_payout - corrected_payout)
        / NULLIF(corrected_payout, 0) AS overpayment_pct

FROM totals;


SELECT * FROM a6_creator_payouts
ORDER BY week3_rank;

SELECT * FROM week3_payout_summary;