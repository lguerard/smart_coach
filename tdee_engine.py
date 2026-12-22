#!/usr/bin/env python3
"""Self-Calibrating Adaptive Metabolism (True TDEE Engine).

The real personal expenditure (kcal/day) comes from progress.observed_tdee
-- logged intake against the weight's trend, with its margin -- behind a
data-quality guardrail (confidence < 75%, or a margin too wide, locks
adjustments: no deficit is changed on sparse logs or weigh-ins). The scale
smoothed by an exponentially weighted average (EWMA) is drawn next to it.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Optional

import db
import progress

CONFIDENCE_LOCK_THRESHOLD = 75
NEAT_BASELINE_STEPS = 7500
NEAT_KCAL_PER_STEP = 0.04


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _log_adapt(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    trigger: str,
    effects: str,
    undo_kind: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO adaptation_log (user_id, created_at, local_date, "
        "trigger_label, effects, undo_kind) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, _now_iso(), date, trigger, effects, undo_kind),
    )


def ewma_weight_series(
    conn: sqlite3.Connection,
    user_id: int,
    end_date: str,
    days: int = 30,
    alpha: float = 0.15,
) -> list[dict]:
    """Return 30-day smoothed weight series with raw scale readings."""
    end_d = dt.date.fromisoformat(end_date)
    start_view = end_d - dt.timedelta(days=days - 1)
    seed_start = start_view - dt.timedelta(days=21)

    rows = conn.execute(
        "SELECT local_date, AVG(kg) AS kg FROM weight "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? "
        "GROUP BY local_date ORDER BY local_date ASC",
        (user_id, seed_start.isoformat(), end_d.isoformat()),
    ).fetchall()
    if not rows:
        return []

    raw_by_day = {r["local_date"]: float(r["kg"]) for r in rows if r["kg"] is not None}
    first_day = min(raw_by_day)
    cursor = min(seed_start, dt.date.fromisoformat(first_day))

    ewma: Optional[float] = None
    out: list[dict] = []
    while cursor <= end_d:
        iso = cursor.isoformat()
        raw = raw_by_day.get(iso)
        if raw is not None:
            ewma = raw if ewma is None else alpha * raw + (1.0 - alpha) * ewma
        if cursor >= start_view and ewma is not None:
            out.append({
                "date": iso,
                "label": f"{iso[8:10]}/{iso[5:7]}",
                "raw_kg": round(raw, 2) if raw is not None else None,
                "ewma_kg": round(ewma, 2),
            })
        cursor += dt.timedelta(days=1)
    return out


def compute_tdee(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    """Compute EWMA weight trend, sensor gap, confidence %, and NEAT delta."""
    end_d = dt.date.fromisoformat(date)
    start_30 = (end_d - dt.timedelta(days=30)).isoformat()
    yesterday = (end_d - dt.timedelta(days=1)).isoformat()
    start_14 = (end_d - dt.timedelta(days=14)).isoformat()

    ewma_pts = ewma_weight_series(conn, user_id, date, days=30)
    weigh_days_30d = conn.execute(
        "SELECT COUNT(DISTINCT local_date) AS n FROM weight "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ?",
        (user_id, start_30, date),
    ).fetchone()["n"]

    food_days_30d = conn.execute(
        "SELECT COUNT(*) AS n FROM ("
        "  SELECT local_date FROM nutrition WHERE user_id = ? "
        "  AND local_date BETWEEN ? AND ? GROUP BY local_date "
        "  HAVING SUM(calories) >= 800"
        ")",
        (user_id, start_30, date),
    ).fetchone()["n"]

    conf_w = min(1.0, weigh_days_30d / 14.0)
    conf_f = min(1.0, food_days_30d / 18.0)
    confidence_pct = max(0, min(99, round(100 * (0.5 * conf_w + 0.5 * conf_f))))
    locked = confidence_pct < CONFIDENCE_LOCK_THRESHOLD

    watch_row = conn.execute(
        "SELECT AVG(daily_total) AS avg FROM ("
        "  SELECT local_date, SUM(kcal) AS daily_total FROM total_calories_burned "
        "  WHERE user_id = ? AND local_date BETWEEN ? AND ? GROUP BY local_date"
        ")",
        (user_id, start_14, yesterday),
    ).fetchone()
    watch_tdee = round(watch_row["avg"]) if watch_row and watch_row["avg"] is not None else None

    obs = progress.observed_tdee(conn, user_id, date)
    w_latest = conn.execute(
        "SELECT kg FROM weight WHERE user_id = ? AND local_date <= ? "
        "ORDER BY local_date DESC LIMIT 1",
        (user_id, date),
    ).fetchone()
    fallback_est = (
        progress.tdee_estimate(conn, user_id, date, float(w_latest["kg"]))
        if w_latest and w_latest["kg"] is not None else None
    )

    ewma_delta = (
        round(ewma_pts[-1]["ewma_kg"] - ewma_pts[0]["ewma_kg"], 2)
        if len(ewma_pts) >= 2 else None
    )

    # One figure everywhere: the scale-and-diary measure with its margin
    # (progress.observed_tdee). The smoothed series above is only drawn:
    # an average that lags behind a steady loss reads it as smaller than
    # it is, ~100 kcal a day short with a weigh-in every four days.
    true_tdee: Optional[int] = None
    source = "none"
    margin = obs["margin_kcal"] if obs else None
    if obs and not obs["precise"]:
        locked = True
        confidence_pct = min(confidence_pct, CONFIDENCE_LOCK_THRESHOLD - 1)
    if not locked and obs:
        true_tdee = obs["tdee_kcal"]
        source = "observed"
    elif fallback_est is not None:
        true_tdee = round(fallback_est)
        source = "formula_or_watch"
    elif watch_tdee is not None:
        true_tdee = watch_tdee
        source = "watch"

    if true_tdee is not None:
        true_tdee = max(1200, min(5500, true_tdee))

    sensor_gap = (
        true_tdee - watch_tdee
        if true_tdee is not None and watch_tdee is not None else None
    )

    raw_off = (db.get_setting(conn, user_id, "tdee_manual_offset_kcal") or "0").strip()
    try:
        manual_offset = max(-400, min(400, round(float(raw_off.replace(",", ".")))))
    except ValueError:
        manual_offset = 0

    hc_steps = conn.execute(
        "SELECT COALESCE(SUM(count), 0) AS n FROM steps WHERE user_id = ? AND local_date = ?",
        (user_id, date),
    ).fetchone()["n"] or 0
    g_steps = conn.execute(
        "SELECT total_steps FROM garmin_daily_summary WHERE user_id = ? AND local_date = ?",
        (user_id, date),
    ).fetchone()
    steps_today = round(max(hc_steps, g_steps["total_steps"] if g_steps and g_steps["total_steps"] else 0))
    neat_delta_kcal = round((steps_today - NEAT_BASELINE_STEPS) * NEAT_KCAL_PER_STEP)

    series = []
    if ewma_pts:
        base_t = true_tdee or watch_tdee or 2300
        start_t = base_t - (round((ewma_delta or 0) * -25) if ewma_delta is not None else 0)
        n = len(ewma_pts)
        for idx, pt in enumerate(ewma_pts):
            frac = idx / max(1, n - 1)
            est_i = round(start_t + (base_t - start_t) * frac)
            series.append({**pt, "tdee_kcal": est_i})

    return {
        "true_tdee_kcal": true_tdee,
        "watch_tdee_kcal": watch_tdee,
        "sensor_gap_kcal": sensor_gap,
        "source": source,
        # Plus or minus, about 3 times in 4; None without a measure.
        "margin_kcal": margin if source == "observed" else None,
        "confidence_pct": confidence_pct,
        "locked": locked,
        "weigh_days_30d": weigh_days_30d,
        "food_days_30d": food_days_30d,
        "ewma_latest_kg": ewma_pts[-1]["ewma_kg"] if ewma_pts else (round(w_latest["kg"], 2) if w_latest else None),
        "ewma_delta_30d_kg": ewma_delta,
        "manual_offset_kcal": manual_offset,
        "steps_today": steps_today,
        "neat_delta_kcal": neat_delta_kcal,
        "series": series,
    }


def apply_adjustment(
    conn: sqlite3.Connection,
    user_id: int,
    delta_kcal: int,
    date: str,
    *,
    force: bool = False,
) -> dict:
    """Apply an explicit ±kcal TDEE target shift unless Confidence < 75%."""
    state = compute_tdee(conn, user_id, date)
    if state["locked"] and not force:
        return {
            "ok": False,
            "reason": f"Calibrage verrouillé (confiance {state['confidence_pct']}% < {CONFIDENCE_LOCK_THRESHOLD}%).",
            "state": state,
        }
    new_off = max(-400, min(400, int(state["manual_offset_kcal"]) + int(delta_kcal)))
    db.set_setting(conn, user_id, "tdee_manual_offset_kcal", str(new_off))
    _log_adapt(
        conn, user_id, date,
        f"Ajustement TDEE ({delta_kcal:+d} kcal)",
        f"Décalage cumulé cible : {new_off:+d} kcal/j",
        undo_kind=None,
    )
    conn.commit()
    return {"ok": True, "offset_kcal": new_off, "state": compute_tdee(conn, user_id, date)}


def reset_adjustment(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    """Reset any manual TDEE adjustment offset back to 0."""
    db.set_setting(conn, user_id, "tdee_manual_offset_kcal", "0")
    _log_adapt(conn, user_id, date, "TDEE réinitialisé", "Ajustement manuel remis à 0 kcal", undo_kind=None)
    conn.commit()
    return {"ok": True, "offset_kcal": 0, "state": compute_tdee(conn, user_id, date)}


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp()) / "tdee_test.db"
    c = db.connect(tmp)
    db.init_db(c)
    uid = db.create_user(c, "laurent", "pw-123456", approved=True)

    # 1. Sparse DB -> guardrail locked
    c.execute(
        "INSERT INTO weight (uuid, user_id, time_utc, local_date, kg) VALUES "
        "('w1', ?, '2026-12-10T08:00:00Z', '2026-12-10', 78.0)", (uid,),
    )
    c.commit()
    sparse = compute_tdee(c, uid, "2026-12-17")
    assert sparse["locked"] is True and sparse["confidence_pct"] < CONFIDENCE_LOCK_THRESHOLD
    refused = apply_adjustment(c, uid, -60, "2026-12-17")
    assert refused["ok"] is False

    # 2. Seed 30 complete days -> EWMA unlocks & computes true TDEE ~ 2480
    end_d = dt.date(2026, 12, 17)
    for i in range(29, -1, -1):
        d = (end_d - dt.timedelta(days=i)).isoformat()
        kg = 78.0 - (29 - i) * 0.04  # ~ -0.28 kg/week (~ -308 kcal/day deficit)
        c.execute(
            "INSERT OR REPLACE INTO weight (uuid, user_id, time_utc, local_date, kg) "
            "VALUES (?, ?, ?, ?, ?)",
            (f"w-{i}", uid, f"{d}T08:00:00+00:00", d, round(kg, 2)),
        )
        c.execute(
            "INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, local_date, calories, protein_g) "
            "VALUES (?, ?, ?, ?, ?, 2150, 160)",
            (f"n-{i}", uid, f"{d}T12:00:00+00:00", f"{d}T12:30:00+00:00", d),
        )
        c.execute(
            "INSERT INTO total_calories_burned (uuid, user_id, start_utc, end_utc, local_date, kcal) "
            "VALUES (?, ?, ?, ?, ?, 2650)",
            (f"tc-{i}", uid, f"{d}T00:00:00+00:00", f"{d}T23:59:00+00:00", d),
        )
    c.commit()

    full = compute_tdee(c, uid, "2026-12-17")
    assert not full["locked"] and full["confidence_pct"] >= 90
    assert full["source"] == "observed" and full["margin_kcal"] <= 125
    assert 2350 <= full["true_tdee_kcal"] <= 2600, full
    assert full["watch_tdee_kcal"] == 2650 and full["sensor_gap_kcal"] < 0
    assert len(full["series"]) == 30

    ok_adj = apply_adjustment(c, uid, -60, "2026-12-17")
    assert ok_adj["ok"] and ok_adj["offset_kcal"] == -60
    t_with_offset = progress.macro_targets(c, uid, "2026-12-17")
    assert t_with_offset["tdee_manual_offset_kcal"] == -60

    reset_adjustment(c, uid, "2026-12-17")
    assert db.get_setting(c, uid, "tdee_manual_offset_kcal") == "0"
    print("tdee_engine.py: all checks passed")
