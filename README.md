# Clipstream — Creator Analytics and Experiment Audit

A Python and SQLite data analytics and engineering project
completed for Assignment TH01, Python and SQL Developer,
Data Platform.

## Overview

This project investigates two business concerns:

- The reliability of the reported feed_ranker_v2 experiment lift.
- Potential overpayment of creator payouts during Week 3.

The project covers identity resolution, event cleaning,
statistical analysis, incremental processing, streaming
reconciliation and performance benchmarking.

A reproducible synthetic dataset is used because the original
production database was not provided.

## Dataset

The dataset is generated using seed 42.

| Metric | Count |
|---|---:|
| Users | 8,000 |
| Devices | 10,460 |
| Raw events | 1,096,139 |
| Deduplicated events | 1,046,777 |
| Creators | 100 |
| Experiment assignments | 5,017 |
| Observation period | 28 days |

The dataset includes deliberately introduced data-quality
problems such as duplicate deliveries, account merges,
automated activity, late arrivals, excessive watch times,
timezone differences and experiment assignment imbalance.

The analytical implementations discover these issues from
the data rather than using planted ground-truth labels.

## Requirements

- Python 3.12 or compatible
- GNU Make
- SQLite with JSON and window-function support
- Python dependencies listed in requirements.txt
- Sufficient disk space for the 20x benchmark database

Development and benchmarking were performed on Windows 11.

## Reproducing the Results

From a clean repository checkout:

```bash
make all
```

This installs the Python dependencies and runs the complete
reproduction workflow.

For Windows environments without GNU Make:

```powershell
python -m pip install -r requirements.txt
python -m src.reproduce
```

The workflow generates the dataset, executes the SQL and
experiment analyses, runs the incremental and streaming
pipelines, performs benchmarks, executes regression tests
and exports the resulting evidence.

Generated results are stored in outputs/.

Existing analytical databases are protected from accidental
replacement. Full reproduction should be performed in a
clean checkout.

## Repository Structure

```text
clipstream-audit/
├── sql/
│   ├── a1_identity_resolution.sql
│   ├── a2_daily_active_users.sql
│   ├── a3_retention.sql
│   ├── a4_sessionization.sql
│   ├── a5_activity_streaks.sql
│   ├── a6_creator_payouts.sql
│   └── a7_net_revenue.sql
├── src/
│   ├── generate_data.py
│   ├── schema.sql
│   ├── identity.py
│   ├── identity_reference.py
│   ├── run_sql.py
│   ├── experiment.py
│   ├── pipeline.py
│   ├── streaming.py
│   ├── naive_pipeline.py
│   └── reproduce.py
├── tests/
│   └── test_pipeline.py
├── bench.py
├── growth_team_query.sql
├── requirements.txt
├── ASSUMPTIONS.md
├── WRITEUP.pdf
├── Makefile
└── README.md
```

The data/ and outputs/ directories are generated locally
and are excluded from version control.

## Part A — SQL Analytics

All seven analytical tasks are implemented using SQLite SQL.

| Task | Description |
|---|---|
| A1 | Transitive identity resolution |
| A2 | Daily active human users |
| A3 | Cohort retention |
| A4 | Foreground-based session reconstruction |
| A5 | Longest activity streaks |
| A6 | Creator rankings and payout audit |
| A7 | Net USD revenue |

Identity resolution was independently verified against a
Python union-find implementation.

All 18,460 identity mappings matched exactly.

## Part B — Experiment Audit

| Metric | Result |
|---|---:|
| Synthetic naive lift | 7.5694% |
| Corrected lift | 6.5462% |
| Corrected 95% confidence interval | [5.0079%, 8.1658%] |
| CUPED-adjusted lift | 6.5282% |
| CUPED variance reduction | 0.1831% |
| Overall SRM p-value | 0.0001302 |
| Android client treatment allocation | 75.65% |
| Early treatment lift | 13.5638% |
| Late treatment lift | 1.6706% |

Recommendation: RERUN the experiment.

Although the corrected overall effect is positive, the
assignment imbalance and declining treatment effect prevent
a reliable shipping decision.

The reported production lift of 11.4% is not directly
reproduced because the original production dataset and
growth-team query were unavailable.

## Creator Payout Findings

| Metric | USD |
|---|---:|
| Raw Week 3 payout | 178.215630 |
| Corrected Week 3 payout | 162.420152 |
| Overpayment | 15.795478 |

The raw payout exceeds the corrected payout by 9.7251%.

The primary contributors are duplicate events, excessive
watch time, deleted-video views and automated activity.

## Part C — Data Engineering

### Incremental Processing

The daily pipeline supports:

- Late event arrivals with a 96-hour watermark.
- Historical identity corrections.
- Historical bot classification corrections.
- Idempotent daily processing.
- Transactional checkpoints.
- Selective recalculation of affected dates.

### Performance Benchmark

```bash
python bench.py --scale 20
```

| Metric | 1x scale | 20x scale |
|---|---:|---:|
| Raw events | 1,096,139 | 21,922,780 |
| Processing time | 1.8236s | 17.5174s |
| Peak process memory | 28.64 MB | 119.03 MB |

The measured 20x daily run satisfies the requirements of
90 seconds runtime and 1.5 GB peak memory.

Dataset and initial index construction are measured separately.
The benchmark covers the first processing day, not the
worst-case historical backfill workload.

### Streaming

The streaming implementation consumes individual events
in server timestamp order using disk-backed deduplication.

Full-period reconciliation against the incremental batch
implementation produced:

| Table | Matching rows | Differences |
|---|---:|---:|
| user_daily | 67,275 | 0 |
| creator_daily | 2,299 | 0 |

Both processing modes produced identical daily aggregates.

### Automated Tests

```bash
python -m pytest tests/ -v
```

Results: 11 passed.

The tests cover eight distinct data-quality problems,
idempotence, streaming parity and schema evolution.

An intentionally naive implementation is also included.
All eight data-quality tests fail against this baseline,
demonstrating the necessity of the corrections.

### Schema Evolution

Both observed video-view JSON payload shapes are supported
through field-based extraction rather than hard-coded
migration dates.

## Verification

Once the analytical tables and incremental pipeline have
been generated:

```bash
python -m src.reproduce --verify
```

This verifies identity resolution, event counts, bot
classification, DAU, creator payouts and revenue
reconciliation.

## Assumptions and Limitations

ASSUMPTIONS.md documents analytical decisions, supporting
SQL queries, rejected alternatives and known limitations
in accordance with business rule R7.

WRITEUP.pdf contains the executive findings and business
recommendations.

All reported findings are based on the synthetic dataset.
They should not be interpreted as measured production results.