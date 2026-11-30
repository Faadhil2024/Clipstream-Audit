"""Uncorrected baseline used to demonstrate data-quality failures."""

import sqlite3


def run_naive_day(day, db_path):

    with sqlite3.connect(db_path) as con:

        con.execute("""
            CREATE TABLE IF NOT EXISTS user_daily (
                local_day TEXT,
                user_id INTEGER,
                event_count INTEGER,
                valid_views INTEGER,
                watch_ms INTEGER,
                PRIMARY KEY (local_day, user_id)
            )
        """)

        # The naive job processes only the requested UTC day.
        # It trusts raw user IDs and does not revisit older days.
        con.execute("""
            DELETE FROM user_daily
            WHERE local_day = ?
        """, (day,))

        con.execute("""
            INSERT INTO user_daily

            SELECT
                DATE(client_ts),
                user_id,
                COUNT(*),
                SUM(event_type = 'video_view'),

                SUM(
                    CASE
                        WHEN event_type = 'video_view'
                        THEN COALESCE(
                            JSON_EXTRACT(payload_json, '$.watch_ms'),
                            0
                        )
                        ELSE 0
                    END
                )

            FROM events

            WHERE DATE(client_ts) = ?
              AND user_id IS NOT NULL
              AND UNIXEPOCH(server_ts) <
                  UNIXEPOCH(?, '+1 day')

            GROUP BY DATE(client_ts), user_id

        """, (day, day))