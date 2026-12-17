#!/usr/bin/env python3
"""Personal 90-day correlations detector across sleep, HRV, RHR, load, nutrition and tags.

Exploits the database the app already collects to surface grounded, directional
observations for this user (e.g. late workouts vs deep sleep, high steps vs next-day HRV,
hydration vs body battery, or late caffeine tag vs sleep duration).
"""

import datetime as dt
import sqlite3
from typing import Optional

import db
import life_modes
import metrics
import progress

_HIGHER_IS_BETTER = {
    "sleep_hours": True,
    "deep_pct": True,
    "hrv": True,
    "rhr": False,
    "battery_high": True,
}


def _pct_delta(with_avg: float, without_avg: float) -> float:
    if abs(without_avg) < 1e-6:
        return 0.0
    return (with_avg - without_avg) / abs(without_avg) * 100.0


def _meaningful(outcome_key: str, delta: float, pct: float) -> bool:
    if outcome_key == "rhr":
        return abs(delta) >= 1.5 or abs(pct) >= 4.0
    if outcome_key == "sleep_hours":
        return abs(delta) >= 0.35 or abs(pct) >= 5.0
    if outcome_key == "deep_pct":
        return abs(delta) >= 2.5 or abs(pct) >= 10.0
    if outcome_key == "hrv":
        return abs(delta) >= 3.0 or abs(pct) >= 6.0
    if outcome_key == "battery_high":
        return abs(delta) >= 4.0 or abs(pct) >= 6.0
    return abs(pct) >= 5.0


def _fmt_num(val: float, digits: int = 1) -> str:
    if digits == 0:
        return str(round(val))
    return f"{round(val, digits):.{digits}f}".replace(".", ",")


def analyze(
    conn: sqlite3.Connection,
    user_id: int,
    end_date: str,
    days: int = 90,
    min_group: int = 4,
) -> dict:
    """Detect meaningful lifestyle/training -> next-morning recovery correlations.

    Parameters:
        conn: smart_coach db connection.
        user_id (int): Owning user.
        end_date (str): Last local date in window.
        days (int): Lookback span (default 90).
        min_group (int): Minimum samples in both WITH and WITHOUT groups.

    Returns:
        dict: ``{"days_analyzed", "days_with_data", "insights", "top_insight"}``.
    """
    end = dt.date.fromisoformat(end_date)
    start = end - dt.timedelta(days=days - 1)
    # Outcomes come from next day (+1), so extend end by +1 if present, bounded at end_date
    start_iso = start.isoformat()
    end_iso = end.isoformat()
    tz = metrics.local_tz(conn, user_id)

    # Targets used as thresholds for factor booleans
    step_goal = float(db.get_setting(conn, user_id, "step_goal") or 10000)
    targets = progress.macro_targets(conn, user_id, end_iso) or {}
    prot_target = float(targets.get("protein_target_g") or 0)
    hyd_target = float(targets.get("hydration_target_ml") or 0)

    # --- Load daily outcomes keyed by local_date D (where D is the morning after factor D-1) ---
    hrv_by_day = {
        r["local_date"]: float(r["last_night_avg"])
        for r in conn.execute(
            "SELECT local_date, last_night_avg FROM garmin_hrv "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND last_night_avg IS NOT NULL",
            (user_id, start_iso, end_iso),
        )
    }

    rhr_by_day: dict[str, float] = {}
    for r in conn.execute(
        "SELECT local_date, MIN(bpm) AS bpm FROM resting_heart_rate "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? GROUP BY local_date",
        (user_id, start_iso, end_iso),
    ):
        if r["bpm"] is not None:
            rhr_by_day[r["local_date"]] = float(r["bpm"])
    for r in conn.execute(
        "SELECT local_date, resting_hr FROM garmin_daily_summary "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND resting_hr IS NOT NULL",
        (user_id, start_iso, end_iso),
    ):
        rhr_by_day.setdefault(r["local_date"], float(r["resting_hr"]))

    battery_by_day = {
        r["local_date"]: float(r["highest"])
        for r in conn.execute(
            "SELECT local_date, highest FROM garmin_body_battery "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND highest IS NOT NULL",
            (user_id, start_iso, end_iso),
        )
    }

    # Sleep outcomes: group sleep_stages per sleep session ending on local date
    sleep_rows = conn.execute(
        "SELECT uuid, start_utc, end_utc, local_date FROM sleep_sessions "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND end_utc > start_utc",
        (user_id, start_iso, end_iso),
    ).fetchall()
    longest_sleep: dict[str, sqlite3.Row] = {}
    for s in sleep_rows:
        try:
            d = dt.datetime.fromisoformat(s["end_utc"]).astimezone(tz).date().isoformat()
        except Exception:
            d = s["local_date"]
        dur = (dt.datetime.fromisoformat(s["end_utc"]) - dt.datetime.fromisoformat(s["start_utc"])).total_seconds()
        prev = longest_sleep.get(d)
        if prev is None:
            longest_sleep[d] = (s["uuid"], dur)
        elif dur > prev[1]:
            longest_sleep[d] = (s["uuid"], dur)

    sleep_hours_by_day: dict[str, float] = {}
    deep_pct_by_day: dict[str, float] = {}
    if longest_sleep:
        uuid_to_day = {uid_dur[0]: day for day, uid_dur in longest_sleep.items()}
        stages = conn.execute(
            "SELECT parent_uuid, stage_type, stage_start_utc, stage_end_utc "
            "FROM sleep_stages WHERE user_id = ? AND parent_uuid IN ({})".format(
                ",".join("?" for _ in uuid_to_day)
            ),
            (user_id, *uuid_to_day.keys()),
        ).fetchall()
        asleep_sec: dict[str, float] = {}
        deep_sec: dict[str, float] = {}
        for st in stages:
            d = uuid_to_day.get(st["parent_uuid"])
            if not d:
                continue
            try:
                sec = max(0.0, (
                    dt.datetime.fromisoformat(st["stage_end_utc"])
                    - dt.datetime.fromisoformat(st["stage_start_utc"])
                ).total_seconds())
            except Exception:
                continue
            if st["stage_type"] in metrics.ASLEEP_STAGE_TYPES:
                asleep_sec[d] = asleep_sec.get(d, 0.0) + sec
            if st["stage_type"] == 5:
                deep_sec[d] = deep_sec.get(d, 0.0) + sec
        for day, (suid, raw_dur) in longest_sleep.items():
            a = asleep_sec.get(day)
            if a and a > 0:
                sleep_hours_by_day[day] = a / 3600.0
                deep_pct_by_day[day] = 100.0 * deep_sec.get(day, 0.0) / a
            elif raw_dur > 0:
                sleep_hours_by_day[day] = raw_dur / 3600.0

    # --- Load daily factor flags keyed by local_date D (to predict D+1 outcomes) ---
    steps_by_day: dict[str, float] = {
        r["local_date"]: float(r["total"])
        for r in conn.execute(
            "SELECT local_date, SUM(count) AS total FROM steps "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? GROUP BY local_date",
            (user_id, start_iso, end_iso),
        ) if r["total"] is not None
    }
    for r in conn.execute(
        "SELECT local_date, total_steps FROM garmin_daily_summary "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND total_steps IS NOT NULL",
        (user_id, start_iso, end_iso),
    ):
        steps_by_day.setdefault(r["local_date"], float(r["total_steps"]))

    protein_by_day: dict[str, float] = {
        r["local_date"]: float(r["p"])
        for r in conn.execute(
            "SELECT local_date, SUM(protein_g) AS p FROM nutrition "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND protein_g IS NOT NULL GROUP BY local_date",
            (user_id, start_iso, end_iso),
        ) if r["p"] is not None
    }

    hyd_by_day: dict[str, float] = {
        r["local_date"]: float(r["v"])
        for r in conn.execute(
            "SELECT local_date, volume_ml AS v FROM garmin_hydration "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND volume_ml IS NOT NULL",
            (user_id, start_iso, end_iso),
        )
    }
    for r in conn.execute(
        "SELECT local_date, SUM(volume_ml) AS v FROM hydration "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? GROUP BY local_date",
        (user_id, start_iso, end_iso),
    ):
        if r["v"] is not None:
            hyd_by_day.setdefault(r["local_date"], float(r["v"]))

    late_workout_days: set[str] = set()
    workout_days: set[str] = set()
    for r in conn.execute(
        "SELECT local_date, start_utc FROM exercise_sessions "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ?",
        (user_id, start_iso, end_iso),
    ):
        workout_days.add(r["local_date"])
        try:
            st_local = dt.datetime.fromisoformat(r["start_utc"]).astimezone(tz)
            if st_local.hour >= 20:
                late_workout_days.add(r["local_date"])
        except Exception:
            pass

    tags_by_day = life_modes.tags_in_range(conn, user_id, start_iso, end_iso)

    # Candidate binary factors: key -> (label_fr, eval_fn(day_iso) -> Optional[bool])
    # Returning None omits the day from both WITH and WITHOUT (missing data isn't treated as False)
    factors: list[tuple[str, str, dict[str, bool]]] = []

    if workout_days:
        factors.append((
            "late_workout", "Séance après 20h",
            {d: (d in late_workout_days) for d in workout_days},
        ))
        all_days_with_obs = set(steps_by_day) | set(sleep_hours_by_day) | workout_days
        factors.append((
            "training_day", "Jour d'entraînement",
            {d: (d in workout_days) for d in all_days_with_obs},
        ))

    if steps_by_day:
        factors.append((
            "steps_goal", f"Pas ≥ {int(step_goal):,}".replace(",", " "),
            {d: v >= step_goal for d, v in steps_by_day.items()},
        ))

    if prot_target > 0 and protein_by_day:
        thresh = round(0.85 * prot_target)
        factors.append((
            "protein_hit", f"Protéines ≥ {thresh} g",
            {d: v >= thresh for d, v in protein_by_day.items()},
        ))

    if hyd_target > 0 and hyd_by_day:
        thresh_l = round(0.8 * hyd_target / 1000.0, 1)
        factors.append((
            "hydration_hit", f"Eau ≥ {str(thresh_l).replace('.', ',')} L",
            {d: v >= 0.8 * hyd_target for d, v in hyd_by_day.items()},
        ))

    active_meds = conn.execute(
        "SELECT id, times, weekdays FROM meds WHERE user_id = ? AND active = 1",
        (user_id,),
    ).fetchall()
    if active_meds:
        med_rows = conn.execute(
            "SELECT local_date, status FROM med_log "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ?",
            (user_id, start_iso, end_iso),
        ).fetchall()
        if med_rows:
            med_by_day: dict[str, list[str]] = {}
            for r in med_rows:
                med_by_day.setdefault(r["local_date"], []).append(r["status"])
            factors.append((
                "meds_taken", "Médicaments tous pris",
                {d: all(s == "taken" for s in statuses) for d, statuses in med_by_day.items()},
            ))

    # Lifestyle tags (compare days WITH tag vs other tracked days in window)
    tracked_days = set(steps_by_day) | set(hrv_by_day) | set(sleep_hours_by_day) | set(tags_by_day)
    for tmeta in life_modes.TAG_CATALOG:
        tkey = tmeta["key"]
        tagged = {d for d, s in tags_by_day.items() if tkey in s}
        if len(tagged) >= min_group:
            factors.append((
                f"tag:{tkey}", tmeta["label"],
                {d: (d in tagged) for d in tracked_days},
            ))

    outcomes = (
        ("sleep_hours", "Durée de sommeil", "h", 1, sleep_hours_by_day),
        ("deep_pct", "Sommeil profond", "%", 1, deep_pct_by_day),
        ("hrv", "HRV (VFC)", "ms", 0, hrv_by_day),
        ("rhr", "FC au repos", "bpm", 1, rhr_by_day),
        ("battery_high", "Body Battery max", "pts", 0, battery_by_day),
    )

    insights: list[dict] = []
    for fkey, flabel, fseries in factors:
        for okey, olabel, unit, digits, oseries in outcomes:
            with_vals: list[float] = []
            without_vals: list[float] = []
            for d_str, flag in fseries.items():
                next_d = (dt.date.fromisoformat(d_str) + dt.timedelta(days=1)).isoformat()
                val = oseries.get(next_d)
                if val is None:
                    continue
                if flag:
                    with_vals.append(val)
                else:
                    without_vals.append(val)
            if len(with_vals) < min_group or len(without_vals) < min_group:
                continue
            w_avg = sum(with_vals) / len(with_vals)
            wo_avg = sum(without_vals) / len(without_vals)
            delta = w_avg - wo_avg
            pct = _pct_delta(w_avg, wo_avg)
            if not _meaningful(okey, delta, pct):
                continue

            higher_good = _HIGHER_IS_BETTER.get(okey, True)
            tone = "good" if ((delta > 0 and higher_good) or (delta < 0 and not higher_good)) else "warning"
            sign = "+" if delta > 0 else ""
            pct_sign = "+" if pct > 0 else ""
            unit_lbl = f" {unit}" if unit != "%" else " %"
            summary = (
                f"{flabel} → {olabel} {pct_sign}{round(pct)} % "
                f"({_fmt_num(w_avg, digits)}{unit_lbl} vs {_fmt_num(wo_avg, digits)}{unit_lbl} "
                f"sur {len(with_vals)} j)"
            )
            insights.append({
                "factor_key": fkey,
                "factor_label": flabel,
                "outcome_key": okey,
                "outcome_label": olabel,
                "unit": unit,
                "with_avg": round(w_avg, digits or 1),
                "without_avg": round(wo_avg, digits or 1),
                "delta": round(delta, 2),
                "pct_delta": round(pct, 1),
                "n_with": len(with_vals),
                "n_without": len(without_vals),
                "tone": tone,
                "score": abs(pct) + min(15, len(with_vals)) * 0.4,
                "summary_fr": summary,
            })

    insights.sort(key=lambda item: item["score"], reverse=True)
    # Deduplicate so one factor doesn't monopolize all slots at the top unless needed
    picked: list[dict] = []
    per_factor: dict[str, int] = {}
    for ins in insights:
        cnt = per_factor.get(ins["factor_key"], 0)
        if cnt >= 2:
            continue
        per_factor[ins["factor_key"]] = cnt + 1
        picked.append(ins)
        if len(picked) >= 8:
            break

    days_with_data = len(set(hrv_by_day) | set(rhr_by_day) | set(sleep_hours_by_day) | set(steps_by_day))
    return {
        "days_analyzed": days,
        "days_with_data": days_with_data,
        "insights": picked,
        "top_insight": picked[0] if picked else None,
    }


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    conn = db.connect(Path(tempfile.mkdtemp()) / "corr.db")
    db.init_db(conn)
    uid = db.create_user(conn, "alice", "pw-123456")
    other = db.create_user(conn, "bob", "pw-123456")

    # Seed 16 days: odd days have late caffeine tag -> next day's HRV drops clearly
    base = dt.date(2026, 10, 1)
    for i in range(16):
        d = (base + dt.timedelta(days=i)).isoformat()
        next_d = (base + dt.timedelta(days=i + 1)).isoformat()
        late_coffee = (i % 2 == 1)
        if late_coffee:
            life_modes.toggle_tag(conn, uid, d, "cafe_tard")
        conn.execute(
            "INSERT INTO garmin_hrv (user_id, local_date, last_night_avg, status) "
            "VALUES (?, ?, ?, 'BALANCED')",
            (uid, next_d, 38.0 if late_coffee else 54.0),
        )
        conn.execute(
            "INSERT INTO resting_heart_rate (uuid, user_id, time_utc, local_date, bpm) "
            "VALUES (?, ?, ?, ?, ?)",
            (f"rhr-{i}", uid, f"{next_d}T07:00:00+00:00", next_d, 61 if late_coffee else 54),
        )
    conn.commit()

    res = analyze(conn, uid, (base + dt.timedelta(days=16)).isoformat(), days=30, min_group=4)
    assert res["insights"], f"expected correlations, got {res}"
    hrv_ins = [x for x in res["insights"] if x["factor_key"] == "tag:cafe_tard" and x["outcome_key"] == "hrv"]
    assert hrv_ins and hrv_ins[0]["tone"] == "warning" and hrv_ins[0]["delta"] < -10, hrv_ins
    assert analyze(conn, other, (base + dt.timedelta(days=16)).isoformat(), days=30)["insights"] == []
    print("correlations.py: all checks passed")
