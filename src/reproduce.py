"""Reproduce the Clipstream assessment from a clean repository checkout."""

import csv
import os
import sqlite3
import subprocess
import sys
import re
import xml.etree.ElementTree as ET

from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from src.pipeline import run_day


DB = Path("data/clipstream.db")
OUTPUT = Path("outputs")

SQL_FILES = [
    "a1_identity_resolution.sql",
    "a2_daily_active_users.sql",
    "a3_retention.sql",
    "a4_sessionization.sql",
    "a5_activity_streaks.sql",
    "a6_creator_payouts.sql",
    "a7_net_revenue.sql"
]

RESULT_TABLES = [
    "identity_map",
    "bot_evidence",
    "bot_users",
    "a2_dau",
    "a3_retention",
    "a4_sessionization",
    "a5_activity_streaks",
    "user_longest_streaks",
    "a6_creator_payouts",
    "creator_weekly",
    "week3_payout_summary",
    "payout_affected_rows",
    "a7_net_revenue",
    "a7_revenue_control",
    "user_daily",
    "creator_daily"
]


def run_step(name, *args, env=None, expected_code=0):
    """Execute a project command and retain its output as evidence."""

    print(f"\n{'=' * 60}", flush=True)
    print(name, flush=True)
    print("=" * 60, flush=True)

    log_path = OUTPUT / f"{name}.txt"

    environment = os.environ.copy()

    if env:
        environment.update(env)

    environment["PYTHONIOENCODING"] = "utf-8"

    command = [sys.executable, *args]

    with log_path.open("w", encoding="utf-8") as log:

        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment
        )

        for line in process.stdout:
            print(line, end="", flush=True)
            log.write(line)

        exit_code = process.wait()

    if exit_code != expected_code:
        raise RuntimeError(
            f"{name} returned {exit_code}; "
            f"expected {expected_code}. See {log_path}"
        )

    return log_path.read_text(encoding="utf-8")


def check_clean_checkout():
    """Protect existing analytical databases from accidental replacement."""

    generated_files = [
        DB,
        Path("data/clipstream_stream.db"),
        Path("data/clipstream_bench_1x.db"),
        Path("data/clipstream_bench_20x.db")
    ]

    existing = [
        str(path)
        for path in generated_files
        if path.exists()
    ]

    if existing:
        raise FileExistsError(
            "Reproduction requires a clean checkout. "
            "Existing databases will not be overwritten: "
            + ", ".join(existing)
        )


def replay_daily():
    """Run C1 through the observation period and late-arrival window."""

    day = date(2026, 3, 1)
    end = date(2026, 4, 3)

    while day <= end:
        run_day(day)
        day += timedelta(days=1)


def verify_results():
    """Check independent identity and aggregate reconciliations."""

    with closing(sqlite3.connect(DB)) as con:

        sql_rows = set(con.execute("""
            SELECT any_id, id_type, final_user_id
            FROM identity_map
        """))

        with open(
            "data/identity_reference.csv",
            encoding="utf-8-sig"
        ) as file:

            reference_rows = {
                (
                    int(row["any_id"]),
                    row["id_type"],
                    int(row["final_user_id"])
                    if row["final_user_id"].strip().lower()
                    not in ("", "none", "null")
                    else None
                )
                for row in csv.DictReader(file)
            }

        identity_match = sql_rows == reference_rows

        print("SQL identity rows:", len(sql_rows))
        print("Python identity rows:", len(reference_rows))
        print("Exact identity parity:", identity_match)

        if not identity_match:
            raise AssertionError("Identity reference mismatch")

        checks = {
            "Event counts match": """
                SELECT
                    (SELECT COUNT(*) FROM prepared_events)
                    =
                    (SELECT COUNT(*) FROM pipeline_events)
            """,

            "Bot classifications match": """
                SELECT NOT EXISTS (
                    SELECT final_user_id FROM bot_users
                    EXCEPT
                    SELECT final_user_id FROM pipeline_bots
                )
                AND NOT EXISTS (
                    SELECT final_user_id FROM pipeline_bots
                    EXCEPT
                    SELECT final_user_id FROM bot_users
                )
            """,

            "Incremental identity matches": """
                SELECT NOT EXISTS (
                    SELECT id_type, any_id, final_user_id
                    FROM identity_map
                    EXCEPT
                    SELECT id_type, any_id, final_user_id
                    FROM pipeline_identity
                )
                AND NOT EXISTS (
                    SELECT id_type, any_id, final_user_id
                    FROM pipeline_identity
                    EXCEPT
                    SELECT id_type, any_id, final_user_id
                    FROM identity_map
                )
            """,

            "Daily active users match": """
                SELECT NOT EXISTS (
                    SELECT local_day, dau
                    FROM a2_dau
                    EXCEPT
                    SELECT local_day, COUNT(*)
                    FROM user_daily
                    GROUP BY local_day
                )
                AND NOT EXISTS (
                    SELECT local_day, COUNT(*)
                    FROM user_daily
                    GROUP BY local_day
                    EXCEPT
                    SELECT local_day, dau
                    FROM a2_dau
                )
            """,

            "Week 3 payout matches": """
                SELECT ABS(
                    (
                        SELECT SUM(payout_usd)
                        FROM creator_weekly
                        WHERE week = 3
                    )
                    -
                    (
                        SELECT SUM(payout_usd)
                        FROM creator_daily
                        WHERE local_day BETWEEN
                            '2026-03-15' AND '2026-03-21'
                    )
                ) < 0.000001
            """,

            "Revenue reconciles": """
                SELECT reconciled
                FROM a7_revenue_control
            """,

            "No missing FX rates": """
                SELECT COUNT(*) = 0
                FROM revenue_entries
                WHERE usd_rate IS NULL
            """
        }

        for label, sql in checks.items():

            passed = bool(
                con.execute(sql).fetchone()[0]
            )

            print(f"{label}: {passed}")

            if not passed:
                raise AssertionError(label)

        print("\nAll reconciliation checks passed.")


def export_results():
    """Export actual query results rather than only SQL execution times."""

    with closing(sqlite3.connect(DB)) as con:

        for table in RESULT_TABLES:

            cursor = con.execute(
                f'SELECT * FROM "{table}"'
            )

            path = OUTPUT / f"{table}.csv"

            with path.open(
                "w",
                newline="",
                encoding="utf-8"
            ) as file:

                writer = csv.writer(file)

                writer.writerow([
                    column[0]
                    for column in cursor.description
                ])

                writer.writerows(cursor)

            print(f"Exported {path}")


def export_assumption_evidence():
    """Re-execute the SQL evidence documented in ASSUMPTIONS.md."""

    document = Path(
        "ASSUMPTIONS.md"
    ).read_text(encoding="utf-8")

    blocks = re.findall(
        r"```sql\s*\n(.*?)```",
        document,
        flags=re.DOTALL
    )

    path = OUTPUT / "assumption_evidence.txt"

    # Evidence queries are read-only so documentation cannot
    # accidentally modify the analytical database.
    uri = DB.resolve().as_uri() + "?mode=ro"

    with closing(sqlite3.connect(uri, uri=True)) as con:

        with path.open("w", encoding="utf-8") as file:

            for index, block in enumerate(blocks, 1):

                for statement in block.split(";"):

                    statement = statement.strip()

                    if not statement:
                        continue

                    cursor = con.execute(statement)

                    file.write(f"\nEvidence block {index}\n")
                    file.write(statement + "\n")

                    if cursor.description:

                        columns = [
                            column[0]
                            for column in cursor.description
                        ]

                        file.write(str(columns) + "\n")

                        for row in cursor:
                            file.write(str(row) + "\n")

    print(f"Exported assumption evidence to {path}")


def verify_naive_tests():
    """Confirm expected naive failures are assertions, not crashes."""

    report = OUTPUT / "naive_tests.xml"

    run_step(
        "c4_naive_tests",
        "-m", "pytest",
        "tests/test_pipeline.py",
        "-k", "data_problem",
        "-v",
        f"--junitxml={report}",
        env={"CLIPSTREAM_NAIVE": "1"},
        expected_code=1
    )

    root = ET.parse(report).getroot()

    cases = root.findall(".//testcase")
    failures = root.findall(".//failure")
    errors = root.findall(".//error")

    if (
        len(cases) != 8
        or len(failures) != 8
        or errors
    ):
        raise AssertionError(
            "Naive implementation did not produce "
            "the expected eight test failures"
        )

    for failure in failures:

        details = (
            failure.get("message", "")
            + (failure.text or "")
        )

        if "AssertionError" not in details:
            raise AssertionError(
                "Naive test failed for an unexpected reason"
            )

    print("All eight expected naive assertion failures verified.")


def run_benchmark(scale):
    """Record benchmark measurements and remove disposable databases."""

    output = run_step(
        f"c2_benchmark_{scale}x",
        "bench.py",
        "--scale",
        str(scale)
    )

    if "Overall benchmark passed: True" not in output:
        raise AssertionError(
            f"The {scale}x benchmark did not pass"
        )

    # The measured results remain in outputs. Keeping the
    # multi-gigabyte benchmark database is unnecessary.
    benchmark_db = Path(
        f"data/clipstream_bench_{scale}x.db"
    )

    benchmark_db.unlink()


def main():

    check_clean_checkout()

    Path("data").mkdir(exist_ok=True)
    OUTPUT.mkdir(exist_ok=True)

    os.environ.pop("CLIPSTREAM_NAIVE", None)

    run_step(
        "dataset_generation",
        "src/generate_data.py"
    )

    run_step(
        "identity_reference",
        "src/identity_reference.py"
    )

    # Later SQL tasks depend on tables produced by earlier tasks.
    for filename in SQL_FILES:

        run_step(
            Path(filename).stem,
            "src/run_sql.py",
            f"sql/{filename}"
        )

    run_step(
        "part_b_experiment",
        "src/experiment.py"
    )

    run_step(
        "c1_incremental_pipeline",
        "-m", "src.reproduce",
        "--daily"
    )

    run_step(
        "c1_reconciliation",
        "-m", "src.reproduce",
        "--verify"
    )

    run_benchmark(1)
    run_benchmark(20)

    run_step(
        "c3_streaming",
        "-m", "src.streaming"
    )

    run_step(
        "c4_c5_corrected_tests",
        "-m", "pytest",
        "tests/test_pipeline.py",
        "-v"
    )

    verify_naive_tests()

    export_results()
    export_assumption_evidence()

    print("\n" + "=" * 60)
    print("REPRODUCTION COMPLETED SUCCESSFULLY")
    print(f"Results and evidence saved to {OUTPUT}/")
    print("=" * 60)


if __name__ == "__main__":

    if "--daily" in sys.argv:
        replay_daily()

    elif "--verify" in sys.argv:
        verify_results()

    else:
        main()