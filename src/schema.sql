-- Raw Clipstream schema based on Section 2 of Assignment TH01.
-- Foreign key constraints are intentionally omitted so the synthetic
-- dataset can represent orphaned records and inconsistent relationships.
-- Timestamps remain TEXT to support mixed source formats.
-- Data validation and reconciliation are handled by the audit pipeline.

CREATE TABLE users (
  user_id INTEGER PRIMARY KEY,
  signup_ts TEXT,
  country TEXT,
  signup_platform TEXT,
  referred_by INTEGER
);

CREATE TABLE devices (
  device_id INTEGER PRIMARY KEY,
  user_id INTEGER,           -- NULL until the device is logged in
  first_seen_ts TEXT,
  os TEXT,
  os_version TEXT
);

-- Edges of the identity graph (rule R2): a device was linked to a user.
-- source is one of: login, sso, merge.
CREATE TABLE device_links (
  device_id INTEGER,
  user_id INTEGER,
  linked_ts TEXT,
  source TEXT
);

-- More edges: old account was merged into new account. Cycles exist on purpose (task A1).
CREATE TABLE account_merges (
  old_user_id INTEGER,
  new_user_id INTEGER,
  merged_ts TEXT
);

CREATE TABLE events (
  event_id INTEGER PRIMARY KEY,
  device_id INTEGER,
  user_id INTEGER,           -- NULL before the first login
  session_id TEXT,           -- client value, untrusted (rule R3): never use it
  event_type TEXT,           -- app_open, video_view, video_complete, like, share, gift, app_background, app_close
  video_id INTEGER,
  client_ts TEXT,            -- phone clock, can be wrong
  server_ts TEXT,            -- arrival time at our server
  tz_offset_min INTEGER,     -- phone's UTC offset in minutes, used for the local day (rule R1)
  app_version TEXT,
  payload_json TEXT          -- video_view: watch_ms, and in newer versions position_ms, autoplay
);

CREATE TABLE videos (
  video_id INTEGER PRIMARY KEY,
  creator_id INTEGER,
  duration_ms INTEGER,
  upload_ts TEXT,
  deleted_ts TEXT            -- NULL if never deleted (rule R5)
);

CREATE TABLE creators (
  creator_id INTEGER PRIMARY KEY,
  user_id INTEGER,
  tier TEXT,
  payout_rate_usd_per_1k_min REAL
);

CREATE TABLE experiments (
  user_id INTEGER,
  experiment TEXT,
  variant TEXT,
  assigned_ts TEXT,
  assignment_source TEXT
);

-- Multiple payment records may refer to the same order.
-- Refunds and chargebacks reference the original order through ref_order_id.
CREATE TABLE purchases (
  row_id INTEGER PRIMARY KEY,
  order_id TEXT,
  user_id INTEGER,
  amount REAL,
  currency TEXT,
  status TEXT,
  ref_order_id TEXT,
  created_ts TEXT,
  app_version TEXT
);

CREATE TABLE fx_rates (
  date TEXT,
  currency TEXT,
  usd_rate REAL
);

-- Human-written notes about pipeline changes (task C5 reads this).
CREATE TABLE schema_log (
  changed_ts TEXT,
  table_name TEXT,
  note TEXT
);