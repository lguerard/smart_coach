#!/usr/bin/env python3
"""Daily-adaptive training levels.

Ported from garmin-coach/training.py: same per-session-type level
(0-10), same green/yellow/red daily status, same level -> concrete
workout numbers. Changes from the original:

1. State lives in smart_coach's db (``levels`` table) instead of a
   flat JSON file.
2. Resting-HR baseline is computed directly from smart_coach's own
   ingested history (no more manual rolling-window bookkeeping -- the
   full history is already in the db), plus a NEW activity-load vote
   with no garmin-coach equivalent.
3. HRV and training-readiness are back as real votes (they were
   dropped in the Health-Connect-only era -- see metrics.py's
   ``garmin_wellness`` -- now pulled straight from the Garmin API via
   ingest/garmin_api.py). Body battery and stress have no vote: body
   battery is a running energy gauge, not a morning score, and a
   separate stress vote would double-count what training-readiness's
   own aggregate already factors in -- both are dashboard/LLM context
   only (metrics.daily_wellness).
"""

import datetime as dt
import json
import math
import sqlite3
from typing import Optional

import db
import exercise_library
import muscles
# For the sleep window in calibration_report(). metrics imports db and
# training_load, never training, so this stays acyclic.
import metrics

LEVEL_MIN, LEVEL_MAX = 0, 10

SESSION_LABEL_FR = {
    "treadmill": "Tapis",
    "lower_body": "Muscu bas du corps",
    "upper_body": "Muscu haut du corps + gainage",
    "calisthenics": "Calisthenie",
    "kettlebell": "Kettlebell a la maison",
}

STATUS_LABEL_FR = {
    "green": "vert - progression",
    "yellow": "jaune - maintien",
    "red": "rouge - seance allegee",
}

# Tunable thresholds -- reasonable starting points, same posture as
# garmin-coach's original constants: retune against real mornings.
SLEEP_SCORE_GOOD, SLEEP_SCORE_POOR = 75, 60
RHR_SPIKE_RED_MIN = 5  # bpm above rolling personal baseline
RHR_BASELINE_DAYS = 14
ACTIVITY_LOAD_SPIKE_RATIO = 1.5  # recent-7d vs previous-7d minutes
ACTIVITY_LOAD_HIGH_RPE = 7.0
TRAINING_READINESS_GOOD, TRAINING_READINESS_POOR = 75, 50  # 0-100 scale
# The day's VOTES use gentler bands than the "good night" / "poor
# readiness" marks above (achievements, illness watch): Garmin's own
# readiness bands call 50-74 "moderate -- ready for moderate training",
# and a fair night (60-79) is not a reason to stop progressing. With 75
# as the green line, someone who sleeps averagely was yellow every day
# and their levels never moved.
SLEEP_VOTE_GREEN, SLEEP_VOTE_RED = 70, 50
READINESS_VOTE_GREEN, READINESS_VOTE_RED = 55, 30
# Supporting signals (the watch's blend of the same heart data) weigh
# half a yellow; core ones a full one.
HALF_WEIGHT_LABELS = {"Batterie", "Stress (veille)"}
# Signals strong enough to turn the day red alone; any other red only
# makes it yellow, two reds make it red.
STRONG_RED_LABELS = {"FC de repos", "VFC"}
# A yellow that holds the day back by itself: tonight's main muscles
# still tired (muscles.session_vote) -- pushing them up a level is
# exactly what not to do.
BLOCKING_YELLOW_LABELS = {"Fatigue musculaire"}
# Steady progression: a level held this many done sessions in a row,
# none of them too hard, goes up on a non-red day.
STEADY_SESSIONS = 2
# TSB (yesterday's CTL - ATL): very negative means fatigue has been
# accumulating for a while -- unlike a single red day, TSB is already
# a smoothed signal (42d/7d windows), so one critical reading is
# trustworthy enough to force a deload immediately, no streak needed.
TSB_DELOAD_THRESHOLD = -20.0


def get_level(
    conn: sqlite3.Connection, user_id: int, session_type: str,
) -> int:
    """Current level for a session type (0 if never set).

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        session_type (str): One of ``SESSION_LABEL_FR``'s
            values.

    Returns:
        int: Current level.
    """
    row = conn.execute(
        "SELECT level FROM levels WHERE user_id = ? AND session_type = ?",
        (user_id, session_type),
    ).fetchone()
    return row["level"] if row else 0


def set_level(
    conn: sqlite3.Connection, user_id: int, session_type: str, level: int,
) -> None:
    """Persist a session type's new level.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        session_type (str): Session type key.
        level (int): New level.
    """
    conn.execute(
        "INSERT INTO levels (user_id, session_type, level) VALUES "
        "(?, ?, ?) ON CONFLICT(user_id, session_type) DO UPDATE SET "
        "level = excluded.level",
        (user_id, session_type, level),
    )
    conn.commit()


def get_red_streak(
    conn: sqlite3.Connection, user_id: int, session_type: str,
) -> int:
    """Current consecutive-red count for a session type (0 if unset)."""
    row = conn.execute(
        "SELECT red_streak FROM levels WHERE user_id = ? AND "
        "session_type = ?", (user_id, session_type),
    ).fetchone()
    return row["red_streak"] if row else 0


def set_red_streak(
    conn: sqlite3.Connection, user_id: int, session_type: str, streak: int,
) -> None:
    """Persist a session type's consecutive-red count."""
    conn.execute(
        "INSERT INTO levels (user_id, session_type, level, red_streak) "
        "VALUES (?, ?, 0, ?) ON CONFLICT(user_id, session_type) DO "
        "UPDATE SET red_streak = excluded.red_streak",
        (user_id, session_type, streak),
    )
    conn.commit()


def get_deload_until(
    conn: sqlite3.Connection, user_id: int, session_type: str,
) -> Optional[str]:
    """ISO date a session type's active deload window ends, if any."""
    row = conn.execute(
        "SELECT deload_until FROM levels WHERE user_id = ? AND "
        "session_type = ?", (user_id, session_type),
    ).fetchone()
    return row["deload_until"] if row else None


def set_deload_until(
    conn: sqlite3.Connection, user_id: int, session_type: str,
    date: Optional[str],
) -> None:
    """Persist (or clear, with ``None``) a session type's deload window."""
    conn.execute(
        "INSERT INTO levels (user_id, session_type, level, deload_until) "
        "VALUES (?, ?, 0, ?) ON CONFLICT(user_id, session_type) DO "
        "UPDATE SET deload_until = excluded.deload_until",
        (user_id, session_type, date),
    )
    conn.commit()


# Deload guardrail: one red day is a lighter session that day; 3 reds in
# a row (or accumulated fatigue, or an illness) make a whole week of
# them. The level itself stays: a tired week takes no strength away, and
# since levels only go up on sessions done, each one lost would cost two
# good sessions to win back. Only the work moves a level (level_step).
RED_STREAK_THRESHOLD = 3
DELOAD_DAYS = 7
# Lighter sessions still ahead on the first days after an illness.
ILLNESS_LIGHT_DAYS_AFTER = 3
LIGHT_INCLINE_CUT = 3  # treadmill points off on a lighter day
LIGHT_DURATION = 0.75  # of a walk's length


def lighten(values: dict) -> dict:
    """The day's session made lighter: one tour less of the same moves
    (never under two), or a shorter, flatter walk."""
    minutes = values.get("duration_min") or 0
    if "speed_kmh" in values:
        return {**values, "duration_min": max(min(minutes, 15), round(minutes * LIGHT_DURATION)),
                "incline_pct": max(0, (values.get("incline_pct") or 0) - LIGHT_INCLINE_CUT)}
    rounds = values.get("rounds") or 1
    if rounds < 3:
        return values
    out = {**values, "rounds": rounds - 1,
           "duration_min": max(1, round(minutes * (rounds - 1) / rounds))}
    if "tours" in out:
        out["tours"] = rounds - 1
    return out


def is_light(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
) -> bool:
    """Whether the morning made that day's session lighter -- and the
    person did not ask for the full one anyway (day_actions)."""
    decided = _level_decided(conn, user_id, session_type, date)
    if not decided or not decided.get("light"):
        return False
    import day_actions

    return day_actions.anyway_for(conn, user_id, date) is None


def _trigger_deload(
    conn: sqlite3.Connection, user_id: int, session_type: str, level: int,
    date: str, trigger: str,
) -> dict:
    """Open the week of lighter sessions, shared by every trigger; the
    level is kept.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        session_type (str): Session type key.
        level (int): Current level.
        date (str): ISO local date (today) -- deload window start.
        trigger (str): ``"red_streak"`` or ``"tsb"``, logged to
            ``deload_events`` for the Progress page's history.

    Returns:
        dict: ``level``, ``in_deload=True``, ``deload_triggered=True``,
        ``trigger``.
    """
    ends_at = (
        dt.date.fromisoformat(date) + dt.timedelta(days=DELOAD_DAYS)
    ).isoformat()
    set_red_streak(conn, user_id, session_type, 0)
    set_deload_until(conn, user_id, session_type, ends_at)
    conn.execute(
        "INSERT INTO deload_events (user_id, session_type, triggered_at, "
        "ends_at, trigger) VALUES (?, ?, ?, ?, ?)",
        (user_id, session_type, date, ends_at, trigger),
    )
    conn.commit()
    return {
        "level": level, "in_deload": True, "deload_triggered": True,
        "trigger": trigger, "light": True,
    }


# --- Tiers: what a day actually asks for ---------------------------
#
# The level system has a floor. At level 0 the treadmill session is
# still 5.5 km/h at 12% incline for 20 minutes, which is a real
# workout, and every red day after that changes nothing: a person ill
# for a week was handed the identical prescription each morning,
# because "lighter" had run out of room. Below the floor there are two
# more steps, neither of which has a level:
#
#   recovery  an easy flat walk, in place of the scheduled session
#   rest      no session at all
TIER_TRAIN, TIER_RECOVERY, TIER_REST = "train", "recovery", "rest"
TIER_LABEL_FR = {
    TIER_TRAIN: "entrainement", TIER_RECOVERY: "recuperation",
    TIER_REST: "repos",
}
RECOVERY_VALUES = {"speed_kmh": 4.5, "incline_pct": 0, "duration_min": 20}
# A red day with nothing left to cut, and no sign of illness: a walk that
# still counts -- brisk, uphill, long enough to burn ~200-250 kcal --
# while sparing the muscles. The flat walk above stays for the way back
# from a rest day, when the body was the problem.
ACTIVE_RECOVERY_VALUES = {"speed_kmh": 5.0, "incline_pct": 5, "duration_min": 35}
RECOVERY_GENTLE, RECOVERY_ACTIVE = "gentle", "active"
# Recoveries that are not about illness: at most this many per rolling
# week. Past that, a red day trains at its (already lowered) level --
# weight loss and muscle both need the sessions to happen.
ACTIVE_RECOVERY_PER_WEEK = 1


def recovery_values(kind: Optional[str], cap_min: Optional[int] = None) -> dict:
    """Walk targets for a recovery day of ``kind`` (gentle by default,
    which is also what rows logged before kinds existed were), never
    longer than the person's session cap."""
    values = dict(
        ACTIVE_RECOVERY_VALUES if kind == RECOVERY_ACTIVE else RECOVERY_VALUES
    )
    if cap_min:
        values["duration_min"] = min(values["duration_min"], cap_min)
    return values


def active_recoveries_recent(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> int:
    """Active (non-illness) recovery days in the 6 days before ``date``.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): Today's ISO local date (not counted).

    Returns:
        int: How many of those days the morning run made an active
        recovery walk (latest row per day).
    """
    start = (dt.date.fromisoformat(date) - dt.timedelta(days=6)).isoformat()
    return conn.execute(
        "SELECT COUNT(*) AS n FROM coach_log c WHERE c.user_id = ? "
        "AND c.local_date >= ? AND c.local_date < ? "
        "AND c.id = (SELECT MAX(id) FROM coach_log WHERE user_id = c.user_id "
        "AND local_date = c.local_date) "
        "AND c.tier = 'recovery' AND c.recovery_kind = 'active'",
        (user_id, start, date),
    ).fetchone()["n"]


def sick_until(conn: sqlite3.Connection, user_id: int) -> Optional[str]:
    """The date the person said they are ill until, if it is set.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.

    Returns:
        str | None: ISO date, or None when unset or not a valid date.
    """
    value = (db.get_setting(conn, user_id, "sick_until") or "").strip()
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return None
    return value


def is_self_reported_sick(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> bool:
    """Whether ``date`` falls inside a declared illness.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date.

    Returns:
        bool: True up to and including the ``sick_until`` date.
    """
    until = sick_until(conn, user_id)
    return until is not None and date <= until


def set_sick(
    conn: sqlite3.Connection, user_id: int, today: str, days: int,
) -> Optional[str]:
    """Declare an illness for ``days`` days counting today, or clear it.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        today (str): ISO local date.
        days (int): 1 means today only; 0 (or less) clears the flag.

    Returns:
        str | None: The new ``sick_until`` date, None when cleared.
    """
    if days <= 0:
        db.set_setting(conn, user_id, "sick_until", "")
        return None
    until = (
        dt.date.fromisoformat(today) + dt.timedelta(days=days - 1)
    ).isoformat()
    db.set_setting(conn, user_id, "sick_until", until)
    return until


def consecutive_red_days(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> int:
    """Run of red days immediately before ``date``.

    Across every session type, unlike ``get_red_streak`` which belongs
    to one type: what a red day says about the body does not depend on
    which session happened to be scheduled. A day with no coach_log row
    ends the run, and the latest row wins when a day was logged twice.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today, excluded).

    Returns:
        int: How many days in a row, ending yesterday, were red.
    """
    rows = conn.execute(
        "SELECT local_date, status FROM coach_log WHERE id IN ("
        "SELECT MAX(id) FROM coach_log WHERE user_id = ? AND "
        "local_date < ? GROUP BY local_date) ORDER BY local_date DESC",
        (user_id, date),
    ).fetchall()
    run = 0
    expected = dt.date.fromisoformat(date) - dt.timedelta(days=1)
    for row in rows:
        if row["local_date"] != expected.isoformat() or row["status"] != "red":
            break
        run += 1
        expected -= dt.timedelta(days=1)
    return run


def previous_tier(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> str:
    """What yesterday asked for; ``train`` when unknown.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today).

    Returns:
        str: One of the ``TIER_*`` constants.
    """
    yesterday = (
        dt.date.fromisoformat(date) - dt.timedelta(days=1)
    ).isoformat()
    row = conn.execute(
        "SELECT tier FROM coach_log WHERE user_id = ? AND local_date = ? "
        "ORDER BY id DESC LIMIT 1", (user_id, yesterday),
    ).fetchone()
    return (row["tier"] if row and row["tier"] else TIER_TRAIN)


def tier_before_guardrail(
    conn: sqlite3.Connection, user_id: int, date: str, illness: dict,
) -> Optional[dict]:
    """Rest or recovery decided without needing today's level.

    Checked BEFORE the deload guardrail on purpose: when the body is
    the problem, the day should not also be scored against the level
    system -- no further level cut, no red streak counted on a day the
    session is not even happening.

    Order of precedence: a declared illness, then the sensors' own
    reading of one (``illness_watch``), then the first day back after a
    rest, which is a walk and not the full session again.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today).
        illness (dict): ``illness_watch`` output.

    Returns:
        dict | None: ``{"tier", "reasons"}``, or None to carry on with
        the normal level-based flow.
    """
    if is_self_reported_sick(conn, user_id, date):
        return {
            "tier": TIER_REST,
            "reasons": [f"tu es declare malade jusqu'au {sick_until(conn, user_id)}"],
        }
    if illness.get("suspected"):
        shown = ", ".join(illness.get("signals", [])[:3])
        return {
            "tier": TIER_REST,
            "reasons": [
                "signes compatibles avec une maladie ou un gros "
                f"surmenage ({shown})"
            ],
        }
    if previous_tier(conn, user_id, date) == TIER_REST:
        return {
            "tier": TIER_RECOVERY, "kind": RECOVERY_GENTLE,
            "reasons": ["reprise douce apres un jour de repos"],
        }
    return None


def tier_after_guardrail(
    status: Optional[str], level: Optional[int], active_recent: int = 0,
) -> Optional[dict]:
    """Active recovery for a red day the level system cannot absorb.

    A red day normally trains lighter (``lighten``), including the
    second or third red day running -- the deload guardrail handles
    streaks. Only a red day with the level already at
    its floor, nothing left to lighten, becomes a walk: an active one,
    uphill, and at most ``ACTIVE_RECOVERY_PER_WEEK`` per rolling week;
    past that it trains at the floor level.

    Parameters:
        status (str | None): Today's ``compute_status`` result.
        level (int | None): Today's level.
        active_recent (int): ``active_recoveries_recent`` for today.

    Returns:
        dict | None: ``{"tier": recovery, "kind": active, "reasons"}``,
        or None to train.
    """
    if status != "red" or level is None or level > LEVEL_MIN:
        return None
    if active_recent >= ACTIVE_RECOVERY_PER_WEEK:
        return None
    return {
        "tier": TIER_RECOVERY, "kind": RECOVERY_ACTIVE,
        "reasons": [
            "jour rouge et niveau deja au minimum : marche active a la "
            "place, pour garder la depense sans fatiguer les muscles"
        ],
    }


def describe_tier_fr(
    tier: str, scheduled_title: str, reasons: list[str],
    values: Optional[dict] = None,
) -> str:
    """French calendar/coach description of a rest or recovery day.

    Parameters:
        tier (str): ``TIER_REST`` or ``TIER_RECOVERY``.
        scheduled_title (str): The session the week plan had scheduled.
        reasons (list[str]): Why, from the tier functions above.
        values (dict | None): ``RECOVERY_VALUES`` for a recovery day.

    Returns:
        str: One sentence, reasons included.
    """
    why = " ; ".join(reasons)
    if tier == TIER_REST:
        return (
            f"REPOS - pas de seance aujourd'hui ({scheduled_title} "
            f"annule) : {why}. Hydrate-toi, dors, et au plus une marche "
            "tranquille si l'envie est la."
        )
    values = values or RECOVERY_VALUES
    kind = ("marche active en pente" if values.get("incline_pct")
            else "marche tranquille a plat")
    return (
        f"RECUPERATION - {kind} : "
        f"{values['speed_kmh']} km/h, inclinaison "
        f"{values['incline_pct']}%, {values['duration_min']} min continu, "
        f"a la place de {scheduled_title} ({why})."
    )


def tier_event_title(
    tier: str, scheduled_title: str, values: Optional[dict] = None,
) -> Optional[str]:
    """Calendar title for a day the morning run changed, else ``None``.

    The event keeps the plan's title on a training day. On a rest or
    recovery day it says what actually happens, so the calendar never
    reads "Kettlebell" above a description that cancels it.

    Parameters:
        tier (str): ``TIER_TRAIN`` / ``TIER_RECOVERY`` / ``TIER_REST``.
        scheduled_title (str): The week plan's title for the day.
        values (dict | None): Today's values (recovery duration).

    Returns:
        str | None: The new title, or ``None`` to keep the planned one.
    """
    if tier == TIER_REST:
        return f"Repos ({scheduled_title} annulé)"
    if tier == TIER_RECOVERY:
        values = values or RECOVERY_VALUES
        walk = "Marche active" if values.get("incline_pct") else "Marche de récupération"
        return f"{walk} {values.get('duration_min')} min ({scheduled_title} annulé)"
    return None


# Illness/overreaching watch: independent physiological signals
# agreeing on the same day, sustained across days, rather than any
# single vote -- a hard training day alone can spike RHR or dent
# readiness, but RHR, HRV and readiness all bad together, more than
# one day running, is a much more specific pattern. Reuses the exact
# thresholds each vote already uses (RHR_SPIKE_RED_MIN,
# TRAINING_READINESS_POOR, HRV "LOW"), not new ones invented for
# this -- there is no clinical basis here to pick a different cutoff,
# only a basis to combine the ones already tuned.
ILLNESS_WATCH_DAYS = 3
ILLNESS_MIN_SIGNALS = 2  # bad signals on one day, at least one a core one
ILLNESS_MIN_DISTRESSED_DAYS = 2  # of ILLNESS_WATCH_DAYS
# Enough on a single day to act without waiting for a second one: three
# independent signals agreeing, one of them core, is not a bad night.
ILLNESS_FAST_PATH_SIGNALS = 3
# Supporting signals. None of these can make a day distressed alone or
# together -- a stressful week and a poor night look the same from the
# wrist -- they only count next to a core signal.
BODY_BATTERY_POOR = 40  # morning peak below this: never really recharged
STRESS_HIGH = metrics.STRESS_HIGH  # Garmin's "medium" band starts at 51
RESPIRATION_RISE_BRPM = 2.0  # waking rate above the personal baseline
RESPIRATION_BASELINE_DAYS = 14


def respiration_baseline(
    conn: sqlite3.Connection, user_id: int, date: str,
    days: int = RESPIRATION_BASELINE_DAYS,
) -> Optional[float]:
    """Mean waking respiration rate over the ``days`` before ``date``.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date, excluded from the window.
        days (int): Window length.

    Returns:
        float | None: Mean breaths per minute, or None with fewer than
        5 readings (a baseline from two nights is not one).
    """
    start = (dt.date.fromisoformat(date) - dt.timedelta(days=days)).isoformat()
    end = (dt.date.fromisoformat(date) - dt.timedelta(days=1)).isoformat()
    row = conn.execute(
        "SELECT AVG(avg_waking) AS mean, COUNT(avg_waking) AS n FROM "
        "garmin_respiration WHERE user_id = ? AND local_date BETWEEN ? "
        "AND ?", (user_id, start, end),
    ).fetchone()
    return row["mean"] if row["n"] >= 5 else None


def _distress_signals(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> list[tuple[str, bool]]:
    """Which recovery signals were bad on one date.

    Core signals are the autonomic ones -- resting HR above baseline,
    HRV status LOW, training readiness poor. Supporting signals are
    body battery that never recharged, high stress, and a waking
    respiration rate above the personal baseline: each real, none
    specific to illness, so they only add weight beside a core one.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date.

    Returns:
        list[tuple[str, bool]]: ``(French label, is_core)`` for each
        signal that was bad that day (empty if none, or if there is no
        data at all).
    """
    wellness = metrics.daily_wellness(conn, user_id, date)
    baseline = rhr_baseline(conn, user_id, date)
    signals: list[tuple[str, bool]] = []
    resting_hr = wellness.get("resting_hr")
    if resting_hr is not None and baseline is not None:
        spike = resting_hr - baseline
        if spike >= RHR_SPIKE_RED_MIN:
            signals.append((f"FC repos {spike:+.0f} vs base", True))
    if wellness.get("hrv_status") == "LOW":
        signals.append(("VFC basse", True))
    readiness = wellness.get("training_readiness_score")
    if readiness is not None and readiness < TRAINING_READINESS_POOR:
        signals.append((f"recuperation {readiness:.0f}/100", True))
    battery = wellness.get("body_battery_highest")
    if battery is not None and battery < BODY_BATTERY_POOR:
        signals.append((f"batterie corporelle {battery:.0f}", False))
    stress = wellness.get("stress_avg_level")
    if stress is not None and stress >= STRESS_HIGH:
        signals.append((f"stress {stress:.0f}", False))
    breathing = wellness.get("respiration_avg_waking")
    breathing_base = respiration_baseline(conn, user_id, date)
    if (
        breathing is not None and breathing_base is not None
        and breathing - breathing_base >= RESPIRATION_RISE_BRPM
    ):
        signals.append(
            (f"respiration {breathing:.0f} vs base {breathing_base:.0f}", False)
        )
    return signals


def _is_distressed(signals: list[tuple[str, bool]]) -> bool:
    """Enough signals on one day, at least one of them core."""
    return (
        len(signals) >= ILLNESS_MIN_SIGNALS
        and any(core for _, core in signals)
    )


def illness_watch(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> dict:
    """Flag a pattern of recovery signals consistent with illness or
    serious overreaching -- not a diagnosis, a reason to back off.

    A day counts as "distressed" when at least ``ILLNESS_MIN_SIGNALS``
    signals are bad together and at least one is a core one (see
    ``_distress_signals``). ``suspected`` is true when at least
    ``ILLNESS_MIN_DISTRESSED_DAYS`` of the last ``ILLNESS_WATCH_DAYS``
    days (today included) were distressed -- or when today alone shows
    ``ILLNESS_FAST_PATH_SIGNALS`` signals including a core one, since a
    person who woke up with a resting HR spike, low HRV and a body
    battery that never filled should not be sent out on the treadmill
    to wait for a second day to confirm it. Deliberately harder to
    trigger than any single vote: what this feeds is telling someone to
    train less, and the sensors' own reading is only half the story --
    ``sick_until`` in Settings is the other half.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today).

    Returns:
        dict: ``suspected`` (bool), ``distressed_days`` (int, out of
        ``ILLNESS_WATCH_DAYS``), and ``signals`` (the union of every
        distress label seen in the window, most recent day's signals
        first) -- ``signals`` is empty when ``suspected`` is False.
    """
    per_day = []
    for offset in range(ILLNESS_WATCH_DAYS):
        day = (
            dt.date.fromisoformat(date) - dt.timedelta(days=offset)
        ).isoformat()
        per_day.append((day, _distress_signals(conn, user_id, day)))
    distressed_days = [
        (day, signals) for day, signals in per_day if _is_distressed(signals)
    ]
    today_signals = per_day[0][1]
    fast_path = (
        len(today_signals) >= ILLNESS_FAST_PATH_SIGNALS
        and any(core for _, core in today_signals)
    )
    suspected = (
        len(distressed_days) >= ILLNESS_MIN_DISTRESSED_DAYS or fast_path
    )
    all_signals: list[str] = []
    shown = distressed_days if distressed_days else [(date, today_signals)]
    for _, signals in shown:
        for label, _core in signals:
            if label not in all_signals:
                all_signals.append(label)
    return {
        "suspected": suspected,
        "distressed_days": len(distressed_days),
        "signals": all_signals if suspected else [],
    }


def apply_illness_deload(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> dict[str, dict]:
    """Force a deload across every session type at once.

    apply_deload_guardrail is scoped to one session_type, tied to
    that type's own red streak -- the right shape for "this exercise
    has been going badly," the wrong one for "the body is fighting
    something," which has no opinion about which session type is
    scheduled today. Called once illness_watch says suspected, this
    makes every type lighter in one pass instead of waiting for each one
    to separately rack up its own red streak, which a sick week spread
    across different session types might never do.

    Idempotent: a type already inside an active window only has it
    stretched to ``ILLNESS_LIGHT_DAYS_AFTER`` days from today, so the
    first sessions after a long illness are lighter too.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today) -- deload window start.

    Returns:
        dict[str, dict]: ``_trigger_deload`` result per session type
        this call opened a window for; types already in deload are omitted
        entirely (empty dict if illness was already accounted for
        everywhere).
    """
    triggered = {}
    for session_type in SESSION_LABEL_FR:
        deload_until = get_deload_until(conn, user_id, session_type)
        if deload_until is not None and date <= deload_until:
            stretched = (dt.date.fromisoformat(date) + dt.timedelta(
                days=ILLNESS_LIGHT_DAYS_AFTER)).isoformat()
            if stretched > deload_until:
                set_deload_until(conn, user_id, session_type, stretched)
            continue
        level = get_level(conn, user_id, session_type)
        triggered[session_type] = _trigger_deload(
            conn, user_id, session_type, level, date, "illness",
        )
    return triggered


def apply_deload_guardrail(
    conn: sqlite3.Connection, user_id: int, session_type: str, status: str,
    date: str, tsb: Optional[float] = None, step: int = 0,
) -> dict:
    """Today's level and whether the session is lighter.

    The body decides the day, the work decides the level: a red day (or
    a deload window) makes today's session lighter and leaves the level
    where it is; ``step`` -- what the sessions done say (``level_step``)
    -- moves it on any other day.

    Two triggers open a week of lighter sessions: 3 reds in a row, or
    TSB dropping below ``TSB_DELOAD_THRESHOLD`` -- the latter on a single
    reading, since TSB is already a smoothed 42d/7d signal that catches
    what a red/yellow/red streak never does.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        session_type (str): Session type key.
        status (str): Today's ``compute_status`` result.
        date (str): ISO local date (today).
        tsb (float | None): Yesterday's Training Stress Balance
            (``training_load.latest_training_load``), if computed yet.
        step (int): -1, 0 or +1, from the sessions done.

    Returns:
        dict: ``level`` (already persisted), ``light`` (lighter session
        today), ``in_deload`` (a window is active today),
        ``deload_triggered`` (this call opened it), and ``trigger``
        (``"red_streak"`` or ``"tsb"``) only when it did.
    """
    level = get_level(conn, user_id, session_type)
    deload_until = get_deload_until(conn, user_id, session_type)
    in_deload = deload_until is not None and date <= deload_until

    if (
        not in_deload and tsb is not None
        and tsb <= TSB_DELOAD_THRESHOLD
    ):
        return _trigger_deload(conn, user_id, session_type, level, date, "tsb")

    if status == "red":
        streak = get_red_streak(conn, user_id, session_type) + 1
        if streak >= RED_STREAK_THRESHOLD:
            return _trigger_deload(
                conn, user_id, session_type, level, date, "red_streak",
            )
        set_red_streak(conn, user_id, session_type, streak)
        return {"level": level, "in_deload": in_deload,
                "deload_triggered": False, "light": True}

    set_red_streak(conn, user_id, session_type, 0)
    if in_deload:
        return {"level": level, "in_deload": True,
                "deload_triggered": False, "light": True}
    if deload_until is not None:
        # Window just ended: clear it so next time starts fresh.
        set_deload_until(conn, user_id, session_type, None)
    new_level = max(LEVEL_MIN, min(LEVEL_MAX, level + step))
    set_level(conn, user_id, session_type, new_level)
    return {"level": new_level, "in_deload": False,
            "deload_triggered": False, "light": False}


def rhr_baseline(
    conn: sqlite3.Connection, user_id: int, date: str,
    days: int = RHR_BASELINE_DAYS,
) -> Optional[float]:
    """Mean resting HR over the ``days`` before ``date``.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today), excluded from the window.
        days (int): Window length.

    Returns:
        float | None: Rolling average, or ``None`` if fewer than 3
        readings are on record in that window.
    """
    start = (
        dt.date.fromisoformat(date) - dt.timedelta(days=days)
    ).isoformat()
    end = (dt.date.fromisoformat(date) - dt.timedelta(days=1)).isoformat()
    rows = conn.execute(
        "SELECT bpm FROM resting_heart_rate WHERE user_id = ? AND "
        "local_date BETWEEN ? AND ?", (user_id, start, end),
    ).fetchall()
    if len(rows) < 3:
        return None
    return sum(r["bpm"] for r in rows) / len(rows)


def _sleep_vote(wellness: dict) -> Optional[str]:
    # The person's own "how did you sleep" first: lying awake and still
    # with a low heart rate reads as sleep to the watch, so its score
    # can call a bad night good. "Bad" holds the day and the level
    # (compute_status, plan_day) but never cancels the session on its
    # own.
    import sleep_feedback

    felt = wellness.get("sleep_felt")
    if felt == "ok":
        # A normal night: the watch decides, but a night the person
        # calls normal is never a red one.
        score = _score_vote(wellness.get("sleep_score"))
        return "yellow" if score == "red" else score
    if felt in sleep_feedback.VOTE:
        vote = sleep_feedback.VOTE[felt]
        # A bad night the watch also scores red stays red: saying so
        # never makes the day look better than the measure.
        if felt == "bad" and _score_vote(wellness.get("sleep_score")) == "red":
            return "red"
        return vote
    return _score_vote(wellness.get("sleep_score"))


def _score_vote(score) -> Optional[str]:
    if score is None:
        return None
    if score >= SLEEP_VOTE_GREEN:
        return "green"
    if score < SLEEP_VOTE_RED:
        return "red"
    return "yellow"


def _sleep_detail(wellness: dict) -> str:
    import sleep_feedback

    score = wellness.get("sleep_score")
    garmin = "" if score is None else f"score {score:.0f}"
    felt = sleep_feedback.LABEL_FR.get(wellness.get("sleep_felt") or "")
    if felt:
        return f"tu dis : {felt}" + (f" (montre : {garmin})" if garmin else "")
    return garmin


def _activity_load_vote(wellness: dict) -> Optional[str]:
    recent = wellness.get("recent_minutes")
    previous = wellness.get("previous_minutes")
    if recent is None or previous is None:
        return None
    high_rpe = (wellness.get("recent_avg_rpe") or 0) >= ACTIVITY_LOAD_HIGH_RPE
    if previous == 0:
        return "yellow" if recent > 0 and high_rpe else None
    ratio = recent / previous
    if ratio >= ACTIVITY_LOAD_SPIKE_RATIO:
        return "red" if high_rpe else "yellow"
    return "green"


def _resting_hr_vote(
    wellness: dict, baseline_rhr: Optional[float],
) -> Optional[str]:
    resting_hr = wellness.get("resting_hr")
    if resting_hr is None or baseline_rhr is None:
        return None
    spike = resting_hr - baseline_rhr
    return "red" if spike >= RHR_SPIKE_RED_MIN else "green"


_HRV_STATUS_VOTE = {"BALANCED": "green", "UNBALANCED": "yellow", "LOW": "red"}


def _hrv_vote(wellness: dict) -> Optional[str]:
    return _HRV_STATUS_VOTE.get(wellness.get("hrv_status"))


def _training_readiness_vote(wellness: dict) -> Optional[str]:
    score = wellness.get("training_readiness_score")
    if score is None:
        return None
    if score >= READINESS_VOTE_GREEN:
        return "green"
    if score < READINESS_VOTE_RED:
        return "red"
    return "yellow"


def _body_battery_vote(wellness: dict) -> Optional[str]:
    """Morning body battery peak: never really recharged -> yellow.

    Capped at yellow on purpose. Body battery and stress are the
    watch's own blend of the same heart-rate and HRV signals the other
    votes already read, so letting them also turn a day red would count
    one bad night twice -- but a day that was not recharged is not a day
    to be pushed up a level either, which is all yellow does.
    """
    peak = wellness.get("body_battery_highest")
    if peak is None:
        return None
    return "yellow" if peak < BODY_BATTERY_POOR else "green"


def _stress_vote(wellness: dict) -> Optional[str]:
    """Yesterday's whole-day stress average: high -> yellow, capped.

    Yesterday's, not today's: at wake-up today's average only covers the
    night. Capped at yellow for the same reason as the battery vote.
    """
    average = wellness.get("stress_avg_yesterday")
    if average is None:
        return None
    return "yellow" if average >= STRESS_HIGH else "green"


# Two sessions in a row felt too hard means the level is wrong, whatever
# this morning's recovery says -- one bad evening is noise, two is a
# pattern. Same, mirrored, for a level that has become too easy.
FEEDBACK_STREAK = 2

_FEEDBACK_LABEL_FR = {
    "easy": "trop facile", "right": "au bon niveau", "hard": "trop dure",
}


def recent_feedback(
    conn: sqlite3.Connection, user_id: int, session_type: str,
    limit: int = FEEDBACK_STREAK,
) -> list[str]:
    """The last ratings given for one session type, most recent first.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        session_type (str): Session type the ratings belong to.
        limit (int): How many to look back on.

    Returns:
        list[str]: ``"easy"`` / ``"right"`` / ``"hard"``, newest first;
        for a loaded session, only those given since the kettlebell last
        went up (``BELL_CHANGED_KEY``).
    """
    since = (db.get_setting(conn, user_id, BELL_CHANGED_KEY)
             if session_type in LOADED_TYPES else "")
    return [
        row["rating"] for row in conn.execute(
            "SELECT rating FROM session_feedback WHERE user_id = ? AND "
            "session_type = ? AND (? = '' OR created_at > ?) "
            "ORDER BY local_date DESC LIMIT ?",
            (user_id, session_type, since, since, limit),
        )
    ]


RATEABLE_DAYS = 14


def rateable_sessions(
    conn: sqlite3.Connection, user_id: int, date: str,
    days: int = RATEABLE_DAYS,
) -> list[dict]:
    """Sessions that can still be rated, newest first.

    A day counts with the session actually done when that is known
    (``done_sessions``: declared, or read from the activity's name) --
    a kettlebell session on a recovery day is rated as kettlebell --
    else with the planned session on a training day. Rest and recovery
    days with nothing known done, or days declared "nothing" or
    "another activity", have no level to move and are not listed.
    Already-rated days stay listed so a rating can be changed.

    Returns:
        list[dict]: ``{date, session_type, planned, planned_tier, level,
        rating, done}``; ``rating`` None when not rated yet, ``done``
        the ``done_sessions.done_on`` result.
    """
    import done_sessions

    start = (dt.date.fromisoformat(date) - dt.timedelta(days=days - 1)).isoformat()
    planned = {
        r["local_date"]: r for r in conn.execute(
            "SELECT c.local_date, c.session_type, c.level, c.tier "
            "FROM coach_log c WHERE c.user_id = ? AND c.local_date BETWEEN ? AND ? "
            "AND c.id = (SELECT MAX(id) FROM coach_log WHERE user_id = c.user_id "
            "AND local_date = c.local_date)", (user_id, start, date),
        )
    }
    other_days = {
        r["local_date"] for r in conn.execute(
            "SELECT local_date FROM exercise_sessions WHERE user_id = ? AND "
            "local_date BETWEEN ? AND ? UNION SELECT local_date FROM "
            "session_done WHERE user_id = ? AND local_date BETWEEN ? AND ?",
            (user_id, start, date, user_id, start, date),
        )
    }
    ratings = {
        r["local_date"]: r["rating"] for r in conn.execute(
            "SELECT local_date, rating FROM session_feedback WHERE user_id = ? "
            "AND local_date BETWEEN ? AND ?", (user_id, start, date),
        )
    }
    rows = []
    for day in sorted(set(planned) | other_days, reverse=True):
        plan = planned.get(day)
        planned_type = plan["session_type"] if plan else None
        tier = (plan["tier"] or TIER_TRAIN) if plan else None
        actual = done_sessions.actual_type(conn, user_id, day, planned_type, tier)
        if not actual:
            continue
        level = (
            plan["level"] if plan and actual == planned_type and tier == TIER_TRAIN
            else get_level(conn, user_id, actual)
        )
        rows.append({
            "date": day, "session_type": actual, "planned": planned_type,
            "planned_tier": tier, "level": level, "rating": ratings.get(day),
            "done": done_sessions.done_on(conn, user_id, day),
        })
    return rows


def pending_feedback(
    conn: sqlite3.Connection, user_id: int, date: str, now: dt.datetime,
) -> Optional[dict]:
    """The one session the home page asks about, or ``None``.

    Yesterday's unrated session comes first: today's used to win just
    by being newer, so it hid yesterday's behind a session not done
    yet. Today's is only asked once it can have happened -- a workout
    is recorded today, or the scheduled slot is over.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): Today's ISO local date.
        now (datetime): Current local time (naive or aware, local).

    Returns:
        Optional[dict]: A ``rateable_sessions`` row, or ``None``.
    """
    unrated = [
        row for row in rateable_sessions(conn, user_id, date, days=2)
        if row["rating"] is None
    ]
    for row in sorted(unrated, key=lambda r: r["date"]):
        if row["date"] != date:
            return row
        import done_sessions
        import missed_sessions

        done = done_sessions.done_on(conn, user_id, date)

        slot = missed_sessions.day_template(conn, user_id, date)
        try:
            hour, minute = (int(x) for x in str(slot.get("start") or "").split(":"))
            end = (hour * 60 + minute) + int(slot.get("duration_min") or 0)
        except ValueError:
            end = 24 * 60  # no usable slot: wait for a recorded workout
        if done or now.hour * 60 + now.minute >= end:
            return row
    return None


def _feedback_vote(feedback: Optional[list[str]]) -> Optional[str]:
    if not feedback or len(feedback) < FEEDBACK_STREAK:
        return None
    streak = feedback[:FEEDBACK_STREAK]
    if all(r == "hard" for r in streak):
        # Says the level is too high (level_step lowers it), not that
        # the body is unwell today: never a red of its own.
        return "yellow"
    if all(r == "easy" for r in streak):
        return "green"
    return None


_HRV_STATUS_LABEL_FR = {
    "BALANCED": "equilibree", "UNBALANCED": "desequilibree", "LOW": "basse",
}


def _all_votes(
    wellness: dict, baseline_rhr: Optional[float],
    feedback: Optional[list[str]] = None,
    extra_votes: Optional[list[tuple[str, str, str]]] = None,
) -> list[tuple[str, str, str]]:
    """Every signal that has data today, as (label, vote, detail).

    One list, used both to decide the day's status and to explain it on
    the dashboard -- so the explanation can never drift from the verdict
    it explains.

    Parameters:
        wellness (dict): Today's metrics (``metrics.daily_wellness``).
        baseline_rhr (float | None): Rolling personal resting-HR baseline.

    Returns:
        list[tuple[str, str, str]]: Signals with data, in reading order.
    """
    recent = wellness.get("recent_minutes")
    previous = wellness.get("previous_minutes")
    resting_hr = wellness.get("resting_hr")
    readiness = wellness.get("training_readiness_score")
    hrv_status = wellness.get("hrv_status")

    rhr_detail = ""
    if resting_hr is not None and baseline_rhr is not None:
        rhr_detail = (
            f"{resting_hr:.0f} bpm, "
            f"{resting_hr - baseline_rhr:+.0f} vs ta base "
            f"({baseline_rhr:.0f})"
        )

    load_detail = ""
    if recent is not None and previous is not None:
        load_detail = f"{recent:.0f} min cette semaine contre {previous:.0f}"

    candidates = (
        ("Sommeil", _sleep_vote(wellness), _sleep_detail(wellness)),
        ("Charge recente", _activity_load_vote(wellness), load_detail),
        ("FC de repos", _resting_hr_vote(wellness, baseline_rhr), rhr_detail),
        ("VFC", _hrv_vote(wellness),
         _HRV_STATUS_LABEL_FR.get(hrv_status or "", "")),
        ("Recuperation", _training_readiness_vote(wellness),
         "" if readiness is None else f"{readiness:.0f}/100"),
        ("Batterie", _body_battery_vote(wellness),
         "" if wellness.get("body_battery_highest") is None
         else f"pic {wellness['body_battery_highest']:.0f}/100 ce matin"),
        ("Stress (veille)", _stress_vote(wellness),
         "" if wellness.get("stress_avg_yesterday") is None
         else f"moyenne {wellness['stress_avg_yesterday']:.0f}/100"),
        ("Ressenti", _feedback_vote(feedback),
         ", ".join(
             _FEEDBACK_LABEL_FR.get(r, r)
             for r in (feedback or [])[:FEEDBACK_STREAK]
         )),
    )
    # Votes computed outside wellness (muscle fatigue: muscles.py),
    # already capped by whoever computed them.
    candidates = candidates + tuple(extra_votes or ())
    return [
        (label, vote, detail)
        for label, vote, detail in candidates
        if vote is not None
    ]


def explain_status(
    wellness: dict, baseline_rhr: Optional[float],
    feedback: Optional[list[str]] = None,
    extra_votes: Optional[list[tuple[str, str, str]]] = None,
) -> list[dict]:
    """The signals behind today's status, for display.

    A green/yellow/red chip on its own asks to be trusted blindly; the
    same chip with "FC de repos +5 vs ta base" under it can be argued
    with, which is the point of a coach you self-host.

    Parameters:
        wellness (dict): Today's metrics (``metrics.daily_wellness``).
        baseline_rhr (float | None): Rolling personal resting-HR baseline.

    Returns:
        list[dict]: ``{"label", "vote", "detail"}`` per signal with data.
        Empty when nothing was measured -- the caller shows nothing
        rather than a table of dashes.
    """
    return [
        {"label": label, "vote": vote, "detail": detail}
        for label, vote, detail in _all_votes(
            wellness, baseline_rhr, feedback, extra_votes,
        )
    ]


def compute_status(
    wellness: dict, baseline_rhr: Optional[float],
    feedback: Optional[list[str]] = None,
    extra_votes: Optional[list[tuple[str, str, str]]] = None,
) -> str:
    """Combine wellness signals into a green/yellow/red daily status.

    Green used to need EVERY signal green -- up to nine of them -- so an
    average night or a slightly low battery held the level forever. The
    status says how the body is today -- a red day trains lighter -- and
    no longer moves the level, which follows the sessions done
    (``level_step``):

    - red: a strong signal is red (resting HR spike, HRV low), or two
      signals are;
    - green: nothing red, at least one core signal green, and the
      yellows weigh at most 40 % of the signals (battery and stress
      count half);
    - yellow otherwise -- always when tonight's muscles are still tired
      -- and with no data at all (maintain level).

    Parameters:
        wellness (dict): ``metrics.daily_wellness`` output.
        baseline_rhr (float | None): ``training.rhr_baseline``.

    Returns:
        str: ``"green"``, ``"yellow"`` or ``"red"``.
    """
    votes = _all_votes(wellness, baseline_rhr, feedback, extra_votes)
    if not votes:
        return "yellow"
    reds = [label for label, vote, _ in votes if vote == "red"]
    if len(reds) >= 2 or any(label in STRONG_RED_LABELS for label in reds):
        return "red"
    # A night the person calls bad holds the day: never green, never red
    # on its own (sleep_feedback.VOTE).
    if reds or wellness.get("sleep_felt") == "bad" or any(
        vote == "yellow" and label in BLOCKING_YELLOW_LABELS
        for label, vote, _ in votes
    ):
        return "yellow"
    yellow_weight = sum(
        0.5 if label in HALF_WEIGHT_LABELS else 1.0
        for label, vote, _ in votes if vote == "yellow"
    )
    core_green = any(
        vote == "green" and label not in HALF_WEIGHT_LABELS
        for label, vote, _ in votes
    )
    if core_green and yellow_weight <= max(1.0, 0.4 * len(votes)):
        return "green"
    return "yellow"


def _last_was_short(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
) -> bool:
    """Whether the last session of this type was the short version
    (habits): half the work says nothing about being ready for more."""
    import habits

    row = conn.execute(
        "SELECT MAX(local_date) AS day FROM coach_log WHERE user_id = ? AND "
        "session_type = ? AND local_date < ? AND COALESCE(tier, 'train') = "
        "'train'", (user_id, session_type, date)).fetchone()
    return bool(row and row["day"] and habits.is_short(conn, user_id, row["day"]))


def _away_now_or_last(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
) -> bool:
    """Whether this session, or the last one of its type, is done away
    without the usual equipment (life_modes): another exercise, which
    says nothing about the level at home."""
    import life_modes

    if life_modes.without_equipment(conn, user_id, date):
        return True
    row = conn.execute(
        "SELECT MAX(local_date) AS day FROM coach_log WHERE user_id = ? AND "
        "session_type = ? AND local_date < ? AND COALESCE(tier, 'train') = "
        "'train'", (user_id, session_type, date)).fetchone()
    return bool(row and row["day"]
                and life_modes.without_equipment(conn, user_id, row["day"]))


def _tracks_workouts(conn: sqlite3.Connection, user_id: int, date: str) -> bool:
    """Whether this person records workouts at all. Without any logged
    lately, "nothing logged" says nothing about a session."""
    since = (dt.date.fromisoformat(date)
             - dt.timedelta(days=LAST_SESSION_LOOKBACK_DAYS)).isoformat()
    return conn.execute(
        "SELECT 1 FROM exercise_sessions WHERE user_id = ? AND "
        "local_date >= ? LIMIT 1", (user_id, since)).fetchone() is not None


def sessions_at_level(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
    level: int,
) -> list[Optional[str]]:
    """The ratings (None when unrated) of the sessions of this type
    really done at this level before ``date``, newest first, since the
    level was last different -- at most ``STEADY_SESSIONS``.

    A session skipped, replaced, shortened, done away without equipment
    or made lighter (a red morning) neither counts nor starts the count
    again. One rated "too hard" always counts, lighter or not. The type
    done on another day than planned counts like the planned one.
    """
    import done_sessions
    import habits
    import life_modes
    import missed_sessions

    since = (db.get_setting(conn, user_id, BELL_CHANGED_KEY) or ""
             if session_type in LOADED_TYPES else "")
    tracks = _tracks_workouts(conn, user_id, date)
    planned = conn.execute(
        "SELECT c.local_date, c.level FROM coach_log c "
        "WHERE c.user_id = ? AND c.local_date < ? AND c.session_type = ? "
        "AND c.id = (SELECT MAX(id) FROM coach_log WHERE user_id = c.user_id "
        "AND local_date = c.local_date) "
        "AND COALESCE(c.tier, 'train') = 'train' "
        "ORDER BY c.local_date DESC LIMIT 20", (user_id, date, session_type),
    ).fetchall()
    levels = {row["local_date"]: row["level"] for row in planned}
    # The level changes on a planned morning: an unplanned session was
    # done at this one only if a planned day before it already had it.
    first = None
    for row in planned:
        # Levels change on another weight: what came before is over.
        if row["level"] != level or (since and row["local_date"] < since[:10]):
            break
        first = row["local_date"]
    if first is None:
        return []
    yesterday = (dt.date.fromisoformat(date) - dt.timedelta(days=1)).isoformat()
    days = {day for day in levels if day >= first} | set(
        missed_sessions._days_done_as(conn, user_id, session_type, first, yesterday))
    out: list[Optional[str]] = []
    for day in sorted(days, reverse=True):
        rated = conn.execute(
            "SELECT rating, created_at FROM session_feedback WHERE user_id = ? "
            "AND local_date = ? AND session_type = ?", (user_id, day, session_type),
        ).fetchone()
        rating = (rated["rating"] if rated
                  and not (since and rated["created_at"] <= since) else None)
        if done_sessions.actual_type(
                conn, user_id, day, session_type, TIER_TRAIN) != session_type:
            continue
        known = done_sessions.done_on(conn, user_id, day)
        if known is None and rated is None and tracks:
            continue
        eased = (is_light(conn, user_id, session_type, day)
                 or habits.is_short(conn, user_id, day)
                 or life_modes.without_equipment(conn, user_id, day))
        if eased and rating != "hard":
            continue
        out.append(rating)
        if len(out) >= STEADY_SESSIONS:
            break
    return out


def steady_progress(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
    level: int,
) -> Optional[str]:
    """Why the level should go up, if it should: the sessions done.

    The only way up, whatever the morning's colour (a green morning says
    the body is fresh, not that the level has become easy):

    - the last session done at this level was rated "too easy";
    - the last ``STEADY_SESSIONS`` done at this level (recorded, declared
      or rated) were not rated "too hard".

    Returns:
        str | None: The reason, in French, or None.
    """
    if (_last_was_short(conn, user_id, session_type, date)
            or _away_now_or_last(conn, user_id, session_type, date)):
        return None
    ratings = sessions_at_level(conn, user_id, session_type, date, level)
    if ratings and ratings[0] == "easy":
        return "ta derniere seance de ce type etait trop facile"
    if len(ratings) < STEADY_SESSIONS or "hard" in ratings:
        return None
    return f"{STEADY_SESSIONS} seances faites a ce niveau sans difficulte"


def too_hard(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
    level: int,
) -> Optional[str]:
    """Why the level should come down, if it should: the last two
    sessions done at it were both rated "too hard"."""
    ratings = sessions_at_level(conn, user_id, session_type, date, level)
    if len(ratings) == STEADY_SESSIONS and set(ratings) == {"hard"}:
        return f"tes {STEADY_SESSIONS} dernieres seances de ce type etaient trop dures"
    return None


# Session values other than a move's amount, named for the next-step
# lines: (label, unit).
_STEP_LABELS = {
    "speed_kmh": ("vitesse", " km/h"), "incline_pct": ("inclinaison", " %"),
    "duration_min": ("durée", " min"), "rounds": ("tours", ""),
    "rest_sec": ("repos entre exercices", " s"),
}


def next_step_fr(
    conn: sqlite3.Connection, user_id: int, session_type: str, level: int,
    date: Optional[str] = None,
) -> dict:
    """What the next level of this session changes, line by line, and
    how to get there -- the Programme page's "Prochain palier".

    Returns:
        dict: ``at_max`` (level 10), ``changes`` (French lines, "squat
        sur chaise : 20 → squat : 12"), ``how`` (what raises the level;
        at the top, the heavier kettlebell when one applies).
    """
    if level >= LEVEL_MAX:
        bell = heavier_bell_hint(conn, user_id)
        return {"at_max": True, "changes": [], "how": (
            f"Niveau maximum. La suite : une kettlebell de {bell['next']:g} kg "
            "(à indiquer dans Réglages), les niveaux repartent plus bas."
            if bell else "Niveau maximum : la séance ne monte plus avec ce matériel.")}
    now = user_session_values(conn, user_id, session_type, level, date)
    nxt = user_session_values(conn, user_id, session_type, level + 1, date)
    variants_now = now.get("variants") or {}
    variants_next = nxt.get("variants") or {}
    changes = []
    for key, before in now.items():
        after = nxt.get(key)
        if key in ("variants", "tours") or not isinstance(before, (int, float)):
            continue
        name_now = variants_now.get(key, {}).get("name")
        name_next = variants_next.get(key, {}).get("name")
        if before == after and name_now == name_next:
            continue
        sides = ""
        if variants_now.get(key, {}).get("sides") and variants_next.get(key, {}).get("sides"):
            before, after, sides = before // 2, after // 2, " par côté"
        label, unit = _STEP_LABELS.get(
            key, (name_now or key, " s" if key.endswith("_sec") else ""))
        unit += sides
        def fr(n):
            return f"{n:g}".replace(".", ",")
        if name_now and name_next and name_now != name_next:
            changes.append(f"{name_now} {fr(before)}{unit} → {name_next} "
                           f"{fr(after)}{unit} (exercice plus dur)")
        else:
            changes.append(f"{label} : {fr(before)}{unit} → {fr(after)}{unit}")
    how = (
        "monte dès la prochaine séance de ce type"
        if steady_progress(conn, user_id, session_type, date or "9999", level)
        else f"monte après {STEADY_SESSIONS} séances faites à ce niveau sans "
             "difficulté, ou une seule notée « trop facile »")
    return {"at_max": False, "changes": changes, "how": how}


def progress_hint(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
    level: int,
) -> Optional[str]:
    """What would make this type's level go up next, in French -- for
    the message, so a held level comes with a way forward."""
    import life_modes

    if level >= LEVEL_MAX or life_modes.without_equipment(conn, user_id, date):
        return None
    if is_light(conn, user_id, session_type, date):
        return None  # a lighter day does not count towards the next level
    if steady_progress(conn, user_id, session_type, date, level):
        return "la prochaine seance de ce type montera d'un cran"
    done = sessions_at_level(conn, user_id, session_type, date, level)
    if done and "hard" not in done:
        return ("fais la seance : reussie, la prochaine de ce type montera "
                "d'un cran")
    return (
        "fais la seance et note-la : 'trop facile' la fait monter "
        f"des la prochaine fois, sinon elle monte apres {STEADY_SESSIONS} "
        "seances faites a ce niveau"
    )


CALIBRATION_MIN_DAYS = 30


def _share(values: list[float], predicate) -> int:
    return round(100 * sum(1 for v in values if predicate(v)) / len(values))


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2


def calibration_report(
    conn: sqlite3.Connection, user_id: int, date: str, days: int = 90,
) -> list[dict]:
    """Do the built-in thresholds describe THIS body, or someone else's?

    SLEEP_SCORE_GOOD, TRAINING_READINESS_GOOD and the resting-HR spike
    are the same numbers for everyone, and the code has always carried a
    "retune against real mornings" note that nobody ever acts on. This
    reports how often each threshold is actually cleared, next to the
    person's own median -- someone green 8 % of the time is not lazy,
    their thresholds are simply set for another body.

    Deliberately a report and not an auto-tune: silently moving the
    goalposts under someone would make every past status unreadable and
    every future one unfalsifiable.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date, end of the window.
        days (int): Window length.

    Returns:
        list[dict]: ``{"label", "median", "threshold", "share", "unit",
        "note"}`` per signal with at least CALIBRATION_MIN_DAYS of data.
        Empty early on -- a verdict drawn from three nights would be
        worse than none.
    """
    start = (
        dt.date.fromisoformat(date) - dt.timedelta(days=days)
    ).isoformat()
    out: list[dict] = []

    sleep = [
        v for v in metrics.sleep_scores_for_range(
            conn, user_id, date, days,
        ).values() if v is not None
    ]
    if len(sleep) >= CALIBRATION_MIN_DAYS:
        share = _share(sleep, lambda v: v >= SLEEP_SCORE_GOOD)
        out.append({
            "label": "Sommeil", "median": round(_median(sleep)),
            "threshold": SLEEP_SCORE_GOOD, "share": share, "unit": "",
            "days": len(sleep),
            "note": _calibration_note(share, "SLEEP_SCORE_GOOD"),
        })

    readiness = [
        row["score"] for row in conn.execute(
            "SELECT score FROM garmin_training_readiness WHERE "
            "user_id = ? AND local_date >= ? AND score IS NOT NULL",
            (user_id, start),
        )
    ]
    if len(readiness) >= CALIBRATION_MIN_DAYS:
        share = _share(readiness, lambda v: v >= TRAINING_READINESS_GOOD)
        out.append({
            "label": "Recuperation", "median": round(_median(readiness)),
            "threshold": TRAINING_READINESS_GOOD, "share": share,
            "unit": "/100", "days": len(readiness),
            "note": _calibration_note(share, "TRAINING_READINESS_GOOD"),
        })

    return out


def _calibration_note(share: int, constant: str) -> Optional[str]:
    """One line, only when the numbers actually say something."""
    if share < 15:
        return (
            f"Seuil franchi {share} % du temps : {constant} est probablement "
            "trop haut pour toi."
        )
    if share > 85:
        return (
            f"Seuil franchi {share} % du temps : {constant} ne discrimine "
            "plus grand-chose."
        )
    return None


def schedule_for_user(
    conn: sqlite3.Connection, user_id: int,
) -> dict[int, dict]:
    """The user's weekly plan: weekday (Monday=0) -> session template.

    Each template carries ``session_type`` (or ``None`` for a day
    outside the leveling system), ``title``, ``start`` (HH:MM) and
    ``duration_min`` -- the same shape as ``db.DEFAULT_SCHEDULE``.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.

    Returns:
        dict[int, dict]: One template per weekday; a corrupt or
        missing setting falls back to the default week.
    """
    raw = db.get_setting(conn, user_id, "schedule")
    try:
        schedule = json.loads(raw) if raw else db.DEFAULT_SCHEDULE
    except json.JSONDecodeError:
        schedule = db.DEFAULT_SCHEDULE
    return {
        weekday: {**db.DEFAULT_SCHEDULE[str(weekday)],
                  **schedule.get(str(weekday), {})}
        for weekday in range(7)
    }


def scheduled_types(conn: sqlite3.Connection, user_id: int) -> set[str]:
    """Session types the person's weekly plan actually uses."""
    return {
        entry["session_type"]
        for entry in schedule_for_user(conn, user_id).values()
        if entry.get("session_type")
    }


def session_type_for_weekday(
    conn: sqlite3.Connection, user_id: int, weekday: int,
) -> Optional[str]:
    """The user's session type for an ISO weekday (Monday=0).

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        weekday (int): ``date.weekday()`` result.

    Returns:
        str | None: Session type key, or ``None`` for a day outside
        the leveling system.
    """
    return schedule_for_user(conn, user_id)[weekday].get("session_type")


# Density-first philosophy: a higher level first packs more work into
# the same slot (speed, reps, rounds); only once intensity is maxed
# does the session get LONGER, and never past the user's cap.
DEFAULT_SESSION_CAP_MIN = 40
SESSION_CAP_FLOOR_MIN, SESSION_CAP_CEIL_MIN = 10, 240


def session_cap_min(conn: sqlite3.Connection, user_id: int) -> int:
    """The user's max session duration in minutes (Settings).

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.

    Returns:
        int: Cap clamped to a sane range; default 30.
    """
    raw = db.get_setting(conn, user_id, "session_cap_min")
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        cap = DEFAULT_SESSION_CAP_MIN
    return max(SESSION_CAP_FLOOR_MIN, min(SESSION_CAP_CEIL_MIN, cap))


# The walk: faster first (levels 0-4, 5.5 -> 6.3 km/h at 12 %), then
# steeper, one point a level, up to the treadmill's own top (Settings,
# 15 % by default), then faster again up to 7 km/h. From level 5 it
# also lasts 2 minutes longer a level, up to the session cap. Steeper
# before faster: on a slope the effort (and the calories) climbs a lot
# for little speed, and walking stays walking -- 7 km/h is where a walk
# turns into a jog.
TREADMILL_BASE_INCLINE = 12
TREADMILL_SPEED_STEP_LEVELS = 4
TREADMILL_TOP_SPEED = 7.0


def treadmill_values(
    level: int, cap_min: int = DEFAULT_SESSION_CAP_MIN,
    date: Optional[str] = None,
    equipment: Optional[dict] = None,
) -> dict:
    """Level -> treadmill workout values (see the ladder above). Away
    without one (``no_treadmill``): a brisk walk outside, ``outdoor``,
    longer since it is flat."""
    if (equipment or {}).get("no_treadmill"):
        return {"speed_kmh": round(min(6.0, 5.2 + 0.1 * level), 1), "incline_pct": 0,
                "duration_min": min(30 + level, cap_min), "outdoor": True}
    top = (equipment or {}).get("treadmill_max_incline_pct", 15)
    base = min(TREADMILL_BASE_INCLINE, max(0, top))
    first = min(level, TREADMILL_SPEED_STEP_LEVELS)
    speed = round(5.5 + 0.2 * first, 1)
    steps = max(0, level - TREADMILL_SPEED_STEP_LEVELS)
    climb = min(steps, max(0, top) - base)
    speed = min(round(speed + 0.2 * (steps - climb), 1), TREADMILL_TOP_SPEED)
    return {
        "speed_kmh": speed,
        "incline_pct": base + climb,
        "duration_min": min(20 + 2 * steps, cap_min),
    }


def _circuit_duration_min(rounds: int, cap_min: int) -> int:
    """Estimated circuit duration: ~6 min/round + warm-up, capped."""
    return min(12 + 6 * rounds, cap_min)


def _laddered(
    values: dict, level: int, date: Optional[str],
    equipment: Optional[dict] = None,
) -> dict:
    """Apply the exercise ladders to a circuit's values.

    Rep slots with a range take their count from the double
    progression (exercise_library.reps_for); every slot gets its
    variant for the level (and the week, when ``date`` is known) under
    ``values["variants"]``. Time slots and range-less rep slots keep
    the session's own linear count.
    """
    for slot in list(values):
        if slot in exercise_library.LADDERS:
            reps = exercise_library.reps_for(slot, level, equipment)
            if reps is not None:
                values[slot] = reps
    values["variants"] = exercise_library.session_variants(
        values, level, date, equipment,
    )
    return values


def lower_body_values(
    level: int, cap_min: int = DEFAULT_SESSION_CAP_MIN,
    date: Optional[str] = None,
    equipment: Optional[dict] = None,
) -> dict:
    """Level -> lower-body circuit values.

    With a kettlebell, the wall sit and the calf raises give way to the
    single-leg pair (Bulgarian split squat, single-leg deadlift): with
    one light bell, working one leg at a time is what keeps the legs
    challenged, and the calves already climb on the inclined walk."""
    rounds = 3 if level <= 3 else 4 if level <= 7 else 5
    loaded = bool(equipment and equipment.get("kettlebell_kg"))
    middle = ({"split_squat_per_leg": 6 + level,
               "single_leg_deadlift_per_leg": 6 + level} if loaded else
              {"wall_sit_sec": 30 + level * 4, "calf_raises": 15 + level})
    return _laddered({
        "squats": 12 + level,
        "lunges_per_leg": 10 + level,
        **middle,
        "glute_bridge": 15 + level,
        "rounds": rounds,
        "duration_min": _circuit_duration_min(rounds, cap_min),
    }, level, date, equipment)


def upper_body_values(
    level: int, cap_min: int = DEFAULT_SESSION_CAP_MIN,
    date: Optional[str] = None,
    equipment: Optional[dict] = None,
) -> dict:
    """Level -> upper-body + core circuit values."""
    rounds = 3 if level <= 3 else 4
    return _laddered({
        "pushups": 8 + level,
        "dips": 10 + level,
        "superman": 12 + level,
        "plank_sec": 20 + level * 4,
        "rounds": rounds,
        "duration_min": _circuit_duration_min(rounds, cap_min),
    }, level, date, equipment)


def calisthenics_values(
    level: int, cap_min: int = DEFAULT_SESSION_CAP_MIN,
    date: Optional[str] = None,
    equipment: Optional[dict] = None,
) -> dict:
    """Level -> full-body calisthenics circuit values."""
    rounds = 3 if level <= 3 else 4 if level <= 7 else 5
    return _laddered({
        "squats": 15 + level,
        "pushups": 10 + level,
        "reverse_lunges_per_leg": 10 + level,
        "side_plank_sec": 15 + level * 2,
        "mountain_climbers": 20 + level * 2,
        "jumping_jacks": 20 + level * 2,
        "rounds": rounds,
        "duration_min": _circuit_duration_min(rounds, cap_min),
    }, level, date, equipment)


# Two kettlebell circuits. A, the person's favourite and by default
# the only one (Settings "kettlebell_circuits"), is the standing video
# workout with a deadlift, a one-arm row, the overhead triceps
# extension and a squeeze press added: everything B works (chest,
# triceps, biceps, abs, back) plus the hinge -- standing moves first,
# the floor one last. B (chest, triceps, biceps, abs) stays for "AB",
# alternating day by day, and for the bonus workouts.
KETTLEBELL_CIRCUITS = {
    "A": ("kb_woodchop_sec", "kb_around_world_sec", "kb_goblet_squat_sec",
          "kb_deadlift_sec", "kb_row_sec", "kb_upright_row_sec",
          "kb_curl_sec", "kb_triceps_ext_sec", "kb_squeeze_press_sec"),
    "B": ("kb_floor_press_sec", "kb_russian_twist_sec", "kb_triceps_ext_sec",
          "kb_pullover_sec", "kb_hammer_curl_sec", "kb_situp_press_sec"),
}
KETTLEBELL_MOVES = KETTLEBELL_CIRCUITS["A"]


def kettlebell_circuit(date: Optional[str], equipment: Optional[dict] = None) -> str:
    """``"A"`` or ``"B"``: the one circuit the person keeps to
    (``kettlebell_circuits`` in ``equipment``), else alternating every
    calendar day; A without a date (tests, a level edit stay
    deterministic)."""
    only = (equipment or {}).get("kettlebell_circuits")
    if only in KETTLEBELL_CIRCUITS:
        return only
    if not date:
        return "A"
    return "AB"[dt.date.fromisoformat(date).toordinal() % 2]
KETTLEBELL_REST_SEC = 10
KETTLEBELL_MIN_WORK_SEC = 20
KETTLEBELL_WARMUP_MIN = 3
# Level bands. Inside one the work time climbs to 30 s; the next adds a
# tour, moves on to the harder version of the moves (exercise_library's
# rungs, same bands) and takes off the work time that keeps the total
# where it was -- it used to drop when a tour more meant 20 s again.
KETTLEBELL_BANDS = (range(0, 4), range(4, 8), range(8, 11))
KETTLEBELL_MAX_WORK_SEC = 30
# Efforts a session starts with, whatever the circuit's length: three
# tours of the long circuit, five of the short one. Two tours (6 min of
# work) did nothing, the person said so.
KETTLEBELL_FIRST_EFFORTS = 30


def kettlebell_values(
    level: int, cap_min: int = DEFAULT_SESSION_CAP_MIN,
    date: Optional[str] = None, equipment: Optional[dict] = None,
) -> dict:
    """Level -> the kettlebell interval session.

    Nine or six moves with one kettlebell -- circuit A (woodchop,
    around the waist, goblet squat, single-leg deadlift, one-arm row,
    upright row, curl, triceps extension, squeeze press) or circuit B
    (floor press, Russian twist, triceps extension, pull-over, hammer
    curl, sit-up press), alternating by date -- each ``work`` seconds on
    and 10 s off, repeated ``tours`` times. A move done one side after
    the other (``sides`` in its variant) lasts two work times, one per
    side, without a rest between. Tours drop if they would not fit in
    ``cap_min``.
    """
    moves = KETTLEBELL_CIRCUITS[kettlebell_circuit(date, equipment)]
    level = max(LEVEL_MIN, min(LEVEL_MAX, level))
    band_index, band = next(
        (i, band) for i, band in enumerate(KETTLEBELL_BANDS) if level in band)
    shares = {
        move: 2 if exercise_library.is_one_sided(
            move, exercise_library.variant_for(move, level, date, equipment)["key"])
        else 1 for move in moves}
    efforts = sum(shares.values())
    # A longer circuit starts with fewer tours for the same number of
    # efforts, and still gains one tour per band.
    tours = max(2, math.ceil(KETTLEBELL_FIRST_EFFORTS / efforts)) + band_index
    first_work = KETTLEBELL_MIN_WORK_SEC if band_index == 0 else round(
        KETTLEBELL_MAX_WORK_SEC * (tours - 1) / tours)
    position = (level - band.start) / max(1, len(band) - 1)
    work = first_work + round((KETTLEBELL_MAX_WORK_SEC - first_work) * position)
    rest_sec = len(moves) * KETTLEBELL_REST_SEC

    def fitting_work(t: int) -> int:
        """The longest work time that keeps ``t`` tours in the cap."""
        return int(((cap_min - KETTLEBELL_WARMUP_MIN) * 60 / t - rest_sec) / efforts)

    # The cap shortens the work time first, and only takes tours away
    # once even the shortest work time no longer fits: dropping a tour
    # made the top levels lighter than the ones below them.
    while tours > 1 and fitting_work(tours) < KETTLEBELL_MIN_WORK_SEC:
        tours -= 1
    work = max(10, min(work, fitting_work(tours)))
    values = {move: work * share for move, share in shares.items()}
    values.update({
        "rest_sec": KETTLEBELL_REST_SEC, "tours": tours, "rounds": tours,
        "duration_min": round(KETTLEBELL_WARMUP_MIN
                              + tours * (efforts * work + rest_sec) / 60),
    })
    return _laddered(values, level, date, equipment)


SESSION_VALUE_FUNCS = {
    "treadmill": treadmill_values,
    "lower_body": lower_body_values,
    "upper_body": upper_body_values,
    "calisthenics": calisthenics_values,
    "kettlebell": kettlebell_values,
}


def user_session_values(
    conn: sqlite3.Connection, user_id: int, session_type: str, level: int,
    date: Optional[str] = None,
) -> dict:
    """``session_values`` for this person: their session cap, their
    equipment, and their own changes (``custom_moves``). What every
    place that builds a real session uses -- the morning run, the
    dashboard, the watch's week ahead -- so an edit made on the website
    shows up everywhere and survives every morning.
    """
    import custom_moves
    import habits
    import life_modes
    import move_memory

    equipment = exercise_library.equipment_for(conn, user_id, date)
    values = session_values(
        session_type, level, session_cap_min(conn, user_id), date, equipment,
    )
    # Each move at its own level, and not the ones they keep away from;
    # a change made on the Programme page (custom_moves) comes after.
    values = move_memory.apply_offsets(
        conn, user_id, session_type, level, values,
        session_cap_min(conn, user_id), date, equipment)
    values = move_memory.apply_tastes(conn, user_id, values, date, equipment)
    circuit = (kettlebell_circuit(date, equipment)
               if session_type == "kettlebell" else "")
    values = custom_moves.apply(conn, user_id, session_type, values, circuit)
    if date:
        import joint_prehab

        injured = (life_modes.injured_muscles(conn, user_id, date)
                   | joint_prehab.session_protected_muscles(conn, user_id, date))
        if injured:
            values = life_modes.filter_session_for_injuries(values, injured, equipment)
        if is_light(conn, user_id, session_type, date):
            values = lighten(values)
        if habits.is_short(conn, user_id, date):
            values = habits.shorten(values)
    return values


def session_values(
    session_type: str, level: int,
    cap_min: int = DEFAULT_SESSION_CAP_MIN, date: Optional[str] = None,
    equipment: Optional[dict] = None,
) -> dict:
    """Dispatch to the value-mapping function for a session type.

    ``date`` picks the week's variant among equals (exercise_library);
    without it the first alternative is used.
    """
    return SESSION_VALUE_FUNCS[session_type](level, cap_min, date, equipment)


def format_description_fr(
    session_type: str, level: int, values: dict, status: str,
) -> str:
    """Render the French calendar-event description body."""
    label = SESSION_LABEL_FR[session_type]
    status_label = STATUS_LABEL_FR[status]

    if session_type == "treadmill" and values.get("outdoor"):
        label = "Marche rapide dehors"
        body = (f"{values['duration_min']} min d'un bon pas, environ "
                f"{values['speed_kmh']} km/h, sans tapis")
    elif session_type == "treadmill":
        body = (
            f"{values['speed_kmh']} km/h, marche, inclinaison "
            f"{values['incline_pct']}%, {values['duration_min']} min "
            "continu"
        )
    else:
        # Circuits: each slot named by its variant of the day (the
        # ladder rung for this level, the week's alternative).
        variants = values.get("variants") or {}
        parts = []
        for slot, value in values.items():
            if slot in ("rounds", "duration_min", "variants", "rest_sec",
                        "tours", "finisher"):
                continue
            name = variants.get(slot, {}).get("name", slot)
            unit = "s" if slot.endswith("_sec") else ""
            per = (
                "/jambe" if slot.endswith("_per_leg")
                else "/cote" if slot == "side_plank_sec"
                else variants.get(slot, {}).get("per", "")
            )
            if variants.get(slot, {}).get("sides"):
                value, per = value // 2, "/cote"
            parts.append(f"{name} {value}{unit}{per}")
        effort = (
            f", {next(v // (2 if variants.get(k, {}).get('sides') else 1) for k, v in values.items() if k.endswith('_sec') and k != 'rest_sec')}"
            f" s d'effort / {values['rest_sec']} s de repos par mouvement"
            if values.get("rest_sec") else ""
        )
        body = (
            f"{values['rounds']} tours{effort} (~{values['duration_min']} "
            f"min) - " + ", ".join(parts)
        )
        if values.get("finisher"):
            import custom_moves

            body += " ; " + custom_moves.finisher_text(values)

    return (
        f"Niveau {level} - {label}: {body}. "
        f"(statut du jour: {status_label})"
    )


_DELOAD_REASON = {
    "red_streak": ("3 rouges d'affilee", "3 reds in a row"),
    "tsb": ("fatigue accumulee (TSB)", "accumulated fatigue (TSB)"),
}


def _render_session(
    conn: sqlite3.Connection, user_id: int, session_type: Optional[str],
    level: Optional[int], status: Optional[str], tier: str,
    reasons: list[str], title: str, date: Optional[str] = None,
    recovery_kind: Optional[str] = None,
) -> tuple[dict, Optional[str]]:
    """Values and French description for whatever the day asks for.

    One place for this so the morning run, the dashboard and a
    regenerated message can never describe the same day differently.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        session_type (str | None): The scheduled type, None off-system.
        level (int | None): Today's level for that type.
        status (str | None): Today's green/yellow/red.
        tier (str): ``TIER_TRAIN`` / ``TIER_RECOVERY`` / ``TIER_REST``.
        reasons (list[str]): Why the tier is not training.
        title (str): The scheduled session's title.
        recovery_kind (str | None): ``RECOVERY_ACTIVE`` or gentle.

    Returns:
        tuple[dict, str | None]: ``(values, description)``; description
        is None for an ordinary off-system day.
    """
    if tier == TIER_REST:
        return {}, describe_tier_fr(TIER_REST, title, reasons)
    if tier == TIER_RECOVERY:
        values = recovery_values(recovery_kind, session_cap_min(conn, user_id))
        import life_modes

        if date and life_modes.without_equipment(conn, user_id, date):
            values["incline_pct"] = 0  # no treadmill to tilt
        return values, describe_tier_fr(TIER_RECOVERY, title, reasons, values)
    if session_type is None:
        return {}, None
    values = user_session_values(conn, user_id, session_type, level, date)
    return values, format_description_fr(session_type, level, values, status)


def muscle_votes(
    conn: sqlite3.Connection, user_id: int, date: str,
    session_type: Optional[str],
) -> list[tuple[str, str, str]]:
    """The muscle-fatigue vote for tonight's session, as a vote list.

    Shared by the morning decision and the dashboard's explanation, so
    the two always agree on whether tired legs held tonight back.
    """
    if session_type is None:
        return []
    weights = muscles.session_muscle_weights(
        session_type, get_level(conn, user_id, session_type), date,
        conn=conn, user_id=user_id,
    )
    vote = muscles.session_vote(
        muscles.muscle_fatigue(conn, user_id, date), weights,
    )
    return [vote] if vote else []


LAST_SESSION_LOOKBACK_DAYS = 14


def progression_gate(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
) -> Optional[str]:
    """Why the level should NOT go up today, if there is a reason.

    On top of ``steady_progress`` (the sessions done): the last session
    of the type was too hard, short, away or skipped. One skipped holds
    the level until the next one is done; it does not start the count
    again.

    Returns:
        str | None: The reason, in French, or None when the level may
        go up.
    """
    feedback = recent_feedback(conn, user_id, session_type, limit=1)
    if feedback and feedback[0] == "hard":
        return "la derniere seance de ce type etait trop dure"
    if _last_was_short(conn, user_id, session_type, date):
        return "la derniere seance de ce type etait en version courte"
    if _away_now_or_last(conn, user_id, session_type, date):
        return "en deplacement, ou juste au retour, le niveau ne monte pas"
    since = (
        dt.date.fromisoformat(date)
        - dt.timedelta(days=LAST_SESSION_LOOKBACK_DAYS)
    ).isoformat()
    last = conn.execute(
        "SELECT local_date FROM coach_log WHERE user_id = ? AND "
        "session_type = ? AND COALESCE(tier, 'train') = 'train' AND "
        "local_date < ? AND local_date >= ? AND id IN (SELECT MAX(id) "
        "FROM coach_log WHERE user_id = ? GROUP BY local_date) "
        "ORDER BY local_date DESC LIMIT 1",
        (user_id, session_type, date, since, user_id),
    ).fetchone()
    if last and _tracks_workouts(conn, user_id, date):
        import done_sessions

        # Done = a session-like activity that day (done_sessions: not a
        # 10-minute one, not a ride) or a rating given for it -- unless
        # what was done is known to be something else -- or this type
        # done on another day since (declared or recorded).
        actual = done_sessions.done_on(conn, user_id, last["local_date"])
        rated = conn.execute(
            "SELECT 1 FROM session_feedback WHERE user_id = ? AND "
            "local_date = ? LIMIT 1", (user_id, last["local_date"]),
        ).fetchone()
        done = (actual["session_type"] in (None, session_type) if actual
                else bool(rated))
        day = dt.date.fromisoformat(last["local_date"])
        while not done and day < dt.date.fromisoformat(date) - dt.timedelta(days=1):
            day += dt.timedelta(days=1)
            later = done_sessions.done_on(conn, user_id, day.isoformat())
            done = bool(later and later["session_type"] == session_type)
        if not done:
            return (
                f"la derniere seance de ce type ({last['local_date']}) "
                "n'a pas ete faite"
            )
    return None


_STATUS_FR = {"green": "vert", "yellow": "jaune", "red": "rouge"}


def level_reason(
    before: int, after: int, status: str, gate: Optional[str],
    deload: dict, signals: list[tuple[str, str, str]],
    why: Optional[str] = None, done: Optional[list] = None,
    bad_night: bool = False,
) -> str:
    """One sentence on why tonight's level is what it is.

    Parameters:
        before (int): Level before today's decision.
        after (int): Level after it.
        status (str): Today's status.
        gate (str | None): ``progression_gate`` reason, if any.
        deload (dict): ``apply_deload_guardrail`` output.
        signals (list): ``_all_votes`` output.
        why (str | None): ``steady_progress`` or ``too_hard`` reason.
        done (list | None): ``sessions_at_level`` output.
        bad_night (bool): The person calls last night bad.

    Returns:
        str: French, plain language, the deciding signals named.
    """
    def _named(vote: str) -> str:
        names = [label.lower() for label, v, _ in signals if v == vote]
        return f" ({', '.join(names[:3])})" if names else ""

    if deload.get("deload_triggered"):
        cause = _DELOAD_REASON[deload["trigger"]][0]
        return (f"semaine allegee declenchee ({cause}) : seances plus legeres, "
                f"niveau garde a {after}")
    if deload.get("in_deload"):
        return f"semaine allegee en cours : niveau garde a {after}"
    if status == "red":
        return f"jour rouge{_named('red')} : seance allegee, niveau garde a {after}"
    if after != before:
        return f"{why} : niveau {before} -> {after}"
    if after >= LEVEL_MAX:
        return f"niveau maximum ({after}) atteint"
    if why and bad_night:
        return f"{why}, mais mauvaise nuit : niveau maintenu a {after}"
    if gate:
        return (f"{why}, mais {gate}" if why else gate) + f" : niveau maintenu a {after}"
    left = max(1, STEADY_SESSIONS - len(done or []))
    return (f"encore {left} seance{'s' if left > 1 else ''} reussie"
            f"{'s' if left > 1 else ''} a ce niveau avant de monter : "
            f"niveau maintenu a {after}")


# Session types whose moves carry the kettlebell's weight.
LOADED_TYPES = ("kettlebell", "lower_body", "upper_body")
# On a heavier bell, levels go back down this much for a third more
# weight (6 -> 8, 12 -> 16), less for a smaller step, so the first
# sessions with it are doable (kettlebell: 7 tours back to 5).
HEAVIER_BELL_LEVEL_DROP = {"kettlebell": 5, "lower_body": 3, "upper_body": 3}
HEAVIER_BELL_REFERENCE_STEP = 1 / 3
# When the kettlebell last went up (UTC ISO): ratings of loaded
# sessions given before it no longer count.
BELL_CHANGED_KEY = "kettlebell_changed_at"


def next_bell_kg(kg: float) -> float:
    """The usual next kettlebell up: +2 kg below 16 (6 -> 8 -> 10),
    +4 to 24 (16 -> 20), +8 from 24."""
    return kg + (2 if kg < 16 else 4 if kg < 24 else 8)


def heavier_bell_hint(conn: sqlite3.Connection, user_id: int) -> Optional[dict]:
    """Whether the kettlebell has become too light, and the next one.

    Levels top out: past the last level a session cannot get harder with
    the same bell. Too light means a loaded session the person does is
    at level 9-10 and not rated "too hard" last time, or rated "too
    easy" twice in a row from level 7.

    Returns:
        dict | None: ``{current, next, types}`` (French type labels), or
        None (no kettlebell set, or no loaded session at its ceiling).
    """
    kg = exercise_library.equipment_for(conn, user_id).get("kettlebell_kg")
    if not kg:
        return None
    used = scheduled_types(conn, user_id)
    plateau = []
    for session_type in LOADED_TYPES:
        if session_type not in used:
            continue
        level = get_level(conn, user_id, session_type)
        ratings = recent_feedback(conn, user_id, session_type, limit=2)
        at_top = level >= LEVEL_MAX - 1 and (not ratings or ratings[0] != "hard")
        too_easy = level >= 7 and len(ratings) == 2 and set(ratings) == {"easy"}
        if at_top or too_easy:
            plateau.append(SESSION_LABEL_FR[session_type])
    if not plateau:
        return None
    return {"current": kg, "next": next_bell_kg(kg), "types": plateau}


def lower_levels_for_heavier_bell(
    conn: sqlite3.Connection, user_id: int, old_kg: float, new_kg: float,
) -> dict:
    """On a heavier kettlebell, bring the loaded sessions' levels down
    (``HEAVIER_BELL_LEVEL_DROP``) so the new weight starts gently; a
    lighter one, or the same, changes nothing.

    Returns:
        dict: session type -> (old level, new level), for those changed.
    """
    changed = heavier_bell_levels(conn, user_id, old_kg, new_kg)
    for session_type, (_, after) in changed.items():
        set_level(conn, user_id, session_type, after)
    if changed:
        # Ratings given with the old bell say nothing about the new one:
        # a "too easy" at 6 kg must not also lengthen the first sessions
        # at 8 (recent_feedback skips them).
        db.set_setting(conn, user_id, BELL_CHANGED_KEY,
                       dt.datetime.now(dt.timezone.utc).isoformat())
        conn.commit()
    return changed


def heavier_bell_levels(
    conn: sqlite3.Connection, user_id: int, old_kg: float, new_kg: float,
) -> dict:
    """What :func:`lower_levels_for_heavier_bell` would do, without
    doing it: session type -> (old level, new level)."""
    if not old_kg or not new_kg or new_kg <= old_kg:
        return {}
    scale = min(1.0, (new_kg - old_kg) / old_kg / HEAVIER_BELL_REFERENCE_STEP)
    changed = {}
    for session_type, base in HEAVIER_BELL_LEVEL_DROP.items():
        drop = max(1, round(base * scale))
        before = get_level(conn, user_id, session_type)
        after = max(LEVEL_MIN, before - drop)
        if after != before:
            changed[session_type] = (before, after)
    return changed


def _level_decided(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
) -> Optional[dict]:
    """Today's level decision for this type, when one was made."""
    row = conn.execute(
        "SELECT decision FROM level_days WHERE user_id = ? AND "
        "session_type = ? AND local_date = ?", (user_id, session_type, date),
    ).fetchone()
    return json.loads(row["decision"]) if row else None


def _record_level_decision(
    conn: sqlite3.Connection, user_id: int, session_type: str, date: str,
    decision: dict,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO level_days (user_id, session_type, "
        "local_date, decision) VALUES (?, ?, ?, ?)",
        (user_id, session_type, date, json.dumps(decision)))
    conn.commit()


def plan_day(
    conn: sqlite3.Connection, user_id: int, date: str, template: dict,
    wellness: dict, illness: dict, tsb: Optional[float] = None,
    language: str = "fr",
) -> dict:
    """Everything the morning decides about today's training.

    Pulled out of run_coach.py so the part that matters -- what the
    person is actually told to do -- is a function with tests instead of
    a pipeline that needs a calendar, a watch and a phone to run. It
    still writes state (levels, deload windows, red streaks), exactly as
    the inline code did; the calendar and the watch stay in the caller.

    Order of decisions: an illness (declared, or read from the sensors)
    rests the day and opens a lighter week, skipping the level system
    entirely; otherwise the sessions done move the level
    (``steady_progress``, ``too_hard``), a red day makes tonight lighter
    without touching it, and a red day at the level's floor becomes an
    active recovery walk, at most once a week.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today).
        template (dict): Today's ``schedule_for_user`` entry.
        wellness (dict): ``metrics.daily_wellness`` for today.
        illness (dict): ``illness_watch`` output.
        tsb (float | None): Yesterday's training stress balance.
        language (str): ``fr`` or ``en``, for the deload note.

    Returns:
        dict: ``session_type`` (the scheduled one), ``status``,
        ``level``, ``tier``, ``tier_reasons``, ``values``,
        ``recovery_kind`` (gentle / active on a recovery day, else None),
        ``description`` (None for an ordinary off-system day),
        ``in_deload``, ``deload_triggered`` and ``illness_deload``.
    """
    session_type = template.get("session_type")
    sick = bool(illness.get("suspected")) or is_self_reported_sick(
        conn, user_id, date,
    )
    illness_deload = apply_illness_deload(conn, user_id, date) if sick else {}
    tier_info = tier_before_guardrail(conn, user_id, date, illness)

    status = level = None
    reason = None
    extra = []
    deload = {"in_deload": False, "deload_triggered": False}
    if session_type is not None:
        extra = muscle_votes(conn, user_id, date, session_type)
        baseline = rhr_baseline(conn, user_id, date)
        feedback = recent_feedback(conn, user_id, session_type)
        status = compute_status(wellness, baseline, feedback, extra)
        decided = _level_decided(conn, user_id, session_type, date)
        if tier_info is None and decided is not None:
            # Already decided today (the morning run again, a planning
            # changed and changed back): the same level, not one more
            # step. A level set by hand since is kept as it is.
            level = get_level(conn, user_id, session_type)
            reason = (decided.get("reason") if level == decided["level"]
                      else f"niveau regle a la main : {level}")
            until = get_deload_until(conn, user_id, session_type)
            deload = {"in_deload": bool(until and date <= until),
                      "deload_triggered": bool(decided.get("deload_triggered")
                                               and level == decided["level"])}
            if deload["deload_triggered"]:
                deload["trigger"] = decided.get("trigger")
            tier_info = tier_after_guardrail(
                status, level, active_recoveries_recent(conn, user_id, date),
            )
        elif tier_info is None:
            import missed_sessions

            # Back after a break (no session of the type for a while):
            # one level lower, and no step on top of it.
            restart = missed_sessions.apply_layoff(
                conn, user_id, session_type, date)
            before = get_level(conn, user_id, session_type)
            # The level follows the sessions done, the day follows the
            # body: a green morning alone raises nothing, a red one only
            # makes tonight lighter. A night the person calls bad holds.
            bad_night = wellness.get("sleep_felt") == "bad"
            up = down = gate = None
            if not restart:
                down = too_hard(conn, user_id, session_type, date, before)
                up = steady_progress(conn, user_id, session_type, date, before)
                gate = progression_gate(conn, user_id, session_type, date)
            step = (-1 if down else 1 if up and not gate and not bad_night else 0)
            deload = apply_deload_guardrail(
                conn, user_id, session_type, status, date, tsb=tsb, step=step,
            )
            level = deload["level"]
            reason = level_reason(
                before, level, status, gate, deload,
                _all_votes(wellness, baseline, feedback, extra),
                down or up,
                sessions_at_level(conn, user_id, session_type, date, before),
                bad_night,
            )
            if restart:
                reason = f"{restart} : niveau {before + 1} -> {level}"
            tier_info = tier_after_guardrail(
                status, level, active_recoveries_recent(conn, user_id, date),
            )
            _record_level_decision(conn, user_id, session_type, date, {
                "level": level, "reason": reason,
                "light": bool(deload.get("light")),
                "deload_triggered": bool(deload.get("deload_triggered")),
                "trigger": deload.get("trigger")})
        else:
            # A rest or recovery day is not scored against the level
            # system: no further cut, no red counted for a session that
            # is not happening.
            level = get_level(conn, user_id, session_type)
            until = get_deload_until(conn, user_id, session_type)
            deload = {
                "in_deload": bool(until and date <= until),
                "deload_triggered": False,
            }
    tier = tier_info["tier"] if tier_info else TIER_TRAIN
    reasons = list(tier_info["reasons"]) if tier_info else []
    recovery_kind = (tier_info or {}).get("kind") if tier == TIER_RECOVERY else None
    values, description = _render_session(
        conn, user_id, session_type, level, status, tier, reasons,
        template.get("title", ""), date, recovery_kind,
    )
    if tier == TIER_TRAIN and deload.get("deload_triggered") and description:
        reason_fr, reason_en = _DELOAD_REASON[deload["trigger"]]
        note = (
            f"SEMAINE DE DELOAD ({reason_fr})" if language == "fr"
            else f"DELOAD WEEK ({reason_en})"
        )
        description = f"{description}\n{note}"
    return {
        "session_type": session_type, "status": status, "level": level,
        "tier": tier, "tier_reasons": reasons, "values": values,
        "recovery_kind": recovery_kind,
        "description": description,
        "in_deload": bool(deload.get("in_deload")),
        "deload_triggered": bool(deload.get("deload_triggered")),
        "illness_deload": illness_deload,
        "level_reason": reason,
        "tired_muscles": extra[0][2] if extra else None,
    }


def session_payload(plan: dict, template: dict, language: str = "fr") -> dict:
    """The ``today_session`` block the coach message is written from.

    Parameters:
        plan (dict): ``plan_day`` output (or ``plan_from_log``).
        template (dict): Today's ``schedule_for_user`` entry.
        language (str): ``fr`` or ``en``, for the off-system note.

    Returns:
        dict: ``type`` is ``rest`` / ``recovery`` / the session type /
        ``off_system``; ``scheduled_type`` is what the week plan said,
        so the message can say what was replaced.
    """
    tier = plan["tier"]
    if tier == TIER_TRAIN and plan["session_type"] is None:
        return {
            "type": "off_system", "tier": tier,
            **({"holiday": template["holiday"]} if template.get("holiday") else {}),
            "note": (
                f"{template['title']}, jusqu'au {template['holiday_until'][8:10]}/"
                f"{template['holiday_until'][5:7]} : aucune séance prévue, profite"
                if template.get("holiday") and language == "fr" else
                f"Holiday ({template['holiday']}): no session planned, rest"
                if template.get("holiday") else
                f"{template['title']}, hors systeme de niveaux"
                if language == "fr"
                else f"{template['title']}, outside the level system"
            ),
        }
    return {
        "type": tier if tier != TIER_TRAIN else plan["session_type"],
        "scheduled_type": plan["session_type"],
        "scheduled_title": template.get("title"),
        "tier": tier, "tier_reasons": plan["tier_reasons"],
        "status": plan["status"], "level": plan["level"],
        "values": plan["values"], "description_fr": plan["description"],
        "in_deload": plan["in_deload"],
        "deload_triggered": plan["deload_triggered"],
        **({"level_reason": plan["level_reason"]}
           if plan.get("level_reason") else {}),
        **({"tired_muscles": plan["tired_muscles"]}
           if plan.get("tired_muscles") else {}),
    }


def plan_from_log(
    conn: sqlite3.Connection, user_id: int, date: str, template: dict,
    entry: sqlite3.Row,
) -> dict:
    """Rebuild a day's plan from its coach_log row, changing nothing.

    For the dashboard and for regenerating a message: both need today's
    session described exactly as the morning run decided it, and neither
    may re-run the decision, which moves levels and counts red days.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date.
        template (dict): That day's ``schedule_for_user`` entry.
        entry (sqlite3.Row): The ``coach_log`` row.

    Returns:
        dict: Same shape as ``plan_day``; ``deload_triggered`` is always
        False, since regenerating never re-triggers one.
    """
    session_type = entry["session_type"]
    tier = entry["tier"] or TIER_TRAIN
    reasons = [entry["tier_reason"]] if entry["tier_reason"] else []
    recovery_kind = (
        entry["recovery_kind"] if "recovery_kind" in entry.keys() else None
    )
    values, description = _render_session(
        conn, user_id, session_type, entry["level"], entry["status"],
        tier, reasons, template.get("title", ""), date, recovery_kind,
    )
    until = (
        get_deload_until(conn, user_id, session_type) if session_type else None
    )
    return {
        "session_type": session_type, "status": entry["status"],
        "level": entry["level"], "tier": tier, "tier_reasons": reasons,
        "values": values, "recovery_kind": recovery_kind,
        "description": description,
        "in_deload": bool(until and until >= date),
        "deload_triggered": False, "illness_deload": {},
        "level_reason": (
            entry["level_reason"] if "level_reason" in entry.keys() else None
        ),
        "tired_muscles": None,
    }


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    import db as db_module

    # The scenarios below replay the same day on purpose, each from its
    # own start: today's decision is cleared before each one (the
    # once-a-day rule has its own check, with the real function).
    _plan_day_once = plan_day

    def plan_day(conn, *args, **kwargs):  # noqa: F811
        conn.execute("DELETE FROM level_days")
        return _plan_day_once(conn, *args, **kwargs)

    # A lighter day: one tour less (never under two), or a shorter and
    # flatter walk; the moves and the amounts stay.
    assert lighten({"kb_x_sec": 20, "rounds": 5, "tours": 5, "duration_min": 25}) == {
        "kb_x_sec": 20, "rounds": 4, "tours": 4, "duration_min": 20}
    assert lighten({"squats": 9, "rounds": 2, "duration_min": 14})["rounds"] == 2
    assert lighten({"speed_kmh": 6, "incline_pct": 12, "duration_min": 40}) == {
        "speed_kmh": 6, "incline_pct": 9, "duration_min": 30}

    assert compute_status({}, None) == "yellow"
    # Battery and stress are supporting signals: half a yellow each, so
    # one alone next to a good night does not hold the day back...
    well = {"sleep_score": 90}
    assert compute_status({**well, "body_battery_highest": 80}, None) == "green"
    assert compute_status({**well, "body_battery_highest": 30}, None) == "green"
    assert compute_status({**well, "stress_avg_yesterday": 30}, None) == "green"
    assert compute_status({"stress_avg_yesterday": 99}, None) == "yellow"
    # ...but both low, with nothing else to say it went well, do.
    assert compute_status(
        {**well, "body_battery_highest": 30, "stress_avg_yesterday": 70}, None,
    ) == "green"  # 1.0 yellow-weight of 3 signals: still green
    assert compute_status(
        {"body_battery_highest": 30, "stress_avg_yesterday": 70}, None,
    ) == "yellow"  # no core signal says it went well
    assert compute_status(
        {"sleep_score": 65, "body_battery_highest": 30,
         "stress_avg_yesterday": 70}, None,
    ) == "yellow"  # 2.0 > 1
    labels = {
        row["label"]: row for row in explain_status(
            {**well, "body_battery_highest": 30, "stress_avg_yesterday": 70},
            None,
        )
    }
    assert labels["Batterie"]["vote"] == "yellow", labels
    assert "30" in labels["Batterie"]["detail"], labels
    assert "70" in labels["Stress (veille)"]["detail"], labels

    # THE REPORTED CASE: an average night and a moderate readiness used
    # to be yellow every single morning -- the level never moved. A fair
    # night (70+) and a moderate readiness (55+) are green now...
    typical = {"sleep_score": 72, "training_readiness_score": 58,
               "hrv_status": "BALANCED", "body_battery_highest": 35,
               "stress_avg_yesterday": 55}
    assert compute_status(typical, None) == "green"
    # ...one middling signal among several still is...
    assert compute_status({**typical, "sleep_score": 65}, None) == "green"
    # ...two are not.
    assert compute_status(
        {**typical, "sleep_score": 65, "training_readiness_score": 45}, None,
    ) == "yellow"

    # Red: a strong signal alone, or any two reds; one ordinary red is
    # only yellow (a single short night does not cut the level).
    assert compute_status({"sleep_score": 40}, None) == "yellow"
    assert compute_status(
        {"sleep_score": 40, "training_readiness_score": 20}, None,
    ) == "red"
    assert compute_status({"resting_hr": 65}, 58) == "red"
    assert compute_status({"resting_hr": 59}, 58) == "green"
    assert compute_status({"hrv_status": "LOW"}, None) == "red"
    assert compute_status({"sleep_score": 90, "hrv_status": "LOW"}, None) == "red"
    assert compute_status(
        {"sleep_score": 80, "recent_minutes": 100, "previous_minutes": 100},
        None,
    ) == "green"
    assert compute_status(
        {"recent_minutes": 200, "previous_minutes": 100,
         "recent_avg_rpe": 8.5}, None,
    ) == "yellow"  # a load spike alone: hold, not cut
    assert compute_status(
        {"recent_minutes": 200, "previous_minutes": 100,
         "recent_avg_rpe": 4.0}, None,
    ) == "yellow"
    # Two "too hard" in a row is strong: red on its own.
    assert compute_status({"sleep_score": 90}, None, ["hard", "hard"]) != "red"

    # HRV / training readiness: Garmin-API-only votes, no HC equivalent.
    assert compute_status({"hrv_status": "BALANCED"}, None) == "green"
    assert compute_status({"hrv_status": "UNBALANCED"}, None) == "yellow"
    # Unrecognized status casts no vote -> falls back to yellow (no data).
    assert compute_status({"hrv_status": "UNKNOWN_ENUM"}, None) == "yellow"
    assert compute_status({"training_readiness_score": 60}, None) == "green"
    assert compute_status({"training_readiness_score": 40}, None) == "yellow"
    assert compute_status({"training_readiness_score": 25}, None) == "yellow"
    # What the person says about the night wins over the watch: a bad
    # night under a good score holds the level, and never cancels the
    # session on its own -- it takes two real red signals for that; a
    # good one counts green.
    assert _sleep_vote({"sleep_score": 85, "sleep_felt": "bad"}) == "yellow"
    # A normal night: the watch's score decides, never below yellow.
    assert _sleep_vote({"sleep_score": 85, "sleep_felt": "ok"}) == "green"
    assert _sleep_vote({"sleep_score": 30, "sleep_felt": "ok"}) == "yellow"
    assert _sleep_vote({"sleep_felt": "ok"}) is None
    assert compute_status({"sleep_score": 85, "sleep_felt": "bad",
                           "training_readiness_score": 90,
                           "resting_hr": 50}, 52) == "yellow"  # not green
    assert compute_status({"sleep_score": 85, "sleep_felt": "bad",
                           "training_readiness_score": 20}, None) == "yellow"
    assert compute_status({"sleep_score": 40, "sleep_felt": "bad",
                           "training_readiness_score": 20}, None) == "red"
    assert compute_status({"sleep_score": 40,
                           "training_readiness_score": 20}, None) == "red"
    assert compute_status({"sleep_score": 45, "sleep_felt": "good",
                           "training_readiness_score": 70}, None) == "green"
    assert _sleep_detail({"sleep_score": 85, "sleep_felt": "bad"}) == (
        "tu dis : mal dormi (montre : score 85)")

    assert treadmill_values(0)["speed_kmh"] == 5.5
    assert treadmill_values(20)["speed_kmh"] == 7.0
    assert lower_body_values(3)["rounds"] == 3
    assert lower_body_values(4)["rounds"] == 4
    assert lower_body_values(8)["rounds"] == 5
    # Double progression from the ladders: the top level is the top of
    # the hardest rung's range, and each slot names its variant.
    # The kettlebell intervals. Circuit B (six moves, the one-arm curl
    # counting for two): 5 tours of 20 s at level 0, the work time rises
    # inside a band, then a tour is added.
    only_b = {"kettlebell_circuits": "B"}
    kb_b = kettlebell_values(0, equipment=only_b)
    assert kb_b["tours"] == 5 and kb_b["kb_pullover_sec"] == 20, kb_b
    assert kb_b["kb_hammer_curl_sec"] == 40, kb_b  # 20 s per arm
    assert kb_b["duration_min"] == 20, kb_b  # 3 + 5 x (7 x 20 + 6 x 10) s
    assert kettlebell_values(3, equipment=only_b)["kb_pullover_sec"] == 30
    assert kettlebell_values(4, equipment=only_b)["tours"] == 6
    assert kettlebell_values(4, equipment=only_b)["kb_pullover_sec"] == 25
    # Circuit A (nine moves, eleven efforts) does fewer tours.
    kb0 = kettlebell_values(0)
    assert kb0["tours"] == 3 and kb0["kb_curl_sec"] == 20, kb0
    assert kb0["duration_min"] == 18, kb0  # 3 + 3 x (11 x 20 + 9 x 10) s
    assert kb0["rest_sec"] == 10 and len(kb0["variants"]) == 9, kb0
    # A full work time for each arm and each leg; one waist tour.
    for slot in ("kb_row_sec", "kb_deadlift_sec"):
        assert kb0[slot] == 40 and kb0["variants"][slot]["sides"], kb0
    assert "sides" not in kb0["variants"]["kb_curl_sec"]
    assert "kb_around_world_rev_sec" not in kb0
    # Every band brings harder versions of the moves, and never much
    # less work than the level before (it used to lose 11 to 17 %).
    def _kb_work(lv, equipment=None):
        v = kettlebell_values(lv, equipment=equipment)
        return v["tours"] * sum(v[k] for k in v if k in exercise_library.LADDERS)
    for kit in (None, only_b):
        for lv in range(LEVEL_MAX):
            assert _kb_work(lv + 1, kit) >= 0.95 * _kb_work(lv, kit), (kit, lv)
    harder = [{s_: v["key"] for s_, v in kettlebell_values(lv)["variants"].items()}
              for lv in (3, 4, 8)]
    for a_, b_ in zip(harder, harder[1:]):
        assert sum(a_[s_] != b_[s_] for s_ in a_) == 7, (a_, b_)
    assert "pas un étirement" in kb0["variants"]["kb_triceps_ext_sec"]["cue"]
    # One more tour per band, whatever the circuit size.
    assert [kettlebell_values(lv)["tours"] for lv in (0, 4, 8)] == [3, 4, 5]
    assert kb0["variants"]["kb_squeeze_press_sec"]["name"] == "squeeze press au sol"
    # A covers everything B works, plus the back and the hinge: it can
    # be the only circuit, and stand in for the upper-body day.
    a_worked = exercise_library.session_muscles(kettlebell_values(5))
    b_worked = exercise_library.session_muscles(
        kettlebell_values(5, equipment=only_b))
    assert all(a_worked.get(m, 0) >= w for m, w in b_worked.items()), (
        a_worked, b_worked)
    for muscle in ("back", "hamstrings", "triceps", "chest"):
        assert a_worked[muscle] >= 0.8, a_worked
    # Each band is longer than the last, and inside the top band a
    # level up is never less work: the cap shortens the work time
    # before it drops a tour (it used to fall from 7 tours to 5).
    for kb_equipment, top_tours in ((only_b, 7), ({}, 5)):  # B: 6 moves, A: 10
        top = [kettlebell_values(lv, equipment=kb_equipment) for lv in range(8, 11)]
        assert all(v["tours"] == top_tours for v in top), [v["tours"] for v in top]
        slot = "kb_curl_sec" if not kb_equipment else "kb_pullover_sec"
        work = [v[slot] for v in top]
        assert work == sorted(work), work
    for lv in range(11):
        assert kettlebell_values(lv)["duration_min"] <= DEFAULT_SESSION_CAP_MIN
    assert kettlebell_values(10, cap_min=15)["tours"] < 5  # cap holds
    kb_text = format_description_fr("kettlebell", 0, kb0, "green")
    assert "3 tours, 20 s d'effort / 10 s de repos" in kb_text, kb_text
    assert "goblet squat 20s" in kb_text and "rest_sec" not in kb_text
    assert "rowing, 1 bras 20s/cote" in kb_text, kb_text
    assert calisthenics_values(10)["squats"] == 20
    assert calisthenics_values(10)["variants"]["squats"]["name"] in (
        "squat pause 2 s", "squat saute",
    )
    assert upper_body_values(0)["pushups"] == 6
    assert upper_body_values(0)["variants"]["pushups"]["name"] == (
        "pompes inclinees"
    )
    # Time slots keep their linear count.
    assert upper_body_values(5)["plank_sec"] == 40
    described = format_description_fr(
        "upper_body", 0, upper_body_values(0), "green",
    )
    assert "pompes inclinees 6" in described, described
    assert "planche sur les genoux 20s" in described, described
    assert described.split(": ", 1)[1].split(" (statut")[0], described
    kb_text = format_description_fr(
        "upper_body", 0,
        upper_body_values(0, equipment={"kettlebell_kg": 16}), "green",
    )
    assert "rowing kettlebell a deux mains (16 kg) 8" in kb_text, kb_text
    assert "developpe au sol, 1 bras (16 kg) 6/bras" in kb_text, kb_text

    # With a kettlebell, the leg day trades the wall sit and the calf
    # raises for the single-leg pair; without one it keeps them.
    kb_legs = lower_body_values(4, equipment={"kettlebell_kg": 8})
    assert "wall_sit_sec" not in kb_legs and "calf_raises" not in kb_legs, kb_legs
    assert kb_legs["split_squat_per_leg"] == 6, kb_legs
    assert kb_legs["variants"]["split_squat_per_leg"]["key"] == "goblet_split_squat"
    assert kb_legs["variants"]["single_leg_deadlift_per_leg"]["name"].endswith("(8 kg)")
    assert "fente bulgare goblet (8 kg) 6/jambe" in format_description_fr(
        "lower_body", 4, kb_legs, "green")
    # Five different movements, not the same one twice: the lunge goes
    # sideways and the bridge stands in for a second deadlift.
    first_rung = lower_body_values(0, equipment={"kettlebell_kg": 8})["variants"]
    keys = [v["key"] for v in first_rung.values()]
    assert keys[1:] == ["goblet_side_lunge", "kb_supported_split_squat",
                        "kb_supported_single_leg_deadlift", "kb_hip_bridge"], keys
    assert len({tuple(v["garmin"]) for v in first_rung.values()}) == 5, first_rung
    bw_legs = lower_body_values(4)
    assert "wall_sit_sec" in bw_legs and "split_squat_per_leg" not in bw_legs

    # The walk: faster to level 4, then steeper a point a level up to
    # the treadmill's top, then faster again; 2 min longer a level from
    # level 5, never past the cap.
    assert treadmill_values(4) == {"speed_kmh": 6.3, "incline_pct": 12, "duration_min": 20}
    assert treadmill_values(7) == {"speed_kmh": 6.3, "incline_pct": 15, "duration_min": 26}
    assert treadmill_values(10) == {"speed_kmh": 6.9, "incline_pct": 15, "duration_min": 32}
    top12 = {"treadmill_max_incline_pct": 12}
    assert treadmill_values(5, equipment=top12)["incline_pct"] == 12
    assert treadmill_values(8, equipment=top12)["speed_kmh"] == 7.0
    assert treadmill_values(10, equipment={"treadmill_max_incline_pct": 8})["incline_pct"] == 8
    assert all(treadmill_values(n)["speed_kmh"] <= 7.0 for n in range(11))
    assert treadmill_values(10, cap_min=30)["duration_min"] == 30
    assert lower_body_values(8, cap_min=60)["duration_min"] == 42
    assert lower_body_values(8, cap_min=30)["duration_min"] == 30
    assert upper_body_values(0)["duration_min"] == 30  # 3 rounds, under the cap
    assert "min)" in format_description_fr(
        "lower_body", 4, lower_body_values(4), "green",
    )

    tmp = Path(tempfile.mkdtemp()) / "smart_coach.db"
    conn = db_module.connect(tmp)
    db_module.init_db(conn)
    uid = db_module.create_user(conn, "test", "password1234")
    other_uid = db_module.create_user(conn, "other", "password1234")

    assert get_level(conn, uid, "treadmill") == 0
    set_level(conn, uid, "treadmill", 4)
    assert get_level(conn, uid, "treadmill") == 4
    assert get_level(conn, other_uid, "treadmill") == 0  # isolated

    # Schedule: default week, per-user override, corrupt fallback.
    assert session_type_for_weekday(conn, uid, 0) == "treadmill"
    assert session_type_for_weekday(conn, uid, 6) is None
    db_module.set_setting(
        conn, uid, "schedule",
        json.dumps({"6": {"session_type": "treadmill",
                          "title": "Tapis dominical",
                          "start": "10:00", "duration_min": 45}}),
    )
    assert session_type_for_weekday(conn, uid, 6) == "treadmill"
    assert schedule_for_user(conn, uid)[6]["start"] == "10:00"
    # Unspecified weekdays keep the default template.
    assert session_type_for_weekday(conn, uid, 1) == "lower_body"
    # Other user's schedule is untouched.
    assert session_type_for_weekday(conn, other_uid, 6) is None
    db_module.set_setting(conn, uid, "schedule", "not json{")
    assert session_type_for_weekday(conn, uid, 6) is None  # fallback
    db_module.set_setting(
        conn, uid, "schedule", db_module.DEFAULT_SETTINGS["schedule"],
    )

    assert session_cap_min(conn, uid) == 40  # default
    db_module.set_setting(conn, uid, "session_cap_min", "60")
    assert session_cap_min(conn, uid) == 60
    db_module.set_setting(conn, uid, "session_cap_min", "9999")
    assert session_cap_min(conn, uid) == SESSION_CAP_CEIL_MIN
    db_module.set_setting(conn, uid, "session_cap_min", "garbage")
    assert session_cap_min(conn, uid) == 40

    conn.executemany(
        "INSERT INTO resting_heart_rate VALUES (?, ?, ?, ?, ?)",
        [
            (f"r{i}", uid, f"2026-06-{i:02d}T06:00:00+00:00",
             f"2026-06-{i:02d}", 55 + (i % 3))
            for i in range(17, 31)
        ],
    )
    conn.commit()
    baseline = rhr_baseline(conn, uid, "2026-07-01")
    assert baseline is not None and 55 <= baseline <= 58
    assert rhr_baseline(conn, other_uid, "2026-07-01") is None  # isolated

    # Illness watch: independent baseline (2026-07-06..07-19, flat
    # 56 bpm) so "2026-07-20" onward has a clean, unambiguous 56 bpm
    # reference distinct from the 2026-07-01 fixture above.
    conn.executemany(
        "INSERT INTO resting_heart_rate VALUES (?, ?, ?, ?, ?)",
        [
            (f"ib{i}", uid, f"2026-07-{i:02d}T06:00:00+00:00",
             f"2026-07-{i:02d}", 56)
            for i in range(6, 20)
        ],
    )
    conn.commit()
    assert rhr_baseline(conn, uid, "2026-07-20") == 56.0

    # A single bad signal, even a large one, is not "distressed" --
    # ILLNESS_MIN_SIGNALS(2) exists specifically to filter this out.
    conn.execute(
        "INSERT INTO resting_heart_rate VALUES ('is1', ?, "
        "'2026-07-20T06:00:00+00:00', '2026-07-20', 70)", (uid,),
    )  # +14 vs baseline, on its own
    conn.commit()
    only_one = illness_watch(conn, uid, "2026-07-20")
    assert only_one["suspected"] is False, only_one
    assert only_one["distressed_days"] == 0, only_one

    # Two signals together make that same day count...
    conn.execute(
        "INSERT INTO garmin_hrv (user_id, local_date, status) "
        "VALUES (?, '2026-07-20', 'LOW')", (uid,),
    )
    conn.commit()
    two_signals = illness_watch(conn, uid, "2026-07-20")
    assert two_signals["distressed_days"] == 1, two_signals
    assert two_signals["suspected"] is False, two_signals  # only 1 day

    # ...and a second distressed day (today) tips it to suspected --
    # ILLNESS_MIN_DISTRESSED_DAYS(2) of the last ILLNESS_WATCH_DAYS(3).
    conn.execute(
        "INSERT INTO resting_heart_rate VALUES ('is2', ?, "
        "'2026-07-21T06:00:00+00:00', '2026-07-21', 68)", (uid,),
    )
    conn.execute(
        "INSERT INTO garmin_hrv (user_id, local_date, status) "
        "VALUES (?, '2026-07-21', 'LOW')", (uid,),
    )
    conn.execute(
        "INSERT INTO garmin_training_readiness (user_id, local_date, "
        "score) VALUES (?, '2026-07-21', 30)", (uid,),
    )
    conn.commit()
    suspected = illness_watch(conn, uid, "2026-07-21")
    assert suspected["suspected"] is True, suspected
    assert suspected["distressed_days"] == 2, suspected
    assert "VFC basse" in suspected["signals"], suspected
    assert any("recuperation" in s for s in suspected["signals"]), suspected
    assert any("FC repos" in s for s in suspected["signals"]), suspected
    # A clean day (07-19, part of the baseline itself) contributes no
    # signals and isn't in the union.
    assert not any("07-19" in s for s in suspected["signals"])

    # Isolation: another user's readings never feed uid's watch.
    conn.execute(
        "INSERT INTO resting_heart_rate VALUES ('is-other', ?, "
        "'2026-07-21T06:00:00+00:00', '2026-07-21', 120)", (other_uid,),
    )
    conn.commit()
    assert illness_watch(conn, other_uid, "2026-07-21") == {
        "suspected": False, "distressed_days": 0, "signals": [],
    }

    # --- plan_day: what the person is actually told to do ------------
    def _fresh():
        conn_ = db_module.connect(Path(tempfile.mkdtemp()) / "plan.db")
        db_module.init_db(conn_)
        return conn_, db_module.create_user(conn_, "planner", "password1234")

    def _template(conn_, uid_, weekday):
        return schedule_for_user(conn_, uid_)[weekday]

    RED = {"sleep_score": 40, "training_readiness_score": 20}  # two reds
    GREEN = {"sleep_score": 90, "hrv_status": "BALANCED"}
    HEALTHY = {"suspected": False, "distressed_days": 0, "signals": []}
    D = "2026-10-05"  # a Monday: treadmill

    def _worked(conn_, uid_, level_, *ratings, kind="treadmill",
                days=("2026-10-02", "2026-09-30", "2026-09-28")):
        """Sessions of ``kind`` planned at ``level_``, set as the current
        level, and done: one per rating, newest first (None: unrated)."""
        set_level(conn_, uid_, kind, level_)
        for day_, rating_ in zip(days, ratings):
            conn_.execute(
                "INSERT INTO coach_log (user_id, created_at, local_date, status, "
                "session_type, level, message, tier) VALUES (?, 'x', ?, 'green', "
                "?, ?, 'm', 'train')", (uid_, day_, kind, level_))
            conn_.execute(
                "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
                "local_date, exercise_type) VALUES (?, ?, ?, ?, ?, 79)",
                (f"wk-{day_}", uid_, f"{day_}T18:00:00+00:00",
                 f"{day_}T18:30:00+00:00", day_))
            if rating_:
                conn_.execute("INSERT INTO session_feedback VALUES (?, ?, ?, ?, 'x')",
                              (uid_, day_, kind, rating_))
        conn_.commit()

    # THE REPORTED CASE. Level 0, a red morning: the old flow could only
    # hand back the level-0 session -- 5.5 km/h at 12% incline -- again
    # and again. It becomes a walk -- an active, uphill one: no illness
    # here, and a flat 20 minutes does nothing for weight or muscle.
    pc, pu = _fresh()
    plan = plan_day(pc, pu, D, _template(pc, pu, 0), RED, HEALTHY)
    assert get_level(pc, pu, "treadmill") == 0
    assert plan["tier"] == TIER_RECOVERY, plan
    assert plan["recovery_kind"] == RECOVERY_ACTIVE, plan
    # Never longer than the session cap (40 min by default, so the whole
    # 35-minute walk; a 30-minute cap shortens it).
    assert plan["values"] == ACTIVE_RECOVERY_VALUES, plan
    assert recovery_values(RECOVERY_ACTIVE, 30)["duration_min"] == 30
    assert plan["values"]["incline_pct"] > 0
    assert recovery_values(RECOVERY_ACTIVE, 45)["duration_min"] == 35
    assert recovery_values(None, 15)["duration_min"] == 15
    assert "marche active en pente" in plan["description"], plan
    assert plan["description"].startswith("RECUPERATION"), plan
    assert "niveau deja au minimum" in plan["description"], plan
    payload = session_payload(plan, _template(pc, pu, 0))
    assert payload["type"] == "recovery", payload
    assert payload["scheduled_type"] == "treadmill", payload
    assert payload["tier_reasons"], payload
    # The dashboard rebuilds the same walk from the log row.
    pc.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier, tier_reason, recovery_kind) "
        "VALUES (?, 'x', ?, 'red', 'treadmill', 0, 'm', 'recovery', 'r', "
        "'active')", (pu, D))
    pc.commit()
    entry = pc.execute("SELECT * FROM coach_log WHERE user_id = ?", (pu,)).fetchone()
    assert plan_from_log(pc, pu, D, _template(pc, pu, 0), entry)["values"] == (
        plan["values"]
    )
    # One active recovery a week: the next red floor day this week
    # trains at level 0 instead of walking again.
    again = plan_day(pc, pu, "2026-10-07", _template(pc, pu, 2), RED, HEALTHY)
    assert again["tier"] == TIER_TRAIN, again
    # A week later the walk is available again.
    later = plan_day(pc, pu, "2026-10-12", _template(pc, pu, 0), RED, HEALTHY)
    assert later["tier"] == TIER_RECOVERY, later

    # A second red day in a row trains, lighter, at the same level.
    pc, pu = _fresh()
    set_level(pc, pu, "treadmill", 4)
    pc.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, 'x', '2026-10-04', "
        "'red', 'treadmill', 4, 'm', 'train')", (pu,))
    pc.commit()
    second_red = plan_day(pc, pu, D, _template(pc, pu, 0), RED, HEALTHY)
    assert second_red["tier"] == TIER_TRAIN and second_red["level"] == 4, second_red

    # A red day makes the session lighter, for that day only: the level
    # stays, even with everything ready for the next one.
    pc, pu = _fresh()
    _worked(pc, pu, 3, None, "right")
    plan = plan_day(pc, pu, D, _template(pc, pu, 0), RED, HEALTHY)
    full = session_values("treadmill", 3, session_cap_min(pc, pu), D)
    assert plan["tier"] == TIER_TRAIN and plan["level"] == 3, plan
    assert get_level(pc, pu, "treadmill") == 3
    assert plan["values"]["duration_min"] < full["duration_min"], plan
    assert plan["values"]["incline_pct"] < full["incline_pct"], plan
    assert "seance allegee, niveau garde a 3" in plan["level_reason"], plan
    assert progress_hint(pc, pu, "treadmill", D, 3) is None  # does not count
    # The full session after all ("faire quand meme").
    pc.execute("INSERT INTO day_overrides VALUES (?, ?, 'treadmill', 3, 'x')", (pu, D))
    assert user_session_values(pc, pu, "treadmill", 3, D) == user_session_values(
        pc, pu, "treadmill", 3, "2026-10-12")
    pc.execute("DELETE FROM day_overrides")
    # Lighter, done: neither counted nor held against the two before, so
    # the next ordinary morning goes up.
    pc.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, 'x', ?, 'red', "
        "'treadmill', 3, 'm', 'train')", (pu, D))
    pc.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date, exercise_type) VALUES ('light', ?, ?, ?, ?, 79)",
        (pu, D + "T18:00:00+00:00", D + "T18:25:00+00:00", D))
    pc.commit()
    assert sessions_at_level(pc, pu, "treadmill", "2026-10-07", 3) == [None, "right"]
    assert _plan_day_once(pc, pu, "2026-10-07", _template(pc, pu, 2) | {
        "session_type": "treadmill"}, GREEN, HEALTHY)["level"] == 4
    # A green morning alone raises nothing: one session done, one to go.
    pc, pu = _fresh()
    _worked(pc, pu, 3, None)
    plan = plan_day(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert plan["status"] == "green" and plan["level"] == 3, plan
    assert "encore 1 seance reussie" in plan["level_reason"], plan
    assert "reussie, la prochaine" in progress_hint(pc, pu, "treadmill", D, 3)
    # Two done: up, and the reason says so.
    pc, pu = _fresh()
    _worked(pc, pu, 3, None, None)
    plan = plan_day(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert plan["tier"] == TIER_TRAIN and plan["level"] == 4, plan
    assert plan["level_reason"] == (
        "2 seances faites a ce niveau sans difficulte : niveau 3 -> 4"), plan
    # The same session done on a day it was not planned counts too, and
    # one of before the level was reached does not.
    pc, pu = _fresh()
    _worked(pc, pu, 3, None)
    import done_sessions
    for day_ in ("2026-10-03", "2026-10-01"):
        done_sessions.declare(pc, pu, day_, "treadmill", today="2026-10-04")
    assert len(sessions_at_level(pc, pu, "treadmill", D, 3)) == 2
    done_sessions.clear(pc, pu, "2026-10-03")
    assert len(sessions_at_level(pc, pu, "treadmill", D, 3)) == 1
    # Too hard twice in a row: one level down, on any morning; once.
    pc, pu = _fresh()
    _worked(pc, pu, 3, "hard", "hard")
    plan = plan_day(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert plan["level"] == 2 and "trop dures : niveau 3 -> 2" in plan["level_reason"], plan
    assert too_hard(pc, pu, "treadmill", "2026-10-07", 2) is None
    # A "too easy" given at an earlier level raises once, not each time.
    pc, pu = _fresh()
    _worked(pc, pu, 3, "easy")
    assert plan_day(pc, pu, D, _template(pc, pu, 0), {}, HEALTHY)["level"] == 4
    assert steady_progress(pc, pu, "treadmill", "2026-10-07", 4) is None
    # Only on work done and handled: last session too hard -> held.
    pc, pu = _fresh()
    _worked(pc, pu, 3, "hard", None, None)
    held = plan_day(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert held["status"] == "green" and held["level"] == 3, held
    assert "trop dure" in held["level_reason"], held
    # Decided once a day: the morning run again (or a planning changed
    # and changed back) gives the same level, not one more step.
    pc, pu = _fresh()
    _worked(pc, pu, 3, None, None)
    first = _plan_day_once(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    again = _plan_day_once(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert first["level"] == again["level"] == 4, (first, again)
    assert get_level(pc, pu, "treadmill") == 4
    assert again["level_reason"] == first["level_reason"], again
    # A red day counted once too, and a level set by hand since stays.
    set_level(pc, pu, "treadmill", 2)
    by_hand = _plan_day_once(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert by_hand["level"] == 2 and "a la main" in by_hand["level_reason"], by_hand
    pc, pu = _fresh()
    set_level(pc, pu, "treadmill", 3)
    for _ in range(3):
        _plan_day_once(pc, pu, D, _template(pc, pu, 0), RED, HEALTHY)
    assert get_red_streak(pc, pu, "treadmill") == 1
    assert get_level(pc, pu, "treadmill") == 3
    # The next day decides afresh.
    nxt = (dt.date.fromisoformat(D) + dt.timedelta(days=1)).isoformat()
    assert _level_decided(pc, pu, "treadmill", nxt) is None
    # ...and a skipped last session of the type holds it too.
    pc, pu = _fresh()
    set_level(pc, pu, "treadmill", 3)
    pc.executemany(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, 'x', ?, "
        "'green', 'treadmill', 3, 'm', 'train')",
        [(pu, "2026-09-22"), (pu, "2026-09-24"), (pu, "2026-10-02")])
    pc.commit()
    # Nobody who never records a workout is held by this rule...
    untracked = plan_day(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert untracked["level"] == 4, untracked
    # ...but someone who does (a walk logged on another day) is.
    set_level(pc, pu, "treadmill", 3)
    pc.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date, exercise_type) VALUES ('w0', ?, "
        "'2026-09-30T18:00:00+00:00', '2026-09-30T18:30:00+00:00', "
        "'2026-09-30', 79)", (pu,))
    pc.executemany("INSERT INTO session_feedback VALUES (?, ?, 'treadmill', "
                   "'right', 'x')", [(pu, "2026-09-22"), (pu, "2026-09-24")])
    pc.commit()
    skipped = plan_day(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert skipped["level"] == 3, skipped
    assert "pas ete faite" in skipped["level_reason"], skipped
    # A 10-minute activity that day is not the session: still held.
    pc.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date, exercise_type) VALUES ('w1', ?, "
        "'2026-10-02T18:00:00+00:00', '2026-10-02T18:10:00+00:00', "
        "'2026-10-02', 79)", (pu,))
    pc.commit()
    assert "pas ete faite" in (progression_gate(pc, pu, "treadmill", D) or "")
    # A rating given for that day counts as done, logged or not.
    pc.execute(
        "INSERT INTO session_feedback (user_id, local_date, session_type, "
        "rating, created_at) VALUES (?, '2026-10-02', 'treadmill', 'right', "
        "'x')", (pu,))
    pc.commit()
    set_level(pc, pu, "treadmill", 3)
    rated = plan_day(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert rated["level"] == 4, rated
    pc.execute("DELETE FROM session_feedback WHERE user_id = ? AND "
               "local_date = '2026-10-02'", (pu,))
    pc.commit()
    # Done (an exercise session that day) -> it progresses again.
    pc.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date, exercise_type) VALUES ('t1', ?, "
        "'2026-10-02T18:00:00+00:00', '2026-10-02T18:25:00+00:00', "
        "'2026-10-02', 57)", (pu,))
    pc.commit()
    set_level(pc, pu, "treadmill", 3)
    done = plan_day(pc, pu, D, _template(pc, pu, 0), GREEN, HEALTHY)
    assert done["level"] == 4, done
    # Tired legs from a long hike yesterday make a leg day yellow, with
    # the muscles and the cause named; no red.
    pc, pu = _fresh()
    set_level(pc, pu, "lower_body", 5)
    pc.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date, exercise_type) VALUES ('h1', ?, "
        "'2026-10-05T08:00:00+00:00', '2026-10-05T11:30:00+00:00', "
        "'2026-10-05', 37)", (pu,))
    pc.commit()
    legs = plan_day(pc, pu, "2026-10-06", _template(pc, pu, 1), GREEN,
                    HEALTHY)
    assert legs["status"] == "yellow" and legs["level"] == 5, legs
    assert "quadriceps" in legs["tired_muscles"], legs
    assert "randonnee" in legs["tired_muscles"], legs
    assert session_payload(legs, _template(pc, pu, 1))["tired_muscles"]
    # The same hike does not touch an upper-body day.
    arms = plan_day(pc, pu, "2026-10-08", _template(pc, pu, 3), GREEN,
                    HEALTHY)
    assert arms["tired_muscles"] is None and arms["status"] == "green"

    # The reported case: upper body done yesterday on a red day, red
    # again today. It used to cancel today's session for a flat walk;
    # it now trains, lighter.
    pc, pu = _fresh()
    set_level(pc, pu, "treadmill", 3)
    pc.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message) VALUES (?, '2026-10-04T06:00:00', "
        "'2026-10-04', 'red', 'upper_body', 3, 'm')", (pu,))
    pc.commit()
    plan = plan_day(pc, pu, D, _template(pc, pu, 0), RED, HEALTHY)
    assert plan["tier"] == TIER_TRAIN and plan["level"] == 3, plan

    # Declared illness: no session, a lighter week for EVERY type, and
    # the levels untouched -- no red counted for a session not happening.
    pc, pu = _fresh()
    for st in SESSION_LABEL_FR:
        set_level(pc, pu, st, 6)
    set_red_streak(pc, pu, "treadmill", 1)
    set_sick(pc, pu, D, 3)
    plan = plan_day(pc, pu, D, _template(pc, pu, 0), RED, HEALTHY)
    assert plan["tier"] == TIER_REST, plan
    assert plan["values"] == {} and plan["description"].startswith("REPOS")
    assert "tu es declare malade" in plan["description"], plan
    assert set(plan["illness_deload"]) == set(SESSION_LABEL_FR), plan
    for st in SESSION_LABEL_FR:
        assert get_level(pc, pu, st) == 6, st
        assert get_deload_until(pc, pu, st) == "2026-10-12", st
    assert get_red_streak(pc, pu, "treadmill") == 0  # started afresh...
    rest_payload = session_payload(plan, _template(pc, pu, 0))
    assert rest_payload["type"] == "rest", rest_payload
    assert rest_payload["scheduled_title"] == _template(pc, pu, 0)["title"]
    # ...and a second sick morning opens nothing new.
    plan2 = plan_day(
        pc, pu, "2026-10-06", _template(pc, pu, 1), RED, HEALTHY,
    )
    assert plan2["tier"] == TIER_REST and plan2["illness_deload"] == {}
    for st in SESSION_LABEL_FR:
        assert get_level(pc, pu, st) == 6, st
        assert get_deload_until(pc, pu, st) == "2026-10-12", st

    # Coming back: the first day after a rest is a walk, the next
    # trains again -- lighter, at its own level, held through the week.
    pc.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, "
        "'2026-10-07T06:00:00', '2026-10-07', 'red', 'upper_body', 4, "
        "'m', 'rest')", (pu,))
    pc.commit()
    set_sick(pc, pu, D, 0)  # recovered
    back = plan_day(pc, pu, "2026-10-08", _template(pc, pu, 3), GREEN, HEALTHY)
    assert back["tier"] == TIER_RECOVERY, back
    assert "reprise douce" in back["tier_reasons"][0], back
    assert get_level(pc, pu, "upper_body") == 6  # neither cut nor raised
    pc.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, "
        "'2026-10-08T06:00:00', '2026-10-08', 'green', 'upper_body', 4, "
        "'m', 'recovery')", (pu,))
    pc.commit()
    train = plan_day(pc, pu, "2026-10-09", _template(pc, pu, 4), GREEN, HEALTHY)
    assert train["tier"] == TIER_TRAIN and train["level"] == 6, train
    assert is_light(pc, pu, train["session_type"], "2026-10-09")
    assert train["in_deload"] is True, train

    # The sensors' own reading rests the day too, and an off-system day
    # (Sunday's bike ride) is rested like any other.
    pc, pu = _fresh()
    watched = {"suspected": True, "distressed_days": 2,
               "signals": ["VFC basse", "FC repos +9 vs base"]}
    sunday = plan_day(pc, pu, "2026-10-11", _template(pc, pu, 6), {}, watched)
    assert sunday["tier"] == TIER_REST and sunday["status"] is None, sunday
    assert "VFC basse" in sunday["description"], sunday
    sunday_payload = session_payload(sunday, _template(pc, pu, 6))
    assert sunday_payload["type"] == "rest", sunday_payload
    assert sunday_payload["scheduled_type"] is None, sunday_payload
    # Healthy, the same day is the plain off-system one.
    pc, pu = _fresh()
    free = plan_day(pc, pu, "2026-10-11", _template(pc, pu, 6), {}, HEALTHY)
    free_payload = session_payload(free, _template(pc, pu, 6))
    assert free["tier"] == TIER_TRAIN and free["description"] is None, free
    assert free_payload["type"] == "off_system", free_payload
    assert "hors systeme de niveaux" in free_payload["note"], free_payload

    # The deload note still rides on an ordinary training day.
    pc, pu = _fresh()
    set_level(pc, pu, "lower_body", 6)
    set_red_streak(pc, pu, "lower_body", 2)
    for lang, expected in (("fr", "SEMAINE DE DELOAD (3 rouges d'affilee)"),
                           ("en", "DELOAD WEEK (3 reds in a row)")):
        pc2, pu2 = _fresh()
        set_level(pc2, pu2, "lower_body", 6)
        set_red_streak(pc2, pu2, "lower_body", 2)
        plan = plan_day(
            pc2, pu2, "2026-10-06", _template(pc2, pu2, 1), RED, HEALTHY,
            language=lang,
        )
        assert plan["deload_triggered"] is True, plan
        assert expected in plan["description"], plan["description"]

    # plan_from_log gives back the very same day -- the dashboard and a
    # regenerated message must describe what the morning decided, never
    # re-run it (that would move levels and count red days again).
    pc, pu = _fresh()
    set_sick(pc, pu, D, 2)
    morning = plan_day(pc, pu, D, _template(pc, pu, 0), RED, HEALTHY)
    pc.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier, tier_reason) VALUES (?, "
        "'2026-10-05T06:00:00', ?, ?, ?, ?, 'm', ?, ?)",
        (pu, D, morning["status"], morning["session_type"],
         morning["level"], morning["tier"], morning["tier_reasons"][0]))
    pc.commit()
    entry = pc.execute("SELECT * FROM coach_log").fetchone()
    levels_before = {st: get_level(pc, pu, st) for st in SESSION_LABEL_FR}
    rebuilt = plan_from_log(pc, pu, D, _template(pc, pu, 0), entry)
    assert rebuilt["tier"] == TIER_REST, rebuilt
    assert rebuilt["description"] == morning["description"], rebuilt
    assert levels_before == {
        st: get_level(pc, pu, st) for st in SESSION_LABEL_FR
    }, "rebuilding a plan must change nothing"
    # A pre-tier row (NULL tier) reads as an ordinary training day.
    pc.execute("UPDATE coach_log SET tier = NULL, tier_reason = NULL")
    pc.commit()
    old_entry = pc.execute("SELECT * FROM coach_log").fetchone()
    legacy_plan = plan_from_log(pc, pu, D, _template(pc, pu, 0), old_entry)
    assert legacy_plan["tier"] == TIER_TRAIN, legacy_plan
    assert legacy_plan["description"].startswith("Niveau"), legacy_plan

    # --- Wider illness watch: supporting signals and the fast path ---
    watch_conn = db_module.connect(Path(tempfile.mkdtemp()) / "watch.db")
    db_module.init_db(watch_conn)
    wuid = db_module.create_user(watch_conn, "watcher", "password1234")
    watch_conn.executemany(
        "INSERT INTO resting_heart_rate VALUES (?, ?, ?, ?, 56)",
        [(f"wb{i}", wuid, f"2026-11-{i:02d}T06:00:00+00:00",
          f"2026-11-{i:02d}") for i in range(1, 15)],
    )
    # A waking respiration baseline of 14 brpm over five nights.
    watch_conn.executemany(
        "INSERT INTO garmin_respiration (user_id, local_date, "
        "avg_waking) VALUES (?, ?, 14.0)",
        [(wuid, f"2026-11-{i:02d}") for i in range(10, 15)],
    )
    watch_conn.commit()
    assert respiration_baseline(watch_conn, wuid, "2026-11-15") == 14.0
    assert respiration_baseline(watch_conn, wuid, "2026-11-12") is None  # 2

    def _day(day, hrv=None, battery=None, stress=None, breathing=None,
             rhr=None):
        if hrv:
            watch_conn.execute(
                "INSERT INTO garmin_hrv (user_id, local_date, status) "
                "VALUES (?, ?, ?)", (wuid, day, hrv))
        if battery is not None:
            watch_conn.execute(
                "INSERT INTO garmin_body_battery (user_id, local_date, "
                "highest) VALUES (?, ?, ?)", (wuid, day, battery))
        if stress is not None:
            watch_conn.execute(
                "INSERT INTO garmin_stress (user_id, local_date, "
                "avg_level) VALUES (?, ?, ?)", (wuid, day, stress))
        if breathing is not None:
            watch_conn.execute(
                "INSERT INTO garmin_respiration (user_id, local_date, "
                "avg_waking) VALUES (?, ?, ?)", (wuid, day, breathing))
        if rhr is not None:
            watch_conn.execute(
                "INSERT INTO resting_heart_rate VALUES (?, ?, ?, ?, ?)",
                (f"wr-{day}", wuid, f"{day}T06:00:00+00:00", day, rhr))
        watch_conn.commit()

    # Supporting signals alone -- a drained battery, high stress, fast
    # breathing, three days running -- are a hard week, not an illness.
    for day in ("2026-11-15", "2026-11-16", "2026-11-17"):
        _day(day, battery=20, stress=75, breathing=18.0)
    drained = illness_watch(watch_conn, wuid, "2026-11-17")
    assert drained == {
        "suspected": False, "distressed_days": 0, "signals": [],
    }, drained

    # Next to a core signal they count: HRV LOW + a battery that never
    # filled is a distressed day, and two of them suspect an illness.
    _day("2026-11-18", hrv="LOW", battery=25)
    _day("2026-11-19", hrv="LOW", battery=30)
    _day("2026-11-20")  # a clean day in the window
    pair = illness_watch(watch_conn, wuid, "2026-11-19")
    assert pair["suspected"] is True and pair["distressed_days"] == 2, pair
    assert "VFC basse" in pair["signals"], pair
    assert "batterie corporelle 25" in pair["signals"], pair

    # Fourteen-day respiration baseline filler for the later dates.
    watch_conn.executemany(
        "INSERT INTO garmin_respiration (user_id, local_date, "
        "avg_waking) VALUES (?, ?, 14.0)",
        [(wuid, f"2026-11-{i:02d}") for i in range(20, 27)],
    )
    watch_conn.commit()

    # ...and a resting-HR baseline near the fast-path date (14-day
    # window), since rhr_baseline needs three readings inside it.
    watch_conn.executemany(
        "INSERT INTO resting_heart_rate VALUES (?, ?, ?, ?, 56)",
        [(f"wf{n}", wuid, f"{d}T06:00:00+00:00", d) for n, d in enumerate(
            [f"2026-11-{i:02d}" for i in range(21, 31)]
            + [f"2026-12-{i:02d}" for i in range(1, 5)])],
    )
    watch_conn.commit()

    # Stress bounds: 50 is still Garmin's "low" band, 51 is not.
    _day("2026-11-24", hrv="LOW", stress=50)
    assert illness_watch(watch_conn, wuid, "2026-11-24")["distressed_days"] == 0
    watch_conn.execute(
        "UPDATE garmin_stress SET avg_level = 51 WHERE local_date = "
        "'2026-11-24'")
    watch_conn.commit()
    assert illness_watch(watch_conn, wuid, "2026-11-24")["distressed_days"] == 1

    # Respiration only counts when it clears the personal baseline by
    # the threshold -- checked well on both sides of it, computed
    # rather than hard-coded so float rounding cannot make it flaky.
    base = respiration_baseline(watch_conn, wuid, "2026-11-27")
    assert base is not None
    _day("2026-11-27", hrv="LOW", breathing=base + RESPIRATION_RISE_BRPM - 0.5)
    assert illness_watch(watch_conn, wuid, "2026-11-27")["distressed_days"] == 0
    watch_conn.execute(
        "UPDATE garmin_respiration SET avg_waking = ? WHERE local_date = "
        "'2026-11-27'", (base + RESPIRATION_RISE_BRPM + 0.5,))
    watch_conn.commit()
    risen = illness_watch(watch_conn, wuid, "2026-11-27")
    assert risen["distressed_days"] == 1, risen

    # The fast path: three signals on the morning itself, one of them
    # core, acts at once -- no second day needed. Two signals on a
    # single morning still wait for confirmation.
    _day("2026-11-30", hrv="LOW", battery=22)
    waiting = illness_watch(watch_conn, wuid, "2026-11-30")
    assert waiting["suspected"] is False, waiting
    assert waiting["distressed_days"] == 1, waiting
    _day("2026-12-05", hrv="LOW", battery=22, rhr=66)
    fast = illness_watch(watch_conn, wuid, "2026-12-05")
    assert fast["suspected"] is True, fast
    assert fast["distressed_days"] == 1, fast  # one day, but enough
    assert "FC repos +10 vs base" in fast["signals"], fast
    # Three SUPPORTING signals and no core one never take the fast path.
    _day("2026-12-10", battery=20, stress=80, breathing=base + 4)
    assert illness_watch(watch_conn, wuid, "2026-12-10")["suspected"] is False

    # --- Tiers: rest and recovery sit below the level floor ---------
    tier_conn = db_module.connect(Path(tempfile.mkdtemp()) / "tiers.db")
    db_module.init_db(tier_conn)
    tuid = db_module.create_user(tier_conn, "tiers", "password1234")

    def _log(day, status, tier=None, created=None):
        tier_conn.execute(
            "INSERT INTO coach_log (user_id, created_at, local_date, "
            "status, session_type, level, message, tier) VALUES "
            "(?, ?, ?, ?, 'treadmill', 3, 'm', ?)",
            (tuid, created or f"{day}T06:00:00+00:00", day, status, tier),
        )
        tier_conn.commit()

    TODAY = "2026-10-02"
    no_illness = {"suspected": False, "distressed_days": 0, "signals": []}

    # The reported failure: nothing changes once the level is at its
    # floor. Red at level 0 must now become a recovery walk...
    floor = tier_after_guardrail("red", 0, 0)
    assert floor["tier"] == TIER_RECOVERY, floor
    assert floor["kind"] == RECOVERY_ACTIVE, floor
    assert "niveau deja au minimum" in floor["reasons"][0], floor
    # ...a red day with room left to lighten keeps the normal flow...
    assert tier_after_guardrail("red", 3, 0) is None
    # ...and one active recovery already this week -> train at the floor.
    assert tier_after_guardrail("red", 0, 1) is None
    assert tier_after_guardrail("yellow", 0, 0) is None  # not red
    assert tier_after_guardrail(None, None, 0) is None  # off-system day

    # consecutive_red_days: per day across all types, a gap ends the
    # run, and the latest row for a date wins.
    assert consecutive_red_days(tier_conn, tuid, TODAY) == 0
    _log("2026-10-01", "red")
    _log("2026-09-30", "red")
    _log("2026-09-29", "yellow")
    _log("2026-09-28", "red")
    assert consecutive_red_days(tier_conn, tuid, TODAY) == 2
    _log("2026-10-01", "green", created="2026-10-01T09:00:00+00:00")
    assert consecutive_red_days(tier_conn, tuid, TODAY) == 0  # re-logged
    tier_conn.execute("DELETE FROM coach_log WHERE user_id = ?", (tuid,))
    _log("2026-10-01", "red")
    _log("2026-09-29", "red")  # 09-30 missing: the run stops at one
    assert consecutive_red_days(tier_conn, tuid, TODAY) == 1
    tier_conn.execute("DELETE FROM coach_log WHERE user_id = ?", (tuid,))
    tier_conn.commit()

    # Nothing wrong: the normal level-based flow carries on.
    assert previous_tier(tier_conn, tuid, TODAY) == TIER_TRAIN
    assert tier_before_guardrail(tier_conn, tuid, TODAY, no_illness) is None

    # A declared illness wins, through the last day it covers.
    assert set_sick(tier_conn, tuid, TODAY, 3) == "2026-10-04"
    for day, sick in (("2026-10-02", True), ("2026-10-04", True),
                      ("2026-10-05", False)):
        assert is_self_reported_sick(tier_conn, tuid, day) is sick, day
    declared = tier_before_guardrail(tier_conn, tuid, TODAY, no_illness)
    assert declared["tier"] == TIER_REST, declared
    assert "2026-10-04" in declared["reasons"][0], declared
    # Past its date it no longer applies, and a bad value is ignored
    # rather than crashing the morning run.
    assert tier_before_guardrail(
        tier_conn, tuid, "2026-10-05", no_illness,
    ) is None
    db_module.set_setting(tier_conn, tuid, "sick_until", "tomorrow-ish")
    assert sick_until(tier_conn, tuid) is None
    assert tier_before_guardrail(tier_conn, tuid, TODAY, no_illness) is None
    assert set_sick(tier_conn, tuid, TODAY, 0) is None  # cleared
    assert sick_until(tier_conn, tuid) is None

    # The sensors' own reading of an illness rests the day too, and
    # says why.
    watched = {
        "suspected": True, "distressed_days": 2,
        "signals": ["VFC basse", "FC repos +9 vs base", "batterie 31"],
    }
    by_signals = tier_before_guardrail(tier_conn, tuid, TODAY, watched)
    assert by_signals["tier"] == TIER_REST, by_signals
    assert "VFC basse" in by_signals["reasons"][0], by_signals

    # The first day after a rest is a walk, not the full session again.
    _log("2026-10-01", "red", tier=TIER_REST)
    assert previous_tier(tier_conn, tuid, TODAY) == TIER_REST
    back = tier_before_guardrail(tier_conn, tuid, TODAY, no_illness)
    assert back["tier"] == TIER_RECOVERY, back
    # ...and after that walk, training resumes (illness already cut
    # every level by apply_illness_deload).
    tier_conn.execute("UPDATE coach_log SET tier = 'recovery'")
    tier_conn.commit()
    assert tier_before_guardrail(tier_conn, tuid, TODAY, no_illness) is None

    # Descriptions name the session replaced and the reason.
    rest_text = describe_tier_fr(
        TIER_REST, "Tapis - marche rapide inclinee", ["malade"],
    )
    assert rest_text.startswith("REPOS") and "Tapis" in rest_text, rest_text
    walk_text = describe_tier_fr(
        TIER_RECOVERY, "Muscu bas du corps", ["2e jour rouge de suite"],
        RECOVERY_VALUES,
    )
    assert "4.5 km/h" in walk_text and "inclinaison 0%" in walk_text, walk_text
    assert "Muscu bas du corps" in walk_text, walk_text

    # apply_illness_deload opens a lighter week for every type at once...
    for session_type in SESSION_LABEL_FR:
        set_level(conn, uid, session_type, 6)
    illness_cut = apply_illness_deload(conn, uid, "2026-07-21")
    assert set(illness_cut) == set(SESSION_LABEL_FR), illness_cut
    for session_type in SESSION_LABEL_FR:
        assert get_level(conn, uid, session_type) == 6, session_type  # kept
        assert illness_cut[session_type]["trigger"] == "illness"
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM deload_events WHERE user_id = ? AND "
        "trigger = 'illness'", (uid,),
    ).fetchone()["n"] == len(SESSION_LABEL_FR)

    # ...and is idempotent: calling it again the next morning, still
    # inside the same 7-day window, opens nothing new.
    again_cut = apply_illness_deload(conn, uid, "2026-07-22")
    assert again_cut == {}, again_cut
    for session_type in SESSION_LABEL_FR:
        assert get_level(conn, uid, session_type) == 6, session_type
        assert get_deload_until(conn, uid, session_type) == "2026-07-28"
    # Still ill at the end of it: a few lighter days are always ahead.
    apply_illness_deload(conn, uid, "2026-07-27")
    assert get_deload_until(conn, uid, "treadmill") == "2026-07-30"

    # A type that had ALREADY deloaded for its own red streak, before
    # illness_watch ever fired, keeps its own window.
    set_level(conn, uid, "treadmill", 6)
    set_deload_until(conn, uid, "treadmill", "2026-08-01")
    partial_cut = apply_illness_deload(conn, uid, "2026-07-25")
    assert "treadmill" not in partial_cut, partial_cut
    assert get_level(conn, uid, "treadmill") == 6  # untouched

    # Deload guardrail: a red day is lighter, 3 in a row open a lighter
    # week; the level never moves for it.
    set_level(conn, uid, "lower_body", 6)
    d0, d1, d2 = "2026-08-01", "2026-08-03", "2026-08-05"
    for day in (d0, d1):
        assert apply_deload_guardrail(
            conn, uid, "lower_body", "red", day, step=1) == {
                "level": 6, "in_deload": False, "deload_triggered": False,
                "light": True}
    r3 = apply_deload_guardrail(conn, uid, "lower_body", "red", d2)
    assert r3["deload_triggered"] is True and r3["light"] is True
    assert r3["level"] == 6
    assert r3["trigger"] == "red_streak"
    assert get_red_streak(conn, uid, "lower_body") == 0
    deload_until = get_deload_until(conn, uid, "lower_body")
    assert deload_until == (
        dt.date.fromisoformat(d2) + dt.timedelta(days=DELOAD_DAYS)
    ).isoformat()
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM deload_events WHERE user_id = ? AND "
        "session_type = 'lower_body' AND trigger = 'red_streak'", (uid,),
    ).fetchone()["n"] == 1

    # A step earned mid-window waits for its end.
    held = apply_deload_guardrail(
        conn, uid, "lower_body", "green", (
            dt.date.fromisoformat(d2) + dt.timedelta(days=2)
        ).isoformat(), step=1,
    )
    assert held == {"level": 6, "in_deload": True, "deload_triggered": False,
                    "light": True}

    # Once the window passes, normal adjustment resumes.
    after = apply_deload_guardrail(
        conn, uid, "lower_body", "green", deload_until,
    )
    resumed_date = (
        dt.date.fromisoformat(deload_until) + dt.timedelta(days=1)
    ).isoformat()
    after2 = apply_deload_guardrail(
        conn, uid, "lower_body", "green", resumed_date, step=1,
    )
    assert after2["in_deload"] is False
    assert after2["level"] == after["level"] + 1
    assert get_deload_until(conn, uid, "lower_body") is None

    # TSB-triggered deload: fires on a SINGLE critical reading, no
    # streak needed, even on a non-red (yellow) day.
    set_level(conn, uid, "calisthenics", 6)
    tsb_day = "2026-09-01"
    no_trigger = apply_deload_guardrail(
        conn, uid, "calisthenics", "yellow", tsb_day, tsb=-5.0,
    )
    assert no_trigger["deload_triggered"] is False  # above threshold
    tsb_r = apply_deload_guardrail(
        conn, uid, "calisthenics", "yellow", tsb_day,
        tsb=TSB_DELOAD_THRESHOLD - 1,
    )
    assert tsb_r["deload_triggered"] is True
    assert tsb_r["trigger"] == "tsb"
    assert tsb_r["level"] == 6
    assert conn.execute(
        "SELECT trigger FROM deload_events WHERE user_id = ? AND "
        "session_type = 'calisthenics' AND triggered_at = ?",
        (uid, tsb_day),
    ).fetchone()["trigger"] == "tsb"
    # Already in deload -> a second critical reading opens nothing more.
    again = apply_deload_guardrail(
        conn, uid, "calisthenics", "yellow",
        (dt.date.fromisoformat(tsb_day) + dt.timedelta(days=1)).isoformat(),
        tsb=TSB_DELOAD_THRESHOLD - 1,
    )
    assert again["deload_triggered"] is False
    assert again["level"] == 6

    # Rating: yesterday's unrated session is asked before today's, and
    # today's only once it can have happened.
    fb_dir = tempfile.mkdtemp()
    fb_conn = db_module.connect(Path(fb_dir) / "fb.db")
    db_module.init_db(fb_conn)
    fb = db_module.create_user(fb_conn, "fb", "pw-123456")
    for day, kind, tier in (("2026-10-12", "lower_body", "train"),
                            ("2026-10-13", "upper_body", "train"),
                            ("2026-10-11", "treadmill", "rest"),
                            ("2026-09-20", "treadmill", "train")):
        fb_conn.execute(
            "INSERT INTO coach_log (user_id, created_at, local_date, status, "
            "session_type, level, message, tier) VALUES (?, '', ?, 'green', "
            "?, 3, '', ?)", (fb, day, kind, tier),
        )
    fb_conn.commit()
    listed = rateable_sessions(fb_conn, fb, "2026-10-13")
    # Rest day and the 3-week-old session are not offered.
    assert [r["date"] for r in listed] == ["2026-10-13", "2026-10-12"], listed
    morning = dt.datetime(2026, 10, 13, 8, 0)  # a Tuesday
    assert pending_feedback(fb_conn, fb, "2026-10-13", morning)["date"] == "2026-10-12"
    fb_conn.execute(
        "INSERT INTO session_feedback VALUES (?, '2026-10-12', 'lower_body', "
        "'hard', '')", (fb,),
    )
    fb_conn.commit()
    assert rateable_sessions(fb_conn, fb, "2026-10-13")[1]["rating"] == "hard"
    # Yesterday rated; today's 20:00 slot (30 min) is not over at 08:00.
    assert pending_feedback(fb_conn, fb, "2026-10-13", morning) is None
    assert pending_feedback(
        fb_conn, fb, "2026-10-13", dt.datetime(2026, 10, 13, 20, 29),
    ) is None
    assert pending_feedback(
        fb_conn, fb, "2026-10-13", dt.datetime(2026, 10, 13, 20, 30),
    )["date"] == "2026-10-13"
    # A workout already recorded today: ask now.
    fb_conn.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date) VALUES ('w', ?, '', '', '2026-10-13')", (fb,),
    )
    fb_conn.commit()
    assert pending_feedback(fb_conn, fb, "2026-10-13", morning)["date"] == "2026-10-13"

    assert tier_event_title(TIER_TRAIN, "Kettlebell") is None
    assert tier_event_title(TIER_REST, "Kettlebell") == "Repos (Kettlebell annulé)"
    assert tier_event_title(
        TIER_RECOVERY, "Kettlebell", {"duration_min": 20},
    ) == "Marche de récupération 20 min (Kettlebell annulé)"

    # Kettlebell circuits alternate day by day: Friday and Saturday
    # never get the same one, and B works chest, arms and abs.
    friday = kettlebell_values(3, date="2026-10-16")
    saturday = kettlebell_values(3, date="2026-10-17")
    assert set(KETTLEBELL_CIRCUITS[kettlebell_circuit("2026-10-16")]) <= set(friday)
    assert kettlebell_circuit("2026-10-16") != kettlebell_circuit("2026-10-17")
    # Only one circuit, when the person keeps to it.
    assert {kettlebell_circuit(d, {"kettlebell_circuits": "A"})
            for d in ("2026-10-16", "2026-10-17")} == {"A"}
    only_a = kettlebell_values(5, date="2026-10-16",
                               equipment={"kettlebell_circuits": "A"})
    assert set(KETTLEBELL_CIRCUITS["A"]) <= set(only_a), only_a
    circuit_b = friday if "kb_floor_press_sec" in friday else saturday
    worked = {m for slot in KETTLEBELL_CIRCUITS["B"]
              for m, w in exercise_library.LADDERS[slot]["muscles"].items()
              if w >= 0.8}
    assert {"chest", "triceps", "biceps", "abs"} <= worked, worked
    # About the same work per session whichever the circuit.
    efforts = [v["tours"] * sum(v[k] for k in v if k.startswith("kb_"))
               for v in (friday, saturday)]
    assert max(efforts) <= 1.1 * min(efforts), efforts
    b_text = format_description_fr("kettlebell", 3, circuit_b, "green")
    assert "developpe couche au sol" in b_text and "rotation russe" in b_text, b_text

    # A session other than the plan: kettlebell done on a recovery day
    # is listed and rated as kettlebell, at the kettlebell level.
    set_level(fb_conn, fb, "kettlebell", 2)
    fb_conn.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, '', '2026-10-09', "
        "'red', 'kettlebell', 0, '', 'recovery')", (fb,),
    )
    fb_conn.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date, title) VALUES ('k9', ?, '2026-10-09T18:00:00+00:00', "
        "'2026-10-09T18:25:00+00:00', '2026-10-09', "
        "'Smart Coach - Kettlebell a la maison niveau 2')", (fb,),
    )
    fb_conn.commit()
    other = next(r for r in rateable_sessions(fb_conn, fb, "2026-10-13")
                 if r["date"] == "2026-10-09")
    assert other["session_type"] == "kettlebell" and other["level"] == 2, other
    assert other["planned_tier"] == "recovery", other
    # Declared upper body on the 12th instead of the planned lower body:
    # the lower-body gate sees that day as not done.
    import done_sessions
    done_sessions.declare(fb_conn, fb, "2026-10-12", "upper_body", today="2026-10-13")
    assert next(r for r in rateable_sessions(fb_conn, fb, "2026-10-13")
                if r["date"] == "2026-10-12")["session_type"] == "upper_body"
    fb_conn.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
        "local_date) VALUES ('u12', ?, '2026-10-12T18:00:00+00:00', "
        "'2026-10-12T18:25:00+00:00', '2026-10-12')", (fb,),
    )
    fb_conn.execute("DELETE FROM session_feedback WHERE user_id = ?", (fb,))
    fb_conn.commit()
    gate = progression_gate(fb_conn, fb, "lower_body", "2026-10-19")
    assert gate and "pas ete faite" in gate, gate
    done_sessions.declare(fb_conn, fb, "2026-10-12", "lower_body", today="2026-10-13")
    assert progression_gate(fb_conn, fb, "lower_body", "2026-10-19") is None

    # Steady progression: a level done twice without trouble goes up on
    # a yellow day; a "too easy" rating does it after one session.
    sp_conn = db_module.connect(Path(tempfile.mkdtemp()) / "steady.db")
    db_module.init_db(sp_conn)
    sp = db_module.create_user(sp_conn, "s", "pw-123456")
    set_level(sp_conn, sp, "kettlebell", 2)
    assert steady_progress(sp_conn, sp, "kettlebell", "2026-10-17", 2) is None
    for day in ("2026-10-10", "2026-10-11"):
        sp_conn.execute(
            "INSERT INTO coach_log (user_id, created_at, local_date, status, "
            "session_type, level, message, tier) VALUES (?, '', ?, 'yellow', "
            "'kettlebell', 2, '', 'train')", (sp, day),
        )
        sp_conn.execute(
            "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, "
            "local_date, title) VALUES (?, ?, ?, ?, ?, 'Musculation')",
            (f"s{day}", sp, f"{day}T18:00:00+00:00", f"{day}T18:25:00+00:00", day),
        )
    sp_conn.commit()
    assert steady_progress(sp_conn, sp, "kettlebell", "2026-10-17", 2), "two done"
    assert steady_progress(sp_conn, sp, "kettlebell", "2026-10-17", 3) is None
    assert "montera" in progress_hint(sp_conn, sp, "kettlebell", "2026-10-17", 2)
    # One of them "too hard": no.
    sp_conn.execute(
        "INSERT INTO session_feedback VALUES (?, '2026-10-11', 'kettlebell', "
        "'hard', '')", (sp,),
    )
    sp_conn.commit()
    assert steady_progress(sp_conn, sp, "kettlebell", "2026-10-17", 2) is None
    assert "trop facile" in progress_hint(sp_conn, sp, "kettlebell", "2026-10-17", 2)
    # Rated "too easy" last time: up right away.
    sp_conn.execute("UPDATE session_feedback SET rating = 'easy'")
    sp_conn.commit()
    assert "trop facile" in steady_progress(sp_conn, sp, "kettlebell", "2026-10-17", 2)
    # Through plan_day: a yellow morning still steps the level up.
    template = {"session_type": "kettlebell", "title": "Kettlebell",
                "start": "20:00", "duration_min": 30}
    yellow = {"sleep_score": 62, "training_readiness_score": 45,
              "hrv_status": "BALANCED"}
    plan = plan_day(sp_conn, sp, "2026-10-17", template, yellow,
                    {"suspected": False, "distressed_days": 0, "signals": []})
    assert plan["status"] == "yellow" and plan["level"] == 3, plan
    assert "trop facile" in plan["level_reason"] and "2 -> 3" in plan["level_reason"], plan

    # Heavier bell: suggested at the ceiling, levels brought down on a
    # heavier weight.
    hb = db_module.connect(Path(tempfile.mkdtemp()) / "bell.db")
    db_module.init_db(hb)
    hu = db_module.create_user(hb, "h", "pw-123456")
    sched = {str(k): dict(v) for k, v in schedule_for_user(hb, hu).items()}
    sched["4"].update(session_type="kettlebell", title="Kettlebell")
    db_module.set_setting(hb, hu, "schedule", json.dumps(sched))
    assert heavier_bell_hint(hb, hu) is None  # no kettlebell set
    db_module.set_setting(hb, hu, "kettlebell_kg", "12")
    set_level(hb, hu, "kettlebell", 6)
    assert heavier_bell_hint(hb, hu) is None
    set_level(hb, hu, "kettlebell", 9)
    hint = heavier_bell_hint(hb, hu)
    assert hint == {"current": 12.0, "next": 14.0,
                    "types": ["Kettlebell a la maison"]}, hint
    hb.execute("INSERT INTO session_feedback VALUES (?, '2026-10-16', "
               "'kettlebell', 'hard', '')", (hu,))
    hb.commit()
    assert heavier_bell_hint(hb, hu) is None  # still hard at the top
    assert [next_bell_kg(kg) for kg in (6, 8, 14, 16, 24)] == [8, 10, 16, 20, 32]
    assert lower_levels_for_heavier_bell(hb, hu, 12, 12) == {}
    assert lower_levels_for_heavier_bell(hb, hu, 16, 12) == {}
    changed = lower_levels_for_heavier_bell(hb, hu, 12, 16)
    assert changed["kettlebell"] == (9, 4), changed
    assert get_level(hb, hu, "kettlebell") == 4
    # Circuit A only, by default and with "A" in Settings: every
    # kettlebell day is A, the day B would have come included; "AB"
    # alternates again.
    days = ("2026-10-16", "2026-10-17")
    for setting in ("", "A"):
        db_module.set_setting(hb, hu, "kettlebell_circuits", setting)
        for day in days:
            only = user_session_values(hb, hu, "kettlebell", 5, day)
            assert "kb_deadlift_sec" in only and "kb_floor_press_sec" not in only
    db_module.set_setting(hb, hu, "kettlebell_circuits", "AB")
    assert any("kb_floor_press_sec" in user_session_values(
        hb, hu, "kettlebell", 5, day) for day in days)
    db_module.set_setting(hb, hu, "kettlebell_circuits", "A")
    # 6 -> 8 is the same third more: the same drop. 12 -> 14, about half.
    set_level(hb, hu, "kettlebell", 9)
    assert lower_levels_for_heavier_bell(hb, hu, 6, 8)["kettlebell"] == (9, 4)
    set_level(hb, hu, "kettlebell", 9)
    assert lower_levels_for_heavier_bell(hb, hu, 12, 14)["kettlebell"] == (9, 7)

    # The next step, in words: a treadmill level adds speed; the top
    # level says so instead.
    step_conn = db.connect(Path(tempfile.mkdtemp()) / "step.db")
    db.init_db(step_conn)
    step_uid = db.create_user(step_conn, "step", "password1234")
    step = next_step_fr(step_conn, step_uid, "treadmill", 3, "2026-11-17")
    assert step["changes"] == ["vitesse : 6,1 km/h → 6,3 km/h"], step
    assert "trop facile" in step["how"]
    assert next_step_fr(step_conn, step_uid, "treadmill", LEVEL_MAX)["at_max"]
    print("training.py: all checks passed")
