#!/usr/bin/env python3
"""The week as it is really lived: the day that keeps being skipped, and
a short version for the evenings without the time.

A plan followed on paper only is no plan. When the same weekday's session
is missed more often than not over two months, the coach says so and
offers two ways out -- another day, or that evening's session in about
fifteen minutes -- and the person decides: nothing moves by itself, and
"garder" silences it for four weeks.

The short version keeps the moves and their difficulty and takes tours
away: a session done small beats one not done. It holds the level, up or
down (``training.progression_gate``): half the work says nothing about
being ready for more.
"""

import datetime as dt
import json
import sqlite3
from typing import Optional

import db

WINDOW_WEEKS = 8
MIN_PLANNED = 4
MIN_MISSED = 3
MISSED_SHARE = 0.6
KEEP_DAYS = 28
KEEP_KEY = "habit_kept"
SHORT_MIN = 15
DAYS_FR = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")


# --- The short version ---

def is_short(conn: sqlite3.Connection, user_id: int, date: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM short_days WHERE user_id = ? AND local_date = ?",
        (user_id, date)).fetchone() is not None


def set_short(conn: sqlite3.Connection, user_id: int, date: str, on: bool) -> None:
    if on:
        conn.execute("INSERT OR IGNORE INTO short_days (user_id, local_date) "
                     "VALUES (?, ?)", (user_id, date))
    else:
        conn.execute("DELETE FROM short_days WHERE user_id = ? AND local_date = ?",
                     (user_id, date))
    conn.commit()


def shorten(values: dict) -> dict:
    """``values`` in about ``SHORT_MIN`` minutes: fewer tours of the same
    moves, or a shorter walk. The same dict when it is short already."""
    minutes = values.get("duration_min") or 0
    if minutes <= SHORT_MIN:
        return values
    if "speed_kmh" in values:
        return {**values, "duration_min": SHORT_MIN}
    rounds = values.get("rounds") or 1
    if rounds < 2:
        return values
    per_round = minutes / rounds
    fewer = max(1, min(rounds - 1, round(SHORT_MIN / per_round)))
    out = {k: v for k, v in values.items() if k != "finisher"}
    out.update(rounds=fewer, duration_min=max(1, round(per_round * fewer)))
    if "tours" in out:
        out["tours"] = fewer
    return out


# --- The day that keeps being skipped ---

def _missed(conn, user_id: int, date: str) -> bool:
    import done_sessions

    known = done_sessions.done_on(conn, user_id, date)
    # A ride in its place is not a skipped evening.
    return known is None or known["session_type"] == done_sessions.NOTHING


def weekday_record(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> dict[int, dict]:
    """``{weekday: {planned, missed}}`` of the training sessions planned
    in the ``WINDOW_WEEKS`` weeks before ``date``, trips left out."""
    import life_modes

    start = (dt.date.fromisoformat(date) - dt.timedelta(weeks=WINDOW_WEEKS)).isoformat()
    out: dict[int, dict] = {}
    for row in conn.execute(
        "SELECT c.local_date FROM coach_log c WHERE c.user_id = ? AND "
        "c.local_date >= ? AND c.local_date < ? AND c.session_type IS NOT NULL "
        "AND COALESCE(c.tier, 'train') = 'train' AND c.id = (SELECT MAX(id) "
        "FROM coach_log WHERE user_id = c.user_id AND local_date = c.local_date)",
        (user_id, start, date),
    ).fetchall():
        day = row["local_date"]
        if life_modes.active_travel(conn, user_id, day):
            continue
        entry = out.setdefault(dt.date.fromisoformat(day).weekday(),
                               {"planned": 0, "missed": 0})
        entry["planned"] += 1
        entry["missed"] += _missed(conn, user_id, day)
    return out


def _kept(conn, user_id: int) -> dict:
    try:
        kept = json.loads(db.get_setting(conn, user_id, KEEP_KEY) or "{}")
    except ValueError:
        return {}
    return kept if isinstance(kept, dict) else {}


def keep(conn: sqlite3.Connection, user_id: int, weekday: int, date: str) -> None:
    """Leave the day as it is: not mentioned again for ``KEEP_DAYS``."""
    if weekday not in range(7):
        return
    db.set_setting(conn, user_id, KEEP_KEY, json.dumps(
        {**_kept(conn, user_id), str(weekday): date}))
    conn.commit()


def skipped_day(
    conn: sqlite3.Connection, user_id: int, date: str,
    weekday: Optional[int] = None,
) -> Optional[dict]:
    """The planned weekday missed most of the time, or None.

    Only for someone whose sessions are known at all: when none was
    recorded or declared, "missed" would only mean "not recorded".

    Parameters:
        weekday (int | None): Look at this one only (Monday = 0).

    Returns:
        dict | None: ``weekday``, ``day`` (French), ``session_type``,
        ``label``, ``planned``, ``missed`` and ``to``: the free day it
        could move to (``{weekday, day, title}``) or None.
    """
    import training

    record = weekday_record(conn, user_id, date)
    if not any(r["missed"] < r["planned"] for r in record.values()):
        return None
    schedule = training.schedule_for_user(conn, user_id)
    kept = _kept(conn, user_id)
    found = []
    for day, count in record.items():
        if weekday is not None and day != weekday:
            continue
        kind = schedule[day].get("session_type")
        since = kept.get(str(day))
        if (not kind or count["planned"] < MIN_PLANNED or count["missed"] < MIN_MISSED
                or count["missed"] < MISSED_SHARE * count["planned"]
                or since and (dt.date.fromisoformat(date)
                              - dt.date.fromisoformat(since)).days < KEEP_DAYS):
            continue
        found.append((count["missed"] / count["planned"], count["missed"], day))
    if not found:
        return None
    _, missed, day = max(found)
    kind = schedule[day]["session_type"]
    return {"weekday": day, "day": DAYS_FR[day], "session_type": kind,
            "label": training.SESSION_LABEL_FR.get(kind, kind),
            "planned": record[day]["planned"], "missed": missed,
            "to": _free_day(schedule, day)}


def _free_day(schedule: dict, day: int) -> Optional[dict]:
    """The nearest day without a session (after it first), never next to
    the same type of session."""
    import training

    kind = schedule[day]["session_type"]
    for step in (1, -1, 2, -2, 3, -3):
        other = (day + step) % 7
        if schedule[other].get("session_type"):
            continue
        around = {schedule[(other + n) % 7].get("session_type")
                  for n in (1, -1) if (other + n) % 7 != day}
        if kind in around:
            continue
        title = schedule[other].get("title") or ""
        busy = title if title and title not in training.SESSION_LABEL_FR.values() \
            and title.lower() != "repos" else ""
        return {"weekday": other, "day": DAYS_FR[other], "title": busy}
    return None


def move_day(
    conn: sqlite3.Connection, user_id: int, source: int, target: int,
) -> bool:
    """Put the session of weekday ``source`` on the free ``target``, for
    every week. False when the plan does not allow it (any more)."""
    import training

    if source not in range(7) or target not in range(7) or source == target:
        return False
    schedule = training.schedule_for_user(conn, user_id)
    if not schedule[source].get("session_type") or schedule[target].get("session_type"):
        return False
    session = schedule[source]
    schedule[target] = {**schedule[target], **session}
    schedule[source] = {**session, "session_type": None, "title": "Repos"}
    db.set_setting(conn, user_id, "schedule",
                   json.dumps({str(k): v for k, v in schedule.items()}))
    conn.commit()
    return True


def for_morning(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> Optional[dict]:
    """The habit to mention this morning: only when today is that day."""
    found = skipped_day(conn, user_id, date, dt.date.fromisoformat(date).weekday())
    if not found:
        return None
    text = (f"Le {found['day']}, la séance saute souvent ({found['missed']} fois sur "
            f"{found['planned']}). Si la soirée est courte, la version de {SHORT_MIN} "
            "minutes suffit")
    text += (f", ou déplace-la au {found['to']['day']} : les deux sont sur l'accueil."
             if found["to"] else " : elle est sur l'accueil.")
    return {"day": found["day"], "missed": found["missed"],
            "planned": found["planned"], "text": text}


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    import done_sessions
    import training

    conn = db.connect(Path(tempfile.mkdtemp()) / "habits.db")
    db.init_db(conn)
    uid = db.create_user(conn, "h", "pw-123456")
    today = dt.date(2026, 12, 24)  # a Thursday
    schedule = training.schedule_for_user(conn, uid)
    schedule[4] = {**schedule[4], "session_type": None, "title": "Repos"}
    db.set_setting(conn, uid, "schedule", json.dumps({str(k): v for k, v in schedule.items()}))

    def log(day, kind, done):
        d = day.isoformat()
        conn.execute("INSERT INTO coach_log (user_id, created_at, local_date, status, "
                     "session_type, level, message, tier) VALUES (?, 'x', ?, 'green', "
                     "?, 3, 'm', 'train')", (uid, d, kind))
        if done:
            conn.execute("INSERT INTO session_done (user_id, local_date, session_type, "
                         "created_at) VALUES (?, ?, ?, 'x')", (uid, d, kind))

    # Thursdays skipped 5 times out of 7, Mondays done.
    for week in range(1, 8):
        log(today - dt.timedelta(weeks=week), "upper_body", week > 5)
    now = today.isoformat()
    conn.commit()
    assert skipped_day(conn, uid, now)["missed"] == 5
    for week in range(1, 8):
        log(today - dt.timedelta(weeks=week, days=3), "treadmill", True)
    conn.commit()
    found = skipped_day(conn, uid, now)
    assert (found["day"], found["planned"], found["to"]["day"]) == ("jeudi", 7, "vendredi"), found
    said = for_morning(conn, uid, now)
    assert "5 fois sur 7" in said["text"] and "vendredi" in said["text"], said
    assert for_morning(conn, uid, "2026-12-21") is None  # a Monday
    # Kept as it is: silent for four weeks.
    keep(conn, uid, 3, now)
    assert skipped_day(conn, uid, now) is None
    db.set_setting(conn, uid, KEEP_KEY, "{bad")
    assert skipped_day(conn, uid, now) is not None
    # Moved for good; a second click changes nothing.
    assert move_day(conn, uid, 3, 4) and not move_day(conn, uid, 3, 4)
    plan = training.schedule_for_user(conn, uid)
    assert plan[3]["session_type"] is None and plan[4]["session_type"] == "upper_body", plan
    assert skipped_day(conn, uid, now) is None
    # Someone who records nothing at all is not told they skip.
    conn.execute("DELETE FROM session_done")
    db.set_setting(conn, uid, "schedule", json.dumps({str(k): v for k, v in schedule.items()}))
    conn.commit()
    assert skipped_day(conn, uid, now) is None

    # The short version: same moves, fewer tours, shorter walk, one day only.
    full = training.user_session_values(conn, uid, "lower_body", 5, now)
    set_short(conn, uid, now, True)
    small = training.user_session_values(conn, uid, "lower_body", 5, now)
    assert small["rounds"] < full["rounds"] and small["squats"] == full["squats"], small
    assert 12 <= small["duration_min"] <= 20, small
    walk = training.user_session_values(conn, uid, "treadmill", 5, now)
    assert walk["duration_min"] == SHORT_MIN and walk["incline_pct"] > 0, walk
    assert training.user_session_values(conn, uid, "lower_body", 5, "2026-12-25")["rounds"] == full["rounds"]
    # Done short: the level holds, even called too easy.
    log(today, "lower_body", True)
    conn.execute("INSERT INTO session_feedback (user_id, local_date, session_type, rating, "
                 "created_at) VALUES (?, ?, 'lower_body', 'easy', 'x')", (uid, now))
    conn.commit()
    assert "courte" in training.progression_gate(conn, uid, "lower_body", "2026-12-26")
    assert training.steady_progress(conn, uid, "lower_body", "2026-12-26", 3) is None
    set_short(conn, uid, now, False)
    assert training.steady_progress(conn, uid, "lower_body", "2026-12-26", 3)
    print("habits.py: all checks passed")
