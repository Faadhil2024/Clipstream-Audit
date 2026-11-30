-- A4: Reconstruct sessions using foreground inactivity rather than
-- the unreliable session_id supplied by the client.

CREATE INDEX IF NOT EXISTS idx_prepared_user_time
ON prepared_events(final_user_id, client_epoch, event_id);


DROP TABLE IF EXISTS reconstructed_sessions;

CREATE TABLE reconstructed_sessions AS

WITH settings AS (
    SELECT 30 * 60 AS timeout_seconds
),

human_events AS (
    SELECT
        e.event_id,
        e.final_user_id,
        e.client_epoch,
        e.local_day,
        e.event_type,

        CASE
            WHEN e.event_type IN (
                'app_open',
                'video_view',
                'video_complete',
                'like',
                'share',
                'gift'
            )
            THEN 1 ELSE 0
        END AS foreground

    FROM prepared_events e

    LEFT JOIN bot_users b
        ON b.final_user_id = e.final_user_id

    WHERE e.final_user_id IS NOT NULL
      AND b.final_user_id IS NULL
),

previous_activity AS (
    SELECT
        *,

        -- Background and close events must not reset the timeout.
        MAX(
            CASE WHEN foreground = 1
                 THEN client_epoch END
        ) OVER (
            PARTITION BY final_user_id
            ORDER BY client_epoch, event_id
            ROWS BETWEEN UNBOUNDED PRECEDING
                     AND 1 PRECEDING
        ) AS previous_foreground

    FROM human_events
),

boundaries AS (
    SELECT
        p.*,

        CASE
            WHEN foreground = 1
             AND (
                 previous_foreground IS NULL
                 OR client_epoch - previous_foreground
                    >= timeout_seconds
             )
            THEN 1 ELSE 0
        END AS new_session

    FROM previous_activity p
    CROSS JOIN settings
),

numbered AS (
    SELECT
        *,

        SUM(new_session) OVER (
            PARTITION BY final_user_id
            ORDER BY client_epoch, event_id
            ROWS BETWEEN UNBOUNDED PRECEDING
                     AND CURRENT ROW
        ) AS session_number

    FROM boundaries
),

valid_events AS (
    SELECT n.*

    FROM numbered n
    CROSS JOIN settings

    -- A background or close event outside the inactivity window
    -- cannot create a session or extend an expired session.
    WHERE foreground = 1
       OR (
           previous_foreground IS NOT NULL
           AND client_epoch - previous_foreground
               < timeout_seconds
       )
),

session_details AS (
    SELECT
        final_user_id,
        session_number,

        MIN(client_epoch) AS start_epoch,
        MAX(client_epoch) AS end_epoch,

        -- Use the local day of the first foreground event.
        MAX(
            CASE WHEN new_session = 1
                 THEN local_day END
        ) AS session_day,

        COUNT(*) AS event_count,
        SUM(foreground) AS foreground_count,

        SUM(
            CASE WHEN event_type = 'video_view'
                 THEN 1 ELSE 0 END
        ) AS video_views

    FROM valid_events

    GROUP BY
        final_user_id,
        session_number
)

SELECT
    s.final_user_id,
    s.session_number,
    u.country,
    s.session_day,

    CAST(
        (JULIANDAY(s.session_day)
         - JULIANDAY('2026-03-01')) / 7
        AS INTEGER
    ) + 1 AS session_week,

    DATETIME(s.start_epoch, 'unixepoch') AS session_start,
    DATETIME(s.end_epoch, 'unixepoch') AS session_end,

    s.end_epoch - s.start_epoch AS duration_seconds,

    s.event_count,
    s.foreground_count,
    s.video_views

FROM session_details s

JOIN users u
    ON u.user_id = s.final_user_id;


DROP TABLE IF EXISTS a4_sessionization;

CREATE TABLE a4_sessionization AS

WITH ranked_sessions AS (
    SELECT
        country,
        session_week,
        duration_seconds,

        ROW_NUMBER() OVER (
            PARTITION BY country, session_week
            ORDER BY duration_seconds
        ) AS duration_rank,

        COUNT(*) OVER (
            PARTITION BY country, session_week
        ) AS group_size

    FROM reconstructed_sessions
)

SELECT
    country,
    session_week,

    COUNT(*) AS total_sessions,

    ROUND(
        AVG(duration_seconds) / 60.0,
        4
    ) AS mean_minutes,

    -- For an even number of sessions, average the two middle values.
    ROUND(
        AVG(
            CASE
                WHEN duration_rank IN (
                    (group_size + 1) / 2,
                    (group_size + 2) / 2
                )
                THEN duration_seconds
            END
        ) / 60.0,
        4
    ) AS median_minutes,

    -- Nearest-rank p90: the observation at CEIL(0.9 * group_size).
    ROUND(
        MAX(
            CASE
                WHEN duration_rank = (9 * group_size + 9) / 10
                THEN duration_seconds
            END
        ) / 60.0,
        4
    ) AS p90_minutes

FROM ranked_sessions

GROUP BY
    country,
    session_week

ORDER BY
    country,
    session_week;


SELECT * FROM a4_sessionization ORDER BY country, session_week;