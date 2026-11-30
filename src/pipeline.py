"""Incremental daily analytics pipeline for Clipstream."""

import argparse
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter


DB = Path("data/clipstream.db")


PIPELINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS pipeline_state (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_identity (
    id_type TEXT NOT NULL,
    any_id INTEGER NOT NULL,
    final_user_id INTEGER,
    PRIMARY KEY (id_type, any_id)
);

CREATE TABLE IF NOT EXISTS pipeline_events (
    event_id INTEGER PRIMARY KEY,
    device_id INTEGER NOT NULL,
    raw_user_id INTEGER,
    final_user_id INTEGER,
    event_type TEXT NOT NULL,
    video_id INTEGER,
    client_epoch INTEGER NOT NULL,
    local_day TEXT NOT NULL,
    watch_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_pipeline_day
    ON pipeline_events(local_day);

CREATE INDEX IF NOT EXISTS idx_pipeline_device
    ON pipeline_events(device_id);

CREATE INDEX IF NOT EXISTS idx_pipeline_raw_user
    ON pipeline_events(raw_user_id);

CREATE INDEX IF NOT EXISTS idx_pipeline_final_user
    ON pipeline_events(final_user_id);

CREATE INDEX IF NOT EXISTS idx_pipeline_arrival
    ON events(UNIXEPOCH(server_ts));

CREATE TABLE IF NOT EXISTS pipeline_bot_days (
    final_user_id INTEGER NOT NULL,
    local_day TEXT NOT NULL,
    PRIMARY KEY (final_user_id, local_day)
);

CREATE INDEX IF NOT EXISTS idx_pipeline_bot_day
    ON pipeline_bot_days(local_day);

CREATE TABLE IF NOT EXISTS pipeline_bots (
    final_user_id INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS user_daily (
    local_day TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    event_count INTEGER NOT NULL,
    valid_views INTEGER NOT NULL,
    watch_ms INTEGER NOT NULL,
    PRIMARY KEY (local_day, user_id)
);

CREATE TABLE IF NOT EXISTS creator_daily (
    local_day TEXT NOT NULL,
    creator_id INTEGER NOT NULL,
    valid_views INTEGER NOT NULL,
    distinct_viewers INTEGER NOT NULL,
    watch_ms INTEGER NOT NULL,
    payout_usd REAL NOT NULL,
    PRIMARY KEY (local_day, creator_id)
);
"""


TEMP_SCHEMA = """
CREATE TEMP TABLE dirty_days (
    local_day TEXT PRIMARY KEY
);

CREATE TEMP TABLE new_identity (
    id_type TEXT NOT NULL,
    any_id INTEGER NOT NULL,
    final_user_id INTEGER,
    PRIMARY KEY (id_type, any_id)
);

CREATE TEMP TABLE changed_identity (
    id_type TEXT NOT NULL,
    any_id INTEGER NOT NULL,
    PRIMARY KEY (id_type, any_id)
);

CREATE TEMP TABLE new_bots (
    final_user_id INTEGER PRIMARY KEY
);

CREATE TEMP TABLE changed_bots (
    final_user_id INTEGER PRIMARY KEY
);
"""


class UnionFind:
    """Resolve transitive identity components without recursive traversal."""

    def __init__(self):
        self.parent = {}
        self.size = {}

    def add(self, node):
        if node not in self.parent:
            self.parent[node] = node
            self.size[node] = 1

    def find(self, node):
        while self.parent[node] != node:
            self.parent[node] = self.parent[
                self.parent[node]
            ]

            node = self.parent[node]

        return node

    def union(self, left, right):
        if left not in self.parent or right not in self.parent:
            return

        a = self.find(left)
        b = self.find(right)

        if a == b:
            return

        if self.size[a] < self.size[b]:
            a, b = b, a

        self.parent[b] = a
        self.size[a] += self.size[b]


def identity_snapshot(con, cutoff):
    """Resolve identities using links and merges known before cutoff."""

    graph = UnionFind()

    for (user_id,) in con.execute(
        "SELECT user_id FROM users"
    ):
        graph.add(("user", user_id))

    for (device_id,) in con.execute(
        "SELECT device_id FROM devices"
    ):
        graph.add(("device", device_id))

    for device_id, user_id in con.execute("""
        SELECT device_id, user_id
        FROM devices
        WHERE user_id IS NOT NULL
          AND UNIXEPOCH(first_seen_ts) < ?
    """, (cutoff,)):
        graph.union(
            ("device", device_id),
            ("user", user_id)
        )

    for device_id, user_id in con.execute("""
        SELECT device_id, user_id
        FROM device_links
        WHERE UNIXEPOCH(linked_ts) < ?
    """, (cutoff,)):
        graph.union(
            ("device", device_id),
            ("user", user_id)
        )

    merged_away = set()

    for old_id, new_id in con.execute("""
        SELECT old_user_id, new_user_id
        FROM account_merges
        WHERE UNIXEPOCH(merged_ts) < ?
    """, (cutoff,)):

        old_node = ("user", old_id)
        new_node = ("user", new_id)

        if (
            old_node not in graph.parent
            or new_node not in graph.parent
        ):
            continue

        graph.union(old_node, new_node)
        merged_away.add(old_id)

    smallest_user = {}
    surviving_user = {}

    # Match A1's deterministic survivor policy, including
    # components where cycles leave no unmerged account.
    for node in graph.parent:
        id_type, any_id = node

        if id_type != "user":
            continue

        root = graph.find(node)

        smallest_user[root] = min(
            smallest_user.get(root, any_id),
            any_id
        )

        if any_id not in merged_away:
            surviving_user[root] = min(
                surviving_user.get(root, any_id),
                any_id
            )

    for node in graph.parent:
        root = graph.find(node)

        final_user = surviving_user.get(
            root,
            smallest_user.get(root)
        )

        yield node[0], node[1], final_user


def refresh_identity(con, cutoff):
    """Mark historical dates affected by changes in account resolution."""

    con.executemany("""
        INSERT INTO new_identity
        VALUES (?, ?, ?)
    """, identity_snapshot(con, cutoff))

    con.execute("""
        INSERT INTO changed_identity

        SELECT n.id_type, n.any_id
        FROM new_identity n

        LEFT JOIN pipeline_identity p
            ON p.id_type = n.id_type
            AND p.any_id = n.any_id

        WHERE p.any_id IS NULL
           OR p.final_user_id IS NOT n.final_user_id
    """)

    con.execute("""
        INSERT OR IGNORE INTO dirty_days

        SELECT DISTINCT e.local_day
        FROM changed_identity c

        JOIN pipeline_events e
            ON e.device_id = c.any_id

        WHERE c.id_type = 'device'
    """)

    con.execute("""
        INSERT OR IGNORE INTO dirty_days

        SELECT DISTINCT e.local_day
        FROM changed_identity c

        JOIN pipeline_events e
            ON e.raw_user_id = c.any_id

        WHERE c.id_type = 'user'
    """)

    con.execute("""
        INSERT OR REPLACE INTO pipeline_identity

        SELECT *
        FROM new_identity
    """)


def ingest_events(con, previous_cutoff, cutoff):
    """Ingest only newly arrived events, deduplicating identical records."""

    parameters = (previous_cutoff, cutoff)

    con.execute("""
        INSERT OR IGNORE INTO dirty_days

        SELECT DISTINCT
            DATE(
                client_ts,
                PRINTF('%+d minutes', tz_offset_min)
            )

        FROM events

        WHERE UNIXEPOCH(server_ts) >= ?
          AND UNIXEPOCH(server_ts) < ?
    """, parameters)

    before = con.total_changes

    # Exact duplicates share the same server timestamp, so they
    # enter the same arrival window even when event IDs differ.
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

        WITH deduplicated AS (
            SELECT
                MIN(event_id) AS event_id,
                device_id,
                user_id,
                event_type,
                video_id,
                client_ts,
                tz_offset_min,
                payload_json

            FROM events

            WHERE UNIXEPOCH(server_ts) >= ?
              AND UNIXEPOCH(server_ts) < ?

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
            event_id,
            device_id,
            user_id,
            event_type,
            video_id,
            UNIXEPOCH(client_ts),

            DATE(
                client_ts,
                PRINTF('%+d minutes', tz_offset_min)
            ),

            -- Both payload versions retain watch_ms.
            -- Optional new fields do not affect watch accounting.
            CASE
                WHEN event_type = 'video_view'
                THEN CAST(
                    JSON_EXTRACT(payload_json, '$.watch_ms')
                    AS INTEGER
                )
            END

        FROM deduplicated
    """, parameters)

    return con.total_changes - before


def resolve_day(con, local_day):
    """Refresh event identities for an affected local day."""

    con.execute("""
        UPDATE pipeline_events

        SET final_user_id = COALESCE(
            (
                SELECT i.final_user_id
                FROM pipeline_identity i

                WHERE i.id_type = 'device'
                  AND i.any_id = pipeline_events.device_id
            ),
            (
                SELECT i.final_user_id
                FROM pipeline_identity i

                WHERE i.id_type = 'user'
                  AND i.any_id = pipeline_events.raw_user_id
            )
        )

        WHERE local_day = ?
    """, (local_day,))


def refresh_bot_evidence(con, local_day):
    """Apply the same behavioural detection rule used in A2."""

    con.execute("""
        DELETE FROM pipeline_bot_days
        WHERE local_day = ?
    """, (local_day,))

    con.execute("""
        INSERT INTO pipeline_bot_days

        SELECT
            final_user_id,
            local_day

        FROM pipeline_events

        WHERE local_day = ?
          AND event_type = 'video_view'
          AND final_user_id IS NOT NULL

        GROUP BY final_user_id, local_day

        HAVING COUNT(*) >= 40

           AND COUNT(DISTINCT client_epoch) = COUNT(*)

           AND COUNT(watch_ms) = COUNT(*)

           AND MIN(watch_ms) = MAX(watch_ms)

           AND MAX(client_epoch) - MIN(client_epoch)
               <= 3 * (COUNT(*) - 1)
    """, (local_day,))


def refresh_bot_users(con):
    """Backfill historical activity when a user's bot status changes."""

    con.execute("""
        INSERT INTO new_bots

        SELECT final_user_id
        FROM pipeline_bot_days
        GROUP BY final_user_id
        HAVING COUNT(*) >= 2
    """)

    con.execute("""
        INSERT INTO changed_bots

        SELECT n.final_user_id
        FROM new_bots n

        LEFT JOIN pipeline_bots b
            ON b.final_user_id = n.final_user_id

        WHERE b.final_user_id IS NULL
    """)

    con.execute("""
        INSERT OR IGNORE INTO changed_bots

        SELECT b.final_user_id
        FROM pipeline_bots b

        LEFT JOIN new_bots n
            ON n.final_user_id = b.final_user_id

        WHERE n.final_user_id IS NULL
    """)

    con.execute("""
        INSERT OR IGNORE INTO dirty_days

        SELECT DISTINCT e.local_day
        FROM changed_bots b

        JOIN pipeline_events e
            ON e.final_user_id = b.final_user_id
    """)

    con.execute("DELETE FROM pipeline_bots")

    con.execute("""
        INSERT INTO pipeline_bots
        SELECT * FROM new_bots
    """)


def dirty_dates(con):
    return [
        row[0]
        for row in con.execute("""
            SELECT local_day
            FROM dirty_days
            ORDER BY local_day
        """)
    ]


def rebuild_day(con, local_day):
    """Atomically replace aggregates for one affected local day."""

    # Replacing a day's totals, rather than incrementing them,
    # prevents double counting when a job is retried or backfilled.
    con.execute("""
        DELETE FROM user_daily
        WHERE local_day = ?
    """, (local_day,))

    con.execute("""
        DELETE FROM creator_daily
        WHERE local_day = ?
    """, (local_day,))

    con.execute("""
        INSERT INTO user_daily

        WITH human_events AS (
            SELECT
                e.*,

                CASE
                    WHEN e.event_type = 'video_view'
                     AND v.video_id IS NOT NULL
                     AND (
                         v.deleted_ts IS NULL
                         OR UNIXEPOCH(v.deleted_ts) >= e.client_epoch
                     )
                    THEN MIN(e.watch_ms, 3 * v.duration_ms)
                END AS valid_watch_ms

            FROM pipeline_events e

            LEFT JOIN videos v
                ON v.video_id = e.video_id

            WHERE e.local_day = ?
              AND e.final_user_id IS NOT NULL

              AND NOT EXISTS (
                  SELECT 1
                  FROM pipeline_bots b

                  WHERE b.final_user_id = e.final_user_id
              )
        )

        SELECT
            local_day,
            final_user_id,
            COUNT(*),
            COUNT(valid_watch_ms),
            COALESCE(SUM(valid_watch_ms), 0)

        FROM human_events

        GROUP BY local_day, final_user_id
    """, (local_day,))

    con.execute("""
        INSERT INTO creator_daily

        WITH creator_totals AS (
            SELECT
                e.local_day,
                v.creator_id,
                COUNT(*) AS valid_views,

                COUNT(DISTINCT e.final_user_id)
                    AS distinct_viewers,

                SUM(
                    MIN(e.watch_ms, 3 * v.duration_ms)
                ) AS watch_ms

            FROM pipeline_events e

            JOIN videos v
                ON v.video_id = e.video_id

            WHERE e.local_day = ?
              AND e.event_type = 'video_view'
              AND e.watch_ms IS NOT NULL
              AND e.final_user_id IS NOT NULL

              AND (
                  v.deleted_ts IS NULL
                  OR UNIXEPOCH(v.deleted_ts) >= e.client_epoch
              )

              AND NOT EXISTS (
                  SELECT 1
                  FROM pipeline_bots b

                  WHERE b.final_user_id = e.final_user_id
              )

            GROUP BY e.local_day, v.creator_id
        )

        SELECT
            t.local_day,
            t.creator_id,
            t.valid_views,
            t.distinct_viewers,
            t.watch_ms,

            t.watch_ms
                * c.payout_rate_usd_per_1k_min
                / 60000000.0

        FROM creator_totals t

        JOIN creators c
            ON c.creator_id = t.creator_id
    """, (local_day,))


def run_day(day, db_path=DB, *, ingest=ingest_events):
    """Process arrivals through the end of a UTC processing day.

    The arrival checkpoint is an exclusive UTC server-time boundary.
    Events are grouped by their own local calendar days, not the
    processing date.

    The event-time watermark is the arrival checkpoint minus 96 hours.
    Local days are provisionally complete once their entire UTC span
    lies behind that watermark.

    New arrivals mark their local dates dirty. Account links, merges
    and bot classification changes can reopen older dates, even
    after the event-time watermark passes.

    Only affected daily aggregates are replaced. Staged event history
    is retained on disk to support retrospective identity corrections.

    All updates and the checkpoint commit in one transaction.
    Repeating a processing date cannot increment existing totals.

    Assumes immutable source events, with server_ts representing
    their arrival time. Process dates must not move backwards.
    """

    day = date.fromisoformat(str(day))

    cutoff = int(
        datetime.combine(
            day + timedelta(days=1),
            datetime.min.time(),
            tzinfo=timezone.utc
        ).timestamp()
    )

    started = perf_counter()

    with sqlite3.connect(db_path, timeout=30) as con:

        con.execute("PRAGMA temp_store = FILE")

        con.executescript(PIPELINE_SCHEMA)
        con.executescript(TEMP_SCHEMA)

        con.execute("BEGIN IMMEDIATE")

        state = con.execute("""
            SELECT value
            FROM pipeline_state
            WHERE name = 'arrival_checkpoint'
        """).fetchone()

        previous_cutoff = (
            state[0] if state else -62135596800
        )

        if cutoff < previous_cutoff:
            raise ValueError(
                "Processing date cannot move backwards"
            )

        new_events = ingest(
            con,
            previous_cutoff,
            cutoff
        )

        refresh_identity(con, cutoff)

        for local_day in dirty_dates(con):
            resolve_day(con, local_day)
            refresh_bot_evidence(con, local_day)

        refresh_bot_users(con)

        affected_days = dirty_dates(con)

        for local_day in affected_days:
            rebuild_day(con, local_day)

        con.execute("""
            INSERT OR REPLACE INTO pipeline_state
            VALUES ('arrival_checkpoint', ?)
        """, (cutoff,))

    elapsed = perf_counter() - started

    watermark = datetime.fromtimestamp(
        cutoff - 96 * 3600,
        tz=timezone.utc
    )

    result = {
        "processing_date": str(day),
        "new_events": new_events,
        "affected_days": affected_days,
        "watermark_utc": watermark.isoformat(),
        "elapsed_seconds": elapsed
    }

    print(f"\nProcessing date: {day}")
    print("New deduplicated events:", new_events)
    print("Affected local days:", affected_days)
    print("Event watermark:", watermark.isoformat())
    print(f"Runtime: {elapsed:.4f}s")

    return result


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("date")

    parser.add_argument(
        "--db",
        default=str(DB)
    )

    args = parser.parse_args()

    run_day(args.date, args.db)


if __name__ == "__main__":
    main()