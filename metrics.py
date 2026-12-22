#!/usr/bin/env python3
"""Derive a daily wellness dict from smart_coach's ingested tables.

Replaces garmin-coach's coach.fetch_wellness()/fetch_nutrition(),
which called the Garmin Connect API directly for every value. Most
signals here now come from smart_coach's own Health-Connect-sourced
database instead; HRV/training-readiness/body-battery (see
``garmin_wellness``) are the exception -- they're ingested from the
Garmin API too (ingest/garmin_api.py), just staged through the db
instead of a live call. Two fields (sleep_score, activity_load) are
NEW approximations with no Garmin equivalent at all -- see
training.py for how everything feeds the daily readiness vote.

Multi-user: every function takes ``user_id`` and scopes its queries to
that person's rows only -- this is the actual data-isolation boundary
between accounts sharing one deployment.
"""

import datetime as dt
import sqlite3
from typing import Optional
from zoneinfo import ZoneInfo

import db
import training_load
from ingest.parse_health_connect import EXERCISE_TYPE_LABELS

# Tunable sleep-score weights/target, same "reasonable starting point,
# retune against real mornings" posture as garmin-coach's constants.
SLEEP_TARGET_HOURS = 7.5
SLEEP_MIN_HOURS = 4.0
DEEP_REM_TARGET_PCT = 40.0
ASLEEP_STAGE_TYPES = {2, 4, 5, 6}  # sleeping, light, deep, rem
DEEP_REM_STAGE_TYPES = {5, 6}
AWAKE_STAGE_TYPES = {1, 7}  # awake, awake_in_bed


def local_tz(conn: sqlite3.Connection, user_id: int) -> ZoneInfo:
    """The configured local timezone for day-boundary calculations.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.

    Returns:
        ZoneInfo: Timezone from settings (default Europe/Paris).
    """
    return ZoneInfo(db.get_setting(conn, user_id, "timezone") or "Europe/Paris")


def _local_date_of(iso_utc: str, tz: ZoneInfo) -> str:
    """Local calendar date of a UTC ISO timestamp.

    Parameters:
        iso_utc (str): ISO 8601 UTC timestamp.
        tz (ZoneInfo): Target timezone.

    Returns:
        str: ``YYYY-MM-DD`` in the given timezone.
    """
    return dt.datetime.fromisoformat(iso_utc).astimezone(tz).date().isoformat()


def score_sleep(stages: list[sqlite3.Row]) -> dict:
    """Approximate a sleep score from stage durations.

    No Health Connect / Garmin field gives this directly, so it's
    derived from three tunable components: total asleep duration vs
    target, in-bed efficiency, and deep+REM proportion.

    Parameters:
        stages (list[sqlite3.Row]): Rows with ``stage_type``,
            ``stage_start_utc``, ``stage_end_utc`` for one sleep
            session.

    Returns:
        dict: ``sleep_hours``, ``deep_rem_pct``, ``efficiency_pct``,
        ``sleep_score`` (0-100), or ``{}`` if no stage data at all.
    """
    if not stages:
        return {}

    def minutes(stage_types: set[int]) -> float:
        total = 0.0
        for row in stages:
            if row["stage_type"] not in stage_types:
                continue
            start = dt.datetime.fromisoformat(row["stage_start_utc"])
            end = dt.datetime.fromisoformat(row["stage_end_utc"])
            total += (end - start).total_seconds() / 60
        return total

    asleep_min = minutes(ASLEEP_STAGE_TYPES)
    deep_rem_min = minutes(DEEP_REM_STAGE_TYPES)
    awake_min = minutes(AWAKE_STAGE_TYPES)
    if asleep_min <= 0:
        return {}

    sleep_hours = asleep_min / 60
    duration_score = 100 * min(
        1.0,
        max(0.0, sleep_hours - SLEEP_MIN_HOURS)
        / (SLEEP_TARGET_HOURS - SLEEP_MIN_HOURS),
    )
    efficiency_pct = 100 * asleep_min / (asleep_min + awake_min or 1)
    deep_rem_pct = 100 * deep_rem_min / asleep_min
    deep_rem_score = 100 * min(1.0, deep_rem_pct / DEEP_REM_TARGET_PCT)

    sleep_score = round(
        0.5 * duration_score + 0.3 * efficiency_pct + 0.2 * deep_rem_score
    )
    return {
        "sleep_hours": round(sleep_hours, 1),
        "deep_rem_pct": round(deep_rem_pct, 1),
        "efficiency_pct": round(efficiency_pct, 1),
        "sleep_score": sleep_score,
    }


def sleep_for_date(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    """Sleep score for the night that ended on ``date`` (wake-up day).

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date, the morning readiness is computed
            for.

    Returns:
        dict: ``score_sleep`` output for the longest session ending
        that local day, with Garmin's own nightly summary merged in
        where it has one -- its ``sleep_score`` replaces the
        stage-derived approximation (``sleep_score_source`` says
        which), and ``avg_sleep_hrv``/``avg_spo2``/``*_respiration``
        are added. ``{}`` if there's no session at all.
    """
    tz = local_tz(conn, user_id)
    sessions = conn.execute(
        "SELECT uuid, start_utc, end_utc, sleep_score, avg_sleep_hrv, "
        "avg_spo2, avg_respiration, lowest_respiration, "
        "highest_respiration FROM sleep_sessions "
        "WHERE user_id = ?", (user_id,),
    ).fetchall()
    candidates = [
        row for row in sessions
        if _local_date_of(row["end_utc"], tz) == date
        # Corrupt HC rows (end <= start) are dropped outright: mixing
        # them into max() would compare bool vs timedelta and crash.
        and row["end_utc"] > row["start_utc"]
    ]
    if not candidates:
        return {}
    longest = max(
        candidates,
        key=lambda row: (
            dt.datetime.fromisoformat(row["end_utc"])
            - dt.datetime.fromisoformat(row["start_utc"])
        ),
    )
    stages = conn.execute(
        "SELECT stage_type, stage_start_utc, stage_end_utc "
        "FROM sleep_stages WHERE user_id = ? AND parent_uuid = ?",
        (user_id, longest["uuid"]),
    ).fetchall()
    result = score_sleep(stages)
    # Garmin scores the night itself (same payload as the stages);
    # that beats approximating one from stage durations, so it wins
    # when present -- and still leaves a score on nights Garmin
    # scored but sent no usable stages.
    if longest["sleep_score"] is not None:
        result["sleep_score"] = longest["sleep_score"]
        result["sleep_score_source"] = "garmin"
    elif result:
        result["sleep_score_source"] = "estimated"
    for key in (
        "avg_sleep_hrv", "avg_spo2", "avg_respiration",
        "lowest_respiration", "highest_respiration",
    ):
        if longest[key] is not None:
            result[key] = longest[key]
    return result


def sleep_scores_for_range(
    conn: sqlite3.Connection, user_id: int, end_date: str, days: int,
) -> dict[str, Optional[float]]:
    """Sleep score per wake-up day over a trailing window.

    Same rule as ``sleep_for_date`` (longest session ending that local
    day), but the whole window in one pass: the Trends page used to call
    ``sleep_for_date`` once per day, and each of those calls read *every*
    sleep session the account ever recorded before filtering in Python.
    Thirty days of chart meant thirty full scans of a table that only
    grows.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        end_date (str): ISO local date, last day of the window.
        days (int): Window length, ``end_date`` included.

    Returns:
        dict[str, float | None]: Score per ISO date; a day with no
        usable session is absent rather than ``None``, so callers can
        tell "no data" from "scored zero".
    """
    tz = local_tz(conn, user_id)
    last = dt.date.fromisoformat(end_date)
    wanted = {
        (last - dt.timedelta(days=n)).isoformat() for n in range(days)
    }
    longest: dict[str, sqlite3.Row] = {}
    spans: dict[str, dt.timedelta] = {}
    for row in conn.execute(
        "SELECT uuid, start_utc, end_utc FROM sleep_sessions "
        "WHERE user_id = ?", (user_id,),
    ):
        # Corrupt rows (end <= start) are dropped outright, as in
        # sleep_for_date: they would poison the max() below.
        if row["end_utc"] <= row["start_utc"]:
            continue
        day = _local_date_of(row["end_utc"], tz)
        if day not in wanted:
            continue
        span = (
            dt.datetime.fromisoformat(row["end_utc"])
            - dt.datetime.fromisoformat(row["start_utc"])
        )
        if day not in spans or span > spans[day]:
            longest[day], spans[day] = row, span

    if not longest:
        return {}

    # One query for every night's stages instead of one per night.
    by_uuid: dict[str, list] = {}
    placeholders = ",".join("?" * len(longest))
    for stage in conn.execute(
        "SELECT parent_uuid, stage_type, stage_start_utc, stage_end_utc "
        f"FROM sleep_stages WHERE user_id = ? AND parent_uuid IN ({placeholders})",
        (user_id, *[row["uuid"] for row in longest.values()]),
    ):
        by_uuid.setdefault(stage["parent_uuid"], []).append(stage)

    scores: dict[str, Optional[float]] = {}
    for day, row in longest.items():
        score = score_sleep(by_uuid.get(row["uuid"], [])).get("sleep_score")
        if score is not None:
            scores[day] = score
    return scores


def steps_for_range(
    conn: sqlite3.Connection, user_id: int, end_date: str, days: int,
) -> dict[str, int]:
    """Daily step totals for a trailing window ending on ``end_date``.

    Garmin's own daily total comes first: it is the number the person
    sees in Garmin Connect, and the one they trust. Health Connect's
    records are rebuilt here from several apps (the watch through
    Garmin Connect, the phone's own counter, MyFitnessPal...) with the
    app priority set on the phone, and that sum drifted from Garmin's
    by hundreds of steps a day. Health Connect only fills a day Garmin
    has no total for (watch not worn: the phone still counted), or one
    under half of its own (a Garmin total frozen early that day).

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        end_date (str): ISO local date, last day of the window.
        days (int): Window length in days (inclusive of end_date).

    Returns:
        dict[str, int]: ``{local_date: total_steps}``, missing days
        simply absent (no data that day).
    """
    start_date = (
        dt.date.fromisoformat(end_date) - dt.timedelta(days=days - 1)
    ).isoformat()
    rows = conn.execute(
        "SELECT local_date, SUM(count) AS total FROM steps "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? "
        "GROUP BY local_date", (user_id, start_date, end_date),
    ).fetchall()
    totals = {row["local_date"]: row["total"] for row in rows}
    for row in conn.execute(
        "SELECT local_date, total_steps FROM garmin_daily_summary WHERE "
        "user_id = ? AND local_date BETWEEN ? AND ? AND total_steps > 0",
        (user_id, start_date, end_date),
    ):
        phone = totals.get(row["local_date"])
        # Except a total frozen early that day: rows fetched once at
        # the morning ingest, before the days behind today were fetched
        # again (garmin_api._upsert_recent), hold a few hundred steps.
        if phone is None or phone <= 2 * row["total_steps"]:
            totals[row["local_date"]] = row["total_steps"]
    return totals


def resting_hr_for_date(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> int | None:
    """Resting heart rate reading for a specific local date.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date.

    Returns:
        int | None: bpm, or ``None`` if no reading that day.
    """
    row = conn.execute(
        "SELECT bpm FROM resting_heart_rate WHERE user_id = ? AND "
        "local_date = ? ORDER BY time_utc DESC LIMIT 1", (user_id, date),
    ).fetchone()
    return row["bpm"] if row else None


def activity_load(
    conn: sqlite3.Connection, user_id: int, end_date: str,
) -> dict:
    """Recent training load: last 7 days vs the prior 7 days.

    NEW signal (no Garmin equivalent) feeding training.compute_status
    in place of the dropped training-readiness/body-battery vote:
    a jump in recent exercise minutes with no matching recovery is
    read the same way a red training-readiness score would be.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        end_date (str): ISO local date, last day of the window.

    Returns:
        dict: ``recent_minutes`` (last 7 days), ``previous_minutes``
        (7 days before that), ``recent_avg_rpe`` if any RPE logged.
    """
    end = dt.date.fromisoformat(end_date)
    recent_start = (end - dt.timedelta(days=6)).isoformat()
    previous_start = (end - dt.timedelta(days=13)).isoformat()
    previous_end = (end - dt.timedelta(days=7)).isoformat()

    rows = conn.execute(
        "SELECT local_date, start_utc, end_utc, rpe FROM "
        "exercise_sessions WHERE user_id = ? AND local_date BETWEEN ? "
        "AND ?", (user_id, previous_start, end_date),
    ).fetchall()

    def duration_min(row: sqlite3.Row) -> float:
        start = dt.datetime.fromisoformat(row["start_utc"])
        finish = dt.datetime.fromisoformat(row["end_utc"])
        return max(0.0, (finish - start).total_seconds() / 60)

    recent = [r for r in rows if r["local_date"] >= recent_start]
    previous = [
        r for r in rows
        if previous_start <= r["local_date"] <= previous_end
    ]
    rpes = [r["rpe"] for r in recent if r["rpe"] is not None]
    return {
        "recent_minutes": round(sum(duration_min(r) for r in recent)),
        "previous_minutes": round(
            sum(duration_min(r) for r in previous)
        ),
        "recent_avg_rpe": round(sum(rpes) / len(rpes), 1) if rpes else None,
    }


def nutrition_for_date(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> dict:
    """Sum logged nutrition for a local date.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date.

    Returns:
        dict: Calorie/macro totals, empty if nothing logged that day
        (currently sparse -- the user just started logging).
    """
    row = conn.execute(
        "SELECT SUM(calories) AS calories, SUM(protein_g) AS protein_g, "
        "SUM(carbs_g) AS carbs_g, SUM(fat_g) AS fat_g FROM nutrition "
        "WHERE user_id = ? AND local_date = ?", (user_id, date),
    ).fetchone()
    if row["calories"] is None:
        return {}
    return {
        "calories_kcal": round(row["calories"]),
        "protein_g": round(row["protein_g"] or 0, 1),
        "carbs_g": round(row["carbs_g"] or 0, 1),
        "fat_g": round(row["fat_g"] or 0, 1),
    }


def sum_for_date(
    conn: sqlite3.Connection, user_id: int, table: str, column: str,
    date: str,
) -> Optional[float]:
    """Sum a single-value interval table's column for one local date.

    Shared by hydration/distance/floors/total-calories -- all four are
    HC interval tables with one value column, ingested the same shape.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        table (str): Table name.
        column (str): Column to sum.
        date (str): ISO local date.

    Returns:
        float | None: Sum, or ``None`` if nothing recorded that day.
    """
    row = conn.execute(
        f"SELECT SUM({column}) AS total FROM {table} WHERE user_id = ? "
        "AND local_date = ?", (user_id, date),
    ).fetchone()
    return row["total"]


def latest_body_comp(
    conn: sqlite3.Connection, user_id: int, on_or_before: str,
) -> dict:
    """Most recent weight/body-fat readings up to a date.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        on_or_before (str): ISO local date ceiling.

    Returns:
        dict: ``weight_kg``, ``body_fat_pct`` if known.
    """
    result: dict = {}
    weight = conn.execute(
        "SELECT kg FROM weight WHERE user_id = ? AND local_date <= ? "
        "ORDER BY local_date DESC LIMIT 1", (user_id, on_or_before),
    ).fetchone()
    if weight:
        result["weight_kg"] = round(weight["kg"], 1)
    fat = conn.execute(
        "SELECT percentage FROM body_fat WHERE user_id = ? AND "
        "local_date <= ? ORDER BY local_date DESC LIMIT 1",
        (user_id, on_or_before),
    ).fetchone()
    if fat:
        result["body_fat_pct"] = round(fat["percentage"], 1)
    return result


def garmin_wellness(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    """Garmin-API-only signals for a date: HRV, readiness, body battery.

    No Health Connect equivalent for any of these (see
    ingest/garmin_api.py) -- absent entirely until the Garmin
    ingestion step has run for this date.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date.

    Returns:
        dict: ``hrv_last_night_avg``, ``hrv_status``,
        ``training_readiness_score``, ``training_readiness_level``,
        ``body_battery_charged``, ``body_battery_drained``,
        ``body_battery_highest``, ``body_battery_lowest``,
        ``stress_avg_level``, ``stress_max_level``,
        ``respiration_avg_waking``, ``respiration_avg_sleep``,
        ``respiration_highest``, ``respiration_lowest``,
        ``spo2_average``, ``spo2_lowest``, ``intensity_moderate_min``,
        ``intensity_vigorous_min``, ``intensity_weekly_goal_min``,
        ``vo2max``, ``fitness_age``,
        ``menstrual_cycle_phase`` (only present if the user opted
        into tracking it) -- keys with no data that day are simply
        absent.
    """
    result: dict = {}
    hrv = conn.execute(
        "SELECT last_night_avg, status FROM garmin_hrv WHERE "
        "user_id = ? AND local_date = ?", (user_id, date),
    ).fetchone()
    if hrv:
        result["hrv_last_night_avg"] = hrv["last_night_avg"]
        result["hrv_status"] = hrv["status"]
    readiness = conn.execute(
        "SELECT score, level FROM garmin_training_readiness WHERE "
        "user_id = ? AND local_date = ?", (user_id, date),
    ).fetchone()
    if readiness:
        result["training_readiness_score"] = readiness["score"]
        result["training_readiness_level"] = readiness["level"]
    battery = conn.execute(
        "SELECT charged, drained, highest, lowest FROM "
        "garmin_body_battery WHERE user_id = ? AND local_date = ?",
        (user_id, date),
    ).fetchone()
    if battery:
        result["body_battery_charged"] = battery["charged"]
        result["body_battery_drained"] = battery["drained"]
        result["body_battery_highest"] = battery["highest"]
        result["body_battery_lowest"] = battery["lowest"]
    stress = conn.execute(
        "SELECT avg_level, max_level FROM garmin_stress WHERE "
        "user_id = ? AND local_date = ?", (user_id, date),
    ).fetchone()
    if stress:
        result["stress_avg_level"] = stress["avg_level"]
        result["stress_max_level"] = stress["max_level"]
    respiration = conn.execute(
        "SELECT avg_waking, avg_sleep, highest, lowest FROM "
        "garmin_respiration WHERE user_id = ? AND local_date = ?",
        (user_id, date),
    ).fetchone()
    if respiration:
        result["respiration_avg_waking"] = respiration["avg_waking"]
        result["respiration_avg_sleep"] = respiration["avg_sleep"]
        result["respiration_highest"] = respiration["highest"]
        result["respiration_lowest"] = respiration["lowest"]
    spo2 = conn.execute(
        "SELECT average, lowest FROM garmin_spo2 WHERE user_id = ? "
        "AND local_date = ?", (user_id, date),
    ).fetchone()
    if spo2:
        result["spo2_average"] = spo2["average"]
        result["spo2_lowest"] = spo2["lowest"]
    intensity = conn.execute(
        "SELECT moderate_min, vigorous_min, weekly_goal_min FROM "
        "garmin_intensity_minutes WHERE user_id = ? AND local_date = ?",
        (user_id, date),
    ).fetchone()
    if intensity:
        result["intensity_moderate_min"] = intensity["moderate_min"]
        result["intensity_vigorous_min"] = intensity["vigorous_min"]
        result["intensity_weekly_goal_min"] = intensity["weekly_goal_min"]
    vo2max = conn.execute(
        "SELECT value, fitness_age FROM garmin_vo2max WHERE "
        "user_id = ? AND local_date = ?", (user_id, date),
    ).fetchone()
    if vo2max:
        result["vo2max"] = vo2max["value"]
        result["fitness_age"] = vo2max["fitness_age"]
    cycle = conn.execute(
        "SELECT phase FROM garmin_menstrual_cycle WHERE user_id = ? "
        "AND local_date = ?", (user_id, date),
    ).fetchone()
    if cycle and cycle["phase"]:
        result["menstrual_cycle_phase"] = cycle["phase"]
    return result


def activity_yesterday(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> dict:
    """Yesterday's movement totals, for the morning coaching message.

    The morning run fires just after wake-up, so every "today"
    counter in :func:`daily_wellness` is still near zero by
    construction -- a few hundred steps, no hydration logged, no
    distance. Judging the day's activity on those says nothing, and
    asking the LLM to compare them against a daily goal produces
    exactly the sort of line that reads as broken ("no step data to
    go on"). Yesterday's totals are the number that actually carries
    information at 07:45, which is the same reason
    :func:`progress.nutrition_gap` reports on yesterday rather than
    on an empty morning food log.

    Built by running :func:`daily_wellness` for the previous day, so
    it inherits the same Health-Connect-vs-Garmin reconciliation
    rather than re-deriving totals from a second set of queries.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): Today's ISO local date -- yesterday is derived.

    Stress and body battery are here for the same reason as the step
    count: this morning's own reading only covers the night, so it
    says little about how demanding the day was -- yesterday's
    whole-day average does.

    Returns:
        dict: ``date`` plus whichever of ``steps``, ``distance_km``,
        ``floors_climbed``, ``hydration_ml``, ``calories_burned``,
        ``active_kcal``, ``intensity_moderate_min``,
        ``intensity_vigorous_min``, ``active_seconds``,
        ``highly_active_seconds``, ``sedentary_seconds``,
        ``stress_avg_level``, ``stress_max_level``,
        ``body_battery_drained``, ``body_battery_lowest`` and
        ``step_goal`` have data.
    """
    yesterday = (
        dt.date.fromisoformat(date) - dt.timedelta(days=1)
    ).isoformat()
    full = daily_wellness(conn, user_id, yesterday)
    result = {"date": yesterday}
    for source, key in (
        ("steps_today", "steps"),
        ("step_goal", "step_goal"),
        ("distance_km_today", "distance_km"),
        ("floors_climbed_today", "floors_climbed"),
        ("hydration_ml_today", "hydration_ml"),
        ("total_calories_burned_today", "calories_burned"),
        ("active_kcal", "active_kcal"),
        ("intensity_moderate_min", "intensity_moderate_min"),
        ("intensity_vigorous_min", "intensity_vigorous_min"),
        ("active_seconds", "active_seconds"),
        ("highly_active_seconds", "highly_active_seconds"),
        ("sedentary_seconds", "sedentary_seconds"),
        ("stress_avg_level", "stress_avg_level"),
        ("stress_max_level", "stress_max_level"),
        ("body_battery_drained", "body_battery_drained"),
        ("body_battery_lowest", "body_battery_lowest"),
    ):
        if source in full:
            result[key] = full[source]
    return result


# Thresholds for movement_summary. Plain judgement calls, not clinical
# cut-offs: the point is a consistent yardstick between days.
STRESS_HIGH = 51  # Garmin's "medium" band starts at 51 (0-100 scale)
SEDENTARY_HIGH_H = 11  # awake-and-still hours: a desk day
MOVEMENT_LOW_PCT = 70  # under this share of a goal: "low"
BATTERY_DRAINED = 15  # yesterday's lowest body battery under this: drained
MOVEMENT_WEEK_DAYS = 7


def _goal_row(value, goal) -> Optional[dict]:
    """``{value, goal, pct, verdict}`` for one metric against its goal."""
    if value is None or not goal:
        return None
    pct = round(100 * value / goal)
    return {
        "value": value, "goal": goal, "pct": pct,
        "verdict": (
            "reached" if pct >= 100
            else "low" if pct < MOVEMENT_LOW_PCT else "close"
        ),
    }


def movement_summary(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> dict:
    """Yesterday's movement and strain, judged against the person's goals.

    The raw numbers were already in the payload, but the model was left
    to decide whether 2765 steps, 4 floors and a 23 body-battery floor
    are good or bad, and in practice it quoted a few and ignored the
    rest. The verdicts are computed here, once, so every signal --
    steps, floors, intensity minutes, sitting time, stress, battery --
    reaches the message with its meaning attached, and the desk-break
    suggestions can be driven by the same flags.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): Today's ISO local date -- yesterday is judged.

    Returns:
        dict: ``date`` plus, where data exists, ``steps``, ``floors``,
        ``intensity_week`` (weighted minutes over the last 7 days up to
        yesterday: vigorous counts double, as Garmin counts it) -- each
        ``{value, goal, pct, verdict}`` -- and ``sedentary_hours``,
        ``stress_avg``, ``battery_lowest``; ``flags`` lists the ones
        worth acting on (``steps_low``, ``floors_low``,
        ``intensity_low``, ``sedentary_high``, ``stress_high``,
        ``battery_drained``) so callers branch on names, not numbers.
    """
    yesterday_wellness = activity_yesterday(conn, user_id, date)
    result: dict = {"date": yesterday_wellness["date"]}

    steps = _goal_row(
        yesterday_wellness.get("steps"),
        yesterday_wellness.get("step_goal")
        or int(db.get_setting(conn, user_id, "step_goal") or 0),
    )
    floors = _goal_row(
        yesterday_wellness.get("floors_climbed"),
        int(db.get_setting(conn, user_id, "floors_goal") or 0),
    )
    window_start = (
        dt.date.fromisoformat(date)
        - dt.timedelta(days=MOVEMENT_WEEK_DAYS)
    ).isoformat()
    week = conn.execute(
        "SELECT COUNT(*) AS days, "
        "SUM(COALESCE(moderate_intensity_min, 0) + "
        "2 * COALESCE(vigorous_intensity_min, 0)) AS minutes "
        "FROM garmin_daily_summary WHERE user_id = ? AND local_date >= ? "
        "AND local_date < ? AND (moderate_intensity_min IS NOT NULL "
        "OR vigorous_intensity_min IS NOT NULL)",
        (user_id, window_start, date),
    ).fetchone()
    intensity = None
    if week and week["days"]:
        # Only judged once the week has enough days behind it to be a
        # week: three days in, 40 minutes is on pace, not "low".
        goal = int(db.get_setting(
            conn, user_id, "intensity_weekly_goal_min",
        ) or 0)
        intensity = _goal_row(week["minutes"], goal)
        if intensity and week["days"] < MOVEMENT_WEEK_DAYS - 2:
            intensity["verdict"] = "too_early"
            intensity["days_counted"] = week["days"]
    for key, row in (
        ("steps", steps), ("floors", floors), ("intensity_week", intensity),
    ):
        if row:
            result[key] = row

    flags = []
    if steps and steps["verdict"] == "low":
        flags.append("steps_low")
    if floors and floors["verdict"] == "low":
        flags.append("floors_low")
    if intensity and intensity["verdict"] == "low":
        flags.append("intensity_low")
    sedentary = yesterday_wellness.get("sedentary_seconds")
    if sedentary is not None:
        result["sedentary_hours"] = round(sedentary / 3600, 1)
        if sedentary / 3600 >= SEDENTARY_HIGH_H:
            flags.append("sedentary_high")
    stress = yesterday_wellness.get("stress_avg_level")
    if stress is not None:
        result["stress_avg"] = stress
        if stress >= STRESS_HIGH:
            flags.append("stress_high")
    lowest = yesterday_wellness.get("body_battery_lowest")
    if lowest is not None:
        result["battery_lowest"] = lowest
        if lowest < BATTERY_DRAINED:
            flags.append("battery_drained")
    result["flags"] = flags
    return result


def garmin_daily_summary(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> dict:
    """Garmin's whole-day rollup for a date, or ``{}`` if not fetched.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date.

    Returns:
        dict: The ``garmin_daily_summary`` row as a plain dict (minus
        the key columns), or ``{}`` if there's no row for that day.
    """
    row = conn.execute(
        "SELECT total_steps, daily_step_goal, total_distance_m, "
        "resting_hr, min_hr, max_hr, total_kcal, active_kcal, "
        "bmr_kcal, moderate_intensity_min, vigorous_intensity_min, "
        "floors_ascended, active_seconds, sedentary_seconds, "
        "highly_active_seconds FROM garmin_daily_summary "
        "WHERE user_id = ? AND local_date = ?", (user_id, date),
    ).fetchone()
    return dict(row) if row else {}


def period_stats(
    conn: sqlite3.Connection, user_id: int, date: str, days: int,
) -> dict:
    """Totals over the last ``days`` days, today included -- the
    dashboard's week/month switch.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): Today's ISO local date (last day of the window).
        days (int): Window length, e.g. 7 or 30.

    Returns:
        dict: ``days``, ``sessions`` (recorded exercise sessions),
        ``active_min`` (sum of their durations), ``intensity_min``
        (vigorous counts double, as Garmin counts it), ``steps_avg``
        (per day with data) and ``distance_km``. A total with no data
        behind it is ``None``, never a made-up zero.
    """
    start = (dt.date.fromisoformat(date) - dt.timedelta(days=days - 1)).isoformat()
    sessions = conn.execute(
        "SELECT COUNT(*) AS n, SUM((julianday(end_utc) - "
        "julianday(start_utc)) * 1440) AS minutes FROM exercise_sessions "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ?",
        (user_id, start, date),
    ).fetchone()
    daily = conn.execute(
        "SELECT AVG(total_steps) AS steps, SUM(total_distance_m) AS dist, "
        "SUM(COALESCE(moderate_intensity_min, 0) + "
        "2 * COALESCE(vigorous_intensity_min, 0)) AS intensity, "
        "COUNT(moderate_intensity_min) + COUNT(vigorous_intensity_min) "
        "AS intensity_days FROM garmin_daily_summary "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ?",
        (user_id, start, date),
    ).fetchone()
    return {
        "days": days,
        "sessions": sessions["n"],
        "active_min": round(sessions["minutes"]) if sessions["minutes"] else 0,
        "intensity_min": daily["intensity"] if daily["intensity_days"] else None,
        "steps_avg": round(daily["steps"]) if daily["steps"] is not None else None,
        "distance_km": (round(daily["dist"] / 1000, 1)
                        if daily["dist"] is not None else None),
    }


def daily_wellness(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    """Full daily wellness dict for a date, in garmin-coach's shape.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today, in the run's timezone).

    Two sources overlap here and the tie-breaks differ by field:
    steps are Garmin's own daily total (``steps_for_range``); Health
    Connect wins on RHR/floors/distance/calories, since it merges every
    app writing to the phone rather than just the watch -- but it only
    syncs overnight, so Garmin's same-day rollup fills those in for
    today rather than leaving the day blank.
    Intensity minutes go the other way: the rollup's names are the
    ones the Garmin client library models, so they beat the
    undocumented endpoint's guessed ones outright.

    Returns:
        dict: Merged sleep/steps/RHR/activity-load/body-comp signals,
        used by training.compute_status and the LLM payload. Keys
        with no data are omitted entirely.
    """
    steps_window = steps_for_range(conn, user_id, date, days=7)
    wellness: dict = {
        **sleep_for_date(conn, user_id, date),
        "resting_hr": resting_hr_for_date(conn, user_id, date),
        "steps_today": steps_window.get(date),
        "steps_last_7_days": [
            steps_window.get(
                (
                    dt.date.fromisoformat(date) - dt.timedelta(days=n)
                ).isoformat()
            )
            for n in range(6, -1, -1)
        ],
        "step_goal": int(
            db.get_setting(conn, user_id, "step_goal") or 0
        ) or None,
        **activity_load(conn, user_id, date),
        **latest_body_comp(conn, user_id, date),
        **garmin_wellness(conn, user_id, date),
    }
    # What the person says about the night wins over the watch's score
    # in the sleep vote (training._sleep_vote).
    import sleep_feedback

    felt = sleep_feedback.felt(conn, user_id, date)
    if felt:
        wellness["sleep_felt"] = felt
    # Yesterday's whole-day stress: at wake-up today's own average only
    # covers the night, so this is the one the status vote can use.
    stress_before = conn.execute(
        "SELECT avg_level FROM garmin_stress WHERE user_id = ? AND "
        "local_date = ?", (user_id, (
            dt.date.fromisoformat(date) - dt.timedelta(days=1)
        ).isoformat()),
    ).fetchone()
    if stress_before and stress_before["avg_level"] is not None:
        wellness["stress_avg_yesterday"] = stress_before["avg_level"]
    hydration = sum_for_date(conn, user_id, "hydration", "volume_ml", date)
    distance = sum_for_date(conn, user_id, "distance", "meters", date)
    floors = sum_for_date(conn, user_id, "floors_climbed", "floors", date)
    total_cal = sum_for_date(
        conn, user_id, "total_calories_burned", "kcal", date,
    )
    # Garmin wins outright here rather than just filling a gap, same
    # as intensity minutes below and unlike steps/floors/calories:
    # Health Connect's hydration is MyFitnessPal's, and its water
    # total for a day reaches the export a full day after its meals
    # do (confirmed structural, not occasional) -- so on a day Garmin
    # also has a reading, it is the one actually current, whether or
    # not Health Connect already has something for the same day.
    garmin_hydration_ml = conn.execute(
        "SELECT volume_ml FROM garmin_hydration WHERE user_id = ? "
        "AND local_date = ?", (user_id, date),
    ).fetchone()
    nt_water = conn.execute(
        "SELECT COALESCE(SUM(volume_ml), 0) AS total FROM hydration "
        "WHERE user_id = ? AND local_date = ? AND uuid LIKE 'nutritrace-water-%'",
        (user_id, date),
    ).fetchone()["total"] or 0
    if garmin_hydration_ml and garmin_hydration_ml["volume_ml"] is not None:
        app_water = conn.execute(
            "SELECT COALESCE(SUM(volume_ml), 0) AS extra FROM hydration "
            "WHERE user_id = ? AND local_date = ? AND uuid LIKE 'smartcoach-water-%'",
            (user_id, date),
        ).fetchone()["extra"] or 0
        wellness["hydration_ml_today"] = round(
            max(garmin_hydration_ml["volume_ml"], nt_water) + app_water
        )
    else:
        wellness["hydration_ml_today"] = (
            round(hydration) if hydration is not None else None
        )
    wellness["distance_km_today"] = (
        round(distance / 1000, 1) if distance is not None else None
    )
    wellness["floors_climbed_today"] = (
        round(floors) if floors is not None else None
    )
    wellness["total_calories_burned_today"] = (
        round(total_cal) if total_cal is not None else None
    )
    hydration_target = db.get_setting(
        conn, user_id, "hydration_target_ml_per_kg",
    )
    if hydration_target and wellness.get("weight_kg"):
        wellness["hydration_target_ml"] = round(
            wellness["weight_kg"] * float(hydration_target)
        )

    # Reconcile the two sources that overlap. Health Connect stays
    # authoritative where it has the day -- it merges every app that
    # writes to the phone, not just the watch -- but it only syncs
    # overnight, so TODAY is always missing from it. Garmin's rollup
    # has today, so it fills the holes instead of the dashboard
    # showing a blank day until tomorrow's export.
    summary = garmin_daily_summary(conn, user_id, date)
    for key, column in (
        ("steps_today", "total_steps"),
        ("resting_hr", "resting_hr"),
        ("floors_climbed_today", "floors_ascended"),
        ("total_calories_burned_today", "total_kcal"),
    ):
        if wellness.get(key) is None and summary.get(column) is not None:
            wellness[key] = summary[column]
    if wellness.get("distance_km_today") is None and summary.get(
        "total_distance_m"
    ) is not None:
        wellness["distance_km_today"] = round(
            summary["total_distance_m"] / 1000, 1
        )
    # Intensity minutes are the opposite case: the rollup's field
    # names are the library-modelled ones, while garmin_intensity_
    # minutes rides an undocumented endpoint whose names are a guess,
    # so here the rollup wins outright rather than just filling gaps.
    for key, column in (
        ("intensity_moderate_min", "moderate_intensity_min"),
        ("intensity_vigorous_min", "vigorous_intensity_min"),
    ):
        if summary.get(column) is not None:
            wellness[key] = summary[column]
    for key, column in (
        ("active_seconds", "active_seconds"),
        ("sedentary_seconds", "sedentary_seconds"),
        ("highly_active_seconds", "highly_active_seconds"),
        ("active_kcal", "active_kcal"),
        ("bmr_kcal", "bmr_kcal"),
        ("hr_min_today", "min_hr"),
        ("hr_max_today", "max_hr"),
    ):
        if summary.get(column) is not None:
            wellness[key] = summary[column]
    return {k: v for k, v in wellness.items() if v is not None}


def session_duration_min(row: sqlite3.Row) -> int:
    """Whole minutes between a session row's start/end timestamps."""
    start = dt.datetime.fromisoformat(row["start_utc"])
    end = dt.datetime.fromisoformat(row["end_utc"])
    return max(0, round((end - start).total_seconds() / 60))


# Standard 5-zone %-of-max-HR model (Z1 <60%, Z2 60-70%, ... Z5 >=90%).
HR_ZONE_BOUNDS_PCT = (0.6, 0.7, 0.8, 0.9)


def estimated_max_hr(conn: sqlite3.Connection, user_id: int) -> int | None:
    """Age-based max-HR estimate (220-age), or None if age isn't set.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.

    Returns:
        int | None: Estimated max HR, or ``None`` (age_years unset).
    """
    age = db.get_setting(conn, user_id, "age_years")
    try:
        return 220 - int(age)
    except (TypeError, ValueError):
        return None


def hr_zone_pct(
    conn: sqlite3.Connection, user_id: int, uuid: str, max_hr: int,
) -> list[float]:
    """Time-in-zone breakdown for one exercise session's HR samples.

    ponytail: each sample's weight is the time gap to the NEXT sample
    (last sample reuses the previous gap) -- correct for roughly-even
    sampling (this project's source data), a coarser approximation if
    the watch samples very unevenly.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        uuid (str): exercise_sessions uuid.
        max_hr (int): Estimated or known max HR (see
            ``estimated_max_hr``).

    Returns:
        list[float]: 5 percentages (Z1..Z5) summing to ~100, or an
        empty list if this session has no HR samples.
    """
    rows = conn.execute(
        "SELECT epoch_utc, bpm FROM exercise_hr_samples WHERE "
        "user_id = ? AND exercise_uuid = ? ORDER BY epoch_utc",
        (user_id, uuid),
    ).fetchall()
    if not rows or not max_hr:
        return []
    times = [dt.datetime.fromisoformat(r["epoch_utc"]) for r in rows]
    zone_seconds = [0.0] * 5
    for i, row in enumerate(rows):
        if i + 1 < len(rows):
            gap = (times[i + 1] - times[i]).total_seconds()
        elif i > 0:
            gap = (times[i] - times[i - 1]).total_seconds()
        else:
            gap = 0.0
        ratio = row["bpm"] / max_hr
        zone = sum(1 for bound in HR_ZONE_BOUNDS_PCT if ratio >= bound)
        zone_seconds[zone] += max(gap, 0.0)
    total = sum(zone_seconds)
    if total <= 0:
        return []
    return [round(100 * s / total, 1) for s in zone_seconds]


def all_route_polylines(
    conn: sqlite3.Connection, user_id: int,
) -> dict[str, list[list[float]]]:
    """Every exercise session's GPS track, across all history.

    Keyed by session uuid (not just a bare list) so callers can join
    each route back to its session's details -- e.g. clicking a route
    on the Sessions map to show that session's info.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.

    Returns:
        dict[str, list[[lat, lon]]]: ``{exercise_uuid: points}`` for
        every session with a GPS track, points in chronological
        order. Sessions with none (the common case for this
        project's bodyweight-circuit types) are simply absent.
    """
    rows = conn.execute(
        "SELECT exercise_uuid, latitude, longitude FROM "
        "exercise_route_points WHERE user_id = ? ORDER BY "
        "exercise_uuid, epoch_utc", (user_id,),
    ).fetchall()
    polylines: dict[str, list[list[float]]] = {}
    for row in rows:
        polylines.setdefault(row["exercise_uuid"], []).append(
            [row["latitude"], row["longitude"]]
        )
    return polylines


def history_snapshot(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> dict:
    """Last-7-days context for the LLM payload.

    Surfaces the per-activity Garmin detail (HR, effort, duration,
    calories) that the daily aggregates flatten away, plus the
    status history and fitness/fatigue trend the coach needs to
    speak to consistency instead of just today's snapshot.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today).

    Returns:
        dict: ``activities_last_7_days`` (date, label, duration_min,
        rpe, avg_hr, max_hr, kcal -- absent keys mean no data),
        ``statuses_last_7_days`` (date, status),
        ``adherence_last_7_days`` (date, planned, tier, done,
        duration_min -- ends yesterday: today's session hasn't
        happened yet; only ``tier == "train"`` with ``done`` false is
        a skipped session),
        ``session_skipped_yesterday`` ({date, session_type} if
        yesterday had a planned training session that was not done,
        else None -- a day told to rest or to walk is never a skip --
        pulled out of adherence_last_7_days so it cannot be missed
        the way one row in a week-long list can), and
        ``training_load`` ({date, ctl, atl, tsb} or ``{}``).
    """
    start = (
        dt.date.fromisoformat(date) - dt.timedelta(days=6)
    ).isoformat()
    yesterday = (
        dt.date.fromisoformat(date) - dt.timedelta(days=1)
    ).isoformat()

    sessions = conn.execute(
        "SELECT uuid, local_date, start_utc, end_utc, exercise_type, "
        "label_override, rpe FROM exercise_sessions WHERE user_id = ? "
        "AND local_date BETWEEN ? AND ? ORDER BY start_utc",
        (user_id, start, date),
    ).fetchall()

    hr_by_uuid: dict[str, sqlite3.Row] = {}
    if sessions:
        marks = ",".join("?" * len(sessions))
        hr_by_uuid = {
            row["exercise_uuid"]: row
            for row in conn.execute(
                f"SELECT exercise_uuid, AVG(bpm) AS avg_hr, "
                f"MAX(bpm) AS max_hr FROM exercise_hr_samples "
                f"WHERE user_id = ? AND exercise_uuid IN ({marks}) "
                f"GROUP BY exercise_uuid",
                (user_id, *[s["uuid"] for s in sessions]),
            ).fetchall()
        }

    activities = []
    for row in sessions:
        item: dict = {
            "date": row["local_date"],
            "label": row["label_override"] or EXERCISE_TYPE_LABELS.get(
                row["exercise_type"], "other"
            ),
            "duration_min": session_duration_min(row),
        }
        if row["rpe"] is not None:
            item["rpe"] = row["rpe"]
        hr = hr_by_uuid.get(row["uuid"])
        if hr:
            item["avg_hr"] = round(hr["avg_hr"])
            item["max_hr"] = hr["max_hr"]
        kcal = conn.execute(
            "SELECT SUM(kcal) AS kcal FROM active_calories WHERE "
            "user_id = ? AND start_utc < ? AND end_utc > ?",
            (user_id, row["end_utc"], row["start_utc"]),
        ).fetchone()["kcal"]
        if kcal is not None:
            item["kcal"] = round(kcal)
        activities.append(item)

    # Latest coach_log row per date wins (same dedup posture as
    # achievements' streak logic -- not imported: achievements
    # imports metrics, importing back would cycle).
    planned = conn.execute(
        "SELECT local_date, status, session_type, tier FROM coach_log "
        "WHERE id IN (SELECT MAX(id) FROM coach_log WHERE user_id = ? "
        "AND local_date BETWEEN ? AND ? GROUP BY local_date) "
        "ORDER BY local_date", (user_id, start, date),
    ).fetchall()

    statuses = [
        {"date": row["local_date"], "status": row["status"]}
        for row in planned if row["status"] is not None
    ]

    done_min: dict[str, int] = {}
    for row in sessions:
        done_min[row["local_date"]] = (
            done_min.get(row["local_date"], 0)
            + session_duration_min(row)
        )
    import done_sessions

    adherence = []
    for row in planned:
        if row["session_type"] is None or row["local_date"] > yesterday:
            continue
        # What was actually done (declared on the Sessions page, or read
        # from the activity's name): a declared session counts as done
        # even without a recorded activity, a declared "nothing" never.
        actual = done_sessions.done_on(conn, user_id, row["local_date"])
        declared = actual and actual["source"] == "declared"
        adherence.append({
            "date": row["local_date"],
            "planned": row["session_type"],
            # rest / recovery days were told NOT to do the scheduled
            # session -- not doing it is the plan, not a lapse.
            "tier": row["tier"] or "train",
            "done": (
                actual["session_type"] != done_sessions.NOTHING if declared
                # A 10-minute activity is no session (done_sessions).
                else bool(actual)
            ),
            "done_type": actual["session_type"] if actual else None,
            "duration_min": done_min.get(row["local_date"], 0),
        })

    load = training_load.latest_training_load(conn, user_id)
    # A skipped session sitting inside adherence_last_7_days is easy
    # for the LLM to miss or soften into nothing -- it is one row
    # among several, competing for attention with everything else in
    # the payload. Yesterday specifically is pulled out and named,
    # the same reason activity_yesterday/nutrition_gap exist: it is
    # the one skip actually worth a sentence in this morning's
    # message, not a pattern buried in a week of rows.
    yesterday_row = next(
        (row for row in adherence if row["date"] == yesterday), None,
    )
    session_skipped_yesterday = (
        {"date": yesterday, "session_type": yesterday_row["planned"]}
        if (
            yesterday_row and not yesterday_row["done"]
            and yesterday_row["tier"] == "train"
        ) else None
    )
    # Yesterday done, but not what was planned (a kettlebell session on
    # a recovery day, the arms instead of the legs): named so the
    # message acknowledges it instead of talking about the plan.
    labels = __import__("training").SESSION_LABEL_FR
    session_changed_yesterday = None
    if yesterday_row and yesterday_row["done_type"] in labels and (
        yesterday_row["done_type"] != yesterday_row["planned"]
        or yesterday_row["tier"] != "train"
    ):
        session_changed_yesterday = {
            "date": yesterday, "done": yesterday_row["done_type"],
            "planned": yesterday_row["planned"],
            "planned_tier": yesterday_row["tier"],
        }
    return {
        "activities_last_7_days": activities,
        "statuses_last_7_days": statuses,
        "adherence_last_7_days": adherence,
        "session_skipped_yesterday": session_skipped_yesterday,
        "session_changed_yesterday": session_changed_yesterday,
        "training_load": {
            "date": load["local_date"], "ctl": round(load["ctl"], 1),
            "atl": round(load["atl"], 1), "tsb": round(load["tsb"], 1),
        } if load else {},
    }


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp()) / "smart_coach.db"
    conn = db.connect(tmp)
    db.init_db(conn)
    uid = db.create_user(conn, "test", "password1234")
    other_uid = db.create_user(conn, "other", "password1234")

    conn.execute(
        "INSERT INTO sleep_sessions (uuid, user_id, start_utc, "
        "end_utc, local_date) VALUES "
        "('s1', ?, '2026-07-12T22:00:00+00:00', "
        "'2026-07-13T06:00:00+00:00', '2026-07-12')", (uid,),
    )
    stages = [
        ("s1", uid, "2026-07-12T22:00:00+00:00", "2026-07-12T22:30:00+00:00", 1),
        ("s1", uid, "2026-07-12T22:30:00+00:00", "2026-07-13T00:30:00+00:00", 4),
        ("s1", uid, "2026-07-13T00:30:00+00:00", "2026-07-13T02:00:00+00:00", 5),
        ("s1", uid, "2026-07-13T02:00:00+00:00", "2026-07-13T05:30:00+00:00", 6),
    ]
    conn.executemany(
        "INSERT INTO sleep_stages VALUES (?, ?, ?, ?, ?)", stages
    )
    conn.execute(
        "INSERT INTO resting_heart_rate VALUES "
        "('r1', ?, '2026-07-13T06:00:00+00:00', '2026-07-13', 54)", (uid,),
    )
    conn.execute(
        "INSERT INTO steps VALUES "
        "('st1', ?, '2026-07-13T08:00:00+00:00', "
        "'2026-07-13T08:10:00+00:00', '2026-07-13', 4000)", (uid,),
    )
    # Another user's data, same date -- must never leak into uid's results.
    conn.execute(
        "INSERT INTO steps VALUES "
        "('st1-other', ?, '2026-07-13T08:00:00+00:00', "
        "'2026-07-13T08:10:00+00:00', '2026-07-13', 99999)", (other_uid,),
    )
    conn.execute(
        "INSERT INTO exercise_sessions VALUES ('e1', ?, "
        "'2026-07-12T18:00:00+00:00', '2026-07-12T18:30:00+00:00', "
        "'2026-07-12', 70, 'Muscu', NULL, 6.0, NULL)", (uid,),
    )
    conn.execute(
        "INSERT INTO hydration VALUES ('h1', ?, "
        "'2026-07-13T08:00:00+00:00', '2026-07-13T08:01:00+00:00', "
        "'2026-07-13', 500)", (uid,),
    )
    conn.execute(
        "INSERT INTO total_calories_burned VALUES ('tc1', ?, "
        "'2026-07-13T00:00:00+00:00', '2026-07-13T23:59:00+00:00', "
        "'2026-07-13', 2400)", (uid,),
    )
    conn.execute(
        "INSERT INTO weight VALUES ('w1', ?, '2026-07-13T07:00:00+00:00', "
        "'2026-07-13', 80.0)", (uid,),
    )
    conn.execute(
        "INSERT INTO garmin_hrv VALUES (?, '2026-07-13', 55.0, 58.0, "
        "'BALANCED')", (uid,),
    )
    conn.execute(
        "INSERT INTO garmin_training_readiness VALUES (?, '2026-07-13', "
        "62, 'MODERATE', 'note')", (uid,),
    )
    conn.execute(
        "INSERT INTO garmin_body_battery VALUES (?, '2026-07-13', 80, "
        "45, 90, 30)", (uid,),
    )
    conn.execute(
        "INSERT INTO garmin_stress VALUES (?, '2026-07-13', 32, 68)",
        (uid,),
    )
    conn.execute(
        "INSERT INTO garmin_menstrual_cycle VALUES (?, '2026-07-13', "
        "'LUTEAL')", (uid,),
    )
    conn.commit()

    # 2026-07-13 06:00 UTC = 08:00 Europe/Paris (CEST), so this
    # session's local wake-up date is 2026-07-13, not 07-12.
    sleep = sleep_for_date(conn, uid, "2026-07-13")
    assert sleep["sleep_hours"] == 7.0, sleep
    assert 0 < sleep["sleep_score"] <= 100
    # No Garmin summary on this row yet, so the score is the
    # stage-derived approximation.
    assert sleep["sleep_score_source"] == "estimated", sleep

    # Once Garmin's own summary lands on the same night, its score
    # wins and its extra signals come through.
    conn.execute(
        "UPDATE sleep_sessions SET sleep_score = 83, avg_sleep_hrv = 42.0, "
        "avg_spo2 = 95.0, avg_respiration = 14.5 WHERE uuid = 's1'"
    )
    conn.commit()
    sleep = sleep_for_date(conn, uid, "2026-07-13")
    assert sleep["sleep_score"] == 83, sleep
    assert sleep["sleep_score_source"] == "garmin", sleep
    assert sleep["avg_sleep_hrv"] == 42.0, sleep
    assert sleep["avg_spo2"] == 95.0, sleep
    assert sleep["avg_respiration"] == 14.5, sleep
    # The stage-derived figures stay alongside it.
    assert sleep["sleep_hours"] == 7.0, sleep

    assert resting_hr_for_date(conn, uid, "2026-07-13") == 54
    assert resting_hr_for_date(conn, uid, "2026-07-01") is None

    load = activity_load(conn, uid, "2026-07-13")
    assert load["recent_minutes"] == 30
    assert load["recent_avg_rpe"] == 6.0

    wellness = daily_wellness(conn, uid, "2026-07-13")
    assert wellness["sleep_score"] == sleep["sleep_score"]
    assert wellness["resting_hr"] == 54
    assert wellness["steps_today"] == 4000  # not 99999 from the other user
    assert wellness["hydration_ml_today"] == 500
    assert wellness["total_calories_burned_today"] == 2400
    assert wellness["hydration_target_ml"] == round(80.0 * 35)
    assert "distance_km_today" not in wellness  # none logged -> omitted
    assert nutrition_for_date(conn, uid, "2026-07-13") == {}

    # --- Garmin rollup vs Health Connect ---
    # A day HC hasn't synced yet (its export only lands overnight) is
    # blank until Garmin's same-day rollup fills it in.
    assert daily_wellness(conn, uid, "2026-07-14").get("steps_today") is None
    conn.execute(
        "INSERT INTO garmin_daily_summary (user_id, local_date, "
        "total_steps, resting_hr, moderate_intensity_min, "
        "vigorous_intensity_min, total_distance_m) VALUES "
        "(?, '2026-07-14', 8200, 51, 25, 10, 6400.0)", (uid,),
    )
    # Same rollup on a day HC *does* have, to prove precedence below.
    conn.execute(
        "INSERT INTO garmin_daily_summary (user_id, local_date, "
        "total_steps, resting_hr, moderate_intensity_min) VALUES "
        "(?, '2026-07-13', 4321, 60, 25)", (uid,),
    )
    conn.commit()
    filled = daily_wellness(conn, uid, "2026-07-14")
    assert filled["steps_today"] == 8200, filled
    assert filled["resting_hr"] == 51, filled
    assert filled["distance_km_today"] == 6.4, filled

    # The morning message reports on yesterday, since today's counters
    # are still ~0 when it runs.
    yday = activity_yesterday(conn, uid, "2026-07-14")
    assert yday["date"] == "2026-07-13", yday
    assert yday["steps"] == 4321, yday  # Garmin's own total
    assert yday["hydration_ml"] == 500, yday
    # ...and it inherits the rollup fallback for a day HC never synced.
    assert activity_yesterday(conn, uid, "2026-07-15")["steps"] == 8200

    # Yesterday's whole-day stress and battery, not this morning's
    # night-only reading.
    conn.execute(
        "INSERT INTO garmin_stress (user_id, local_date, avg_level, "
        "max_level) VALUES (?, '2026-07-14', 47, 91)", (uid,),
    )
    conn.execute(
        "INSERT INTO garmin_body_battery (user_id, local_date, charged, "
        "drained, highest, lowest) VALUES (?, '2026-07-14', 55, 71, 80, "
        "9)", (uid,),
    )
    conn.commit()
    busy = activity_yesterday(conn, uid, "2026-07-15")
    assert busy["stress_avg_level"] == 47, busy
    assert busy["stress_max_level"] == 91, busy
    assert busy["body_battery_drained"] == 71, busy
    assert busy["body_battery_lowest"] == 9, busy

    # Steps are Garmin's own total even where HC has the day (the
    # number Garmin Connect shows); HC stays authoritative on resting
    # HR, which it merges from every app...
    wellness = daily_wellness(conn, uid, "2026-07-13")
    assert wellness["steps_today"] == 4321, wellness
    assert steps_for_range(conn, uid, "2026-07-14", 2) == {
        "2026-07-13": 4321, "2026-07-14": 8200}
    assert wellness["resting_hr"] == 54, wellness
    # A day the watch was not worn (Garmin total 0): the phone's count.
    conn.execute("UPDATE garmin_daily_summary SET total_steps = 0 WHERE "
                 "user_id = ? AND local_date = '2026-07-13'", (uid,))
    assert steps_for_range(conn, uid, "2026-07-13", 1) == {"2026-07-13": 4000}
    # A total frozen at 07:15 (211 steps): the full day from HC instead.
    conn.execute("UPDATE garmin_daily_summary SET total_steps = 211 WHERE "
                 "user_id = ? AND local_date = '2026-07-13'", (uid,))
    assert steps_for_range(conn, uid, "2026-07-13", 1) == {"2026-07-13": 4000}
    conn.execute("UPDATE garmin_daily_summary SET total_steps = 4321 WHERE "
                 "user_id = ? AND local_date = '2026-07-13'", (uid,))
    conn.commit()
    # ...but intensity minutes come off the rollup regardless, since
    # those are the library-modelled field names.
    assert wellness["intensity_moderate_min"] == 25, wellness

    # Hydration is the same "wins outright" case as intensity minutes,
    # for the opposite reason: 2026-07-13 already has 500ml from HC
    # (MyFitnessPal), but a Garmin reading for that exact day means
    # the water was logged in Garmin Connect and is the current
    # number -- HC's is what's stale here, a day behind as usual.
    conn.execute(
        "INSERT INTO garmin_hydration (user_id, local_date, volume_ml) "
        "VALUES (?, '2026-07-13', 2200.0)", (uid,),
    )
    conn.commit()
    hydrated = daily_wellness(conn, uid, "2026-07-13")
    assert hydrated["hydration_ml_today"] == 2200, hydrated
    # A day with no Garmin reading still falls back to HC as before.
    assert daily_wellness(conn, uid, "2026-07-14").get(
        "hydration_ml_today"
    ) is None

    # Garmin-API-only signals (no HC equivalent): merged into wellness.
    assert wellness["hrv_status"] == "BALANCED"
    assert wellness["hrv_last_night_avg"] == 55.0
    assert wellness["training_readiness_score"] == 62
    assert wellness["body_battery_charged"] == 80
    assert wellness["body_battery_lowest"] == 30
    assert wellness["stress_avg_level"] == 32
    assert wellness["stress_max_level"] == 68
    assert wellness["menstrual_cycle_phase"] == "LUTEAL"
    assert garmin_wellness(conn, uid, "2026-07-01") == {}  # no data that day

    # Data isolation: the other user sees none of uid's data.
    other_wellness = daily_wellness(conn, other_uid, "2026-07-13")
    assert other_wellness.get("steps_today") == 99999
    assert "sleep_score" not in other_wellness
    assert "hrv_status" not in other_wellness
    assert "menstrual_cycle_phase" not in other_wellness

    # --- history_snapshot ---
    # HR samples + overlapping active-calories for e1 (07-12 18:00-30).
    conn.executemany(
        "INSERT INTO exercise_hr_samples VALUES (?, ?, ?, ?)",
        [("e1", uid, "2026-07-12T18:05:00+00:00", 120),
         ("e1", uid, "2026-07-12T18:15:00+00:00", 140),
         ("e1", uid, "2026-07-12T18:25:00+00:00", 160)],
    )
    conn.execute(
        "INSERT INTO active_calories VALUES ('ac1', ?, "
        "'2026-07-12T18:00:00+00:00', '2026-07-12T18:30:00+00:00', "
        "'2026-07-12', 250)", (uid,),
    )
    # Non-overlapping burn the same day must NOT count for e1.
    conn.execute(
        "INSERT INTO active_calories VALUES ('ac2', ?, "
        "'2026-07-12T10:00:00+00:00', '2026-07-12T10:30:00+00:00', "
        "'2026-07-12', 99)", (uid,),
    )
    # Session with a manual label, older than the 7-day window.
    conn.execute(
        "INSERT INTO exercise_sessions VALUES ('e-old', ?, "
        "'2026-07-01T18:00:00+00:00', '2026-07-01T18:30:00+00:00', "
        "'2026-07-01', 70, NULL, NULL, NULL, 'tapis')", (uid,),
    )
    # Other user's session in-window -- must never leak.
    conn.execute(
        "INSERT INTO exercise_sessions VALUES ('e-other', ?, "
        "'2026-07-12T18:00:00+00:00', '2026-07-12T19:00:00+00:00', "
        "'2026-07-12', 70, NULL, NULL, NULL, NULL)", (other_uid,),
    )
    # coach_log: planned+done (07-12, has e1), planned+skipped (07-11).
    conn.executemany(
        "INSERT INTO coach_log (user_id, created_at, local_date, "
        "status, session_type, level, message) VALUES (?, ?, ?, ?, ?, "
        "?, ?)",
        [(uid, "2026-07-11T06:00:00+00:00", "2026-07-11", "green",
          "treadmill", 4, "m"),
         (uid, "2026-07-12T06:00:00+00:00", "2026-07-12", "yellow",
          "upper_body", 3, "m")],
    )
    conn.execute(
        "INSERT INTO training_load VALUES (?, '2026-07-12', 30.0, "
        "10.123, 20.456, -10.333)", (uid,),
    )
    conn.commit()

    # HR zone breakdown for e1's samples (120/140/160 bpm, 600s gaps
    # each): with max_hr 190, zones land Z2/Z3/Z4 respectively.
    assert estimated_max_hr(conn, uid) is None  # age_years unset
    db.set_setting(conn, uid, "age_years", "30")
    assert estimated_max_hr(conn, uid) == 190
    zones = hr_zone_pct(conn, uid, "e1", 190)
    assert zones == [0.0, 33.3, 33.3, 33.3, 0.0], zones
    assert hr_zone_pct(conn, uid, "no-such-uuid", 190) == []

    # All-history route polylines: e1 has a track, e-other (other
    # user) must never leak into uid's polylines.
    conn.executemany(
        "INSERT INTO exercise_route_points VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("e1", uid, "2026-07-12T18:05:00+00:00", 45.75, 4.85, 200.0),
            ("e1", uid, "2026-07-12T18:15:00+00:00", 45.76, 4.86, None),
            ("e-old", uid, "2026-07-01T18:05:00+00:00", 45.70, 4.80, None),
            ("e-other", other_uid, "2026-07-12T18:05:00+00:00", 1.0, 1.0, None),
        ],
    )
    conn.commit()
    polylines = all_route_polylines(conn, uid)
    assert len(polylines) == 2, polylines  # e1 + e-old, e-other excluded
    assert polylines["e1"] == [[45.75, 4.85], [45.76, 4.86]], polylines
    assert all_route_polylines(conn, other_uid) == {"e-other": [[1.0, 1.0]]}

    snap = history_snapshot(conn, uid, "2026-07-13")
    acts = snap["activities_last_7_days"]
    assert len(acts) == 1, acts  # e-old out of window, e-other scoped
    assert acts[0]["duration_min"] == 30 and acts[0]["rpe"] == 6.0
    assert acts[0]["avg_hr"] == 140 and acts[0]["max_hr"] == 160
    assert acts[0]["kcal"] == 250, acts  # ac2 doesn't overlap e1
    assert snap["statuses_last_7_days"] == [
        {"date": "2026-07-11", "status": "green"},
        {"date": "2026-07-12", "status": "yellow"},
    ]
    adherence = snap["adherence_last_7_days"]
    assert adherence == [
        {"date": "2026-07-11", "planned": "treadmill", "tier": "train",
         "done": False, "done_type": None, "duration_min": 0},
        {"date": "2026-07-12", "planned": "upper_body", "tier": "train",
         "done": True, "done_type": None, "duration_min": 30},
    ], adherence
    assert snap["training_load"] == {
        "date": "2026-07-12", "ctl": 10.1, "atl": 20.5, "tsb": -10.3,
    }
    # Yesterday (07-12) was planned AND done -- nothing to flag.
    assert snap["session_skipped_yesterday"] is None, snap

    # One day earlier, yesterday becomes 07-11: planned (treadmill)
    # but no exercise_sessions row exists for it -- a real skip,
    # pulled out on its own rather than left inside the adherence list.
    skip_snap = history_snapshot(conn, uid, "2026-07-12")
    assert skip_snap["session_skipped_yesterday"] == {
        "date": "2026-07-11", "session_type": "treadmill",
    }, skip_snap

    # A day told to rest, or to walk instead, is not a skipped
    # session: the prompt used to answer "plusieurs jours rouges avec
    # seances sautees : relance la regularite" to someone in bed.
    for tier in ("rest", "recovery"):
        conn.execute(
            "UPDATE coach_log SET tier = ? WHERE user_id = ? AND "
            "local_date = '2026-07-11'", (tier, uid),
        )
        conn.commit()
        told = history_snapshot(conn, uid, "2026-07-12")
        assert told["session_skipped_yesterday"] is None, (tier, told)
        row = [r for r in told["adherence_last_7_days"]
               if r["date"] == "2026-07-11"][0]
        assert row["tier"] == tier and row["done"] is False, row
    # A recovery day where kettlebell was done anyway (declared): done,
    # and named as a change for the message.
    import done_sessions
    done_sessions.declare(conn, uid, "2026-07-11", "kettlebell", today="2026-07-12")
    changed = history_snapshot(conn, uid, "2026-07-12")
    assert changed["session_changed_yesterday"] == {
        "date": "2026-07-11", "done": "kettlebell", "planned": "treadmill",
        "planned_tier": "recovery",
    }, changed["session_changed_yesterday"]
    assert [r for r in changed["adherence_last_7_days"]
            if r["date"] == "2026-07-11"][0]["done"] is True
    # Declared "nothing": a skip on a training day, whatever was logged.
    conn.execute("UPDATE coach_log SET tier = 'train' WHERE user_id = ? AND "
                 "local_date = '2026-07-11'", (uid,))
    conn.commit()
    done_sessions.declare(conn, uid, "2026-07-11", done_sessions.NOTHING, today="2026-07-12")
    assert history_snapshot(conn, uid, "2026-07-12")["session_skipped_yesterday"]
    done_sessions.clear(conn, uid, "2026-07-11")
    conn.execute(
        "UPDATE coach_log SET tier = NULL WHERE user_id = ? AND "
        "local_date = '2026-07-11'", (uid,),
    )
    conn.commit()
    # ...and rows from before the column existed read as training.
    assert history_snapshot(conn, uid, "2026-07-12")[
        "session_skipped_yesterday"
    ] == {"date": "2026-07-11", "session_type": "treadmill"}

    # label_override wins when the old session is in range.
    old_snap = history_snapshot(conn, uid, "2026-07-02")
    assert old_snap["activities_last_7_days"][0]["label"] == "tapis"
    # Empty DB degrades to empty containers.
    empty = history_snapshot(conn, other_uid, "2026-01-01")
    assert empty == {
        "activities_last_7_days": [], "statuses_last_7_days": [],
        "adherence_last_7_days": [], "session_skipped_yesterday": None,
        "session_changed_yesterday": None,
        "training_load": {},
    }, empty

    # --- movement_summary: every signal judged against a goal --------
    mv_conn = db.connect(Path(tempfile.mkdtemp()) / "mv.db")
    db.init_db(mv_conn)
    mv = db.create_user(mv_conn, "mover", "password1234")
    db.set_setting(mv_conn, mv, "step_goal", "10000")
    # The reported day: a desk job. 2765 steps, 4 floors, sat all day,
    # stressed, battery drained to 23.
    mv_conn.execute(
        "INSERT INTO garmin_daily_summary (user_id, local_date, "
        "total_steps, floors_ascended, sedentary_seconds, "
        "moderate_intensity_min, vigorous_intensity_min) VALUES "
        "(?, '2026-10-01', 2765, 4, 46800, 6, 0)", (mv,),
    )
    mv_conn.execute(
        "INSERT INTO garmin_stress (user_id, local_date, avg_level, "
        "max_level) VALUES (?, '2026-10-01', 58, 90)", (mv,),
    )
    mv_conn.execute(
        "INSERT INTO garmin_body_battery (user_id, local_date, charged, "
        "drained, highest, lowest) VALUES (?, '2026-10-01', 30, 70, 61, "
        "9)", (mv,),
    )
    mv_conn.commit()
    summary = movement_summary(mv_conn, mv, "2026-10-02")
    assert summary["steps"] == {
        "value": 2765, "goal": 10000, "pct": 28, "verdict": "low",
    }, summary
    assert summary["floors"]["verdict"] == "low", summary  # 4 of 10
    assert summary["sedentary_hours"] == 13.0, summary
    assert summary["stress_avg"] == 58 and summary["battery_lowest"] == 9
    assert summary["flags"] == [
        "steps_low", "floors_low", "sedentary_high", "stress_high",
        "battery_drained",
    ], summary
    # One day of a week is "too early", never "low".
    assert summary["intensity_week"]["verdict"] == "too_early", summary
    assert "intensity_low" not in summary["flags"]
    # A full week short of the goal IS low; vigorous counts double.
    for offset in range(2, 8):
        day = (dt.date(2026, 10, 2) - dt.timedelta(days=offset)).isoformat()
        mv_conn.execute(
            "INSERT INTO garmin_daily_summary (user_id, local_date, "
            "total_steps, moderate_intensity_min, vigorous_intensity_min) "
            "VALUES (?, ?, 9000, 5, 5)", (mv, day),
        )
    mv_conn.commit()
    week = movement_summary(mv_conn, mv, "2026-10-02")["intensity_week"]
    assert week["value"] == 6 + 6 * 15, week  # 6 + six days of 5 + 2*5
    assert week["verdict"] == "low" and week["pct"] == 64, week
    # Goals met -> no flag; nothing known -> no judgement invented.
    db.set_setting(mv_conn, mv, "step_goal", "2000")
    db.set_setting(mv_conn, mv, "floors_goal", "3")
    met = movement_summary(mv_conn, mv, "2026-10-02")
    assert met["steps"]["verdict"] == "reached", met
    assert "steps_low" not in met["flags"] and "floors_low" not in met["flags"]
    assert movement_summary(mv_conn, mv, "2026-01-01")["flags"] == []

    # Yesterday's whole-day stress is what the status vote reads.
    assert daily_wellness(mv_conn, mv, "2026-10-02")[
        "stress_avg_yesterday"
    ] == 58

    # Week/month totals: the 7-day window holds 2026-09-26..10-02.
    mv_conn.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date) VALUES ('ps1', ?, '2026-10-01T18:00:00Z', "
        "'2026-10-01T18:40:00Z', '2026-10-01')", (mv,),
    )
    mv_conn.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date) VALUES ('ps2', ?, '2026-09-10T18:00:00Z', "
        "'2026-09-10T18:30:00Z', '2026-09-10')", (mv,),
    )
    mv_conn.commit()
    week_stats = period_stats(mv_conn, mv, "2026-10-02", 7)
    assert week_stats["sessions"] == 1 and week_stats["active_min"] == 40, week_stats
    # 10-01 (6) plus 09-26..09-30 (five days of 15); 09-25 is outside.
    assert week_stats["intensity_min"] == 6 + 5 * 15, week_stats
    month_stats = period_stats(mv_conn, mv, "2026-10-02", 30)
    assert month_stats["sessions"] == 2 and month_stats["active_min"] == 70
    assert month_stats["distance_km"] is None, month_stats  # never synced
    empty = period_stats(mv_conn, mv, "2020-01-01", 7)
    assert empty["steps_avg"] is None and empty["intensity_min"] is None
    assert empty["sessions"] == 0 and empty["active_min"] == 0, empty

    print("metrics.py: all checks passed")
