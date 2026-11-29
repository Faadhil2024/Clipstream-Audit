"""generate_data.py: builds data/clipstream.db, the synthetic Clipstream database.

Run from the project root:  python src/generate_data.py
Same SEED gives the same database every time, so `make all` reproduces every number.

This file holds DATASET settings only. Business rules (session timeout, local-day mode,
bot exclusion) belong in src/rules.py, so a rule change never needs a regenerate.
"""
import pathlib
import random
import sqlite3
from datetime import datetime, timedelta

# Reproducible dataset configuration
SEED = 42
N_USERS = 2000                 # retune once events exist, so total events is about 1.1M
START = datetime(2026, 3, 1)   # My choice, not from the assignment (goes in ASSUMPTIONS.md)
DAYS = 28
COUNTRIES = {"MY": 0.30, "ID": 0.25, "BR": 0.20, "UK": 0.15, "US": 0.10}  # My choice too
PLATFORMS = ["ios", "android"]
DB = pathlib.Path("data/clipstream.db")


def make_users(rng):
    """One clean row per user. Messy timestamps and orphans get added in later steps."""
    countries = rng.choices(list(COUNTRIES), weights=COUNTRIES.values(), k=N_USERS)
    # Signup times start 30 days before the window so some users are old (retention needs history).
    #  Sort signup dates from oldest to newest before assigning user IDs.Ensures users are referred only by existing accounts.
    signup_dates = sorted(
        START - timedelta(days=30) + timedelta(seconds=rng.randrange((DAYS + 30) * 86400))
        for _ in range(N_USERS)
    )
    rows = []
    for uid, (country, signup) in enumerate(zip(countries, signup_dates), start=1):
        # 10% of users were referred, always by an earlier id, so always by an earlier signup
        referred_by = rng.randrange(1, uid) if uid > 1 and rng.random() < 0.10 else None
        rows.append((uid, signup.strftime("%Y-%m-%d %H:%M:%S"), country, rng.choice(PLATFORMS), referred_by))
    return rows


def main():
    rng = random.Random(SEED)
    DB.parent.mkdir(exist_ok=True)
    DB.unlink(missing_ok=True)  # Rebuild the generated database from scratch.
    con = sqlite3.connect(DB)
    con.executescript(pathlib.Path("src/schema.sql").read_text(encoding="utf-8"))
    con.executemany(
        """INSERT INTO users (user_id, signup_ts, country, signup_platform, referred_by)
           VALUES (?, ?, ?, ?, ?)""",
        make_users(rng),
    )
    con.commit()
    con.close()


if __name__ == "__main__":
    main()