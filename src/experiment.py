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

def variance_of_difference(data, column):
    """Estimate the sampling variance of the difference between group means."""
    control = data.loc[
        data["variant"] == "control", column
    ]

    treatment = data.loc[
        data["variant"] == "treatment", column
    ]

    if len(control) < 2 or len(treatment) < 2:
        return np.nan

    return (
        control.var(ddof=1) / len(control)
        + treatment.var(ddof=1) / len(treatment)
    )


def run_b2(assignments, daily, metrics):
    """Apply CUPED using pre-experiment behaviour.

    Users without pre-period activity are retained using mean imputation
    and a missing-history indicator instead of assuming zero watch time.
    """
    pre_metrics = user_level_metrics(
        assignments,
        daily,
        PRE_START,
        EXPERIMENT_START
    )

    pre_metrics = pre_metrics[
        [
            "final_user_id",
            "watch_per_active_day",
            "active_days"
        ]
    ].rename(columns={
        "watch_per_active_day": "pre_watch",
        "active_days": "pre_active_days"
    })

    data = metrics.merge(
        pre_metrics,
        on="final_user_id",
        how="left",
        validate="one_to_one"
    )

    data["missing_history"] = (
        data["pre_watch"].isna().astype(int)
    )

    pre_mean = data["pre_watch"].mean()

    if pd.isna(pre_mean):
        raise ValueError("No pre-experiment behaviour available")

    data["pre_watch"] = data["pre_watch"].fillna(pre_mean)

    features = ["pre_watch", "missing_history"]

    x = data[features].to_numpy(dtype=float)
    y = data["watch_per_active_day"].to_numpy(dtype=float)

    # Estimate the adjustment coefficients within treatment groups
    # so the experiment effect itself does not determine the coefficients.
    centered_x = (
        data[features]
        - data.groupby("variant")[features].transform("mean")
    ).to_numpy(dtype=float)

    centered_y = (
        data["watch_per_active_day"]
        - data.groupby("variant")[
            "watch_per_active_day"
        ].transform("mean")
    ).to_numpy(dtype=float)

    theta = np.linalg.lstsq(
        centered_x,
        centered_y,
        rcond=None
    )[0]

    # Centering around the pooled covariate means preserves the
    # overall scale of the original outcome.
    data["cuped_watch"] = (
        y - (x - x.mean(axis=0)) @ theta
    )

    raw_variance = variance_of_difference(
        data,
        "watch_per_active_day"
    )

    adjusted_variance = variance_of_difference(
        data,
        "cuped_watch"
    )

    variance_reduction = (
        100 * (1 - adjusted_variance / raw_variance)
        if raw_variance > 0 else np.nan
    )

    control = data.loc[
        data["variant"] == "control",
        "cuped_watch"
    ]

    treatment = data.loc[
        data["variant"] == "treatment",
        "cuped_watch"
    ]

    adjusted_effect = treatment.mean() - control.mean()

    adjusted_lift = (
        100 * adjusted_effect / control.mean()
    )

    print("\n=== B2: CUPED variance reduction ===")

    print("Experimental users:", len(data))

    print(
        "Users with pre-period history:",
        (data["missing_history"] == 0).sum()
    )

    print(
        "Users without pre-period history:",
        data["missing_history"].sum()
    )

    print(f"Watch-time coefficient: {theta[0]:.6f}")
    print(f"Missing-history coefficient: {theta[1]:.6f}")

    print(f"Raw variance: {raw_variance:.8f}")
    print(f"Adjusted variance: {adjusted_variance:.8f}")

    print(f"Variance reduction: {variance_reduction:.4f}%")

    print(f"CUPED control mean: {control.mean():.6f}")
    print(f"CUPED treatment mean: {treatment.mean():.6f}")

    print(f"CUPED absolute effect: {adjusted_effect:.6f}")
    print(f"CUPED relative lift: {adjusted_lift:.6f}%")

    country_results = []

    for country, group in data.groupby("country"):
        raw_var = variance_of_difference(
            group,
            "watch_per_active_day"
        )

        adjusted_var = variance_of_difference(
            group,
            "cuped_watch"
        )

        reduction = (
            100 * (1 - adjusted_var / raw_var)
            if raw_var > 0 else np.nan
        )

        observed = group[group["missing_history"] == 0]

        correlation = observed["pre_watch"].corr(
            observed["watch_per_active_day"]
        )

        country_results.append({
            "country": country,
            "users": len(group),
            "pre_history_pct": (
                100 * (1 - group["missing_history"].mean())
            ),
            "pre_post_correlation": correlation,
            "raw_variance": raw_var,
            "adjusted_variance": adjusted_var,
            "variance_reduction_pct": reduction
        })

    country_results = pd.DataFrame(country_results)

    print("\nCUPED results by country:")

    print(
        country_results.round(6).to_string(index=False)
    )

    return data, country_results


def main():
    with sqlite3.connect(DB) as con:
        assignments, daily = load_experiment_data(con)

    print("Experiment assignments:", len(assignments))
    print("User-day observations:", len(daily))
    print("Missing watch metrics:",
          daily["watch_minutes"].isna().sum())

    metrics, b1_result = run_b1(assignments, daily)

    cuped_metrics, country_results = run_b2(
        assignments,
        daily,
        metrics
    )


if __name__ == "__main__":
    main()