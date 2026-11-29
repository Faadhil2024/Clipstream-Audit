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
FMT = "%Y-%m-%d %H:%M:%S"
END = START + timedelta(days=DAYS)
DEVICES_PER_USER = {1: 70, 2: 25, 3: 5}  # weights: most users have one phone
LINK_SOURCES = ["login", "sso"]  # "merge" links arrive with account_merges in the next step
OS = {"ios": ("iOS", ["17.4", "18.0", "18.2"]), "android": ("Android", ["12", "13", "14"])}


def make_users(rng):
    """One clean row per user. Messy timestamps and orphans get added in later steps."""
    countries = rng.choices(list(COUNTRIES), weights=COUNTRIES.values(), k=N_USERS)
    # Signup times start 30 days before the window so some users are old (retention needs history).
    # Sort signup times before assigning IDs so referrals cannot point to future accounts.
    signup_dates = sorted(
        START - timedelta(days=30) + timedelta(seconds=rng.randrange((DAYS + 30) * 86400))
        for _ in range(N_USERS)
    )
    rows = []
    for uid, (country, signup) in enumerate(zip(countries, signup_dates), start=1):
        # 10% of users were referred, always by an earlier id, so always by an earlier signup
        referred_by = rng.randrange(1, uid) if uid > 1 and rng.random() < 0.10 else None
        rows.append((uid, signup.strftime(FMT), country, rng.choice(PLATFORMS), referred_by))
    return rows


def make_devices(rng, users):
    """Return (devices, device_links). Clean baseline: each device belongs to exactly one user.
    Shared devices, orphan devices and cycles are added in later steps."""
    devices, links = [], []
    device_id = 0
    for uid, signup, _country, platform, _referred_by in users:
        signup_dt = datetime.strptime(signup, FMT)
        os_name, versions = OS[platform]
        n_devices = rng.choices(list(DEVICES_PER_USER), weights=DEVICES_PER_USER.values())[0]

        seen_dates = []
        for n in range(n_devices):
            if n == 0:
                # The first device appears within an hour of signup, but never after the window closes.
                max_seconds = min(3600, int((END - signup_dt).total_seconds()))
                seen = signup_dt + timedelta(seconds=rng.randrange(max_seconds))
            else:
                seen = signup_dt + timedelta(days=n * rng.randint(1, 10), seconds=rng.randrange(3600))
                if seen >= END:
                    continue  # An extra device that would appear after the window is dropped, not clamped.
            seen_dates.append(seen)

        for seen in sorted(seen_dates):
            device_id += 1
            # A delayed login means events before it have no user_id (rule R2).
            # Links may land after the window closes; ASSUMPTIONS.md must say so.
            linked = seen + timedelta(minutes=rng.randint(1, 2880))
            # devices.user_id is a partial snapshot on purpose: the full truth is in device_links.
            owner = uid if rng.random() < 0.70 else None
            devices.append((device_id, owner, seen.strftime(FMT), os_name, rng.choice(versions)))
            links.append((device_id, uid, linked.strftime(FMT), rng.choice(LINK_SOURCES)))
    return devices, links


def main():
    rng = random.Random(SEED)
    DB.parent.mkdir(exist_ok=True)
    DB.unlink(missing_ok=True)  # Rebuild the generated database from scratch.
    con = sqlite3.connect(DB)
    con.executescript(pathlib.Path("src/schema.sql").read_text(encoding="utf-8"))
    users = make_users(rng)
    devices, links = make_devices(rng, users)
    con.executemany(
        """INSERT INTO users (user_id, signup_ts, country, signup_platform, referred_by)
           VALUES (?, ?, ?, ?, ?)""",
        users,
    )
    con.executemany(
        """INSERT INTO devices (device_id, user_id, first_seen_ts, os, os_version)
           VALUES (?, ?, ?, ?, ?)""",
        devices,
    )
    con.executemany(
        """INSERT INTO device_links (device_id, user_id, linked_ts, source)
           VALUES (?, ?, ?, ?)""",
        links,
    )
    con.commit()
    con.close()


if __name__ == "__main__":
    main()