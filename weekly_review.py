#!/usr/bin/env python3
"""Sunday / Weekly Review synthesis: turns 7 days of raw tracking into
one clear retrospective plus the single highest-impact priority for next week.
"""

import datetime as dt
import sqlite3
from typing import Optional

import correlations
import meds
import metrics
import missed_sessions
import muscles
import progress
import training_load
import workout_logs


def _avg(vals: list[float], digits: int = 1) -> Optional[float]:
    if not vals:
        return None
    return round(sum(vals) / len(vals), digits)


def build_review(
    conn: sqlite3.Connection, user_id: int, end_date: str,
) -> dict:
    """Build the 7-day Sunday Review ending on ``end_date``."""
    end = dt.date.fromisoformat(end_date)
    start = end - dt.timedelta(days=6)
    prev_end = start - dt.timedelta(days=1)
    prev_start = prev_end - dt.timedelta(days=6)
    start_iso, end_iso = start.isoformat(), end.isoformat()
    pstart_iso, pend_iso = prev_start.isoformat(), prev_end.isoformat()

    # 1. Training adherence, volume, PRs, CTL/ATL/TSB
    adherence = missed_sessions.week_sessions(conn, user_id, end_iso)
    period7 = metrics.period_stats(conn, user_id, end_iso, 7)
    prs = workout_logs.week_prs(conn, user_id, start_iso, end_iso)
    load_hist = training_load.training_load_history(conn, user_id, days=14)
    load_now = load_hist[-1] if load_hist else None
    load_prev = load_hist[max(0, len(load_hist) - 8)] if len(load_hist) >= 2 else None

    # 2. Muscles worked vs neglected
    fatigue = muscles.muscle_fatigue(conn, user_id, end_iso)
    last_worked = muscles.last_worked(conn, user_id, end_iso)
    worked_sorted = sorted(
        [(muscles.MUSCLES[m], info["week_volume"]) for m, info in fatigue["muscles"].items() if info["week_volume"] > 0],
        key=lambda x: -x[1],
    )
    neglected = []
    for m, d in last_worked.items():
        gap = (end - dt.date.fromisoformat(d)).days if d else None
        if gap is None or gap >= 12:
            neglected.append({"muscle": m, "label": muscles.MUSCLES[m], "gap": gap})
    neglected.sort(key=lambda x: -(x["gap"] if x["gap"] is not None else 999))

    # 3. Nutrition weekly balance & weight slope
    balance_fn = getattr(progress, "weekly_nutrition_balance", None)
    if balance_fn:
        nutrition_balance = balance_fn(conn, user_id, end_iso)
    else:
        rows = conn.execute(
            "SELECT local_date, SUM(calories) AS kcal, SUM(protein_g) AS p "
            "FROM nutrition WHERE user_id = ? AND local_date BETWEEN ? AND ? "
            "GROUP BY local_date",
            (user_id, start_iso, end_iso),
        ).fetchall()
        kcal_avg = _avg([float(r["kcal"]) for r in rows if r["kcal"]], 0)
        prot_avg = _avg([float(r["p"]) for r in rows if r["p"]], 0)
        nutrition_balance = {
            "days_logged": len(rows),
            "avg_kcal": kcal_avg,
            "avg_protein_g": prot_avg,
            "target_kcal": None,
            "target_protein_g": None,
            "kcal_delta_total": None,
        }
    # The rate Progrès shows (the same weigh-ins as the expenditure).
    observed = progress.observed_tdee(conn, user_id, end_iso)
    weekly_rate = (observed["weekly_kg"] if observed
                   else progress._weekly_rate_kg(conn, user_id, end_iso, 28))
    w_trend = progress.weight_trend(conn, user_id, end_iso, 14)

    # 4. Sleep, HRV, RHR vs previous week
    sleep_rows = conn.execute(
        "SELECT local_date, sleep_score, start_utc, end_utc FROM sleep_sessions "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND end_utc > start_utc",
        (user_id, start_iso, end_iso),
    ).fetchall()
    sleep_scores = [float(r["sleep_score"]) for r in sleep_rows if r["sleep_score"] is not None]
    sleep_hours = [
        (dt.datetime.fromisoformat(r["end_utc"]) - dt.datetime.fromisoformat(r["start_utc"])).total_seconds() / 3600
        for r in sleep_rows
    ]
    hrv_now = _avg([
        float(r["last_night_avg"]) for r in conn.execute(
            "SELECT last_night_avg FROM garmin_hrv WHERE user_id = ? "
            "AND local_date BETWEEN ? AND ? AND last_night_avg IS NOT NULL",
            (user_id, start_iso, end_iso),
        )
    ])
    hrv_prev = _avg([
        float(r["last_night_avg"]) for r in conn.execute(
            "SELECT last_night_avg FROM garmin_hrv WHERE user_id = ? "
            "AND local_date BETWEEN ? AND ? AND last_night_avg IS NOT NULL",
            (user_id, pstart_iso, pend_iso),
        )
    ])
    rhr_now = _avg([
        float(r["bpm"]) for r in conn.execute(
            "SELECT MIN(bpm) AS bpm FROM resting_heart_rate WHERE user_id = ? "
            "AND local_date BETWEEN ? AND ? GROUP BY local_date",
            (user_id, start_iso, end_iso),
        ) if r["bpm"] is not None
    ], 1)

    # 5. Meds adherence
    med_hist = meds.history(conn, user_id, end_iso, days=7)
    med_planned = sum(m["planned"] for m in med_hist)
    med_taken = sum(m["taken"] for m in med_hist)
    med_pct = round(100 * med_taken / med_planned) if med_planned else None

    # 6. Top personal correlation
    corr = correlations.analyze(conn, user_id, end_iso, days=90)

    # 7. Single Priority for next week
    adh_pct = round(100 * adherence["done"] / adherence["planned"]) if adherence["planned"] else None
    sleep_avg_h = _avg(sleep_hours, 1)
    prot_ratio = (
        round(100 * nutrition_balance["avg_protein_g"] / nutrition_balance["target_protein_g"])
        if nutrition_balance.get("avg_protein_g") and nutrition_balance.get("target_protein_g")
        else None
    )

    if load_now and load_now["tsb"] is not None and load_now["tsb"] <= -15:
        priority = {
            "title": "Alléger et recharger en début de semaine",
            "detail": f"Ta forme (TSB {round(load_now['tsb'])}) montre une fatigue accumulée. Privilégie le sommeil et des séances maîtrisées.",
            "href": "/muscles",
            "icon": "battery",
        }
    elif sleep_avg_h is not None and sleep_avg_h < 6.8:
        priority = {
            "title": "Regagner 30 à 45 min de sommeil par nuit",
            "detail": f"Moyenne de {str(sleep_avg_h).replace('.', ',')} h cette semaine. C'est le premier levier pour relancer la récupération.",
            "href": "/sommeil",
            "icon": "moon",
        }
    elif prot_ratio is not None and prot_ratio < 85:
        priority = {
            "title": "Sécuriser tes protéines dès le déjeuner",
            "detail": f"Moyenne à {round(nutrition_balance['avg_protein_g'])} g / {round(nutrition_balance['target_protein_g'])} g ({prot_ratio} %).",
            "href": "/repas",
            "icon": "flame",
        }
    elif adh_pct is not None and adh_pct < 70 and adherence["planned"] >= 2:
        priority = {
            "title": "Simplifier l'horaire des séances",
            "detail": f"{adherence['done']} sur {adherence['planned']} séances prévues réalisées. Cale un créneau réaliste ou raccourcis la durée max.",
            "href": "/settings#planning",
            "icon": "calendar",
        }
    elif neglected and neglected[0]["gap"] is not None and neglected[0]["gap"] >= 14:
        priority = {
            "title": f"Réveiller : {neglected[0]['label']}",
            "detail": f"Aucun travail ciblé depuis {neglected[0]['gap']} jours. Ajoute un exercice de rappel au programme.",
            "href": "/programme",
            "icon": "dumbbell",
        }
    else:
        priority = {
            "title": "Maintenir exactement ce rythme",
            "detail": "Récupération, volume et régularité sont alignés — continue sur la même lancée la semaine prochaine.",
            "href": "/programme",
            "icon": "trophy",
        }

    return {
        "start_date": start_iso,
        "end_date": end_iso,
        "adherence": {**adherence, "pct": adh_pct},
        "period": period7,
        "prs": prs,
        "load_now": load_now,
        "load_delta_ctl": (
            round(load_now["ctl"] - load_prev["ctl"], 1)
            if load_now and load_prev and load_now["ctl"] is not None and load_prev["ctl"] is not None
            else None
        ),
        "worked_muscles": [{"label": lbl, "volume": vol} for lbl, vol in worked_sorted[:6]],
        "neglected_muscles": neglected[:5],
        "nutrition": nutrition_balance,
        "weight_rate_kg": round(weekly_rate, 2) if weekly_rate is not None else None,
        "weight_trend": w_trend,
        "recovery": {
            "sleep_avg_h": sleep_avg_h,
            "sleep_avg_score": _avg(sleep_scores, 0),
            "hrv_avg": hrv_now,
            "hrv_delta": round(hrv_now - hrv_prev, 1) if hrv_now is not None and hrv_prev is not None else None,
            "rhr_avg": rhr_now,
        },
        "meds": {"planned": med_planned, "taken": med_taken, "pct": med_pct},
        "top_correlation": corr.get("top_insight"),
        "priority": priority,
    }


def format_push_message(review: dict, language: str = "fr") -> str:
    """Short Sunday evening push summary."""
    adh = review["adherence"]
    prio = review["priority"]
    if language == "en":
        parts = [f"Weekly review ({review['start_date'][5:]} -> {review['end_date'][5:]})"]
        if adh.get("planned"):
            parts.append(f"Sessions: {adh['done']}/{adh['planned']}")
        if review["prs"]:
            parts.append(f"{len(review['prs'])} PR(s)")
        parts.append(f"Priority: {prio['title']}")
        return " · ".join(parts)
    parts = [f"Bilan de la semaine :"]
    if adh.get("planned"):
        parts.append(f"{adh['done']}/{adh['planned']} séances")
    if review["prs"]:
        parts.append(f"{len(review['prs'])} record(s)")
    if review["recovery"]["sleep_avg_h"] is not None:
        parts.append(f"sommeil {str(review['recovery']['sleep_avg_h']).replace('.', ',')} h")
    return f"{parts[0]} {' · '.join(parts[1:]) or 'à jour'}\nPriorité : {prio['title']}"


if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    import db

    conn = db.connect(Path(tempfile.mkdtemp()) / "rev.db")
    db.init_db(conn)
    uid = db.create_user(conn, "alice", "pw-123456")
    other = db.create_user(conn, "bob", "pw-123456")

    for i in range(5):
        d = (dt.date(2026, 11, 2) + dt.timedelta(days=i)).isoformat()
        conn.execute(
            "INSERT INTO sleep_sessions (uuid, user_id, start_utc, end_utc, local_date, sleep_score) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (f"s-{i}", uid, f"{d}T00:30:00+00:00", f"{d}T06:30:00+00:00", d, 68),
        )
    conn.commit()
    rev = build_review(conn, uid, "2026-11-08")
    assert rev["recovery"]["sleep_avg_h"] == 6.0, rev
    assert rev["priority"]["icon"] == "moon", rev["priority"]
    msg = format_push_message(rev, "fr")
    assert "Bilan" in msg and "Priorité" in msg
    assert build_review(conn, other, "2026-11-08")["recovery"]["sleep_avg_h"] is None
    print("weekly_review.py: all checks passed")
