"""generate_data.py: builds data/clipstream.db, the synthetic Clipstream database.

Run from the project root:  python src/generate_data.py
Same SEED gives the same database every time, so `make all` reproduces every number.

This file holds DATASET settings only. Business rules (session timeout, local-day mode,
bot exclusion) belong in src/rules.py, so a rule change never needs a regenerate.
"""
import pathlib
import json
from bisect import bisect_right
import random
import sqlite3
from datetime import datetime, timedelta, timezone

# Reproducible dataset configuration
SEED = 42
N_USERS = 8000                 # tuned so the clean baseline is about 850k events; noise and extra event types bring it to about 1.1M
START = datetime(2026, 3, 1)   # My choice, not from the assignment (goes in ASSUMPTIONS.md)
DAYS = 28
COUNTRIES = {"MY": 0.30, "ID": 0.25, "BR": 0.20, "UK": 0.15, "US": 0.10}  # My choice too
PLATFORMS = ["ios", "android"]
DB = pathlib.Path("data/clipstream.db")
FMT = "%Y-%m-%d %H:%M:%S"
END = START + timedelta(days=DAYS)
DEVICES_PER_USER = {1: 70, 2: 25, 3: 5}  # weights: most users have one phone
LINK_SOURCES = ["login", "sso"]  # "merge" links are added later by make_merge_links
OS = {"ios": ("iOS", ["17.4", "18.0", "18.2"]), "android": ("Android", ["12", "13", "14"])}
MERGES = {"pairs": 60, "chains": 10, "two_cycles": 4, "three_cycles": 2}  # how many of each shape
SHARED_DEVICES = 15  # pairs of unmerged accounts that log in on the same phone
N_CREATORS = 100
VIDEOS_PER_CREATOR = (5, 25)  # min and max, inclusive
TIER_RATES = {"bronze": 0.80, "silver": 1.20, "gold": 2.00}  # payout_rate_usd_per_1k_min, our choice
TZ_OFFSET_MIN = {"MY": 480, "ID": 420, "BR": -180, "UK": 0, "US": -300}  # fixed for now; travel and DST noise comes later
APP_VERSION = "3.2.0"
SESSION_HOURS = [8, 11, 14, 17, 20]  # local start hours, 3 h apart so clean sessions never merge under R3
P_COMPLETE = 0.08    # share of views that are full watches (and so get a video_complete)
P_LIKE = 0.04        # per view
P_SHARE = 0.008      # per view
P_GIFT = 0.002       # per view
P_BACKGROUND = 0.40  # share of sessions that end with app_background before app_close
N_BOTS = 80
BOT_ACTIVE_DAYS = 12   # days on which a bot runs a session
BOT_VIEWS = 60         # views per bot session
BOT_GAP_SECONDS = 2    # a bot starts each view exactly this long after the last
BOT_WATCH_MS = 1500    # one fixed watch time, always below a video's duration
EXPERIMENT_NAME = "feed_ranker_v2"
PRE_PERIOD_DAYS = 7
EXPERIMENT_START = START + timedelta(days=PRE_PERIOD_DAYS)
P_CLIENT_ASSIGNMENT = 0.20
P_ANDROID_CLIENT_TREATMENT = 0.75

# Treatment watch-time effect decreases as the novelty wears off.
TREATMENT_MULTIPLIERS = (1.18, 1.09, 1.03)

CURRENCIES = {
    "MY": "MYR",
    "ID": "IDR",
    "BR": "BRL",
    "UK": "GBP",
    "US": "USD"
}

# Synthetic exchange rates: USD received per unit of local currency.
BASE_FX_RATES = {
    "MYR": 0.23,
    "IDR": 0.000063,
    "BRL": 0.18,
    "GBP": 1.28,
    "USD": 1.00
}

PURCHASE_AMOUNTS = {
    "MYR": [5, 10, 20, 50, 100],
    "IDR": [15000, 30000, 50000, 100000, 200000],
    "BRL": [5, 10, 25, 50, 100],
    "GBP": [1, 3, 5, 10, 20],
    "USD": [1, 3, 5, 10, 25]
}

P_PURCHASER = 0.18
PURCHASES_PER_USER = (1, 4)
P_PAYMENT_FAILED = 0.05
P_REFUND = 0.06
P_CHARGEBACK = 0.02
FX_DAILY_VARIATION = 0.015

N_DELETED_VIDEOS = 8
P_EXCESSIVE_WATCH = 0.004
EXCESSIVE_WATCH_MULTIPLIER = 8
P_DUPLICATE_EVENTS = 0.05
P_LATE_EVENTS = 0.02
MAX_LATE_HOURS = 96

N_TRAVELLERS = 30
TRAVEL_START = START + timedelta(days=11)
TRAVEL_END = START + timedelta(days=18)
TRAVEL_OFFSET_MIN = -240

# Model US users using Eastern Time, including the March DST transition.
US_DST_START = datetime(2026, 3, 8, 7, 0, 0)

# New video_view payload fields are introduced halfway through the window.
SCHEMA_CHANGE = START + timedelta(days=14)
LEGACY_VERSIONS = ("3.0.0", "3.1.0")

# Finance's week 3 refers to the third week of the observation window.
WEEK3_START = START + timedelta(days=14)
WEEK3_END = START + timedelta(days=21)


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
            # devices.user_id is a partial ownership snapshot on purpose; identity resolution combines all sources.
            owner = uid if rng.random() < 0.70 else None
            devices.append((device_id, owner, seen.strftime(FMT), os_name, rng.choice(versions)))
            links.append((device_id, uid, linked.strftime(FMT), rng.choice(LINK_SOURCES)))
    return devices, links


def make_merges(rng, users):
    """Return account_merges rows as (old_user_id, new_user_id, merged_ts).
    Cycles are bad data on purpose: A1's recursive query has to terminate on them."""
    signup = {uid: datetime.strptime(ts, FMT) for uid, ts, *_ in users}
    ids = list(signup)
    needed = (MERGES["pairs"] * 2 + MERGES["chains"] * 3
              + MERGES["two_cycles"] * 2 + MERGES["three_cycles"] * 3)
    if needed > len(ids):
        raise ValueError("Not enough users to generate merge groups")
    rng.shuffle(ids)

    def take(k):
        """Pop k accounts; each account joins at most one group."""
        return [ids.pop() for _ in range(k)]

    rows = []

    def merge(old, new, after=START):
        # A merge happens after both accounts exist, and after the previous merge in a chain.
        lo = max(signup[old], signup[new], after)
        when = lo + timedelta(seconds=rng.randrange(int((END - lo).total_seconds())))
        rows.append((old, new, when.strftime(FMT)))
        return when

    for _ in range(MERGES["pairs"]):
        a, b = take(2)
        merge(a, b)
    for _ in range(MERGES["chains"]):
        a, b, c = take(3)
        merge(b, c, after=merge(a, b))  # a into b first, then b into c
    for _ in range(MERGES["two_cycles"]):
        a, b = take(2)
        merge(a, b)
        merge(b, a)
    for _ in range(MERGES["three_cycles"]):
        a, b, c = take(3)
        merge(a, b)
        merge(b, c)
        merge(c, a)
    return rows


def make_merge_links(links, merges):
    """Link devices of the old account to the destination account.
        Preserve historical links for retrospective identity resolution.
        Only original login and SSO links are copied to avoid propagating
        relationships repeatedly through chains and cycles.
    """
    devices_of = {}
    for device_id, uid, linked_ts, _source in links:
        devices_of.setdefault(uid, []).append((device_id, linked_ts))
    rows = []
    for old, new, merged_ts in merges:
        for device_id, linked_ts in devices_of.get(old, []):
            # Timestamps are fixed-width text, so max() compares them correctly.
            # The merge link can never be earlier than the login that created the device link.
            rows.append((device_id, new, max(merged_ts, linked_ts), "merge"))
    return rows


def make_creators_videos(rng, users):
    """Clean baseline: creators are ordinary users, videos are uploaded after the creator's signup
    and never deleted. Deleted videos and bad rates are added in later steps."""
    signup = {uid: datetime.strptime(ts, FMT) for uid, ts, *_ in users}
    # A creator needs room to upload before the window closes.
    eligible = sorted(uid for uid in signup if signup[uid] <= END - timedelta(days=2))

    if len(eligible) < N_CREATORS:
        raise ValueError("Not enough eligible users to generate creators")

    creators, videos = [], []
    video_id = 0
    for creator_id, uid in enumerate(rng.sample(eligible, N_CREATORS), start=1):
        tier = rng.choices(list(TIER_RATES), weights=[60, 30, 10])[0]
        creators.append((creator_id, uid, tier, TIER_RATES[tier]))
        room = int((END - timedelta(days=1) - signup[uid]).total_seconds())
        for _ in range(rng.randint(*VIDEOS_PER_CREATOR)):
            video_id += 1
            upload = signup[uid] + timedelta(seconds=rng.randrange(room))
            videos.append((video_id, creator_id, rng.randrange(8_000, 180_000), upload.strftime(FMT), None))
    return creators, videos


def make_experiments(users, merges, links):
    """Assign existing accounts to control or treatment.

    Most assignments are balanced. Android client assignments have
    a treatment imbalance to simulate a faulty assignment mechanism.
    Accounts with ambiguous identities are excluded from enrollment.
    """
    rng = random.Random(f"{SEED}-experiments")

    excluded = {
        u for old, new, _ in merges for u in (old, new)
    }

    device_users = {}

    for device_id, uid, _, _source in links:
        device_users.setdefault(device_id, set()).add(uid)

    for members in device_users.values():
        if len(members) > 1:
            excluded.update(members)

    rows = []

    for uid, signup_ts, country, platform, _referred_by in users:
        if uid in excluded:
            continue

        offset = timedelta(minutes=TZ_OFFSET_MIN[country])
        assigned = EXPERIMENT_START - offset

        # Only accounts that exist when the experiment begins are eligible.
        if datetime.strptime(signup_ts, FMT) >= assigned:
            continue

        source = (
            "client"
            if rng.random() < P_CLIENT_ASSIGNMENT
            else "server"
        )

        # Simulate an assignment bug affecting Android client enrollment.
        p_treatment = 0.50

        if source == "client" and platform == "android":
            p_treatment = P_ANDROID_CLIENT_TREATMENT

        variant = (
            "treatment"
            if rng.random() < p_treatment
            else "control"
        )

        rows.append((
            uid,
            EXPERIMENT_NAME,
            variant,
            assigned.strftime(FMT),
            source
        ))

    return rows


def make_events(users, devices, links, videos, experiments, skip=frozenset()):
    """Clean baseline events. Each session: app_open, 3-10 video_views, optional reactions,
    optional app_background, app_close. Late arrivals, bots, bad timestamps and duplicates
    are added in later steps.
    Uses its own random stream so changing event code never changes the tables built before it."""
    rng = random.Random(f"{SEED}-events")

    assignments = {
        uid: (variant, datetime.strptime(assigned_ts, FMT))
        for uid, _, variant, assigned_ts, _ in experiments
    }

    first_seen = {d[0]: datetime.strptime(d[2], FMT) for d in devices}
    # A user's own devices come from login/sso links only; merge links belong to the old account.
    own = {}
    for device_id, uid, linked_ts, source in links:
        if source != "merge":
            own.setdefault(uid, []).append((device_id, datetime.strptime(linked_ts, FMT), first_seen[device_id]))
    by_upload = sorted(videos, key=lambda v: v[3])  # only videos uploaded before a session can be watched
    upload_times = [v[3] for v in by_upload]

    rows = []
    for uid, signup_ts, country, *_ in users:

        if uid in skip:
            continue  # bots get their own generator

        mine = own.get(uid, [])
        offset = timedelta(minutes=TZ_OFFSET_MIN[country])
        signup = datetime.strptime(signup_ts, FMT)
        variant, assigned_dt = assignments.get(uid, (None, None))

        p_active = rng.betavariate(2, 3)  # each user has their own daily activity rate, mean 0.4

        for day in range(DAYS):  # local calendar days (rule R1)
            if rng.random() > p_active:
                continue

            n_sessions = rng.choices([1, 2, 3], weights=[60, 30, 10])[0]

            for hour in sorted(rng.sample(SESSION_HOURS, n_sessions)):
                start = START + timedelta(days=day, hours=hour, minutes=rng.randrange(31)) - offset  # UTC
                usable = [m for m in mine if m[2] <= start]  # devices already seen
                n_videos = bisect_right(upload_times, start.strftime(FMT))

                if start < signup or not usable or n_videos == 0:
                    continue

                device_id, linked_dt, _ = rng.choice(usable)
                session_id = f"s{rng.getrandbits(48):012x}"
                steps = [("app_open", start, None, None)]
                t = start

                for _ in range(rng.randint(3, 10)):
                    t += timedelta(seconds=rng.randint(1, 3))
                    video = by_upload[rng.randrange(n_videos)]
                    full = rng.random() < P_COMPLETE

                    # Clean: a partial watch is strictly below the duration, so "full" means video_complete.
                    watch_ms = video[2] if full else rng.randint(1000, video[2] - 1)

                    # Treatment increases watch time only after experiment assignment.
                    if (
                        not full
                        and variant == "treatment"
                        and assigned_dt is not None
                        and start >= assigned_dt
                    ):
                        experiment_day = day - PRE_PERIOD_DAYS
                        week = min(experiment_day // 7, 2)
                        multiplier = TREATMENT_MULTIPLIERS[week]

                        watch_ms = min(
                            int(watch_ms * multiplier),
                            video[2] - 1
                        )

                    payload = json.dumps({"watch_ms": watch_ms,
                                          "position_ms": rng.randint(0, video[2] - watch_ms),
                                          "autoplay": rng.random() < 0.6})

                    steps.append(("video_view", t, video[0], payload))
                    t += timedelta(milliseconds=watch_ms)

                    if full:
                        steps.append(("video_complete", t, video[0], None))

                    # Reactions come after the view ends.
                    for kind, p in (("like", P_LIKE), ("share", P_SHARE), ("gift", P_GIFT)):
                        if rng.random() < p:
                            t += timedelta(seconds=1)
                            steps.append((kind, t, video[0], None))

                if rng.random() < P_BACKGROUND:
                    t += timedelta(seconds=rng.randint(1, 3))
                    steps.append(("app_background", t, None, None))
                    t += timedelta(seconds=rng.randint(1, 3))

                steps.append(("app_close", t, None, None))

                for kind, at, video_id, payload in steps:
                    server = at + timedelta(seconds=rng.randint(0, 5))

                    # Events before the device's login have no user_id (rule R2).
                    rows.append((device_id, uid if at >= linked_dt else None, session_id, kind, video_id,
                                 at, server, TZ_OFFSET_MIN[country], APP_VERSION, payload))

    return rows


def pick_bots(users, merges, creators, links):
    """Choose N_BOTS ordinary accounts to act as bots: outside every merge group, not creators,
    not connected to other accounts through shared devices, and signed up before the window
    so they have time to generate activity."""
    rng = random.Random(f"{SEED}-bots")
    excluded = {u for old, new, _ in merges for u in (old, new)} | {c[1] for c in creators}

    device_users = {}
    for device_id, uid, _linked_ts, _source in links:
        device_users.setdefault(device_id, set()).add(uid)

    # Exclude shared-device accounts so bots remain independent final identities.
    for members in device_users.values():
        if len(members) > 1:
            excluded.update(members)

    # Established accounts only: their first device and some videos exist before the window starts.
    cutoff = START - timedelta(days=1)
    candidates = sorted(
        u[0] for u in users
        if u[0] not in excluded and datetime.strptime(u[1], FMT) < cutoff
    )

    if len(candidates) < N_BOTS:
        raise ValueError("Not enough accounts for bots")

    return set(rng.sample(candidates, N_BOTS))


def make_bot_events(users, devices, links, videos, bot_ids):
    """Bot sessions: machine-regular and heavy. Every view starts exactly BOT_GAP_SECONDS after the last,
    with one fixed watch time, always autoplay, no reactions, and start times at any hour of the day.
    Humans never behave like this, so rule R4 can be proved from behaviour, not from a label."""
    rng = random.Random(f"{SEED}-bot-events")
    first_seen = {d[0]: datetime.strptime(d[2], FMT) for d in devices}
    own = {}  # same rule as make_events: original login/sso links only

    for device_id, uid, linked_ts, source in links:
        if source != "merge" and uid in bot_ids:
            own.setdefault(uid, []).append((device_id, datetime.strptime(linked_ts, FMT), first_seen[device_id]))

    by_upload = sorted(videos, key=lambda v: v[3])
    upload_times = [v[3] for v in by_upload]

    rows = []
    for uid, signup_ts, country, *_ in users:
        if uid not in bot_ids:
            continue

        offset = timedelta(minutes=TZ_OFFSET_MIN[country])
        signup = datetime.strptime(signup_ts, FMT)

        for day in rng.sample(range(DAYS), BOT_ACTIVE_DAYS):
            start = START + timedelta(days=day, hours=rng.randrange(24), minutes=rng.randrange(60),
                                      seconds=rng.randrange(60)) - offset  # UTC, any local hour
            usable = [m for m in own.get(uid, []) if m[2] <= start]
            n_videos = bisect_right(upload_times, start.strftime(FMT))

            if start < signup or not usable or n_videos == 0:
                continue

            device_id, linked_dt, _ = usable[0]  # a bot always uses its first device
            session_id = f"s{rng.getrandbits(48):012x}"
            steps = [("app_open", start, None, None)]

            for i in range(1, BOT_VIEWS + 1):
                video = by_upload[rng.randrange(n_videos)]
                payload = json.dumps({"watch_ms": BOT_WATCH_MS, "position_ms": 0, "autoplay": True})
                steps.append(("video_view", start + timedelta(seconds=i * BOT_GAP_SECONDS), video[0], payload))

            steps.append(("app_close", start + timedelta(seconds=(BOT_VIEWS + 1) * BOT_GAP_SECONDS), None, None))

            for kind, at, video_id, payload in steps:
                server = at + timedelta(seconds=rng.randint(0, 5))
                rows.append((device_id, uid if at >= linked_dt else None, session_id, kind, video_id,
                             at, server, TZ_OFFSET_MIN[country], APP_VERSION, payload))

    return rows


def inject_event_noise(rows, videos, original_links, bot_ids):
    """Introduce controlled data-quality problems into the baseline events.

    Bot behaviour is kept unchanged so its detection can be validated separately.
    Noise is applied before event IDs are assigned, allowing duplicate records
    to receive different IDs while retaining their original event information.
    """
    rng = random.Random(f"{SEED}-event-noise")

    bot_devices = {
        device_id
        for device_id, uid, _, _source in original_links
        if uid in bot_ids
    }

    human_indices = [
        i for i, row in enumerate(rows)
        if row[0] not in bot_devices
    ]

    video_lookup = {v[0]: v for v in videos}

    # Deleted videos remain in the catalogue, but views after deletion are invalid.
    deletion_time = WEEK3_START + timedelta(hours=12)

    deletion_candidates = {
        rows[i][4]
        for i in human_indices
        if rows[i][3] == "video_view"
        and rows[i][5] > deletion_time
        and datetime.strptime(
            video_lookup[rows[i][4]][3], FMT
        ) < deletion_time
    }

    if len(deletion_candidates) < N_DELETED_VIDEOS:
        raise ValueError("Not enough eligible videos for deletion")

    deleted_ids = set(
        rng.sample(sorted(deletion_candidates), N_DELETED_VIDEOS)
    )

    videos = [
        (
            video_id,
            creator_id,
            duration,
            upload_ts,
            deletion_time.strftime(FMT)
            if video_id in deleted_ids else deleted_ts
        )
        for video_id, creator_id, duration, upload_ts, deleted_ts in videos
    ]

    # Concentrate excessive watch-time reports in week 3 to simulate
    # the payout discrepancy reported by Finance.
    excessive_candidates = []

    for i in human_indices:
        row = rows[i]

        if row[3] != "video_view":
            continue

        local_time = row[5] + timedelta(minutes=row[7])

        if not WEEK3_START <= local_time < WEEK3_END:
            continue

        # Keep excessive watch time separate from post-deletion views.
        if row[4] in deleted_ids and row[5] >= deletion_time:
            continue

        excessive_candidates.append(i)

    excessive_indices = rng.sample(
        excessive_candidates,
        int(len(excessive_candidates) * P_EXCESSIVE_WATCH)
    )

    for i in excessive_indices:
        row = list(rows[i])
        payload = json.loads(row[9])
        duration = video_lookup[row[4]][2]

        payload["watch_ms"] = (
            duration * EXCESSIVE_WATCH_MULTIPLIER
        )

        row[9] = json.dumps(payload)
        rows[i] = tuple(row)

    # Late events retain their original client time but reach the server later.
    # The delay is measured from client time and never exceeds 96 hours.
    late_indices = rng.sample(
        human_indices,
        int(len(human_indices) * P_LATE_EVENTS)
    )

    for i in late_indices:
        row = list(rows[i])

        row[6] = row[5] + timedelta(
            seconds=rng.randint(
                3600,
                MAX_LATE_HOURS * 3600
            )
        )

        rows[i] = tuple(row)

    # Duplicate records preserve all event fields. finalize_events assigns
    # separate event IDs, so deduplication cannot rely on event_id alone.
    duplicate_indices = rng.sample(
        human_indices,
        int(len(human_indices) * P_DUPLICATE_EVENTS)
    )

    rows.extend(rows[i] for i in duplicate_indices)

    # Ground truth is used only to validate detection, never by audit queries.
    issues = {
        "deleted_video_ids": sorted(deleted_ids),
        "excessive_watch_rows_planted": len(excessive_indices),
        "late_event_rows_planted": len(late_indices),
        "duplicate_event_rows_planted": len(duplicate_indices)
    }

    return rows, videos, issues

def apply_event_metadata(rows, users, original_links, experiments, purchases, bot_ids):
    """Introduce travel, daylight saving, app versions and payload schema changes.

    Metadata changes are deterministic for each event, so duplicate records
    remain identical apart from their eventual event IDs.
    """
    rng = random.Random(f"{SEED}-event-metadata")

    countries = {uid: country for uid, _, country, *_ in users}

    device_owner = {
        device_id: uid
        for device_id, uid, _, _source in original_links
    }

    purchasers = {row[2] for row in purchases}
    enrolled = {row[0] for row in experiments}

    # Exclude purchasers so travel does not introduce unknown purchase timezones.
    # Experiment enrollment also excludes ambiguous identity groups.
    candidates = {
        uid for uid in enrolled
        if countries[uid] == "MY"
        and uid not in bot_ids
        and uid not in purchasers
    }

    active_candidates = {
        device_owner[row[0]]
        for row in rows
        if row[0] in device_owner
        and device_owner[row[0]] in candidates
        and row[3] == "video_view"
        and TRAVEL_START <= row[5] < TRAVEL_END
    }

    if len(active_candidates) < N_TRAVELLERS:
        raise ValueError("Not enough eligible travellers")

    travellers = set(
        rng.sample(sorted(active_candidates), N_TRAVELLERS)
    )

    # Use session start for version assignment so the version remains
    # consistent throughout each generated session.
    session_starts = {
        (row[0], row[2]): row[5]
        for row in rows
        if row[3] == "app_open"
    }

    travel_events = 0
    dst_events = 0
    legacy_views = 0
    new_schema_views = 0

    for i, row in enumerate(rows):
        device_id, uid, session_id, kind, video_id, client, server, offset, version, payload = row

        owner = device_owner.get(device_id)
        country = countries.get(owner)

        # Daylight saving changes the local offset, not the UTC event time.
        if country is not None:
            new_offset = country_offset_at(country, client)

            if new_offset != offset:
                dst_events += 1

            offset = new_offset

        # Travellers keep their original account country but use the
        # timezone offset of their temporary location.
        if owner in travellers and TRAVEL_START <= client < TRAVEL_END:
            offset = TRAVEL_OFFSET_MIN
            travel_events += 1

        session_start = session_starts.get(
            (device_id, session_id), client
        )

        version = app_version_at(device_id, session_start)

        # Older clients report only watch_ms. Newer clients include
        # position_ms and autoplay as additional payload fields.
        if kind == "video_view" and payload is not None:
            if version in LEGACY_VERSIONS:
                data = json.loads(payload)
                payload = json.dumps({"watch_ms": data["watch_ms"]})
                legacy_views += 1
            else:
                new_schema_views += 1

        rows[i] = (
            device_id, uid, session_id, kind, video_id,
            client, server, offset, version, payload
        )

    issues = {
        "traveller_user_ids": sorted(travellers),
        "travel_events": travel_events,
        "dst_events": dst_events,
        "legacy_payload_views": legacy_views,
        "new_schema_payload_views": new_schema_views
    }

    return rows, issues

def format_client_timestamp(at, offset, device_id):
    """Simulate three client timestamp formats without changing the event instant."""
    format_group = device_id % 10

    # Legacy clients store UTC timestamps without timezone information.
    if format_group < 6:
        return at.strftime(FMT)

    # Some clients report ISO 8601 timestamps with an explicit UTC marker.
    if format_group < 8:
        return at.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Other clients report local timestamps with an explicit UTC offset.
    utc_time = at.replace(tzinfo=timezone.utc)
    local_zone = timezone(timedelta(minutes=offset))

    return utc_time.astimezone(local_zone).isoformat(timespec="seconds")

def finalize_events(rows):
    """Number events in the order they reach the server, and turn timestamps into text."""
    rows = sorted(rows, key=lambda r: r[6])  # stable, so ties keep their generation order

    return [
        (
            i,
            d,
            u,
            s,
            k,
            v,
            format_client_timestamp(c, tz, d),
            sv.strftime(FMT),
            tz,
            ver,
            p
        )
        for i, (d, u, s, k, v, c, sv, tz, ver, p)
        in enumerate(rows, start=1)
    ]


def make_shared_device_links(rng, links, merges):
    """Generate shared-device logins between accounts without explicit merges.
    Only accounts outside every merge group are used, so each pair is a new two-account group.
    Rule R2 says shared devices join accounts, so identity resolution must follow them."""
    in_merge = {u for old, new, _ in merges for u in (old, new)}
    first_link = {}  # user_id -> (device_id, linked_ts) of that user's first device

    for device_id, uid, linked_ts, _source in links:
        if uid not in in_merge:
            first_link.setdefault(uid, (device_id, linked_ts))

    ids = sorted(first_link)

    if len(ids) < SHARED_DEVICES * 2:
        raise ValueError("Not enough accounts for shared-device pairs")

    rng.shuffle(ids)

    rows = []
    for _ in range(SHARED_DEVICES):
        owner, borrower = ids.pop(), ids.pop()
        device_id, owner_ts = first_link[owner]
        borrower_ts = first_link[borrower][1]

        # Both accounts must exist before the shared login occurs. Each first login is after its
        # own account's signup, so starting from the later one is enough.
        start = max(owner_ts, borrower_ts)  # fixed-width text timestamps, so max() compares correctly
        when = datetime.strptime(start, FMT) + timedelta(minutes=rng.randint(1, 2880))
        rows.append((device_id, borrower, when.strftime(FMT), "login"))

    return rows


def make_fx_rates():
    """Generate daily USD exchange rates for all supported currencies.
    Small daily variations make using the correct purchase date important."""
    rng = random.Random(f"{SEED}-fx")
    rows = []

    for day in range(DAYS):
        date = (START + timedelta(days=day)).strftime("%Y-%m-%d")

        for currency, base_rate in BASE_FX_RATES.items():
            if currency == "USD":
                rate = 1.0
            else:
                rate = base_rate * (
                    1 + rng.uniform(
                        -FX_DAILY_VARIATION,
                        FX_DAILY_VARIATION
                    )
                )

            rows.append((date, currency, round(rate, 8)))

    return rows

def country_offset_at(country, utc_time):
    """Return the simulated country offset at a given UTC timestamp."""
    if country == "US" and utc_time >= US_DST_START:
        return -240

    return TZ_OFFSET_MIN[country]


def local_to_utc(local_time, country):
    """Convert local purchase time to UTC using the simulated country timezone."""
    offset = TZ_OFFSET_MIN[country]

    if country == "US" and local_time >= datetime(2026, 3, 8, 3):
        offset = -240

    return local_time - timedelta(minutes=offset)


def app_version_at(device_id, at):
    """Older versions remain active during a gradual rollout of the new schema."""
    if at >= SCHEMA_CHANGE and device_id % 5 != 0:
        return APP_VERSION

    return LEGACY_VERSIONS[device_id % len(LEGACY_VERSIONS)]

def make_purchases(users, bot_ids):
    """Generate successful and failed purchases, refunds and chargebacks.

    Purchase timestamps are stored in UTC, but generated inside the user's
    local observation window. Refunds and chargebacks reference the original
    successful order and use positive amounts; analytics subtracts them.

    Bots do not make purchases in the baseline dataset.
    """
    rng = random.Random(f"{SEED}-purchases")
    rows = []
    order_id = 0

    for uid, signup_ts, country, *_ in users:
        if uid in bot_ids:
            continue

        if rng.random() >= P_PURCHASER:
            continue

        currency = CURRENCIES[country]

        signup = datetime.strptime(signup_ts, FMT)
        signup_local = signup + timedelta(
            minutes=country_offset_at(country, signup)
        )

        earliest = max(START, signup_local)

        available_seconds = int((END - earliest).total_seconds())

        if available_seconds <= 0:
            continue

        for _ in range(rng.randint(*PURCHASES_PER_USER)):
            order_id += 1

            local_time = earliest + timedelta(
                seconds=rng.randrange(available_seconds)
            )

            created = local_to_utc(local_time, country)
            amount = rng.choice(PURCHASE_AMOUNTS[currency])

            status = (
                "failed"
                if rng.random() < P_PAYMENT_FAILED
                else "paid"
            )

            original_order = order_id

            rows.append((
                original_order,
                uid,
                amount,
                currency,
                status,
                None,
                created,
                APP_VERSION
            ))

            # Failed payments cannot generate refunds or chargebacks.
            if status != "paid":
                continue

            reversal_probability = rng.random()

            if reversal_probability < P_REFUND:
                reversal_status = "refund"
            elif reversal_probability < P_REFUND + P_CHARGEBACK:
                reversal_status = "chargeback"
            else:
                continue

            reversal_local = local_time + timedelta(
                days=rng.randint(1, 5),
                hours=rng.randint(0, 12)
            )

            # Only include reversals observed inside the dataset window.
            if reversal_local >= END:
                continue

            reversal_created = local_to_utc(reversal_local, country)
            order_id += 1

            # Reversals have their own order id but reference the original order.
            rows.append((
                order_id,
                uid,
                amount,
                currency,
                reversal_status,
                original_order,
                reversal_created,
                APP_VERSION
            ))

    rows.sort(key=lambda r: r[6])

    return [
        (
            row_id,
            order,
            uid,
            amount,
            currency,
            status,
            ref_order,
            created.strftime(FMT),
            version
        )
        for row_id, (
            order, uid, amount, currency, status,
            ref_order, created, version
        ) in enumerate(rows, start=1)
    ]

def make_schema_log():
    """Record the introduction of the newer video_view payload schema."""
    return [
        (
            SCHEMA_CHANGE.strftime(FMT),
            "events",
            "App version 3.2.0 adds position_ms and autoplay to video_view "
            "payload_json. Older app versions continue reporting watch_ms only."
        )
    ]

def main():
    rng = random.Random(SEED)
    DB.parent.mkdir(exist_ok=True)
    DB.unlink(missing_ok=True)  # Rebuild the generated database from scratch.
    con = sqlite3.connect(DB)
    con.executescript(pathlib.Path("src/schema.sql").read_text(encoding="utf-8"))

    users = make_users(rng)
    devices, links = make_devices(rng, users)

    # Preserve original device relationships for baseline activity generation.
    original_links = links.copy()

    merges = make_merges(rng, users)
    links += make_merge_links(links, merges)
    links += make_shared_device_links(rng, links, merges)

    creators, videos = make_creators_videos(rng, users)
    bot_ids = pick_bots(users, merges, creators, links)
    experiments = make_experiments(users, merges, links)
    fx_rates = make_fx_rates()
    purchases = make_purchases(users, bot_ids)

    event_rows = (
        make_events(
            users, devices, original_links, videos,
            experiments, skip=bot_ids
        )
        + make_bot_events(
            users, devices, original_links, videos, bot_ids
        )
    )

    event_rows, videos, planted_issues = inject_event_noise(
        event_rows, videos, original_links, bot_ids
    )

    event_rows, metadata_issues = apply_event_metadata(
        event_rows, users, original_links,
        experiments, purchases, bot_ids
    )

    planted_issues.update(metadata_issues)

    events = finalize_events(event_rows)
    schema_log = make_schema_log()

    # Ground truth for checking planted issues later. Audit rules must never read this file.
    planted_issues["bot_user_ids"] = sorted(bot_ids)

    pathlib.Path("data/planted_issues.json").write_text(
        json.dumps(planted_issues, indent=2),
        encoding="utf-8"
    )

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

    con.executemany(
        """INSERT INTO account_merges (old_user_id, new_user_id, merged_ts)
           VALUES (?, ?, ?)""",
        merges,
    )

    con.executemany(
        """INSERT INTO creators (creator_id, user_id, tier, payout_rate_usd_per_1k_min)
           VALUES (?, ?, ?, ?)""",
        creators,
    )

    con.executemany(
        """INSERT INTO videos (video_id, creator_id, duration_ms, upload_ts, deleted_ts)
           VALUES (?, ?, ?, ?, ?)""",
        videos,
    )

    con.executemany(
        """INSERT INTO events (event_id, device_id, user_id, session_id, event_type, video_id,
                               client_ts, server_ts, tz_offset_min, app_version, payload_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        events,
    )

    con.executemany(
        """INSERT INTO experiments
           (user_id, experiment, variant, assigned_ts, assignment_source)
           VALUES (?, ?, ?, ?, ?)""",
        experiments,
    )

    con.executemany(
        """INSERT INTO fx_rates (date, currency, usd_rate)
           VALUES (?, ?, ?)""",
        fx_rates,
    )

    con.executemany(
        """INSERT INTO purchases
           (row_id, order_id, user_id, amount, currency,
            status, ref_order_id, created_ts, app_version)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        purchases,
    )

    con.executemany(
        """INSERT INTO schema_log (changed_ts, table_name, note)
           VALUES (?, ?, ?)""",
        schema_log,
    )

    con.commit()
    con.close()


if __name__ == "__main__":
    main()