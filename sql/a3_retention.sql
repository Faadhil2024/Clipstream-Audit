-- A3: D1, D7 and D14 retention by signup-week cohort.
-- Signup is defined as the first observed local activity of the final
-- account, not users.signup_ts. Account creation may happen before
-- activity, and merged accounts may have earlier anonymous events.

DROP TABLE IF EXISTS human_active_days;

CREATE TABLE human_active_days AS

SELECT DISTINCT
    e.final_user_id,
    e.local_day

FROM prepared_events e

LEFT JOIN bot_users b
    ON b.final_user_id = e.final_user_id

WHERE e.final_user_id IS NOT NULL
  AND b.final_user_id IS NULL
  AND e.local_day BETWEEN '2026-03-01' AND '2026-03-28';


CREATE UNIQUE INDEX idx_human_active_days
ON human_active_days(final_user_id, local_day);


DROP TABLE IF EXISTS a3_retention;

CREATE TABLE a3_retention AS

WITH first_activity AS (
    SELECT
        final_user_id,
        MIN(local_day) AS signup_day

    FROM human_active_days

    GROUP BY final_user_id
),

cohorts AS (
    SELECT
        final_user_id,
        signup_day,

        -- Weeks are aligned with the start of the observation window.
        CAST(
            (JULIANDAY(signup_day) - JULIANDAY('2026-03-01'))
            / 7 AS INTEGER
        ) + 1 AS signup_week

    FROM first_activity
),

retention_flags AS (
    SELECT
        c.final_user_id,
        c.signup_week,
        c.signup_day,

        CASE
            WHEN DATE(c.signup_day, '+1 day') <= '2026-03-28'
            THEN 1 ELSE 0
        END AS eligible_d1,

        CASE
            WHEN DATE(c.signup_day, '+7 days') <= '2026-03-28'
            THEN 1 ELSE 0
        END AS eligible_d7,

        CASE
            WHEN DATE(c.signup_day, '+14 days') <= '2026-03-28'
            THEN 1 ELSE 0
        END AS eligible_d14,

        CASE WHEN d1.final_user_id IS NOT NULL
            THEN 1 ELSE 0
        END AS retained_d1,

        CASE WHEN d7.final_user_id IS NOT NULL
            THEN 1 ELSE 0
        END AS retained_d7,

        CASE WHEN d14.final_user_id IS NOT NULL
            THEN 1 ELSE 0
        END AS retained_d14

    FROM cohorts c

    LEFT JOIN human_active_days d1
        ON d1.final_user_id = c.final_user_id
        AND d1.local_day = DATE(c.signup_day, '+1 day')

    LEFT JOIN human_active_days d7
        ON d7.final_user_id = c.final_user_id
        AND d7.local_day = DATE(c.signup_day, '+7 days')

    LEFT JOIN human_active_days d14
        ON d14.final_user_id = c.final_user_id
        AND d14.local_day = DATE(c.signup_day, '+14 days')
)

SELECT
    signup_week,

    DATE(
        '2026-03-01',
        PRINTF('+%d days', (signup_week - 1) * 7)
    ) AS cohort_start,

    COUNT(*) AS cohort_size,

    SUM(eligible_d1) AS d1_eligible,
    SUM(retained_d1) AS d1_retained,

    ROUND(
        100.0 * SUM(retained_d1)
        / NULLIF(SUM(eligible_d1), 0), 2
    ) AS d1_retention_pct,

    SUM(eligible_d7) AS d7_eligible,
    SUM(retained_d7) AS d7_retained,

    ROUND(
        100.0 * SUM(retained_d7)
        / NULLIF(SUM(eligible_d7), 0), 2
    ) AS d7_retention_pct,

    SUM(eligible_d14) AS d14_eligible,
    SUM(retained_d14) AS d14_retained,

    ROUND(
        100.0 * SUM(retained_d14)
        / NULLIF(SUM(eligible_d14), 0), 2
    ) AS d14_retention_pct

FROM retention_flags

GROUP BY signup_week

ORDER BY signup_week;


SELECT * FROM a3_retention
ORDER BY signup_week;