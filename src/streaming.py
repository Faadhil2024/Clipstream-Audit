"""Row-by-row event ingestion with persistent daily aggregation."""

import argparse
import json
import sqlite3

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from bench import build_scaled_database
from src.pipeline import run_day


SOURCE = Path("data/clipstream.db")
STREAM_DB = Path("data/clipstream_stream.db")

START = date(2026, 3, 1)
END = date(2026, 4, 3)


def ingest_stream(con, previous_cutoff, cutoff):
    """Consume one event at a time in chronological arrival order.

    Deduplication state is stored in a disk-backed SQLite temporary
    table instead of an unbounded Python set.

    Exact duplicates share their server timestamp, so they enter
    the same processing window under our immutable-source assumption.
    """

    con.execute("""
        CREATE TEMP TABLE stream_seen (
            event_key TEXT PRIMARY KEY
        )
    """)

    cursor = con.execute("""
        SELECT
            event_id,
            device_id,
            user_id,
            session_id,
            event_type,
            video_id,
            client_ts,
            server_ts,
            tz_offset_min,
            app_version,
            payload_json,

            UNIXEPOCH(client_ts) AS client_epoch,

            DATE(
                client_ts,
                PRINTF('%+d minutes', tz_offset_min)
            ) AS local_day,

            CASE
                WHEN event_type = 'video_view'
                THEN CAST(
                    JSON_EXTRACT(payload_json, '$.watch_ms')
                    AS INTEGER
                )
            END AS watch_ms

        FROM events

        WHERE UNIXEPOCH(server_ts) >= ?
          AND UNIXEPOCH(server_ts) < ?

        ORDER BY UNIXEPOCH(server_ts), event_id
    """, (previous_cutoff, cutoff))

    inserted = 0

    for row in cursor:

        (
            event_id,
            device_id,
            raw_user_id,
            session_id,
            event_type,
            video_id,
            client_ts,
            server_ts,
            tz_offset_min,
            app_version,
            payload_json,
            client_epoch,
            local_day,
            watch_ms
        ) = row

        # Match A2 and C1's exact duplicate definition.
        # Exclude event_id because duplicate deliveries can
        # receive different ingestion identifiers.
        event_key = json.dumps(
            row[1:11],
            separators=(",", ":"),
            ensure_ascii=False
        )

        seen = con.execute("""
            INSERT OR IGNORE INTO stream_seen
            VALUES (?)
        """, (event_key,))

        if seen.rowcount == 0:
            continue

        # Ordering by event_id within an arrival timestamp
        # retains the smallest ID among exact duplicates.
        con.execute("""
            INSERT INTO pipeline_events (
                event_id,
                device_id,
                raw_user_id,
                event_type,
                video_id,
                client_epoch,
                local_day,
                watch_ms
            )

            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            event_id,
            device_id,
            raw_user_id,
            event_type,
            video_id,
            client_epoch,
            local_day,
            watch_ms
        ))

        con.execute("""
            INSERT OR IGNORE INTO dirty_days
            VALUES (?)
        """, (local_day,))

        inserted += 1

    cursor.close()

    return inserted


def compare_daily(batch_db, stream_db):
    """Compare complete aggregate rows in both directions."""

    with sqlite3.connect(stream_db, uri=True) as con:

        reference_uri = (
            Path(batch_db).resolve().as_uri()
            + "?mode=ro"
        )

        con.execute(
            "ATTACH DATABASE ? AS reference",
            (reference_uri,)
        )

        results = {}

        for table in [
            "user_daily",
            "creator_daily"
        ]:

            batch_rows = con.execute(f"""
                SELECT COUNT(*)
                FROM reference.{table}
            """).fetchone()[0]

            stream_rows = con.execute(f"""
                SELECT COUNT(*)
                FROM main.{table}
            """).fetchone()[0]

            missing = con.execute(f"""
                SELECT COUNT(*) FROM (
                    SELECT * FROM reference.{table}

                    EXCEPT

                    SELECT * FROM main.{table}
                )
            """).fetchone()[0]

            unexpected = con.execute(f"""
                SELECT COUNT(*) FROM (
                    SELECT * FROM main.{table}

                    EXCEPT

                    SELECT * FROM reference.{table}
                )
            """).fetchone()[0]

            matched = (
                batch_rows == stream_rows
                and missing == 0
                and unexpected == 0
            )

            results[table] = {
                "batch_rows": batch_rows,
                "stream_rows": stream_rows,
                "missing_or_different_rows": missing,
                "unexpected_or_different_rows": unexpected,
                "matched": matched
            }

        con.execute("DETACH DATABASE reference")

    return results


def resume_date(db_path):
    """Resume from the last successfully committed daily checkpoint."""

    with sqlite3.connect(db_path) as con:

        exists = con.execute("""
            SELECT COUNT(*)
            FROM sqlite_master
            WHERE type = 'table'
              AND name = 'pipeline_state'
        """).fetchone()[0]

        if not exists:
            return START

        state = con.execute("""
            SELECT value
            FROM pipeline_state
            WHERE name = 'arrival_checkpoint'
        """).fetchone()

        if state is None:
            return START

        return datetime.fromtimestamp(
            state[0],
            tz=timezone.utc
        ).date()


def run_stream(db_path, start=START, end=END):
    """Replay arrival windows using individual event consumption."""

    day = start

    while day <= end:

        run_day(
            day,
            db_path,
            ingest=ingest_stream
        )

        day += timedelta(days=1)


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--resume",
        action="store_true"
    )

    args = parser.parse_args()

    if STREAM_DB.exists():

        if not args.resume:
            raise FileExistsError(
                "Stream database already exists. "
                "Use --resume to continue."
            )

        start = resume_date(STREAM_DB)

    else:

        # Use an independent raw database so the streaming
        # implementation cannot accidentally reuse C1 aggregates.
        build_scaled_database(
            SOURCE,
            STREAM_DB,
            scale=1
        )

        start = START

    print("\n=== C3: Streaming event replay ===")

    run_stream(
        STREAM_DB,
        start=start,
        end=END
    )

    print("\n=== C3: Batch versus stream reconciliation ===")

    results = compare_daily(
        SOURCE,
        STREAM_DB
    )

    for table, result in results.items():

        print(f"\nTable: {table}")

        for key, value in result.items():
            print(f"{key:<32} {value}")

    passed = all(
        result["matched"]
        for result in results.values()
    )

    print("\nExact daily aggregate parity:", passed)

    if not passed:
        raise AssertionError(
            "Streaming totals differ from batch totals"
        )


if __name__ == "__main__":
    main()