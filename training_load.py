#!/usr/bin/env python3
"""Fitness/Fatigue/Form (CTL/ATL/TSB), intervals.icu/TrainingPeaks-style.

Daily training stress has no power-meter data behind it, so load is
approximated per session: minutes weighted by smart_coach's own
prescribed level for that date (0-10, from ``coach_log``, level 0 ->
factor 1.0, level 10 -> 2.0), raised to rpe/5 when the session
carries a cleaned RPE -- so unplanned efforts (weekend rides) count
for what they actually cost. This is a deliberate proxy, not a
physiological measurement; it is internally consistent (harder
sessions count for more) which is what CTL/ATL/TSB need to be
directionally useful.

CTL (Fitness) is a 42-day exponentially-weighted moving average of
daily load, ATL (Fatigue) the same over 7 days, TSB (Form) = yesterday's
CTL minus yesterday's ATL -- the accumulated fitness-minus-fatigue
going into today, before today's own session lands.
"""

import datetime as dt
import math
import sqlite3

CTL_DAYS = 42
ATL_DAYS = 7
DEFAULT_WINDOW_DAYS = 180  # ample for the EWMA seed-zero bias to decay

_CTL_ALPHA = 1 - math.exp(-1 / CTL_DAYS)
_ATL_ALPHA = 1 - math.exp(-1 / ATL_DAYS)


def _daily_load(
    conn: sqlite3.Connection, user_id: int, local_date: str,
) -> float:
    """Training stress for one day, summed per session.

    Each session's minutes are weighted by the day's prescribed level
    (level 0 -> 1.0, level 10 -> 2.0). When the session carries a
    cleaned RPE, the weight is at least rpe/5 (RPE 5 -> 1.0, RPE 10
    -> 2.0), so an unplanned hard effort -- a long weekend ride, say
    -- counts for what it cost, not for the day's (absent or easy)
    prescription.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        local_date (str): ISO local date.

    Returns:
        float: Daily load (0 on rest days).
    """
    row = conn.execute(
        "SELECT level FROM coach_log WHERE user_id = ? AND local_date = ? "
        "ORDER BY created_at DESC LIMIT 1", (user_id, local_date),
    ).fetchone()
    level = row["level"] if row and row["level"] is not None else 0
    level_factor = 1 + level / 10

    rows = conn.execute(
        "SELECT start_utc, end_utc, rpe FROM exercise_sessions WHERE "
        "user_id = ? AND local_date = ?", (user_id, local_date),
    ).fetchall()
    load = 0.0
    for r in rows:
        minutes = (
            dt.datetime.fromisoformat(r["end_utc"])
            - dt.datetime.fromisoformat(r["start_utc"])
        ).total_seconds() / 60
        factor = level_factor
        if r["rpe"] is not None:
            factor = max(factor, r["rpe"] / 5)
        load += minutes * factor
    return load


def compute_training_load(
    conn: sqlite3.Connection, user_id: int, through_date: str,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> None:
    """Recompute and persist CTL/ATL/TSB for a trailing window.

    Recomputes from scratch every call (no incremental state) --
    cheap at one row/day, and avoids a migration story if the EWMA
    formula ever changes.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        through_date (str): ISO local date, last day to compute.
        window_days (int): Lookback length feeding the EWMA seed.
    """
    start = dt.date.fromisoformat(through_date) - dt.timedelta(
        days=window_days,
    )
    end_date = dt.date.fromisoformat(through_date)
    conn.execute(
        "DELETE FROM training_load WHERE user_id = ? AND local_date >= ?",
        (user_id, start.isoformat()),
    )

    ctl = atl = 0.0
    current = start
    rows = []
    while current <= end_date:
        iso = current.isoformat()
        tsb = ctl - atl
        load = _daily_load(conn, user_id, iso)
        ctl += (load - ctl) * _CTL_ALPHA
        atl += (load - atl) * _ATL_ALPHA
        rows.append((user_id, iso, load, ctl, atl, tsb))
        current += dt.timedelta(days=1)

    conn.executemany(
        "INSERT INTO training_load (user_id, local_date, daily_load, "
        "ctl, atl, tsb) VALUES (?, ?, ?, ?, ?, ?)", rows,
    )
    conn.commit()


def training_load_history(
    conn: sqlite3.Connection, user_id: int, days: int = 90,
) -> list[dict]:
    """Chart-ready CTL/ATL/TSB series for the last ``days`` days.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        days (int): Lookback length.

    Returns:
        list[dict]: Oldest-first rows with ``local_date``,
        ``daily_load``, ``ctl``, ``atl``, ``tsb``.
    """
    rows = conn.execute(
        "SELECT local_date, daily_load, ctl, atl, tsb FROM training_load "
        "WHERE user_id = ? ORDER BY local_date DESC LIMIT ?",
        (user_id, days),
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


def latest_training_load(
    conn: sqlite3.Connection, user_id: int,
) -> dict | None:
    """Most recent CTL/ATL/TSB snapshot, or ``None`` if none computed.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.

    Returns:
        dict | None: ``local_date``, ``ctl``, ``atl``, ``tsb``.
    """
    row = conn.execute(
        "SELECT local_date, daily_load, ctl, atl, tsb FROM training_load "
        "WHERE user_id = ? ORDER BY local_date DESC LIMIT 1", (user_id,),
    ).fetchone()
    return dict(row) if row else None


def simulate_tomorrow_tsb(
    conn: sqlite3.Connection,
    user_id: int,
    duration_min: int = 30,
    levels=range(0, 11),
    today: str | None = None,
) -> dict:
    """Preview tomorrow morning's CTL/ATL/TSB for rest vs training at each level.

    Uses the latest row strictly before ``today`` (when given) as the start-of-day
    EWMA baseline so previewing tonight's session stays deterministic.
    """
    if today:
        base = conn.execute(
            "SELECT local_date, ctl, atl, tsb FROM training_load "
            "WHERE user_id = ? AND local_date < ? ORDER BY local_date DESC LIMIT 1",
            (user_id, today),
        ).fetchone()
    else:
        base = None
    if base is None:
        base = latest_training_load(conn, user_id)
    ctl0 = float(base["ctl"]) if base and base["ctl"] is not None else 0.0
    atl0 = float(base["atl"]) if base and base["atl"] is not None else 0.0

    def _after(load: float) -> tuple[float, float, float]:
        c = ctl0 + (load - ctl0) * _CTL_ALPHA
        a = atl0 + (load - atl0) * _ATL_ALPHA
        return round(c, 1), round(a, 1), round(c - a, 1)

    _, _, rest_tsb = _after(0.0)
    by_level: dict[int, dict] = {}
    mins = max(10, int(duration_min or 30))
    for lv in levels:
        load = round(mins * (1.0 + lv / 10.0), 1)
        c, a, tsb = _after(load)
        by_level[int(lv)] = {
            "load": load,
            "ctl": c,
            "atl": a,
            "tsb": tsb,
            "delta": round(tsb - rest_tsb, 1),
        }
    return {
        "has_data": base is not None,
        "rest_tsb": rest_tsb,
        "by_level": by_level,
    }


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    import db as db_module

    tmp = Path(tempfile.mkdtemp()) / "smart_coach.db"
    conn = db_module.connect(tmp)
    db_module.init_db(conn)
    uid = db_module.create_user(conn, "test", "password1234")
    other_uid = db_module.create_user(conn, "other", "password1234")

    # 10 days of steady 30-minute level-5 sessions -> load should ramp
    # CTL/ATL up from zero, ATL faster than CTL (short vs long EWMA).
    for i in range(10):
        d = (dt.date(2026, 1, 1) + dt.timedelta(days=i)).isoformat()
        conn.execute(
            "INSERT INTO coach_log (user_id, created_at, local_date, "
            "status, session_type, level, message) VALUES "
            "(?, ?, ?, 'green', 'treadmill', 5, 'x')",
            (uid, f"{d}T08:00:00+00:00", d),
        )
        conn.execute(
            "INSERT INTO exercise_sessions (uuid, user_id, start_utc, "
            "end_utc, local_date, exercise_type, title, notes, rpe) "
            "VALUES (?, ?, ?, ?, ?, 1, 't', NULL, NULL)",
            (
                f"ex{i}", uid, f"{d}T08:00:00+00:00",
                f"{d}T08:30:00+00:00", d,
            ),
        )
    conn.commit()

    compute_training_load(conn, uid, "2026-01-10", window_days=30)
    history = training_load_history(conn, uid, days=31)
    assert len(history) == 31  # window_days + through_date, inclusive
    assert history[0]["ctl"] == 0.0  # first day, EWMA hasn't moved yet
    last = history[-1]
    assert last["local_date"] == "2026-01-10"
    # 30min * (1 + 5/10) = 45 load/day once sessions start
    assert abs(last["daily_load"] - 45.0) < 0.01
    assert last["atl"] > last["ctl"] > 0  # short EWMA reacts faster
    assert last["tsb"] < 0  # accumulating fatigue faster than fitness

    latest = latest_training_load(conn, uid)
    assert latest["local_date"] == "2026-01-10"

    # An unplanned hard effort (no coach_log level, RPE 9) counts at
    # rpe/5 = 1.8, not at the day's absent prescription (1.0).
    d = "2026-01-11"
    conn.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, "
        "end_utc, local_date, exercise_type, title, notes, rpe) "
        "VALUES ('ride', ?, ?, ?, ?, 8, 'ride', NULL, 9.0)",
        (uid, f"{d}T09:00:00+00:00", f"{d}T10:00:00+00:00", d),
    )
    conn.commit()
    compute_training_load(conn, uid, d, window_days=30)
    ride_day = latest_training_load(conn, uid)
    assert abs(ride_day["daily_load"] - 60 * 1.8) < 0.01, ride_day

    # Isolation: other_uid has no sessions/coach_log at all.
    compute_training_load(conn, other_uid, "2026-01-10", window_days=30)
    other_history = training_load_history(conn, other_uid, days=31)
    assert all(r["daily_load"] == 0.0 for r in other_history)
    assert other_history[-1]["ctl"] == 0.0
    assert latest_training_load(conn, other_uid)["ctl"] == 0.0

    print("training_load.py: all checks passed")
