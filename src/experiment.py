"""Experiment audit for feed_ranker_v2.

B1 estimates capped watch minutes per user per active day.
Later stages add CUPED, correction analysis, SRM, novelty and power.
"""

import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd


DB = Path("data/clipstream.db")
EXPERIMENT = "feed_ranker_v2"

PRE_START = "2026-03-01"
EXPERIMENT_START = "2026-03-08"
EXPERIMENT_END = "2026-03-29"

SEED = 42
BOOTSTRAP_SAMPLES = 5000


ASSIGNMENTS_SQL = """
SELECT
    i.final_user_id,
    x.variant,
    x.assignment_source,
    x.assigned_ts,
    u.country,
    u.signup_platform

FROM experiments x

JOIN identity_map i
    ON i.any_id = x.user_id
    AND i.id_type = 'user'

JOIN users u
    ON u.user_id = i.final_user_id

LEFT JOIN bot_users b
    ON b.final_user_id = i.final_user_id

WHERE x.experiment = ?
  AND i.final_user_id IS NOT NULL
  AND b.final_user_id IS NULL
"""


def load_experiment_data(con):
    """Build user-day observations using the corrected event data.

    Active days with no valid video views remain in the denominator
    and contribute zero watch minutes.
    """
    assignments = pd.read_sql_query(
        ASSIGNMENTS_SQL,
        con,
        params=(EXPERIMENT,)
    )

    # Multiple assignments for one resolved account would make
    # the experimental unit ambiguous.
    if assignments["final_user_id"].duplicated().any():
        raise ValueError("Conflicting or duplicate resolved assignments")

    sql = f"""
    WITH enrolled AS (
        {ASSIGNMENTS_SQL}
    )

    SELECT
        e.final_user_id,
        e.local_day,

        SUM(
            CASE
                WHEN e.event_type = 'video_view'
                 AND v.video_id IS NOT NULL
                 AND (
                     v.deleted_ts IS NULL
                     OR UNIXEPOCH(v.deleted_ts) >= e.client_epoch
                 )
                THEN MIN(e.watch_ms, 3 * v.duration_ms)
                ELSE 0
            END
        ) / 60000.0 AS watch_minutes

    FROM prepared_events e

    JOIN enrolled a
        ON e.final_user_id = a.final_user_id

    LEFT JOIN videos v
        ON e.video_id = v.video_id

    WHERE e.local_day >= ?
      AND e.local_day < ?
      AND (
          e.local_day < ?
          OR e.client_epoch >= UNIXEPOCH(a.assigned_ts)
      )

    GROUP BY e.final_user_id, e.local_day
    """

    daily = pd.read_sql_query(
        sql,
        con,
        params=(
            EXPERIMENT,
            PRE_START,
            EXPERIMENT_END,
            EXPERIMENT_START
        )
    )

    daily["local_day"] = pd.to_datetime(daily["local_day"])

    return assignments, daily


def user_level_metrics(assignments, daily, start, end):
    """Reduce repeated daily observations to one metric per user.

    The experiment assigns treatment at user level, so individual
    days from the same user are not independent observations.
    """
    period = daily[
        (daily["local_day"] >= pd.Timestamp(start))
        & (daily["local_day"] < pd.Timestamp(end))
    ]

    metrics = (
        period.groupby("final_user_id")
        .agg(
            total_watch_minutes=("watch_minutes", "sum"),
            active_days=("local_day", "nunique")
        )
        .reset_index()
    )

    metrics["watch_per_active_day"] = (
        metrics["total_watch_minutes"]
        / metrics["active_days"]
    )

    return assignments.merge(
        metrics,
        on="final_user_id",
        how="inner",
        validate="one_to_one"
    )


def estimate_effect(control, treatment):
    """Estimate absolute and relative differences with user-level bootstrap.

    Resample whole users independently within each variant instead
    of treating correlated daily observations as independent.
    """
    control = np.asarray(control, dtype=float)
    treatment = np.asarray(treatment, dtype=float)

    if len(control) < 2 or len(treatment) < 2:
        raise ValueError("Insufficient users for effect estimation")

    control_mean = control.mean()
    treatment_mean = treatment.mean()

    if control_mean <= 0:
        raise ValueError("Relative lift requires positive control mean")

    absolute_effect = treatment_mean - control_mean
    relative_effect = 100 * absolute_effect / control_mean

    rng = np.random.default_rng(SEED)

    absolute_samples = np.empty(BOOTSTRAP_SAMPLES)
    relative_samples = np.empty(BOOTSTRAP_SAMPLES)

    for i in range(BOOTSTRAP_SAMPLES):
        c_mean = rng.choice(
            control,
            size=len(control),
            replace=True
        ).mean()

        t_mean = rng.choice(
            treatment,
            size=len(treatment),
            replace=True
        ).mean()

        absolute_samples[i] = t_mean - c_mean
        relative_samples[i] = (
            100 * (t_mean - c_mean) / c_mean
            if c_mean > 0 else np.nan
        )

    absolute_ci = np.percentile(
        absolute_samples, [2.5, 97.5]
    )

    relative_ci = np.nanpercentile(
        relative_samples, [2.5, 97.5]
    )

    return {
        "control_users": len(control),
        "treatment_users": len(treatment),
        "control_mean": control_mean,
        "treatment_mean": treatment_mean,
        "absolute_effect": absolute_effect,
        "absolute_ci_low": absolute_ci[0],
        "absolute_ci_high": absolute_ci[1],
        "relative_lift_pct": relative_effect,
        "relative_ci_low": relative_ci[0],
        "relative_ci_high": relative_ci[1]
    }


def run_b1(assignments, daily):
    metrics = user_level_metrics(
        assignments,
        daily,
        EXPERIMENT_START,
        EXPERIMENT_END
    )

    control = metrics.loc[
        metrics["variant"] == "control",
        "watch_per_active_day"
    ]

    treatment = metrics.loc[
        metrics["variant"] == "treatment",
        "watch_per_active_day"
    ]

    result = estimate_effect(control, treatment)

    print("\n=== B1: User-level experiment effect ===")

    print("Human enrolled accounts:", len(assignments))
    print("Active experimental accounts:", len(metrics))
    print("Accounts without observed activity:",
          len(assignments) - len(metrics))

    for key, value in result.items():
        if key.endswith("_users"):
            print(f"{key:<25} {value}")
        else:
            print(f"{key:<25} {value:.6f}")

    return metrics, result


def main():
    with sqlite3.connect(DB) as con:
        assignments, daily = load_experiment_data(con)

    print("Experiment assignments:", len(assignments))
    print("User-day observations:", len(daily))
    print("Missing watch metrics:",
          daily["watch_minutes"].isna().sum())

    run_b1(assignments, daily)


if __name__ == "__main__":
    main()