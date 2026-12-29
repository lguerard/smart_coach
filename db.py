#!/usr/bin/env python3
"""smart_coach's own SQLite store.

Multi-user: every table carries a ``user_id``, one row per person
sharing this deployment (e.g. a family). uuid-keyed HC tables (steps,
weight, ...) keep uuid as the sole primary key -- ponytail: real
Android-generated UUIDs are effectively globally unique, so a
cross-user collision is not a realistic concern; the upgrade path
(composite (user_id, uuid) PK) is straightforward if that assumption
ever breaks. Tables keyed by short strings that legitimately repeat
across users (session_type, a settings key, an achievement key) use a
composite (user_id, ...) primary key instead, since those WOULD
collide.
"""

import hashlib
import json
import os
import secrets
import sqlite3
from pathlib import Path

# Relative to cwd by default, matching the docker-compose bind mount
# (./data/db/ on the host -> /app/data/db/ in the container). Override
# with SMART_COACH_DB for tests/dev.
DB_PATH = Path(os.environ.get("SMART_COACH_DB", "data/db/smart_coach.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    created_at TEXT NOT NULL,
    -- First account ever created is the admin; self-signed-up
    -- accounts start unapproved and can't log in until the admin
    -- approves them from Settings.
    is_admin INTEGER NOT NULL DEFAULT 0,
    approved INTEGER NOT NULL DEFAULT 0
);

-- WebAuthn passkeys: one row per registered credential. credential_id
-- and public_key are stored as the base64url/raw bytes the webauthn
-- library emits; sign_count backs clone detection.
CREATE TABLE IF NOT EXISTS passkeys (
    credential_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    public_key BLOB NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    label TEXT
);
CREATE INDEX IF NOT EXISTS idx_passkeys_user ON passkeys(user_id);

CREATE TABLE IF NOT EXISTS steps (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_steps_user_date ON steps(user_id, local_date);

-- ponytail: raw heart_rate_record_series_table is ~170k rows/year of
-- beat samples; a dashboard/coach only needs the daily shape, so
-- ingestion aggregates to one row/day instead of storing every beat.
-- Per-exercise-session samples are kept separately for HR-zone
-- analysis, see exercise_hr_samples below.
CREATE TABLE IF NOT EXISTS heart_rate_daily (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    avg_bpm REAL,
    min_bpm INTEGER,
    max_bpm INTEGER,
    sample_count INTEGER,
    PRIMARY KEY (user_id, local_date)
);

CREATE TABLE IF NOT EXISTS resting_heart_rate (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    time_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    bpm INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rhr_user_date ON resting_heart_rate(user_id, local_date);

-- The garmin_* columns are Garmin's own nightly summary, carried in
-- the same get_sleep_data payload the stages come from. sleep_score
-- is Garmin's real score, which beats metrics.score_sleep's
-- stage-derived approximation whenever it's there (see
-- metrics.sleep_for_date); the rest are signals with no equivalent
-- anywhere else. All nullable -- HC-era rows and nights Garmin hasn't
-- scored yet simply don't have them. Added after the table shipped,
-- so init_db ALTERs them in for existing databases.
CREATE TABLE IF NOT EXISTS sleep_sessions (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    title TEXT,
    notes TEXT,
    sleep_score INTEGER,
    avg_sleep_hrv REAL,
    avg_spo2 REAL,
    avg_respiration REAL,
    lowest_respiration REAL,
    highest_respiration REAL
);
CREATE INDEX IF NOT EXISTS idx_sleep_user_date ON sleep_sessions(user_id, local_date);

CREATE TABLE IF NOT EXISTS sleep_stages (
    parent_uuid TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    stage_start_utc TEXT NOT NULL,
    stage_end_utc TEXT NOT NULL,
    stage_type INTEGER NOT NULL,
    PRIMARY KEY (parent_uuid, stage_start_utc)
);
CREATE INDEX IF NOT EXISTS idx_sleep_stages_parent ON sleep_stages(parent_uuid);

-- What happened through the night, sample by sample (sleep_analysis.py):
-- heart rate (Garmin's sleep payload every ~2 min, and the phone's
-- export per minute), blood oxygen and breathing when the watch
-- records them, restless moments. Kept for the sleep windows only.
CREATE TABLE IF NOT EXISTS sleep_samples (
    user_id INTEGER NOT NULL REFERENCES users(id),
    ts_utc TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('hr', 'spo2', 'resp', 'restless')),
    value REAL NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (user_id, kind, ts_utc, source)
);

CREATE TABLE IF NOT EXISTS exercise_sessions (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    exercise_type INTEGER,
    title TEXT,
    notes TEXT,
    rpe REAL,
    -- Manual correction from the Sessions page: Garmin's HC-written
    -- exercise_type is unreliable (observed mislabeling treadmill/
    -- calisthenics as Baseball/Gymnastics on real data). Never
    -- touched by ingestion upserts (not in parse_health_connect's
    -- column list), so it survives every re-ingest.
    label_override TEXT
);
CREATE INDEX IF NOT EXISTS idx_exercise_user_date ON exercise_sessions(user_id, local_date);

-- Per-exercise-session HR samples (bounded to workout windows only,
-- not the full-day firehose) -- backs HR-zone analysis on the
-- Sessions page.
CREATE TABLE IF NOT EXISTS exercise_hr_samples (
    exercise_uuid TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    epoch_utc TEXT NOT NULL,
    bpm INTEGER NOT NULL,
    PRIMARY KEY (exercise_uuid, epoch_utc)
);
CREATE INDEX IF NOT EXISTS idx_exercise_hr_parent ON exercise_hr_samples(exercise_uuid);

-- GPS route points per exercise session (Health Connect's
-- ExerciseRoute). Empty until/unless the source app is granted route
-- permission -- ingested proactively (same "sparse now, ready when
-- logged" posture as hydration/nutrition), but unlike those, whether
-- this ever populates depends on a permission this project doesn't
-- control.
CREATE TABLE IF NOT EXISTS exercise_route_points (
    exercise_uuid TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    epoch_utc TEXT NOT NULL,
    latitude REAL NOT NULL,
    longitude REAL NOT NULL,
    altitude_m REAL,
    PRIMARY KEY (exercise_uuid, epoch_utc)
);
CREATE INDEX IF NOT EXISTS idx_route_parent ON exercise_route_points(exercise_uuid);

-- Garmin-API-only signals (no Health Connect equivalent): one row
-- per (user, day), fetched alongside sleep/activities in
-- ingest/garmin_api.py. All three feed training.compute_status
-- votes and the LLM payload.
CREATE TABLE IF NOT EXISTS garmin_hrv (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    last_night_avg REAL,
    weekly_avg REAL,
    status TEXT,
    PRIMARY KEY (user_id, local_date)
);

CREATE TABLE IF NOT EXISTS garmin_training_readiness (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    score INTEGER,
    level TEXT,
    feedback_long TEXT,
    PRIMARY KEY (user_id, local_date)
);

-- Body battery is a running energy-level gauge, not a morning score
-- like the two above -- context for the LLM/dashboard, not a
-- training.compute_status vote.
CREATE TABLE IF NOT EXISTS garmin_body_battery (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    charged INTEGER,
    drained INTEGER,
    highest INTEGER,
    lowest INTEGER,
    PRIMARY KEY (user_id, local_date)
);

-- Context only, like body battery -- deliberately not a
-- training.compute_status vote (would double-count with the
-- training-readiness vote, which already factors stress history in).
CREATE TABLE IF NOT EXISTS garmin_stress (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    avg_level INTEGER,
    max_level INTEGER,
    PRIMARY KEY (user_id, local_date)
);

-- Garmin Connect's own daily hydration total (usersummary-service
-- hydration/daily), logged via the Garmin Connect app or a watch
-- widget. Kept separate from the Health-Connect-derived `hydration`
-- table on purpose: that one is summed across every row for the
-- day, and a second, independent per-day total sharing that table
-- would double the day's water rather than replace it. Reconciled
-- at read time instead -- see metrics.daily_wellness and
-- progress.intake_for_date -- with Garmin preferred when present,
-- since it is why this table exists: MyFitnessPal's water total
-- reaches the Health Connect export a day later than its meals do,
-- confirmed structural across exports days apart, while Garmin's
-- API returns a completed day's true total the moment it is asked,
-- no export snapshot in between.
CREATE TABLE IF NOT EXISTS garmin_hydration (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    volume_ml REAL,
    PRIMARY KEY (user_id, local_date)
);

-- Garmin's own whole-day rollup (get_stats). Its field names are the
-- one set the client library models explicitly (garminconnect.typed
-- .DailyStats), so unlike the undocumented endpoints below these are
-- verified rather than guessed. Its real value is freshness: steps
-- and resting HR land here for TODAY, while the Health Connect export
-- carrying the same numbers only syncs overnight and so runs a day
-- behind (see metrics.daily_wellness, which prefers HC when it has
-- the day and falls back to this).
CREATE TABLE IF NOT EXISTS garmin_daily_summary (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    total_steps INTEGER,
    daily_step_goal INTEGER,
    total_distance_m REAL,
    resting_hr INTEGER,
    min_hr INTEGER,
    max_hr INTEGER,
    total_kcal REAL,
    active_kcal REAL,
    bmr_kcal REAL,
    moderate_intensity_min INTEGER,
    vigorous_intensity_min INTEGER,
    floors_ascended REAL,
    active_seconds INTEGER,
    sedentary_seconds INTEGER,
    highly_active_seconds INTEGER,
    PRIMARY KEY (user_id, local_date)
);

-- Context only, like body battery/stress -- these four ride the same
-- undocumented wellness endpoints as the tables above (no official
-- Garmin API schema), so field-name mismatches show up as NULLs here
-- rather than a crash; see ingest/garmin_api.py's upsert_* docstrings
-- for the caveat on each.
CREATE TABLE IF NOT EXISTS garmin_respiration (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    avg_waking REAL,
    avg_sleep REAL,
    highest REAL,
    lowest REAL,
    PRIMARY KEY (user_id, local_date)
);

CREATE TABLE IF NOT EXISTS garmin_spo2 (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    average INTEGER,
    lowest INTEGER,
    PRIMARY KEY (user_id, local_date)
);

CREATE TABLE IF NOT EXISTS garmin_intensity_minutes (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    moderate_min INTEGER,
    vigorous_min INTEGER,
    weekly_goal_min INTEGER,
    PRIMARY KEY (user_id, local_date)
);

-- VO2max: even Garmin's own client library warns this endpoint has no
-- stable typed schema (bundles per-sport breakdowns under keys like
-- "generic"/"cycling" that vary by device/account) -- one value per
-- day regardless, most-recently-fetched wins.
CREATE TABLE IF NOT EXISTS garmin_vo2max (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    value REAL,
    fitness_age REAL,
    PRIMARY KEY (user_id, local_date)
);

-- Legacy: the single watch workout earlier versions pushed per user.
-- garmin_api.plan_week_ahead deletes its workout and empties it once;
-- garmin_planned_workouts below replaced it.
CREATE TABLE IF NOT EXISTS garmin_workout_pushes (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    workout_id TEXT NOT NULL,
    local_date TEXT NOT NULL
);

-- One Garmin workout per planned day, the whole week ahead (see
-- garmin_api.sync_planned_workout). ``signature`` is a hash of what
-- was pushed, so the morning run only replaces a day's workout when its
-- decision actually differs from it.
CREATE TABLE IF NOT EXISTS garmin_planned_workouts (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    workout_id TEXT NOT NULL,
    signature TEXT NOT NULL,
    -- What was sent, to tell an edit made in Garmin Connect from our
    -- own workout (watch_sync.py): the session type and the step list
    -- with the slot each step came from. NULL on rows from before.
    kind TEXT,
    shape TEXT,
    PRIMARY KEY (user_id, local_date)
);

-- Counts changed in Garmin Connect and imported (watch_sync.py): a
-- library move's fixed amount, or 'rounds' for the number of tours,
-- per session type and kettlebell circuit ('' = all). Applied by
-- custom_moves.apply; the level no longer moves an overridden count.
CREATE TABLE IF NOT EXISTS slot_overrides (
    user_id INTEGER NOT NULL REFERENCES users(id),
    session_type TEXT NOT NULL,
    circuit TEXT NOT NULL DEFAULT '',
    slot TEXT NOT NULL,
    amount INTEGER NOT NULL,
    PRIMARY KEY (user_id, session_type, circuit, slot)
);

-- What was imported from Garmin Connect, in words, for the Programme
-- page ("tu as ajoute ... sur Garmin : repris dans ton programme").
CREATE TABLE IF NOT EXISTS watch_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    session_type TEXT,
    change TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Earned Garmin Connect badges, surfaced as achievements (see
-- achievements.py's _garmin_badge_items) instead of a separate
-- "Garmin badges" section -- one unified Trophees page/history.
CREATE TABLE IF NOT EXISTS garmin_badges (
    user_id INTEGER NOT NULL REFERENCES users(id),
    badge_key TEXT NOT NULL,
    name TEXT NOT NULL,
    earned_date TEXT NOT NULL,
    PRIMARY KEY (user_id, badge_key)
);

-- Opt-in only (settings.track_menstrual_cycle) -- never fetched
-- otherwise. phase is a best-effort extraction (see
-- ingest/garmin_api.py:upsert_menstrual_cycle) from an endpoint with
-- no typed wrapper or test fixture upstream; context for the LLM
-- only, never a hard training/nutrition rule.
CREATE TABLE IF NOT EXISTS garmin_menstrual_cycle (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    phase TEXT,
    PRIMARY KEY (user_id, local_date)
);

CREATE TABLE IF NOT EXISTS weight (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    time_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    kg REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_weight_user_date ON weight(user_id, local_date);

CREATE TABLE IF NOT EXISTS body_fat (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    time_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    percentage REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_body_fat_user_date ON body_fat(user_id, local_date);

CREATE TABLE IF NOT EXISTS lean_body_mass (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    time_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    kg REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lean_mass_user_date ON lean_body_mass(user_id, local_date);

CREATE TABLE IF NOT EXISTS active_calories (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    kcal REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_active_cal_user_date ON active_calories(user_id, local_date);

CREATE TABLE IF NOT EXISTS basal_metabolic_rate (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    time_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    kcal_per_day REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bmr_user_date ON basal_metabolic_rate(user_id, local_date);

CREATE TABLE IF NOT EXISTS nutrition (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    meal_type INTEGER,
    calories REAL,
    protein_g REAL,
    carbs_g REAL,
    fat_g REAL
);
CREATE INDEX IF NOT EXISTS idx_nutrition_user_date ON nutrition(user_id, local_date);

CREATE TABLE IF NOT EXISTS hydration (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    volume_ml REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hydration_user_date ON hydration(user_id, local_date);

CREATE TABLE IF NOT EXISTS distance (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    meters REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_distance_user_date ON distance(user_id, local_date);

CREATE TABLE IF NOT EXISTS floors_climbed (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    floors REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_floors_user_date ON floors_climbed(user_id, local_date);

CREATE TABLE IF NOT EXISTS elevation_gained (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    meters REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_elevation_user_date ON elevation_gained(user_id, local_date);

-- Device-computed total daily energy expenditure (BMR + activity).
-- Preferred over active_calories + a BMR formula for calorie-balance
-- math whenever the device actually reports it.
CREATE TABLE IF NOT EXISTS total_calories_burned (
    uuid TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    kcal REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_total_cal_user_date ON total_calories_burned(user_id, local_date);

-- Daily training-load model (Fitness/Fatigue/Form, intervals.icu
-- style). Per-session duration * max(1 + level/10, rpe/5): the
-- prescribed level drives planned sessions, a cleaned RPE (see
-- parse_health_connect.py's _clean_rpe) raises unplanned efforts.
CREATE TABLE IF NOT EXISTS training_load (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    daily_load REAL NOT NULL,
    ctl REAL NOT NULL,
    atl REAL NOT NULL,
    tsb REAL NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

-- Ingestion health check: one row per table per run, shown on the
-- dashboard's Settings/Status page.
CREATE TABLE IF NOT EXISTS ingest_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    ran_at TEXT NOT NULL,
    table_name TEXT NOT NULL,
    row_count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingest_runs_user ON ingest_runs(user_id);
CREATE INDEX IF NOT EXISTS idx_ingest_runs_user_table ON ingest_runs(user_id, table_name, ran_at);

-- Which days the latest Health Connect export actually reached, per
-- table. Without this, a day the export never covered and a day the
-- athlete genuinely ate nothing are the same thing here -- zero rows
-- -- and the coach reads the second meaning off the first, telling
-- someone who ate normally that they were 1200 kcal short.
CREATE TABLE IF NOT EXISTS hc_export_coverage (
    user_id INTEGER NOT NULL REFERENCES users(id),
    table_name TEXT NOT NULL,
    first_date TEXT NOT NULL,
    last_date TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (user_id, table_name)
);

-- How the session actually felt, asked the evening after it.
-- The leveling loop was open until this table existed: levels moved on
-- the MORNING's readiness alone and never learned whether the session
-- that followed was too hard, too easy or right. One row per day, so
-- answering twice corrects rather than duplicates.
CREATE TABLE IF NOT EXISTS session_feedback (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    session_type TEXT NOT NULL,
    rating TEXT NOT NULL CHECK (rating IN ('easy', 'right', 'hard')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);
CREATE INDEX IF NOT EXISTS idx_session_feedback_type
    ON session_feedback(user_id, session_type, local_date);

-- Private body photos (body.py). The image itself never lives in the
-- database: it is stored encrypted on disk under data/body-photos and
-- only its file name is kept here, so a copy of the database (backup,
-- Drive sync, a support question) carries no picture. Owner-only by
-- construction: every query filters on user_id, admins included.
CREATE TABLE IF NOT EXISTS body_photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    pose TEXT NOT NULL CHECK (pose IN ('front', 'side', 'back')),
    file_name TEXT NOT NULL UNIQUE,
    analysis TEXT,
    analysis_error TEXT,
    analyzed_at TEXT,
    model TEXT
);
CREATE INDEX IF NOT EXISTS idx_body_photos_user
    ON body_photos(user_id, local_date);

-- Rule-engine state, replacing garmin-coach's levels.json.
-- red_streak/deload_until back the deload guardrail (training.py):
-- 3 reds in a row forces a deload week, tracked per session type.
CREATE TABLE IF NOT EXISTS levels (
    user_id INTEGER NOT NULL REFERENCES users(id),
    session_type TEXT NOT NULL,
    level INTEGER NOT NULL,
    red_streak INTEGER NOT NULL DEFAULT 0,
    deload_until TEXT,
    PRIMARY KEY (user_id, session_type)
);

-- History of triggered deload weeks, one row per event. Used by the
-- "Deload Warrior" achievement (survived a deload = its window ended)
-- and available for a future deload-history view.
CREATE TABLE IF NOT EXISTS deload_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    session_type TEXT NOT NULL,
    triggered_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    -- "red_streak" (3 reds in a row) or "tsb" (critical Training
    -- Stress Balance). NULL for events logged before this column
    -- existed -- see init_db's migration.
    trigger TEXT
);
CREATE INDEX IF NOT EXISTS idx_deload_events_user ON deload_events(user_id);

-- Xbox-Gamerscore-style achievement system. ACHIEVEMENTS in
-- achievements.py is the static registry (name/tier/points); this
-- table only records which keys have been unlocked and when.
CREATE TABLE IF NOT EXISTS achievements (
    user_id INTEGER NOT NULL REFERENCES users(id),
    key TEXT NOT NULL,
    unlocked_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);

-- Auditable XP transaction log backing the Player Level system
-- (achievements.py: xp_total/player_level). Every grant is one row
-- with a human-readable reason, so the level shown on the dashboard
-- is never an opaque number -- it's the sum of a visible, browsable
-- ledger (surfaced on the Achievements page).
CREATE TABLE IF NOT EXISTS xp_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    date TEXT NOT NULL,
    source TEXT NOT NULL,
    amount INTEGER NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_xp_ledger_user_date ON xp_ledger(user_id, date);

-- Tunable goal/config values, editable from the Settings page.
CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER NOT NULL REFERENCES users(id),
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);

-- Replaces garmin-coach's append-only history.log.
-- Meals estimated from a photo (meals.py). The photo itself is never
-- kept; ``added`` = written into nutrition as smartcoach-meal-<id>.
-- How the person says they slept (sleep_feedback.py), per wake-up day:
-- the sleep vote follows it over the watch's score.
CREATE TABLE IF NOT EXISTS sleep_feedback (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    rating TEXT NOT NULL CHECK (rating IN ('good', 'ok', 'bad')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

-- "Faire quand meme" on Today: the planned session sent to the watch
-- on a day the coach cancelled or lightened it (day_actions.py). The
-- coach's own decision (coach_log) is left as it was.
CREATE TABLE IF NOT EXISTS day_overrides (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    session_type TEXT NOT NULL,
    level INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

-- Medications and supplements, their doses taken or skipped, and the
-- reminders sent for each dose (meds.py, run_meds.py).
CREATE TABLE IF NOT EXISTS meds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    dose TEXT NOT NULL DEFAULT '',
    times TEXT NOT NULL,
    weekdays TEXT NOT NULL DEFAULT '0123456',
    repeat_min INTEGER NOT NULL DEFAULT 15,
    active INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS med_log (
    user_id INTEGER NOT NULL REFERENCES users(id),
    med_id INTEGER NOT NULL,
    local_date TEXT NOT NULL,
    slot TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('taken', 'skipped')),
    at TEXT NOT NULL,
    PRIMARY KEY (user_id, med_id, local_date, slot)
);
CREATE TABLE IF NOT EXISTS med_reminders (
    user_id INTEGER NOT NULL REFERENCES users(id),
    med_id INTEGER NOT NULL,
    local_date TEXT NOT NULL,
    slot TEXT NOT NULL,
    sent_count INTEGER NOT NULL,
    last_sent TEXT NOT NULL,
    PRIMARY KEY (user_id, med_id, local_date, slot)
);

-- A day's food totals typed in by hand from MyFitnessPal, until Health
-- Connect has them (nutrition_fixes.py).
CREATE TABLE IF NOT EXISTS nutrition_fixes (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    calories REAL NOT NULL,
    protein_g REAL,
    carbs_g REAL,
    fat_g REAL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

-- A missed session moved to the next day, a rest day in the plan
-- (missed_sessions.py): that day then plans it like a training day.
CREATE TABLE IF NOT EXISTS postponed_sessions (
    user_id INTEGER NOT NULL REFERENCES users(id),
    from_date TEXT NOT NULL,
    to_date TEXT NOT NULL,
    session_type TEXT NOT NULL,
    start TEXT,
    duration_min INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, to_date)
);

-- Waist circumference entered by hand on the Corps page (waist.py).
-- The day's three quests (quests.py), picked once and kept: their XP
-- is in xp_ledger under source "quest:<key>".
CREATE TABLE IF NOT EXISTS daily_quests (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    keys TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

CREATE TABLE IF NOT EXISTS waist_measurements (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    cm REAL NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

-- Every notification pushed to the phone (sent_log.py), failed ones
-- too (ok = 0), for the Messages page.
CREATE TABLE IF NOT EXISTS sent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    sent_utc TEXT NOT NULL,
    local_date TEXT NOT NULL,
    local_time TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS sent_messages_user_date
    ON sent_messages (user_id, local_date);

CREATE TABLE IF NOT EXISTS meal_estimates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    kind TEXT NOT NULL,
    analysis TEXT NOT NULL,
    added INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    -- The food diary's nutrition uuids (JSON list) this estimate was
    -- matched to (added = 2), so one diary meal matches one estimate;
    -- otherwise the ones the person said were another meal.
    diary_uuids TEXT,
    -- Sent to NutriTrace as one entry per macro (JSON: "target", the
    -- grams per macro, and "done", the macros NutriTrace has), so a
    -- send cut short sends only the rest.
    nutritrace_sent TEXT
);

-- What was actually done on a day, as the person declared it on the
-- Sessions page (done_sessions.py): a session type, 'other' (another
-- activity) or 'none'. Wins over what the recorded activity suggests.
CREATE TABLE IF NOT EXISTS session_done (
    user_id INTEGER NOT NULL REFERENCES users(id),
    local_date TEXT NOT NULL,
    session_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

-- The person's own changes to their circuits (custom_moves.py): moves
-- of their own, and library moves taken out. circuit '' = every
-- circuit of the type; 'A'/'B' = one kettlebell circuit.
CREATE TABLE IF NOT EXISTS custom_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    session_type TEXT NOT NULL,
    circuit TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    cue TEXT NOT NULL DEFAULT '',
    unit TEXT NOT NULL CHECK (unit IN ('reps', 'sec')),
    amount INTEGER NOT NULL,
    placement TEXT NOT NULL CHECK (placement IN ('round', 'end')),
    garmin_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_custom_moves_user
    ON custom_moves(user_id, session_type);
-- A programme move replaced by another of its family (custom_moves
-- swaps): the slot keeps its amount and its place, the move changes.
-- The level each session type was given on a day (training.plan_day):
-- decided once, so a second run of the morning, or a planning changed
-- and changed back, never moves it again.
CREATE TABLE IF NOT EXISTS level_days (
    user_id INTEGER NOT NULL REFERENCES users(id),
    session_type TEXT NOT NULL,
    local_date TEXT NOT NULL,
    decision TEXT NOT NULL,
    PRIMARY KEY (user_id, session_type, local_date)
);

-- How each move of a guided session felt (move_memory): its own level
-- is read back from these.
CREATE TABLE IF NOT EXISTS move_feedback (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    session_type TEXT NOT NULL,
    slot TEXT NOT NULL,
    move_key TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('easy', 'ok', 'hard')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date, session_type, slot)
);

-- Moves replaced, skipped or marked to avoid (move_memory).
CREATE TABLE IF NOT EXISTS move_taste (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    session_type TEXT NOT NULL,
    slot TEXT NOT NULL,
    move_key TEXT NOT NULL,
    signal TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date, session_type, slot, move_key)
);

-- Evenings whose session is done in its short version (habits).
CREATE TABLE IF NOT EXISTS short_days (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

CREATE TABLE IF NOT EXISTS slot_swaps (
    user_id INTEGER NOT NULL REFERENCES users(id),
    session_type TEXT NOT NULL,
    circuit TEXT NOT NULL DEFAULT '',
    slot TEXT NOT NULL,
    variant_key TEXT NOT NULL,
    PRIMARY KEY (user_id, session_type, circuit, slot)
);

CREATE TABLE IF NOT EXISTS removed_moves (
    user_id INTEGER NOT NULL REFERENCES users(id),
    session_type TEXT NOT NULL,
    circuit TEXT NOT NULL DEFAULT '',
    slot TEXT NOT NULL,
    PRIMARY KEY (user_id, session_type, circuit, slot)
);

CREATE TABLE IF NOT EXISTS coach_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    status TEXT,
    session_type TEXT,
    level INTEGER,
    message TEXT NOT NULL,
    -- What the day actually asked for: train (the scheduled session at
    -- its level), recovery (an easy flat walk instead) or rest (no
    -- session). session_type stays the scheduled type, so a rest day
    -- is told apart from a skipped one -- a missed session during an
    -- illness is not something to nag about. NULL on older rows = train.
    tier TEXT,
    -- Why, in words, so the dashboard and a regenerated message can say
    -- it without re-deriving a decision that depended on that morning.
    tier_reason TEXT,
    level_reason TEXT,
    -- On a recovery day: gentle (flat walk, back from a rest day) or
    -- active (uphill walk on a red day at the floor level). NULL on
    -- older rows = gentle.
    recovery_kind TEXT,
    -- What the session asked for (session_history.snapshot): tours,
    -- moves and counts, own moves included. NULL on rest days and on
    -- rows logged before it existed (the history rebuilds those).
    values_json TEXT,
    -- Set when an adaptation approved during the day changed this row
    -- (day_actions.adapt_today): the morning's tier, tier_reason and
    -- recovery_kind as JSON, so "keep the original plan" can put them
    -- back. NULL = the row is the morning's decision as made.
    adapted_from TEXT
);
CREATE INDEX IF NOT EXISTS idx_coach_log_user_date ON coach_log(user_id, local_date);

-- Real loads (kg x reps or duration) logged during guided sessions, with PR flags.
CREATE TABLE IF NOT EXISTS exercise_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    session_type TEXT,
    move_key TEXT NOT NULL,
    move_name TEXT NOT NULL,
    set_index INTEGER NOT NULL DEFAULT 1,
    weight_kg REAL,
    reps INTEGER,
    duration_sec INTEGER,
    is_pr INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exercise_logs_user_move ON exercise_logs(user_id, move_key, local_date);

-- Sensitive areas / temporary injuries that adapt exercise selection & coaching context.
CREATE TABLE IF NOT EXISTS injuries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    muscle TEXT NOT NULL,
    note TEXT,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_injuries_user_active ON injuries(user_id, active, end_date);

-- Travel / vacation periods (bodyweight fallback, muted routine nudges, frozen streak).
CREATE TABLE IF NOT EXISTS travel_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    -- A holiday with no session at all, instead of sessions without
    -- equipment.
    rest_only INTEGER NOT NULL DEFAULT 0,
    bodyweight_only INTEGER NOT NULL DEFAULT 1,
    mute_nudges INTEGER NOT NULL DEFAULT 1,
    freeze_streak INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_travel_user_dates ON travel_periods(user_id, start_date, end_date);

-- Saved favorite meals / snacks for 1-tap logging.
CREATE TABLE IF NOT EXISTS meal_favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    kcal INTEGER NOT NULL,
    protein_g INTEGER NOT NULL DEFAULT 0,
    carbs_g INTEGER NOT NULL DEFAULT 0,
    fat_g INTEGER NOT NULL DEFAULT 0,
    meal_type INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_meal_fav_user ON meal_favorites(user_id, name);

-- Planned high-calorie days buffered across the Mon-Sun week (calorie banking).
CREATE TABLE IF NOT EXISTS calorie_bank (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_date TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    extra_kcal INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, event_date)
);
CREATE INDEX IF NOT EXISTS idx_calorie_bank_user_date ON calorie_bank(user_id, event_date);

-- Quick daily lifestyle/feeling tags feeding personal correlation detection.
CREATE TABLE IF NOT EXISTS day_tags (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    tag TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date, tag)
);
CREATE INDEX IF NOT EXISTS idx_day_tags_user_date ON day_tags(user_id, local_date);

-- Short-term or durable user notes remembered by the coach & morning brief.
CREATE TABLE IF NOT EXISTS coach_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    note TEXT NOT NULL,
    expires_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_coach_memory_user ON coach_memory(user_id, expires_at);

-- Privacy-safe friendly cheers between opted-in household accounts.
CREATE TABLE IF NOT EXISTS social_nudges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    to_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'cheer',
    message TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_social_nudges_to ON social_nudges(to_user_id, created_at);

-- Lab biomarker vault (blood panels & longevity markers).
CREATE TABLE IF NOT EXISTS biomarkers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    marker_key TEXT NOT NULL,
    name TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    opt_low REAL,
    opt_high REAL,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_biomarkers_user ON biomarkers(user_id, marker_key, local_date DESC);

-- Blood pressure measurements (clinical vault & morning card).
CREATE TABLE IF NOT EXISTS blood_pressure (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    systolic INTEGER NOT NULL,
    diastolic INTEGER NOT NULL,
    pulse INTEGER,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bp_user ON blood_pressure(user_id, local_date DESC);

-- Daily joint stiffness / early-warning scores (0-3) driving prehab & swaps.
CREATE TABLE IF NOT EXISTS joint_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    joint_key TEXT NOT NULL,
    severity INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, local_date, joint_key)
);
CREATE INDEX IF NOT EXISTS idx_joint_signals_user ON joint_signals(user_id, local_date DESC);

-- Pinned biomechanical form cues and short-clip check summaries per exercise.
CREATE TABLE IF NOT EXISTS form_cues (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    exercise_key TEXT NOT NULL,
    cue TEXT NOT NULL,
    analysis_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, exercise_key)
);

-- N=1 self-experiments & daily adherence logs + graduated personal playbook rules.
CREATE TABLE IF NOT EXISTS experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    protocol_key TEXT,
    target_days INTEGER NOT NULL DEFAULT 14,
    start_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    summary TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_experiments_user ON experiments(user_id, status, id DESC);

CREATE TABLE IF NOT EXISTS experiment_logs (
    experiment_id INTEGER NOT NULL REFERENCES experiments(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    adhered INTEGER NOT NULL DEFAULT 1,
    note TEXT,
    PRIMARY KEY (experiment_id, local_date)
);

CREATE TABLE IF NOT EXISTS playbook_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    rule TEXT NOT NULL,
    impact TEXT,
    source TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_playbook_user ON playbook_rules(user_id, id DESC);

-- 2-second quick capture audit log (iOS Shortcuts / Android Quick Tiles / bar).
CREATE TABLE IF NOT EXISTS quick_captures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    source TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    parsed_kind TEXT NOT NULL,
    parsed_summary TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quick_captures_user ON quick_captures(user_id, id DESC);

-- Deterministic live adaptation & undo audit trail.
CREATE TABLE IF NOT EXISTS adaptation_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    trigger_label TEXT NOT NULL,
    effects TEXT NOT NULL,
    undo_kind TEXT,
    undone INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_adaptation_log_user ON adaptation_log(user_id, id DESC);

-- Per-day intra-day signals, storm mode, overrides and Garmin sync approval key.
CREATE TABLE IF NOT EXISTS day_signals (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    local_date TEXT NOT NULL,
    last_coffee_hhmm TEXT,
    meeting_hours INTEGER,
    storm_mode TEXT,
    overrides_json TEXT,
    approved_sync_key TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);
"""

# Per-user weekly plan: weekday ("0"=Monday ... "6"=Sunday) -> session
# template. session_type null = day outside the leveling system (rest,
# free activity); title/start/duration still drive the calendar event.
# Default mirrors the original hardcoded week; each user edits their
# own copy in Settings.
DEFAULT_SCHEDULE = {
    "0": {"session_type": "treadmill",
          "title": "Tapis - marche rapide inclinee",
          "start": "20:00", "duration_min": 30},
    "1": {"session_type": "lower_body", "title": "Muscu bas du corps",
          "start": "20:00", "duration_min": 30},
    "2": {"session_type": "treadmill",
          "title": "Tapis - marche rapide inclinee",
          "start": "20:00", "duration_min": 30},
    "3": {"session_type": "upper_body",
          "title": "Muscu haut du corps + gainage",
          "start": "20:00", "duration_min": 30},
    "4": {"session_type": "treadmill",
          "title": "Tapis - marche rapide inclinee",
          "start": "20:00", "duration_min": 30},
    "5": {"session_type": "calisthenics",
          "title": "Calisthenie full body",
          "start": "20:00", "duration_min": 30},
    "6": {"session_type": None, "title": "Velo en famille",
          "start": "09:00", "duration_min": 90},
}

DEFAULT_SETTINGS = {
    # Local calendar-day boundaries for sleep/steps/nutrition are
    # computed in this timezone (HC's per-record zone_offset isn't
    # persisted since the user has a single home timezone).
    "timezone": "Europe/Paris",
    "language": "fr",  # "fr" or "en" -- coaching message language
    # Dashboard accent colour: "teal" or "blue" (web/static/theme.css).
    "accent": "teal",
    "step_goal": "10000",
    # Daily floors and weekly intensity minutes: the other two goals the
    # movement summary judges yesterday against (150 is the WHO/Garmin
    # weekly default for moderate minutes).
    "floors_goal": "10",
    # "1": the person sits at a desk on weekdays, so the coach adds a
    # silent, invisible desk break (desk.py) and an afternoon nudge.
    "desk_job": "1",
    # "1": the morning check-in asks how the night was (sleep_feedback).
    "ask_sleep": "1",
    # "1": for someone logging meals in MyFitnessPal, the evening
    # check-in reminds to open it so the day reaches Health Connect
    # before the nightly export (run_checkin._food_diary_lines).
    "remind_mfp_sync": "1",
    # Morning message: "texte" (written by the model from the review of
    # yesterday, the changes and tonight) or "fiche" (the same points,
    # assembled without a model).
    "message_style": "texte",
    # Who writes the morning message: "auto" (Ollama when the chat has
    # one), "ollama" or "claude".
    "message_writer": "auto",
    # Kettlebell weight in kg ("" = bodyweight only). With one set, the
    # circuits swap to loaded ladders (exercise_library.py).
    "kettlebell_kg": "",
    # "1": nothing above the head (exercise_library.LOW_CEILING).
    "low_ceiling": "0",
    # Which kettlebell circuits the person does: only "A" (the default:
    # it covers what B did, plus the back and the legs), only "B", or
    # "AB" alternating day by day (training.kettlebell_circuit).
    "kettlebell_circuits": "A",
    "intensity_weekly_goal_min": "150",
    "protein_target_g_per_kg": "1.8",
    "fat_target_g_per_kg": "0.9",
    "hydration_target_ml_per_kg": "35",
    "target_weight_kg": "",
    "weekly_weight_change_kg": "-0.4",
    # A fixed daily calorie target (kcal), set by hand or from the chat;
    # empty = computed from the expenditure and weekly_weight_change_kg
    # (progress.macro_targets).
    "calorie_target_fixed_kcal": "",
    "height_cm": "",
    "age_years": "",
    "sex": "",
    "bmr_manual_kcal": "",
    # "YYYY-MM-DD" while the person says they are ill, "" otherwise.
    # Self-report beats inference: no sensor knows about a sore throat,
    # and a watch that keeps prescribing the same treadmill session to
    # someone in bed has lost them.
    "sick_until": "",
    # "1" (default): TDEE trusts the device's own trailing-7-day
    # total_calories_burned average outright -- it already bundles
    # the device's basal estimate with real measured activity, and
    # is usually the better number. "0": ignore it and rebuild TDEE
    # from bmr_for_date (manual override, if set, otherwise the
    # formula) + measured active_calories instead -- for someone who
    # has good reason to distrust the device's basal component
    # specifically (bmr_manual_kcal has no effect at all while this
    # stays "1", since the device total is never broken back down
    # into its basal and activity parts to swap just one out).
    "trust_device_tdee": "1",
    # What the calorie target starts from (progress.tdee_estimate):
    # "montre" = the watch's expenditure without the workouts;
    # "bmr_actif" = the basal rate + the watch's active calories (what an
    # unticked trust_device_tdee used to mean); "formule" = no watch at
    # all, Mifflin-St Jeor (or bmr_manual_kcal) x activity_factor.
    # Empty = follow trust_device_tdee, as before this setting.
    "tdee_method": "",
    # Daily activity outside the workouts, for "formule": 1.2 sitting
    # most of the day, 1.3 sitting with some walking (~7,000 steps),
    # 1.4 on your feet a lot, 1.5 physical work.
    "activity_factor": "1.3",
    "rclone_remote": "",  # this user's Drive folder (multi-user: one export per person)
    "calendar_name": "",  # this user's target Google Calendar display name
    "ntfy_topic": "",  # this user's own ntfy topic (falls back to env NTFY_TOPIC)
    # Address the phone reaches the dashboard at (e.g. https://coach.mondomaine.fr
    # or http://192.168.1.20:8080), for the one-tap buttons in notifications.
    # Falls back to env PUBLIC_URL.
    "public_url": "",
    "schedule": json.dumps(DEFAULT_SCHEDULE),
    # Max session duration: sessions stay dense and short by default;
    # raise this to let high levels extend the session instead.
    # Long enough for a 5-round circuit (~42 min) or a walk that has
    # stopped getting steeper or faster; was 30.
    "session_cap_min": "40",
    # The treadmill's steepest setting: the walk climbs to it (training.
    # treadmill_values) before going faster.
    "treadmill_max_incline_pct": "15",
    # Calendar checked for real-life conflicts before pushing tonight's
    # session (gcal.find_available_start) -- "primary" (the account's
    # main calendar) if unset. Only relevant if calendar_name differs
    # from where the user's actual day lives.
    "busy_calendar_name": "",
    # City for the weather context (Open-Meteo, geocoded fresh each
    # ingest run) -- e.g. "Lyon,FR". Empty disables the feature.
    "city": "",
    # Opt-in: fetches Garmin's menstrual cycle data (unofficial API,
    # unverified field names) as LLM context only, never ingested
    # otherwise.
    "track_menstrual_cycle": "0",
    # Opt-in household leaderboard (streak/steps/quests only, never health data).
    "social_opt_in": "0",
    # JSON customizing Today card order & collapsed state (empty = default layout).
    "home_layout": "",
    # "1": send Sunday evening weekly review push summary.
    "sunday_review_push": "1",
    # NutriTrace real-time food & body stats sync (optional per-user override).
    "nutritrace_url": "",
    "nutritrace_api_token": "",
    "nutritrace_webhook_secret": "",
    "nutritrace_last_webhook": "",
    # Lumen OS & 6 adaptive smart-coaching engines.
    "periodization_phase": "recomp",
    "periodization_start": "",
    "periodization_weeks": "12",
    "desk_hours_default": "8",
    "quick_capture_token": "",
    "tz_shift_preset": "home",
    "tdee_manual_offset_kcal": "0",
    "streak_freezes_left": "2",
}


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    """Open (creating if needed) the smart_coach SQLite database.

    Parameters:
        path (Path): Database file location.

    Returns:
        sqlite3.Connection: Connection with row access by column name.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Two processes share this file: the web app reads while the worker
    # writes (05:30 ingest, 06:00 coach). With the default rollback
    # journal they lock each other out and the dashboard answers
    # "database is locked" mid-ingest; WAL lets readers work through a
    # write. busy_timeout covers the brief exclusive moments that remain
    # -- waiting 10 s beats failing a page load.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create all tables/indexes if missing, migrate old schemas.

    Parameters:
        conn (sqlite3.Connection): Open connection.
    """
    conn.executescript(SCHEMA)
    # Migration for databases created before the admin/approval
    # columns existed: everyone already on board is grandfathered as
    # approved, and the oldest account becomes the admin.
    cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(users)")
    }
    if "approved" not in cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN approved "
            "INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute("UPDATE users SET approved = 1")
    if "is_admin" not in cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN is_admin "
            "INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute(
            "UPDATE users SET is_admin = 1 "
            "WHERE id = (SELECT MIN(id) FROM users)"
        )
    deload_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(deload_events)")
    }
    if "trigger" not in deload_cols:
        conn.execute("ALTER TABLE deload_events ADD COLUMN trigger TEXT")
    # Garmin's own nightly sleep summary, added after sleep_sessions
    # shipped -- backfilled by the next ingest, which re-upserts the
    # trailing GARMIN_LOOKBACK_DAYS window anyway.
    sleep_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(sleep_sessions)")
    }
    for column, column_type in (
        ("sleep_score", "INTEGER"),
        ("avg_sleep_hrv", "REAL"),
        ("avg_spo2", "REAL"),
        ("avg_respiration", "REAL"),
        ("lowest_respiration", "REAL"),
        ("highest_respiration", "REAL"),
    ):
        if column not in sleep_cols:
            conn.execute(
                f"ALTER TABLE sleep_sessions ADD COLUMN {column} {column_type}"
            )
    coach_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(coach_log)")
    }
    for column in ("tier", "tier_reason", "level_reason", "recovery_kind",
                   "values_json", "adapted_from", "writer"):
        if column not in coach_cols:
            conn.execute(f"ALTER TABLE coach_log ADD COLUMN {column} TEXT")
    # Once per account: own stretches set in every kettlebell tour go to
    # the end. Circuit A gained the overhead triceps extension, done in
    # the same position as the triceps stretch, so the stretch in every
    # tour read as the same move twice; at the end is what a stretch is
    # for (the form's own advice). The Programme page can put it back.
    for (user_id,) in conn.execute(
        "SELECT id FROM users WHERE id NOT IN (SELECT user_id FROM settings "
        "WHERE key = 'stretch_end_migrated')").fetchall():
        conn.execute(
            "UPDATE custom_moves SET placement = 'end' WHERE user_id = ? AND "
            "session_type = 'kettlebell' AND placement = 'round' AND "
            "garmin_key LIKE '%stretch%'", (user_id,))
        conn.execute(
            "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES "
            "(?, 'stretch_end_migrated', '1')", (user_id,))
    # Kettlebell circuit A has one waist tour instead of two: a move
    # someone had put in the second one's place takes the first's, unless
    # that one is replaced too.
    conn.execute(
        "UPDATE OR IGNORE slot_swaps SET slot = 'kb_around_world_sec' "
        "WHERE slot = 'kb_around_world_rev_sec'")
    # The session cap's default went from 30 to 40 minutes: an account
    # still on the old default follows it (once; a value chosen after
    # stays).
    for (user_id,) in conn.execute(
        "SELECT id FROM users WHERE id NOT IN (SELECT user_id FROM settings "
        "WHERE key = 'cap_40_migrated')").fetchall():
        conn.execute(
            "UPDATE settings SET value = '40' WHERE user_id = ? AND "
            "key = 'session_cap_min' AND value = '30'", (user_id,))
        conn.execute(
            "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES "
            "(?, 'cap_40_migrated', '1')", (user_id,))
    if "rest_only" not in {
        row["name"] for row in conn.execute("PRAGMA table_info(travel_periods)")
    }:
        conn.execute("ALTER TABLE travel_periods ADD COLUMN rest_only INTEGER "
                     "NOT NULL DEFAULT 0")
    meal_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(meal_estimates)")
    }
    if "diary_uuids" not in meal_cols:
        conn.execute("ALTER TABLE meal_estimates ADD COLUMN diary_uuids TEXT")
    if "nutritrace_sent" not in meal_cols:
        conn.execute("ALTER TABLE meal_estimates ADD COLUMN nutritrace_sent TEXT")
    planned_cols = {
        row["name"] for row in conn.execute(
            "PRAGMA table_info(garmin_planned_workouts)"
        )
    }
    for column in ("kind", "shape"):
        if column not in planned_cols:
            conn.execute(
                f"ALTER TABLE garmin_planned_workouts ADD COLUMN {column} TEXT"
            )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingest_runs_user_table "
        "ON ingest_runs(user_id, table_name, ran_at)"
    )
    conn.commit()


# --- Users ---

def _hash_password(password: str, salt: str) -> str:
    """PBKDF2-HMAC-SHA256, stdlib only (no bcrypt/argon2 dependency --
    100k iterations is adequate for a self-hosted, low-QPS login).
    """
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), 100_000
    ).hex()


def create_user(
    conn: sqlite3.Connection, username: str, password: str,
    approved: bool = True,
) -> int:
    """Create a new user account.

    The very first account ever created becomes the admin and is
    always approved, regardless of ``approved`` -- someone has to be
    able to approve the others. Self-signup (the web form) passes
    ``approved=False``; the admin CLI keeps the approved default.

    Parameters:
        conn (sqlite3.Connection): Open connection.
        username (str): Unique login name.
        password (str): Plain-text password (hashed before storing).
        approved (bool): Whether the account can log in immediately.

    Returns:
        int: New user's id.

    Raises:
        ValueError: Username already taken.
    """
    import datetime as dt

    first = conn.execute(
        "SELECT COUNT(*) AS n FROM users"
    ).fetchone()["n"] == 0
    is_admin = first
    if first:
        approved = True

    salt = secrets.token_hex(16)
    password_hash = _hash_password(password, salt)
    try:
        cursor = conn.execute(
            "INSERT INTO users (username, password_hash, password_salt, "
            "created_at, is_admin, approved) VALUES (?, ?, ?, ?, ?, ?)",
            (
                username, password_hash, salt,
                dt.datetime.now(dt.timezone.utc).isoformat(),
                int(is_admin), int(approved),
            ),
        )
    except sqlite3.IntegrityError:
        # Roll back the implicit transaction the failed INSERT opened
        # -- a leaked request connection stuck in a transaction locks
        # every other writer out of the database.
        conn.rollback()
        raise ValueError(f"Username {username!r} is already taken.")
    conn.commit()
    user_id = cursor.lastrowid
    for key, value in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings (user_id, key, value) "
            "VALUES (?, ?, ?)", (user_id, key, value),
        )
    # One-time data fixes in init_db are for accounts that existed then.
    conn.execute(
        "INSERT OR IGNORE INTO settings (user_id, key, value) VALUES "
        "(?, 'stretch_end_migrated', '1')", (user_id,))
    conn.execute(
        "INSERT OR IGNORE INTO settings (user_id, key, value) VALUES "
        "(?, 'cap_40_migrated', '1')", (user_id,))
    conn.commit()
    return user_id


def verify_login(
    conn: sqlite3.Connection, username: str, password: str,
) -> sqlite3.Row | None:
    """Check credentials.

    Parameters:
        conn (sqlite3.Connection): Open connection.
        username (str): Login name.
        password (str): Plain-text password to check.

    Returns:
        sqlite3.Row | None: ``id``/``approved``/``is_admin`` if the
        credentials are valid, else ``None``. Approval is the
        caller's check -- valid-but-pending gets a different message
        than wrong credentials.
    """
    row = conn.execute(
        "SELECT id, password_hash, password_salt, approved, is_admin "
        "FROM users WHERE username = ?", (username,),
    ).fetchone()
    if not row:
        return None
    candidate = _hash_password(password, row["password_salt"])
    if secrets.compare_digest(candidate, row["password_hash"]):
        return row
    return None


def get_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    """Look up a user by id (for the session -> username display)."""
    return conn.execute(
        "SELECT id, username FROM users WHERE id = ?", (user_id,),
    ).fetchone()


def get_user_by_username(
    conn: sqlite3.Connection, username: str,
) -> sqlite3.Row | None:
    """Look up an approved user by login name (for webhook routing)."""
    return conn.execute(
        "SELECT id, username FROM users WHERE username = ? AND approved = 1",
        (username,),
    ).fetchone()


def all_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every approved user account -- used by run_ingest.py /
    run_coach.py to loop the daily pipeline once per person. Pending
    accounts get no pipeline until the admin approves them.
    """
    return conn.execute(
        "SELECT id, username FROM users WHERE approved = 1 ORDER BY id"
    ).fetchall()


def unknown_account_message(
    conn: sqlite3.Connection, username: str,
) -> str | None:
    """Why ``username`` is not an account on this deployment, if it isn't.

    Garmin tokens and Calendar tokens are stored under the account
    name, and the pipeline looks them up by that same name. A setup
    command given any other spelling -- on a real deployment, the
    Google e-mail address and the Garmin display name, one setup each
    -- succeeds, writes a perfectly valid token where nothing will ever
    read it, and leaves the old dead one in place. Nothing fails until
    the morning message, days later.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        username (str): The name the setup command was given.

    Returns:
        str | None: A message listing the real account names, or
        ``None`` when the name is fine. Also ``None`` while no account
        exists yet, since the guide has you run these setups before
        creating the first one.
    """
    names = [
        row["username"]
        for row in conn.execute("SELECT username FROM users ORDER BY id")
    ]
    if not names or username in names:
        return None
    return (
        f"No Smart Coach account is called {username!r}. "
        f"Accounts on this deployment: {', '.join(names)}.\n"
        "Use the account name (the one you sign in with), not an "
        "e-mail address: credentials are stored under it, and any other "
        "spelling writes them where nothing will ever read them.\n"
        "Pass --force to use this name anyway."
    )


def pending_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Self-signed-up accounts awaiting admin approval."""
    return conn.execute(
        "SELECT id, username, created_at FROM users WHERE approved = 0 "
        "ORDER BY id"
    ).fetchall()


def approve_user(conn: sqlite3.Connection, user_id: int) -> None:
    """Let a pending account log in."""
    conn.execute(
        "UPDATE users SET approved = 1 WHERE id = ?", (user_id,),
    )
    conn.commit()


def reject_user(conn: sqlite3.Connection, user_id: int) -> None:
    """Delete a PENDING account (guard in the WHERE clause: an
    approved account with data is never deletable this way).
    """
    conn.execute(
        "DELETE FROM settings WHERE user_id = ? AND EXISTS (SELECT 1 "
        "FROM users WHERE id = ? AND approved = 0)", (user_id, user_id),
    )
    conn.execute(
        "DELETE FROM users WHERE id = ? AND approved = 0", (user_id,),
    )
    conn.commit()


def is_admin(conn: sqlite3.Connection, user_id: int) -> bool:
    """Whether this account may approve/reject signups."""
    row = conn.execute(
        "SELECT is_admin FROM users WHERE id = ?", (user_id,),
    ).fetchone()
    return bool(row and row["is_admin"])


# --- Passkeys (WebAuthn) ---

def add_passkey(
    conn: sqlite3.Connection, user_id: int, credential_id: str,
    public_key: bytes, sign_count: int, label: str = "",
) -> None:
    """Store a newly registered WebAuthn credential."""
    import datetime as dt

    conn.execute(
        "INSERT INTO passkeys (credential_id, user_id, public_key, "
        "sign_count, created_at, label) VALUES (?, ?, ?, ?, ?, ?)",
        (
            credential_id, user_id, public_key, sign_count,
            dt.datetime.now(dt.timezone.utc).isoformat(), label,
        ),
    )
    conn.commit()


def passkeys_for_user(
    conn: sqlite3.Connection, user_id: int,
) -> list[sqlite3.Row]:
    """This user's registered passkeys (Settings list + login allow)."""
    return conn.execute(
        "SELECT credential_id, sign_count, created_at, label "
        "FROM passkeys WHERE user_id = ? ORDER BY created_at",
        (user_id,),
    ).fetchall()


def passkey_by_credential(
    conn: sqlite3.Connection, credential_id: str,
) -> sqlite3.Row | None:
    """Look up a credential during authentication."""
    return conn.execute(
        "SELECT credential_id, user_id, public_key, sign_count "
        "FROM passkeys WHERE credential_id = ?", (credential_id,),
    ).fetchone()


def set_passkey_sign_count(
    conn: sqlite3.Connection, credential_id: str, sign_count: int,
) -> None:
    """Persist the authenticator's counter after a successful login."""
    conn.execute(
        "UPDATE passkeys SET sign_count = ? WHERE credential_id = ?",
        (sign_count, credential_id),
    )
    conn.commit()


def delete_passkey(
    conn: sqlite3.Connection, user_id: int, credential_id: str,
) -> None:
    """Remove one of the user's own passkeys (user-scoped WHERE)."""
    conn.execute(
        "DELETE FROM passkeys WHERE credential_id = ? AND user_id = ?",
        (credential_id, user_id),
    )
    conn.commit()


# --- Per-user settings ---

def get_setting(conn: sqlite3.Connection, user_id: int, key: str) -> str:
    """Read a setting value, empty string if unset/blank.

    Parameters:
        conn (sqlite3.Connection): Open connection.
        user_id (int): Owning user.
        key (str): Setting key.

    Returns:
        str: Stored value, or "" if the key doesn't exist.
    """
    row = conn.execute(
        "SELECT value FROM settings WHERE user_id = ? AND key = ?",
        (user_id, key),
    ).fetchone()
    return row["value"] if row else ""


def set_setting(
    conn: sqlite3.Connection, user_id: int, key: str, value: str,
) -> None:
    """Upsert a setting value.

    Parameters:
        conn (sqlite3.Connection): Open connection.
        user_id (int): Owning user.
        key (str): Setting key.
        value (str): New value (stored as text).
    """
    conn.execute(
        "INSERT INTO settings (user_id, key, value) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
        (user_id, key, value),
    )
    conn.commit()


if __name__ == "__main__":
    import tempfile

    connection = connect()
    init_db(connection)
    tables = [
        row["name"]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "ORDER BY name"
        )
    ]
    assert "steps" in tables and "settings" in tables and "users" in tables
    print(f"db.py: schema OK ({len(tables)} tables) at {DB_PATH}")

    # Self-check against an isolated scratch db (never the real one).
    tmp = Path(tempfile.mkdtemp()) / "smart_coach_selfcheck.db"
    test_conn = connect(tmp)
    init_db(test_conn)

    alice = create_user(test_conn, "alice", "correct horse battery staple")
    bob = create_user(test_conn, "bob", "hunter2")
    assert alice != bob
    login = verify_login(test_conn, "alice", "correct horse battery staple")
    assert login["id"] == alice
    assert verify_login(test_conn, "alice", "wrong password") is None
    assert verify_login(test_conn, "nobody", "x") is None
    try:
        create_user(test_conn, "alice", "another password")
        raise AssertionError("expected ValueError for duplicate username")
    except ValueError:
        pass

    assert get_user(test_conn, alice)["username"] == "alice"
    assert {u["username"] for u in all_users(test_conn)} == {"alice", "bob"}

    # A database from before coach_log.tier existed must gain the
    # columns without losing its rows, and read old days as training.
    legacy_path = Path(tempfile.mkdtemp()) / "legacy.db"
    legacy = sqlite3.connect(legacy_path)
    legacy.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, "
        "password_salt TEXT NOT NULL, created_at TEXT NOT NULL, "
        "is_admin INTEGER NOT NULL DEFAULT 0, approved INTEGER NOT NULL "
        "DEFAULT 0);"
        "CREATE TABLE coach_log (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL, created_at TEXT NOT NULL, local_date "
        "TEXT NOT NULL, status TEXT, session_type TEXT, level INTEGER, "
        "message TEXT NOT NULL);"
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message) VALUES (1, '2026-07-01T06:00:00', "
        "'2026-07-01', 'red', 'treadmill', 0, 'old row');"
    )
    legacy.commit()
    legacy.close()
    migrated = connect(legacy_path)
    init_db(migrated)
    cols = {r["name"] for r in migrated.execute("PRAGMA table_info(coach_log)")}
    assert {"tier", "tier_reason"} <= cols, cols
    old_row = migrated.execute("SELECT * FROM coach_log").fetchone()
    assert old_row["message"] == "old row" and old_row["tier"] is None
    init_db(migrated)  # idempotent: a second run adds nothing, breaks nothing

    # A setup command given anything but a real account name must be
    # refused with the real names listed -- the live failure was an
    # e-mail address typed where the account name belongs, which
    # silently wrote a working token that nothing would ever read.
    assert unknown_account_message(test_conn, "alice") is None
    wrong = unknown_account_message(test_conn, "alice@gmail.com")
    assert wrong is not None and "alice" in wrong and "bob" in wrong, wrong
    assert "--force" in wrong, wrong
    # Before any account exists the guide has you run these setups
    # first, so there is nothing to compare against yet.
    empty_path = Path(tempfile.mkdtemp()) / "empty.db"
    empty_conn = connect(empty_path)
    init_db(empty_conn)
    assert unknown_account_message(empty_conn, "anyone") is None

    # First user is the admin and always approved; a self-signup is
    # pending (invisible to the pipeline loop) until approved.
    assert login["is_admin"] == 1 and login["approved"] == 1
    assert is_admin(test_conn, alice) and not is_admin(test_conn, bob)
    carol = create_user(test_conn, "carol", "password1234", approved=False)
    assert verify_login(test_conn, "carol", "password1234")["approved"] == 0
    assert {u["username"] for u in all_users(test_conn)} == {"alice", "bob"}
    assert [u["id"] for u in pending_users(test_conn)] == [carol]
    approve_user(test_conn, carol)
    assert "carol" in {u["username"] for u in all_users(test_conn)}
    # reject only touches PENDING accounts -- approved carol survives.
    reject_user(test_conn, carol)
    assert get_user(test_conn, carol) is not None
    assert get_user_by_username(test_conn, "carol")["id"] == carol
    dave = create_user(test_conn, "dave", "password1234", approved=False)
    assert get_user_by_username(test_conn, "dave") is None
    reject_user(test_conn, dave)
    assert get_user(test_conn, dave) is None
    assert test_conn.execute(
        "SELECT COUNT(*) AS n FROM settings WHERE user_id = ?", (dave,),
    ).fetchone()["n"] == 0

    # Passkeys: register, look up, count update, user-scoped delete.
    add_passkey(test_conn, alice, "cred-a", b"pk-bytes", 0, "phone")
    add_passkey(test_conn, bob, "cred-b", b"pk-bytes-2", 5)
    assert len(passkeys_for_user(test_conn, alice)) == 1
    found = passkey_by_credential(test_conn, "cred-a")
    assert found["user_id"] == alice and found["public_key"] == b"pk-bytes"
    set_passkey_sign_count(test_conn, "cred-a", 7)
    assert passkey_by_credential(test_conn, "cred-a")["sign_count"] == 7
    delete_passkey(test_conn, bob, "cred-a")  # wrong owner: no-op
    assert passkey_by_credential(test_conn, "cred-a") is not None
    delete_passkey(test_conn, alice, "cred-a")
    assert passkey_by_credential(test_conn, "cred-a") is None

    # Migration path: a pre-admin-era users table gains the columns,
    # everyone grandfathered approved, oldest account is admin.
    old = connect(Path(tempfile.mkdtemp()) / "old.db")
    old.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, "
        "password_salt TEXT NOT NULL, created_at TEXT NOT NULL);"
        "INSERT INTO users (username, password_hash, password_salt, "
        "created_at) VALUES ('legacy1', 'h', 's', 't'), "
        "('legacy2', 'h', 's', 't');"
    )
    init_db(old)
    assert is_admin(old, 1) and not is_admin(old, 2)
    assert {u["username"] for u in all_users(old)} == {"legacy1", "legacy2"}

    # Settings are per-user from creation (seeded by create_user) and
    # independently editable -- this IS the data-isolation contract.
    assert get_setting(test_conn, alice, "step_goal") == "10000"
    set_setting(test_conn, alice, "step_goal", "12000")
    assert get_setting(test_conn, alice, "step_goal") == "12000"
    assert get_setting(test_conn, bob, "step_goal") == "10000"  # untouched

    print("db.py: self-check passed (isolated scratch db, 2 users)")
