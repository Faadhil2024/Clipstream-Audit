"""Regression tests using small, independent SQLite databases."""

import json
import os
import sqlite3

from contextlib import closing
from datetime import datetime, timedelta

import pytest

from src.pipeline import run_day
from src.naive_pipeline import run_naive_day
from src.streaming import ingest_stream, compare_daily


DAY = "2026-03-01"


@pytest.fixture
def db(tmp_path):
    """Create only the raw tables required by the pipeline."""

    path = tmp_path / "fixture.db"

    with closing(sqlite3.connect(path)) as con:

        con.executescript("""
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY
            );

            CREATE TABLE devices (
                device_id INTEGER PRIMARY KEY,
                user_id INTEGER,
                first_seen_ts TEXT
            );

            CREATE TABLE device_links (
                device_id INTEGER,
                user_id INTEGER,
                linked_ts TEXT,
                source TEXT
            );

            CREATE TABLE account_merges (
                old_user_id INTEGER,
                new_user_id INTEGER,
                merged_ts TEXT
            );

            CREATE TABLE creators (
                creator_id INTEGER PRIMARY KEY,
                user_id INTEGER,
                tier TEXT,
                payout_rate_usd_per_1k_min REAL
            );

            CREATE TABLE videos (
                video_id INTEGER PRIMARY KEY,
                creator_id INTEGER,
                duration_ms INTEGER,
                upload_ts TEXT,
                deleted_ts TEXT
            );

            CREATE TABLE events (
                event_id INTEGER PRIMARY KEY,
                device_id INTEGER,
                user_id INTEGER,
                session_id TEXT,
                event_type TEXT,
                video_id INTEGER,
                client_ts TEXT,
                server_ts TEXT,
                tz_offset_min INTEGER,
                app_version TEXT,
                payload_json TEXT
            );

            CREATE TABLE schema_log (
                changed_ts TEXT,
                table_name TEXT,
                note TEXT
            );

            INSERT INTO users VALUES (1), (2);

            INSERT INTO devices VALUES
                (10, 1, '2026-02-01 00:00:00'),
                (20, NULL, '2026-02-01 00:00:00');

            INSERT INTO creators VALUES
                (50, 2, 'silver', 1.2);

            INSERT INTO videos VALUES
                (100, 50, 10000, '2026-02-01 00:00:00', NULL);
        """)

        con.commit()

    return path


def execute(db, sql, params=()):

    with closing(sqlite3.connect(db)) as con:

        result = con.execute(sql, params).fetchall()
        con.commit()

        return result


def add_view(
    db,
    event_id,
    client_ts="2026-03-01 12:00:00",
    server_ts=None,
    user_id=1,
    device_id=10,
    watch_ms=1000,
    offset=0,
    modern=False
):

    payload = {"watch_ms": watch_ms}

    if modern:
        payload.update({
            "position_ms": 0,
            "autoplay": True
        })

    execute(db, """
        INSERT INTO events VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
    """, (
        event_id,
        device_id,
        user_id,
        "session-1",
        "video_view",
        100,
        client_ts,
        server_ts or client_ts,
        offset,
        "3.2.0" if modern else "3.0.0",
        json.dumps(payload)
    ))


def user_metrics(db, day=DAY, user_id=1):

    rows = execute(db, """
        SELECT event_count, valid_views, watch_ms
        FROM user_daily
        WHERE local_day = ?
          AND user_id = ?
    """, (day, user_id))

    return rows[0] if rows else None


def process(db, day=DAY):
    """Allow the same assertions to test corrected and naive behaviour."""

    if os.environ.get("CLIPSTREAM_NAIVE") == "1":
        run_naive_day(day, db)

    else:
        run_day(day, db)


# ----------------------------------------------------------
# C4: Data-quality regression tests
# ----------------------------------------------------------


def test_data_problem_duplicate_events(db):

    add_view(db, 1)
    add_view(db, 2)

    process(db)

    # Different event IDs, but identical underlying delivery.
    assert user_metrics(db) == (1, 1, 1000)


def test_data_problem_local_timezone(db):

    add_view(
        db,
        1,
        client_ts="2026-03-02T01:30:00+08:00",
        offset=480
    )

    process(db)

    # The event arrives on March 1 UTC but belongs to March 2 locally.
    assert user_metrics(db, "2026-03-02") == (1, 1, 1000)


def test_data_problem_excessive_watch_time(db):

    add_view(db, 1, watch_ms=80000)

    process(db)

    # A 10-second video permits at most 30 seconds of watch time.
    assert user_metrics(db) == (1, 1, 30000)


def test_data_problem_deleted_video(db):

    execute(db, """
        UPDATE videos
        SET deleted_ts = '2026-03-01 12:00:00'
        WHERE video_id = 100
    """)

    add_view(db, 1, client_ts="2026-03-01 11:59:59")
    add_view(db, 2, client_ts="2026-03-01 12:00:00")
    add_view(db, 3, client_ts="2026-03-01 12:00:01")

    process(db)

    # Only the view strictly after deletion is invalid.
    assert user_metrics(db) == (3, 2, 2000)


def test_data_problem_late_arrival(db):

    add_view(db, 1)

    add_view(
        db,
        2,
        client_ts="2026-03-01 13:00:00",
        server_ts="2026-03-04 13:00:00",
        watch_ms=2000
    )

    process(db)

    assert user_metrics(db) == (1, 1, 1000)

    process(db, "2026-03-04")

    # The late event must update its original local day.
    assert user_metrics(db) == (2, 2, 3000)


def test_data_problem_posthoc_merge(db):

    add_view(db, 1)

    execute(db, """
        INSERT INTO account_merges VALUES (
            1, 2, '2026-03-08 10:00:00'
        )
    """)

    process(db)

    assert user_metrics(db, user_id=1) == (1, 1, 1000)

    process(db, "2026-03-06")
    process(db, "2026-03-08")

    # Identity changes can reopen days beyond the 96-hour watermark.
    assert user_metrics(db, user_id=1) is None
    assert user_metrics(db, user_id=2) == (1, 1, 1000)


def test_data_problem_prelogin_identity(db):

    add_view(
        db,
        1,
        user_id=None,
        device_id=20
    )

    execute(db, """
        INSERT INTO device_links VALUES (
            20, 2, '2026-03-03 10:00:00', 'login'
        )
    """)

    process(db)

    assert user_metrics(db, user_id=2) is None

    process(db, "2026-03-03")

    # A later login resolves the earlier anonymous activity.
    assert user_metrics(db, user_id=2) == (1, 1, 1000)


def test_data_problem_bot_activity(db):

    event_id = 1

    for day in [1, 2]:

        start = datetime(2026, 3, day, 12, 0, 0)

        for i in range(40):

            timestamp = (
                start + timedelta(seconds=i * 2)
            ).strftime("%Y-%m-%d %H:%M:%S")

            add_view(
                db,
                event_id,
                client_ts=timestamp,
                watch_ms=1500
            )

            event_id += 1

    process(db)
    process(db, "2026-03-02")

    # Two suspicious days classify the account as automated.
    # Earlier aggregates must also be corrected.
    assert user_metrics(db, DAY) is None
    assert user_metrics(db, "2026-03-02") is None


# ----------------------------------------------------------
# C1: Idempotence
# ----------------------------------------------------------


def test_idempotence(db):

    add_view(db, 1)

    run_day(DAY, db)

    before = {
        table: execute(db, f"SELECT * FROM {table}")
        for table in ["user_daily", "creator_daily"]
    }

    result = run_day(DAY, db)

    after = {
        table: execute(db, f"SELECT * FROM {table}")
        for table in ["user_daily", "creator_daily"]
    }

    assert result["new_events"] == 0
    assert result["affected_days"] == []
    assert before == after


# ----------------------------------------------------------
# C3: Exact batch-stream parity
# ----------------------------------------------------------


def test_streaming_parity(db, tmp_path):

    add_view(db, 1)
    add_view(db, 2)

    add_view(
        db,
        3,
        client_ts="2026-03-01 13:00:00",
        server_ts="2026-03-04 13:00:00",
        watch_ms=2000,
        modern=True
    )

    execute(db, """
        INSERT INTO account_merges VALUES (
            1, 2, '2026-03-08 10:00:00'
        )
    """)

    stream_db = tmp_path / "stream.db"

    with closing(sqlite3.connect(db)) as source:
        with closing(sqlite3.connect(stream_db)) as target:
            source.backup(target)

    for day in [
        "2026-03-01",
        "2026-03-04",
        "2026-03-06",
        "2026-03-08"
    ]:

        run_day(day, db)

        run_day(
            day,
            stream_db,
            ingest=ingest_stream
        )

    results = compare_daily(db, stream_db)

    assert results["user_daily"]["matched"]
    assert results["creator_daily"]["matched"]

    # Check the correct answer as well as agreement between modes.
    assert user_metrics(db, user_id=2) == (2, 2, 3000)

    creator = execute(db, """
        SELECT valid_views, distinct_viewers, watch_ms
        FROM creator_daily
        WHERE local_day = ?
          AND creator_id = 50
    """, (DAY,))

    assert creator == [(2, 1, 3000)]


# ----------------------------------------------------------
# C5: Schema evolution
# ----------------------------------------------------------


def test_schema_evolution(db):

    execute(db, """
        INSERT INTO schema_log VALUES (
            '2026-03-02 00:00:00',
            'events',
            'Added optional position_ms and autoplay fields'
        )
    """)

    add_view(db, 1, watch_ms=1000)

    add_view(
        db,
        2,
        client_ts="2026-03-02 12:00:00",
        watch_ms=2000,
        modern=True
    )

    # Older app versions can remain active after the schema change.
    add_view(
        db,
        3,
        client_ts="2026-03-03 12:00:00",
        watch_ms=3000
    )

    for day in [
        "2026-03-01",
        "2026-03-02",
        "2026-03-03"
    ]:
        run_day(day, db)

    assert user_metrics(db, "2026-03-01") == (1, 1, 1000)
    assert user_metrics(db, "2026-03-02") == (1, 1, 2000)
    assert user_metrics(db, "2026-03-03") == (1, 1, 3000)