"""Experiment audit for feed_ranker_v2.

B1 estimates capped watch minutes per user per active day.
Later stages add CUPED, correction analysis, SRM, novelty and power.
"""

import sqlite3
from pathlib import Path
from scipy.stats import chisquare
from statsmodels.stats.multitest import multipletests
from statsmodels.stats.power import TTestIndPower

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


def correction_step(
    con,
    resolve_identity=False,
    local_dates=False,
    exclude_bots=False,
    cap_watch=False,
    exclude_deleted=False,
    equal_user_weight=False
):
    """Calculate the experiment lift under a selected set of corrections.

    Every call starts from deduplicated prepared events. The original
    growth-team query supplies the baseline before deduplication.
    """
    user_column = (
        "e.final_user_id"
        if resolve_identity
        else "e.raw_user_id"
    )

    day_column = (
        "e.local_day"
        if local_dates
        else "DATE(e.client_epoch, 'unixepoch')"
    )

    assignment_user = (
        "i.final_user_id"
        if resolve_identity
        else "x.user_id"
    )

    identity_join = (
        """
        JOIN identity_map i
            ON i.any_id = x.user_id
            AND i.id_type = 'user'
        """
        if resolve_identity
        else ""
    )

    bot_filter = (
        """
        AND NOT EXISTS (
            SELECT 1
            FROM bot_users b
            WHERE b.final_user_id = e.final_user_id
        )
        """
        if exclude_bots
        else ""
    )

    watch_expression = (
        "MIN(e.watch_ms, 3 * v.duration_ms)"
        if cap_watch
        else "e.watch_ms"
    )

    deletion_filter = (
        """
        AND (
            v.deleted_ts IS NULL
            OR UNIXEPOCH(v.deleted_ts) >= e.client_epoch
        )
        """
        if exclude_deleted
        else ""
    )

    video_condition = (
        "AND v.video_id IS NOT NULL"
        if cap_watch or exclude_deleted
        else ""
    )

    sql = f"""
    WITH enrolled AS (
        SELECT
            {assignment_user} AS experiment_user,
            x.variant,
            UNIXEPOCH(x.assigned_ts) AS assigned_epoch

        FROM experiments x

        {identity_join}

        WHERE x.experiment = ?
    )

    SELECT
        a.variant,
        {user_column} AS experiment_user,
        {day_column} AS active_day,

        SUM(
            CASE
                WHEN e.event_type = 'video_view'
                {video_condition}
                {deletion_filter}
                THEN {watch_expression}
                ELSE 0
            END
        ) / 60000.0 AS watch_minutes

    FROM prepared_events e

    JOIN enrolled a
        ON a.experiment_user = {user_column}

    LEFT JOIN videos v
        ON v.video_id = e.video_id

    WHERE {day_column} >= ?
      AND {day_column} < ?
      AND e.client_epoch >= a.assigned_epoch

      {bot_filter}

    GROUP BY
        a.variant,
        {user_column},
        {day_column}
    """

    daily = pd.read_sql_query(
        sql,
        con,
        params=(
            EXPERIMENT,
            EXPERIMENT_START,
            EXPERIMENT_END
        )
    )

    # The original query weights users according to their number of
    # active days. The final estimate gives each active user equal weight.
    if equal_user_weight:
        observations = (
            daily.groupby(
                ["variant", "experiment_user"],
                as_index=False
            )["watch_minutes"]
            .mean()
        )
    else:
        observations = daily

    means = observations.groupby(
        "variant"
    )["watch_minutes"].mean()

    control_mean = means["control"]
    treatment_mean = means["treatment"]

    return {
        "control_mean": control_mean,
        "treatment_mean": treatment_mean,
        "lift_pct": (
            100 * (treatment_mean - control_mean)
            / control_mean
        )
    }


def run_b3(con, b1_result):
    """Reconstruct the growth baseline and apply corrections sequentially."""
    baseline_sql = Path(
        "growth_team_query.sql"
    ).read_text(encoding="utf-8")

    baseline = pd.read_sql_query(
        baseline_sql,
        con
    ).iloc[0].to_dict()

    results = [{
        "step": "0. Synthetic growth baseline",
        **baseline
    }]

    # Settings accumulate so each row introduces one additional
    # correction while retaining all preceding corrections.
    correction_flags = {}

    stages = [
        ("1. Remove duplicate events", None),
        ("2. Resolve account identities", "resolve_identity"),
        ("3. Use local calendar days", "local_dates"),
        ("4. Exclude automated users", "exclude_bots"),
        ("5. Cap excessive watch time", "cap_watch"),
        ("6. Remove deleted video views", "exclude_deleted"),
        ("7. Equal user weighting", "equal_user_weight")
    ]

    for label, flag in stages:
        if flag is not None:
            correction_flags[flag] = True

        result = correction_step(
            con,
            **correction_flags
        )

        results.append({
            "step": label,
            **result
        })

    corrections = pd.DataFrame(results)

    corrections["change_pp"] = (
        corrections["lift_pct"].diff()
    )

    corrections["change_from_baseline_pp"] = (
        corrections["lift_pct"]
        - corrections["lift_pct"].iloc[0]
    )

    final_lift = corrections["lift_pct"].iloc[-1]

    reconciled = np.isclose(
        final_lift,
        b1_result["relative_lift_pct"],
        atol=0.000001,
        rtol=0
    )

    print("\n=== B3: Growth query correction sequence ===")

    print(
        corrections.round(6).to_string(index=False)
    )

    print(
        "\nAssignment's reported lift: 11.4%"
    )

    print(
        f"Synthetic baseline lift: "
        f"{baseline['lift_pct']:.6f}%"
    )

    print(
        f"Final corrected lift: "
        f"{final_lift:.6f}%"
    )

    print(
        f"Total change: "
        f"{final_lift - baseline['lift_pct']:.6f} pp"
    )

    print("Final lift matches B1:", reconciled)

    if not reconciled:
        raise ValueError(
            "B3 final estimate does not reconcile with B1"
        )

    return corrections

def load_srm_assignments(con):
    """Load all experiment assignments, including inactive accounts.

    Use the last observed device and app version before assignment.
    Post-assignment versions may be influenced by treatment or activity,
    so they should not be treated as enrollment-time attributes.
    """
    sql = """
    WITH enrolled AS (
        SELECT
            x.user_id,
            i.final_user_id,
            x.variant,
            x.assignment_source,
            UNIXEPOCH(x.assigned_ts) AS assigned_epoch,
            u.signup_platform,

            CASE WHEN b.final_user_id IS NOT NULL
                THEN 1 ELSE 0
            END AS is_bot

        FROM experiments x

        JOIN users u
            ON u.user_id = x.user_id

        LEFT JOIN identity_map i
            ON i.any_id = x.user_id
            AND i.id_type = 'user'

        LEFT JOIN bot_users b
            ON b.final_user_id = i.final_user_id

        WHERE x.experiment = ?
    ),

    prior_events AS (
        SELECT
            a.user_id,
            e.device_id,
            e.app_version,

            ROW_NUMBER() OVER (
                PARTITION BY a.user_id
                ORDER BY e.client_epoch DESC,
                         e.event_id DESC
            ) AS event_rank

        FROM enrolled a

        JOIN prepared_events e
            ON e.final_user_id = a.final_user_id

        WHERE e.client_epoch < a.assigned_epoch
    )

    SELECT
        a.*,

        COALESCE(
            p.app_version,
            'unknown'
        ) AS app_version,

        COALESCE(
            d.os,
            CASE a.signup_platform
                WHEN 'android' THEN 'Android'
                WHEN 'ios' THEN 'iOS'
                ELSE 'unknown'
            END
        ) AS os

    FROM enrolled a

    LEFT JOIN prior_events p
        ON p.user_id = a.user_id
        AND p.event_rank = 1

    LEFT JOIN devices d
        ON d.device_id = p.device_id
    """

    return pd.read_sql_query(
        sql,
        con,
        params=(EXPERIMENT,)
    )


def srm_test(data, dimension, segment):
    """Test observed assignment counts against an expected 50/50 split."""
    control = int(
        (data["variant"] == "control").sum()
    )

    treatment = int(
        (data["variant"] == "treatment").sum()
    )

    total = control + treatment

    if total == 0:
        return None

    expected = total / 2

    # The chi-square approximation is unreliable for very small groups.
    if expected < 5:
        statistic = np.nan
        p_value = np.nan
    else:
        statistic, p_value = chisquare(
            [control, treatment],
            f_exp=[expected, expected]
        )

    return {
        "dimension": dimension,
        "segment": str(segment),
        "control": control,
        "treatment": treatment,
        "total": total,
        "treatment_pct": 100 * treatment / total,
        "chi_square": statistic,
        "p_value": p_value
    }


def run_b4(con, metrics):
    """Investigate assignment imbalance overall and across enrollment segments."""
    data = load_srm_assignments(con)

    if data["user_id"].duplicated().any():
        raise ValueError("Duplicate experiment enrollment")

    if not data["variant"].isin(["control", "treatment"]).all():
        raise ValueError("Unknown experiment variant")

    results = [
        srm_test(data, "overall", "all assignments"),
        srm_test(
            data[data["is_bot"] == 0],
            "sensitivity",
            "human assignments"
        )
    ]

    # Test each required dimension independently.
    for dimension in [
        "assignment_source",
        "app_version",
        "os"
    ]:
        for segment, group in data.groupby(dimension):
            results.append(
                srm_test(group, dimension, segment)
            )

    # Cross-segmentation helps isolate which assignment mechanism
    # is responsible instead of blaming an entire operating system.
    for (source, os), group in data.groupby(
        ["assignment_source", "os"]
    ):
        results.append(
            srm_test(
                group,
                "source_x_os",
                f"{source} / {os}"
            )
        )

    for (source, version, os), group in data.groupby(
        ["assignment_source", "app_version", "os"]
    ):
        results.append(
            srm_test(
                group,
                "source_x_version_x_os",
                f"{source} / {version} / {os}"
            )
        )

    results = pd.DataFrame(
        [row for row in results if row is not None]
    )

    # Correct for multiple subgroup comparisons using Holm's method.
    # The overall test is our primary, separately reported test.
    results["adjusted_p_value"] = results["p_value"]

    subgroup_mask = (
        results["p_value"].notna()
        & ~results["dimension"].isin(
            ["overall", "sensitivity"]
        )
    )

    if subgroup_mask.any():
        _, adjusted, _, _ = multipletests(
            results.loc[subgroup_mask, "p_value"],
            alpha=0.05,
            method="holm"
        )

        results.loc[
            subgroup_mask,
            "adjusted_p_value"
        ] = adjusted

    results["srm_detected"] = (
        results["adjusted_p_value"] < 0.05
    )

    print("\n=== B4: Sample Ratio Mismatch ===")

    print("Total assigned users:", len(data))
    print("Bot assignments:", data["is_bot"].sum())

    print(
        "Unknown pre-assignment app versions:",
        (data["app_version"] == "unknown").sum()
    )

    print(
        results.to_string(
            index=False,
            formatters={
                "treatment_pct": "{:.4f}".format,
                "chi_square": "{:.4f}".format,
                "p_value": "{:.6e}".format,
                "adjusted_p_value": "{:.6e}".format
            }
        )
    )

    # Check whether restricting analysis to active users introduces
    # additional imbalance after the original assignment process.
    humans = data[data["is_bot"] == 0].copy()

    humans["active"] = humans["final_user_id"].isin(
        metrics["final_user_id"]
    )

    activity_summary = (
        humans.groupby("variant")["active"]
        .agg(["count", "sum", "mean"])
        .rename(columns={
            "count": "assigned_users",
            "sum": "active_users",
            "mean": "activity_rate"
        })
    )

    activity_summary["activity_rate"] *= 100

    print("\nAssignment versus observed activity:")

    print(
        activity_summary.round(4).to_string()
    )

    print("\nSegments with significant SRM:")

    print(
        results.loc[
            results["srm_detected"],
            [
                "dimension",
                "segment",
                "treatment_pct",
                "adjusted_p_value"
            ]
        ].to_string(index=False)
    )

    return results

def run_b5(assignments, daily, label="All human assignments"):
    """Compare early and late experiment effects using paired users."""

    first_end = (
        pd.Timestamp(EXPERIMENT_START)
        + pd.Timedelta(days=7)
    )

    last_start = (
        pd.Timestamp(EXPERIMENT_END)
        - pd.Timedelta(days=7)
    )

    early = user_level_metrics(
        assignments,
        daily,
        EXPERIMENT_START,
        first_end
    )

    late = user_level_metrics(
        assignments,
        daily,
        last_start,
        EXPERIMENT_END
    )

    # Compare the same users in both periods so changes in the
    # active user population do not drive the paired comparison.
    paired = early[
        ["final_user_id", "variant", "watch_per_active_day"]
    ].merge(
        late[
            ["final_user_id", "variant", "watch_per_active_day"]
        ],
        on=["final_user_id", "variant"],
        suffixes=("_early", "_late"),
        validate="one_to_one"
    )

    columns = [
        "watch_per_active_day_early",
        "watch_per_active_day_late"
    ]

    control = paired.loc[
        paired["variant"] == "control",
        columns
    ].to_numpy(dtype=float)

    treatment = paired.loc[
        paired["variant"] == "treatment",
        columns
    ].to_numpy(dtype=float)

    if min(len(control), len(treatment)) < 2:
        raise ValueError("Insufficient paired experimental users")

    control_means = control.mean(axis=0)
    treatment_means = treatment.mean(axis=0)

    if np.any(control_means <= 0):
        raise ValueError("Relative lift requires positive control means")

    absolute_effects = treatment_means - control_means

    relative_lifts = (
        100 * absolute_effects / control_means
    )

    lift_change = relative_lifts[1] - relative_lifts[0]

    rng = np.random.default_rng(SEED)

    bootstrap = np.empty((BOOTSTRAP_SAMPLES, 3))

    # Resample complete user records, keeping each user's early
    # and late outcomes together to preserve their correlation.
    for i in range(BOOTSTRAP_SAMPLES):
        c_indices = rng.integers(
            0, len(control), size=len(control)
        )

        t_indices = rng.integers(
            0, len(treatment), size=len(treatment)
        )

        c_mean = control[c_indices].mean(axis=0)
        t_mean = treatment[t_indices].mean(axis=0)

        lifts = np.divide(
            100 * (t_mean - c_mean),
            c_mean,
            out=np.full(2, np.nan),
            where=c_mean > 0
        )

        bootstrap[i] = [
            lifts[0],
            lifts[1],
            lifts[1] - lifts[0]
        ]

    intervals = np.nanpercentile(
        bootstrap,
        [2.5, 97.5],
        axis=0
    )

    # Test whether the change in absolute watch minutes differs
    # between variants, using one change score per user.
    from scipy.stats import ttest_ind

    control_change = control[:, 1] - control[:, 0]
    treatment_change = treatment[:, 1] - treatment[:, 0]

    change_test = ttest_ind(
        treatment_change,
        control_change,
        equal_var=False
    )

    results = pd.DataFrame({
        "period": ["First 7 days", "Last 7 days"],
        "control_mean": control_means,
        "treatment_mean": treatment_means,
        "absolute_effect": absolute_effects,
        "relative_lift_pct": relative_lifts,
        "ci_low": intervals[0, :2],
        "ci_high": intervals[1, :2]
    })

    print(f"\n=== B5: Novelty effect — {label} ===")

    print("Assigned users:", len(assignments))
    print("Early active users:", len(early))
    print("Late active users:", len(late))
    print("Users active in both periods:", len(paired))
    print("Paired control users:", len(control))
    print("Paired treatment users:", len(treatment))

    print("\nPeriod comparison:")

    print(
        results.round(6).to_string(index=False)
    )

    print(f"\nChange in relative lift: {lift_change:.6f} pp")

    print(
        f"95% CI for lift change: "
        f"[{intervals[0, 2]:.6f}, "
        f"{intervals[1, 2]:.6f}] pp"
    )

    print(
        f"Change in absolute effect: "
        f"{absolute_effects[1] - absolute_effects[0]:.6f} min"
    )

    print(
        f"Welch test p-value (absolute effect change): "
        f"{change_test.pvalue:.6e}"
    )

    if intervals[1, 2] < 0:
        conclusion = "Statistical evidence of declining relative lift"
    elif intervals[0, 2] > 0:
        conclusion = "Statistical evidence of increasing relative lift"
    else:
        conclusion = "No significant change in relative lift detected"

    print("Conclusion:", conclusion)

    return {
        "period_results": results,
        "paired_users": len(paired),
        "lift_change_pp": lift_change,
        "change_ci_low": intervals[0, 2],
        "change_ci_high": intervals[1, 2],
        "absolute_change_p_value": change_test.pvalue
    }


def calculate_required_sample(assignments, metrics, label):
    """Estimate sample size for detecting a 1% relative improvement."""

    control = metrics.loc[
        metrics["variant"] == "control",
        "watch_per_active_day"
    ]

    control_mean = control.mean()
    control_std = control.std(ddof=1)

    if control_mean <= 0 or control_std <= 0:
        raise ValueError("Invalid baseline for power calculation")

    target_lift = 0.01
    alpha = 0.05
    target_power = 0.80

    # Convert the business target of 1% relative improvement
    # into an absolute difference in watch minutes.
    target_difference = control_mean * target_lift

    effect_size = target_difference / control_std

    analysis = TTestIndPower()

    required_per_group = int(np.ceil(
        analysis.solve_power(
            effect_size=effect_size,
            alpha=alpha,
            power=target_power,
            ratio=1.0,
            alternative="two-sided"
        )
    ))

    activity_rate = len(metrics) / len(assignments)

    # The metric is undefined for inactive users, so enrollment
    # targets must account for users without measurable outcomes.
    enrolled_per_group = int(np.ceil(
        required_per_group / activity_rate
    ))

    current_control = int(
        (metrics["variant"] == "control").sum()
    )

    current_treatment = int(
        (metrics["variant"] == "treatment").sum()
    )

    current_power = analysis.power(
        effect_size=effect_size,
        nobs1=current_control,
        alpha=alpha,
        ratio=current_treatment / current_control,
        alternative="two-sided"
    )

    return {
        "population": label,
        "control_mean": control_mean,
        "control_std": control_std,
        "target_difference": target_difference,
        "effect_size": effect_size,
        "current_power_pct": current_power * 100,
        "activity_rate_pct": activity_rate * 100,
        "required_active_per_group": required_per_group,
        "required_active_total": required_per_group * 2,
        "required_enrolled_per_group": enrolled_per_group,
        "required_enrolled_total": enrolled_per_group * 2
    }


def run_b6(
    assignments,
    daily,
    metrics,
    b1_result,
    srm_results,
    novelty_results,
    server_novelty_results
):
    """Recommend an experiment decision and plan a properly powered rerun."""

    server_assignments = assignments[
        assignments["assignment_source"] == "server"
    ]

    server_metrics = metrics[
        metrics["assignment_source"] == "server"
    ]

    # Use the less problematic server-assigned population as
    # the primary planning baseline, with all humans as a comparison.
    all_users_power = calculate_required_sample(
        assignments,
        metrics,
        "All human assignments"
    )

    server_power = calculate_required_sample(
        server_assignments,
        server_metrics,
        "Server assignments"
    )

    last_start = (
        pd.Timestamp(EXPERIMENT_END)
        - pd.Timedelta(days=7)
    )

    late_server_metrics = user_level_metrics(
        server_assignments,
        daily,
        last_start,
        EXPERIMENT_END
    )

    late_server_power = calculate_required_sample(
        server_assignments,
        late_server_metrics,
        "Server assignments - final 7 days"
    )

    power_results = pd.DataFrame([
        all_users_power,
        server_power,
        late_server_power
    ])

    overall_srm = bool(
        srm_results.loc[
            srm_results["dimension"] == "overall",
            "srm_detected"
        ].iloc[0]
    )

    declining_lift = (
        novelty_results["change_ci_high"] < 0
    )

    server_declining_lift = (
        server_novelty_results["change_ci_high"] < 0
    )

    late_effect = (
        server_novelty_results["period_results"].iloc[-1]
    )

    late_positive_effect = late_effect["ci_low"] > 0

    # Statistical significance alone is insufficient when
    # the assignment mechanism or sustained effect is unreliable.
    if overall_srm:
        recommendation = "RERUN"
        reason = "Experiment assignment integrity is compromised"

    elif declining_lift or server_declining_lift:
        recommendation = "RERUN"
        reason = "The observed improvement declines over time"

    elif late_positive_effect and b1_result["relative_ci_low"] > 0:
        recommendation = "SHIP"
        reason = "Positive observed effect with no detected decline or SRM"

    else:
        recommendation = "DO NOT SHIP"
        reason = "Insufficient evidence of sustained improvement"

    print("\n=== B6: Recommendation and power analysis ===")

    print("Recommendation:", recommendation)
    print("Primary reason:", reason)

    print("Overall SRM detected:", overall_srm)
    print("Declining overall lift:", declining_lift)
    print("Declining server-only lift:", server_declining_lift)
    print("Significant positive late effect:", late_positive_effect)

    print("\nPower calculation assumptions:")
    print("Target relative improvement: 1%")
    print("Statistical power: 80%")
    print("Significance level: 5%")
    print("Allocation ratio: 50/50")
    print("Test: Two-sided independent user-level t-test")

    for result in [
        all_users_power,
        server_power,
        late_server_power
    ]:
        print(f"\n--- {result['population']} ---")

        for key, value in result.items():
            if key == "population":
                continue

            if isinstance(value, (int, np.integer)):
                print(f"{key:<32} {value:,}")
            else:
                print(f"{key:<32} {value:.6f}")

    print("\nRecommended rerun actions:")

    print("1. Fix the Android client assignment mechanism.")
    print("2. Use stable server-side user assignment.")
    print("3. Verify the intended 50/50 allocation before analysis.")
    print("4. Monitor SRM throughout the experiment.")
    print("5. Predefine the sustained-effect evaluation window.")
    print("6. Recruit enough users for the target statistical power.")
    print("7. Monitor activity rates and product guardrail metrics.")

    return recommendation, power_results

def main():
    with sqlite3.connect(DB) as con:
        assignments, daily = load_experiment_data(con)

        print("Experiment assignments:", len(assignments))
        print("User-day observations:", len(daily))
        print("Missing watch metrics:",
              daily["watch_minutes"].isna().sum())

        metrics, b1_result = run_b1(
            assignments,
            daily
        )

        cuped_metrics, country_results = run_b2(
            assignments,
            daily,
            metrics
        )

        corrections = run_b3(
            con,
            b1_result
        )

        srm_results = run_b4(
            con,
            metrics
        )

        novelty_results = run_b5(
            assignments,
            daily
        )

        server_assignments = assignments[
            assignments["assignment_source"] == "server"
        ]

        server_novelty_results = run_b5(
            server_assignments,
            daily,
            label="Server-only sensitivity check"
        )

        recommendation, power_results = run_b6(
            assignments,
            daily,
            metrics,
            b1_result,
            srm_results,
            novelty_results,
            server_novelty_results
        )



if __name__ == "__main__":
    main()