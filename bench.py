"""Benchmark the incremental pipeline on a scaled synthetic dataset."""

import argparse
import shutil
import sqlite3
import subprocess
import sys

from pathlib import Path
from time import perf_counter


SOURCE = Path("data/clipstream.db")

RAW_TABLES = [
    "users",
    "devices",
    "device_links",
    "account_merges",
    "creators",
    "videos",
    "events",
    "experiments",
    "purchases",
    "fx_rates",
    "schema_log"
]

# Reference data should remain unique rather than being duplicated.
SHARED_TABLES = {
    "fx_rates",
    "schema_log"
}

ID_DOMAINS = {
    "user_id": "user",
    "referred_by": "user",
    "old_user_id": "user",
    "new_user_id": "user",
    "device_id": "device",
    "video_id": "video",
    "creator_id": "creator",
    "event_id": "event",
    "row_id": "purchase"
}

DOMAIN_SOURCES = {
    "user": ("users", "user_id"),
    "device": ("devices", "device_id"),
    "video": ("videos", "video_id"),
    "creator": ("creators", "creator_id"),
    "event": ("events", "event_id"),
    "purchase": ("purchases", "row_id")
}


def get_id_strides(con):
    """Reserve non-overlapping ID ranges for each dataset copy."""

    strides = {}

    for domain, (table, column) in DOMAIN_SOURCES.items():

        maximum = con.execute(
            f"SELECT MAX({column}) FROM original.{table}"
        ).fetchone()[0]

        strides[domain] = (maximum or 0) + 1

    return strides


def copy_table(con, table, copy_number, strides):
    """Copy a table while preserving relationships between entities."""

    columns = [
        row[1]
        for row in con.execute(
            f"PRAGMA original.table_info({table})"
        )
    ]

    expressions = []

    for column in columns:

        quoted = f'"{column}"'

        if copy_number == 0:
            expression = quoted

        elif column in ID_DOMAINS:
            domain = ID_DOMAINS[column]

            offset = copy_number * strides[domain]

            expression = f"{quoted} + {offset}"

        elif column in {
            "session_id",
            "order_id",
            "ref_order_id"
        }:
            # Preserve duplicate-session relationships and references
            # between payments and their corresponding reversals.
            expression = (
                f"CASE WHEN {quoted} IS NULL THEN NULL "
                f"ELSE 'b{copy_number}:' || {quoted} END"
            )

        else:
            expression = quoted

        expressions.append(expression)

    column_sql = ", ".join(
        f'"{column}"' for column in columns
    )

    select_sql = ", ".join(expressions)

    con.execute(f"""
        INSERT INTO main.{table} ({column_sql})

        SELECT {select_sql}
        FROM original.{table}
    """)


def build_scaled_database(source, target, scale):
    """Create independent copies of raw entities and their event histories."""

    if target.exists():
        raise FileExistsError(
            f"{target} already exists. Use --reuse to benchmark it again."
        )

    started = perf_counter()

    con = sqlite3.connect(target, timeout=60, uri=True)

    try:
        # These settings apply only to the disposable scale database
        # during construction, not to the transactional daily job.
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.execute("PRAGMA temp_store = FILE")

        source_uri = source.resolve().as_uri() + "?mode=ro"

        con.execute(
            "ATTACH DATABASE ? AS original",
            (source_uri,)
        )

        for table in RAW_TABLES:

            schema = con.execute("""
                SELECT sql
                FROM original.sqlite_master
                WHERE type = 'table'
                  AND name = ?
            """, (table,)).fetchone()

            if schema is None:
                raise ValueError(
                    f"Missing source table: {table}"
                )

            con.execute(schema[0])

        strides = get_id_strides(con)

        print("\nBuilding scaled database...", flush=True)

        for copy_number in range(scale):

            for table in RAW_TABLES:

                if (
                    copy_number > 0
                    and table in SHARED_TABLES
                ):
                    continue

                copy_table(
                    con,
                    table,
                    copy_number,
                    strides
                )

            con.commit()

            print(
                f"Completed copy {copy_number + 1}/{scale}",
                flush=True
            )

        build_seconds = perf_counter() - started

        index_started = perf_counter()

        print(
            "\nBuilding arrival-time index...",
            flush=True
        )

        # Build the raw ingestion index before timing the daily job.
        # Index construction is a separate infrastructure setup cost.
        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_pipeline_arrival
            ON events(UNIXEPOCH(server_ts))
        """)

        con.commit()

        index_seconds = perf_counter() - index_started

        con.execute("DETACH DATABASE original")
        con.execute("PRAGMA journal_mode = DELETE")

    finally:
        con.close()

    print(
        f"Dataset construction: {build_seconds:.4f}s"
    )

    print(
        f"Index construction: {index_seconds:.4f}s"
    )

    return build_seconds, index_seconds


def reset_pipeline(target):
    """Remove derived benchmark state without touching raw records."""

    with sqlite3.connect(target) as con:

        tables = con.execute("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
        """).fetchall()

        for (table,) in tables:

            if (
                table.startswith("pipeline_")
                or table in {"user_daily", "creator_daily"}
            ):
                con.execute(
                    f'DROP TABLE "{table}"'
                )


def verify_scale(source, target, scale):

    with sqlite3.connect(source) as original:
        original_count = original.execute("""
            SELECT COUNT(*) FROM events
        """).fetchone()[0]

    with sqlite3.connect(target) as scaled:

        scaled_count = scaled.execute("""
            SELECT COUNT(*) FROM events
        """).fetchone()[0]

        users = scaled.execute("""
            SELECT COUNT(*) FROM users
        """).fetchone()[0]

        devices = scaled.execute("""
            SELECT COUNT(*) FROM devices
        """).fetchone()[0]

        missing_devices = scaled.execute("""
            SELECT COUNT(*)
            FROM events e

            LEFT JOIN devices d
                ON d.device_id = e.device_id

            WHERE d.device_id IS NULL
        """).fetchone()[0]

    expected = original_count * scale

    print("\n=== Dataset verification ===")

    print(f"Original events: {original_count:,}")
    print(f"Scaled events: {scaled_count:,}")
    print(f"Expected events: {expected:,}")
    print(f"Users: {users:,}")
    print(f"Devices: {devices:,}")
    print(f"Missing device references: {missing_devices}")

    if scaled_count != expected:
        raise ValueError("Incorrect event scale")

    if missing_devices != 0:
        raise ValueError("Broken device relationships")


def benchmark_day(target):
    """Measure a daily processing run in a fresh Python process."""

    worker = """
import sys
import psutil

from src.pipeline import run_day

result = run_day(
    "2026-03-01",
    sys.argv[1]
)

if sys.platform == "win32":
    peak_bytes = psutil.Process().memory_info().peak_wset

else:
    import resource

    peak = resource.getrusage(
        resource.RUSAGE_SELF
    ).ru_maxrss

    peak_bytes = (
        peak if sys.platform == "darwin"
        else peak * 1024
    )

elapsed = result["elapsed_seconds"]
peak_mb = peak_bytes / 1_000_000

runtime_pass = elapsed < 90
memory_pass = peak_bytes < 1_500_000_000

print("\\n=== C2: Benchmark results ===")

print(f"Processing time: {elapsed:.4f}s")
print(f"Peak process memory: {peak_mb:.2f} MB")

print("Runtime requirement passed:", runtime_pass)
print("Memory requirement passed:", memory_pass)

print(
    "Overall benchmark passed:",
    runtime_pass and memory_pass
)
"""

    subprocess.run(
        [
            sys.executable,
            "-c",
            worker,
            str(target)
        ],
        check=True
    )


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--scale",
        type=int,
        default=20
    )

    parser.add_argument(
        "--reuse",
        action="store_true"
    )

    args = parser.parse_args()

    if args.scale < 1:
        raise ValueError("Scale must be at least 1")

    if not SOURCE.exists():
        raise FileNotFoundError(SOURCE)

    target = Path(
        f"data/clipstream_bench_{args.scale}x.db"
    )

    free_bytes = shutil.disk_usage(
        target.parent
    ).free

    print(f"Scale factor: {args.scale}x")
    print(f"Benchmark database: {target}")
    print(f"Free disk space: {free_bytes / 1e9:.2f} GB")

    if args.reuse:

        if not target.exists():
            raise FileNotFoundError(target)

        print("Reusing existing scaled dataset.")

        reset_pipeline(target)

    else:

        build_scaled_database(
            SOURCE,
            target,
            args.scale
        )

    verify_scale(
        SOURCE,
        target,
        args.scale
    )

    print(
        f"Database size: "
        f"{target.stat().st_size / 1e9:.3f} GB"
    )

    print("\nStarting daily benchmark...", flush=True)

    benchmark_day(target)


if __name__ == "__main__":
    main()