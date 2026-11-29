"""run_sql.py: execute a SQL file against the Clipstream database and measure runtime.

Usage: python src/run_sql.py sql/a1_identity_resolution.sql
"""
import sqlite3
import sys
import time
from pathlib import Path

DB = "data/clipstream.db"
LIMIT_SECONDS = 15  # Part A performance requirement


def main():
    if len(sys.argv) != 2:
        sys.exit("Usage: python src/run_sql.py <sql_file>")

    path = sys.argv[1]
    sql = Path(path).read_text(encoding="utf-8")
    con = sqlite3.connect(DB)

    try:
        start = time.perf_counter()
        con.executescript(sql)
        con.commit()
        seconds = time.perf_counter() - start
    finally:
        con.close()

    print(f"{path}: {seconds:.4f}s",
          "OK" if seconds < LIMIT_SECONDS else "TOO SLOW")


if __name__ == "__main__":
    main()