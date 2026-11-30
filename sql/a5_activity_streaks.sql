-- A5: Find each human user's longest consecutive activity streak
-- using the gaps-and-islands approach.

DROP TABLE IF EXISTS user_longest_streaks;

CREATE TABLE user_longest_streaks AS

WITH numbered_days AS (
    SELECT
        final_user_id,
        local_day,

        ROW_NUMBER() OVER (
            PARTITION BY final_user_id
            ORDER BY local_day
        ) AS day_number

    FROM human_active_days
),

activity_islands AS (
    SELECT
        final_user_id,
        local_day,

        -- Consecutive dates produce the same value after subtracting
        -- their sequential row numbers. A missing day breaks the island.
        CAST(JULIANDAY(local_day) AS INTEGER)
            - day_number AS island_id

    FROM numbered_days
),

streaks AS (
    SELECT
        final_user_id,
        island_id,
        MIN(local_day) AS streak_start,
        MAX(local_day) AS streak_end,
        COUNT(*) AS streak_length

    FROM activity_islands

    GROUP BY final_user_id, island_id
),

ranked_streaks AS (
    SELECT
        *,

        -- If two streaks have equal lengths, keep the earliest one.
        ROW_NUMBER() OVER (
            PARTITION BY final_user_id
            ORDER BY streak_length DESC, streak_start
        ) AS streak_rank

    FROM streaks
)

SELECT
    final_user_id,
    streak_start,
    streak_end,
    streak_length AS longest_streak

FROM ranked_streaks

WHERE streak_rank = 1;


DROP TABLE IF EXISTS a5_activity_streaks;

CREATE TABLE a5_activity_streaks AS

SELECT
    longest_streak,
    COUNT(*) AS user_count,

    ROUND(
        100.0 * COUNT(*) / (
            SELECT COUNT(*)
            FROM user_longest_streaks
        ),
        4
    ) AS percentage_of_users

FROM user_longest_streaks

GROUP BY longest_streak

ORDER BY longest_streak;


SELECT * FROM a5_activity_streaks
ORDER BY longest_streak;