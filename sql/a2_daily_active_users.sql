-- A2: Daily active users using resolved identities and local calendar days.
-- The prepared event table is also reused by later analytical tasks.

CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_lookup
ON identity_map(id_type, any_id);

DROP TABLE IF EXISTS prepared_events;

CREATE TABLE prepared_events AS

WITH deduplicated AS (
    -- Event IDs are unique even for duplicated records.
    -- Keep the earliest ingested ID for each identical record.
    SELECT
        MIN(event_id) AS event_id,
        device_id,
        user_id,
        session_id,
        event_type,
        video_id,
        client_ts,
        server_ts,
        tz_offset_min,
        app_version,
        payload_json

    FROM events

    GROUP BY
        device_id,
        user_id,
        session_id,
        event_type,
        video_id,
        client_ts,
        server_ts,
        tz_offset_min,
        app_version,
        payload_json
)

SELECT
    e.event_id,
    e.device_id,
    e.user_id AS raw_user_id,

    -- Device resolution also recovers events recorded before login.
    COALESCE(
        d.final_user_id,
        u.final_user_id
    ) AS final_user_id,

    e.event_type,
    e.video_id,
    UNIXEPOCH(e.client_ts) AS client_epoch,
    UNIXEPOCH(e.server_ts) AS server_epoch,

    DATE(
        DATETIME(e.client_ts),
        PRINTF('%+d minutes', e.tz_offset_min)
    ) AS local_day,

    e.tz_offset_min,
    e.app_version,
    e.payload_json,

    CASE
        WHEN e.event_type = 'video_view'
        THEN CAST(
            JSON_EXTRACT(e.payload_json, '$.watch_ms')
            AS INTEGER
        )
    END AS watch_ms

FROM deduplicated e

LEFT JOIN identity_map d
    ON d.any_id = e.device_id
    AND d.id_type = 'device'

LEFT JOIN identity_map u
    ON u.any_id = e.user_id
    AND u.id_type = 'user';


CREATE INDEX idx_prepared_user_day
ON prepared_events(final_user_id, local_day);


-- Detect automated viewing from repeated behaviour rather than
-- using the generator's planted bot labels.

DROP TABLE IF EXISTS bot_evidence;

CREATE TABLE bot_evidence AS

WITH daily_view_patterns AS (
    SELECT
        final_user_id,
        local_day,
        COUNT(*) AS views,
        COUNT(DISTINCT client_epoch) AS distinct_view_times,
        COUNT(watch_ms) AS measured_views,
        MIN(watch_ms) AS min_watch_ms,
        MAX(watch_ms) AS max_watch_ms,
        MAX(client_epoch) - MIN(client_epoch) AS span_seconds

    FROM prepared_events

    WHERE event_type = 'video_view'
      AND final_user_id IS NOT NULL

    GROUP BY final_user_id, local_day
)

SELECT
    final_user_id,
    local_day,
    views,
    min_watch_ms AS fixed_watch_ms,
    span_seconds,
    CAST(span_seconds AS REAL)
        / NULLIF(views - 1, 0) AS average_gap_seconds

FROM daily_view_patterns

-- Require frequent viewing, identical watch durations and
-- unusually fast viewing across distinct timestamps.
WHERE views >= 40
  AND distinct_view_times = views
  AND measured_views = views
  AND min_watch_ms = max_watch_ms
  AND span_seconds <= 3 * (views - 1);


DROP TABLE IF EXISTS bot_users;

CREATE TABLE bot_users AS

SELECT
    final_user_id,
    COUNT(*) AS suspicious_days,
    SUM(views) AS suspicious_views

FROM bot_evidence

GROUP BY final_user_id

-- Repeated behaviour is stronger evidence than a single unusual day.
HAVING COUNT(*) >= 2;


CREATE UNIQUE INDEX idx_bot_user
ON bot_users(final_user_id);


-- Report all 28 observation days, including any day with zero activity.
DROP TABLE IF EXISTS a2_dau;

CREATE TABLE a2_dau AS

WITH RECURSIVE calendar(local_day) AS (
    SELECT '2026-03-01'

    UNION ALL

    SELECT DATE(local_day, '+1 day')
    FROM calendar
    WHERE local_day < '2026-03-28'
),

daily_counts AS (
    SELECT
        e.local_day,
        COUNT(DISTINCT e.final_user_id) AS dau

    FROM prepared_events e

    LEFT JOIN bot_users b
        ON b.final_user_id = e.final_user_id

    WHERE e.final_user_id IS NOT NULL
      AND b.final_user_id IS NULL

    GROUP BY e.local_day
)

SELECT
    c.local_day,
    COALESCE(d.dau, 0) AS dau

FROM calendar c

LEFT JOIN daily_counts d
    ON d.local_day = c.local_day

ORDER BY c.local_day;


SELECT * FROM a2_dau
ORDER BY local_day;