#!/usr/bin/env python3
"""Why the weight does not move: the likely reasons, from the data.

A cut whose weight stays flat for weeks used to leave only numbers that
contradicted each other: a calorie balance green nearly every day, a
scale that did not move. The arithmetic that settles it is simple: over
four weeks, what is logged and what the scale does give what the day
really costs, *as logged* (progress.observed_tdee). Eating that minus
the goal's deficit -- as logged -- loses weight, whatever the watch or
the diary get wrong.

Then each reason the data can show is measured in kcal a day, so they
can be ranked against each other: eating over the target, days not
logged or logged in part, the weekends, the gap between the watch and
the scale, moving less, a short stall inside a longer loss (water), and
the good one -- a waist going down while the scale holds (fat lost,
muscle or water gained). Never a drug, a dose or a diagnosis: a reason
here is about food, movement, sleep or the measures themselves.
"""

import datetime as dt
import sqlite3
from typing import Optional

import db
import progress

WINDOW_DAYS = 28
# Losing less than this a week, on a cut: the weight is not moving.
STALL_KG_PER_WEEK = 0.1
# The four weeks before, losing at least this: the stall is recent.
EARLIER_LOSS_KG_PER_WEEK = 0.15
FEW_WEIGH_INS = 8
PARTIAL_DAY_KCAL = 1200  # logged under this: a day logged in part
WEEKEND_GAP_KCAL = 200
OVER_TARGET_KCAL = 75
LOG_GAP_KCAL = 150
STEPS_DROP = 1000
KCAL_PER_STEP_PER_KG = 0.0005  # ~0.045 kcal a step at 90 kg
SHORT_SLEEP_H = 6.5


def _number(raw: str) -> Optional[float]:
    try:
        return float((raw or "").replace(",", "."))
    except ValueError:
        return None


def _days(date: str, back: int, length: int) -> list[str]:
    end = dt.date.fromisoformat(date) - dt.timedelta(days=back)
    return [(end - dt.timedelta(days=n)).isoformat() for n in range(length, 0, -1)]


def _intake(conn, user_id: int, days: list[str]) -> dict[str, float]:
    rows = conn.execute(
        "SELECT local_date, SUM(calories) AS kcal FROM nutrition WHERE "
        "user_id = ? AND local_date BETWEEN ? AND ? GROUP BY local_date",
        (user_id, days[0], days[-1])).fetchall()
    return {r["local_date"]: r["kcal"] or 0 for r in rows}


def _avg_steps(conn, user_id: int, date: str, back: int) -> Optional[float]:
    import metrics

    end = (dt.date.fromisoformat(date) - dt.timedelta(days=back + 1)).isoformat()
    steps = [v for v in metrics.steps_for_range(conn, user_id, end, WINDOW_DAYS).values()
             if v]
    return sum(steps) / len(steps) if len(steps) >= 10 else None


def _avg_sleep(conn, user_id: int, date: str) -> Optional[float]:
    import metrics

    hours = [metrics.sleep_for_date(conn, user_id, d).get("sleep_hours")
             for d in _days(date, 0, 14)]
    hours = [h for h in hours if h]
    return sum(hours) / len(hours) if len(hours) >= 5 else None


def diagnose(conn: sqlite3.Connection, user_id: int, date: str) -> Optional[dict]:
    """The weight's stall on a cut, explained, or None when it moves (or
    the goal is not to lose, or the data cannot say).

    Returns:
        dict | None: ``weekly_kg`` (the weight's slope), ``weigh_days``,
        ``observed`` (progress.observed_tdee) and ``logged_target_kcal``
        -- what to log a day for the goal, as logged -- when the
        weigh-ins and the log are enough for a precise one, ``weeks`` the
        slope covers, ``reasons``: ``[{key, title, evidence, action,
        kcal, good}]`` most to least likely (``kcal`` = the reason's
        weight in kcal a day, an estimate), and ``few_weigh_ins``.
    """
    goal = _number(db.get_setting(conn, user_id, "weekly_weight_change_kg"))
    if not goal or goal >= 0:
        return None
    observed = progress.observed_tdee(conn, user_id, date)
    # The rate of the same weigh-ins as the expenditure shown with it.
    rate = (observed["weekly_kg"] if observed
            else progress._weekly_rate_kg(conn, user_id, date, WINDOW_DAYS))
    if rate is None or rate <= -STALL_KG_PER_WEEK:
        return None
    window = _days(date, 0, WINDOW_DAYS)
    weigh_days = conn.execute(
        "SELECT COUNT(DISTINCT local_date) AS n FROM weight WHERE user_id = ? "
        "AND local_date BETWEEN ? AND ?", (user_id, window[0], date)).fetchone()["n"]
    targets = progress.macro_targets(conn, user_id, date)
    target = targets.get("calorie_target_kcal")
    estimate = targets.get("tdee_estimate_kcal")
    deficit = round(-goal * progress.KCAL_PER_KG_BODY_MASS / 7)
    reasons: list[dict] = []

    # The good one first when it is there: the waist goes down.
    import waist

    measure = waist.trend(conn, user_id, date)
    if measure and measure["change_cm"] <= -1:
        reasons.append({
            "key": "waist_down", "good": True, "kcal": 10_000,
            "title": "Ton tour de taille baisse : tu perds du gras",
            "evidence": (f"{measure['change_cm']:+.1f} cm en {measure['days']} jours "
                         f"({measure['latest_cm']:g} cm) pendant que la balance tient."),
            "action": ("Continue tel quel : du muscle et de l'eau gagnés avec les séances "
                       "compensent le gras perdu sur la balance. Le tour de taille dit vrai."),
        })

    # A stall inside a longer loss: water, most often.
    earlier = progress._weekly_rate_kg(
        conn, user_id, (dt.date.fromisoformat(date) - dt.timedelta(days=WINDOW_DAYS)).isoformat(),
        WINDOW_DAYS)
    if earlier is not None and earlier <= -EARLIER_LOSS_KG_PER_WEEK:
        reasons.append({
            "key": "recent_stall", "good": True, "kcal": 300,
            "title": "Un palier après une perte : souvent de l'eau",
            "evidence": (f"Les 4 semaines d'avant : {earlier:+.2f} kg par semaine ; "
                         f"ces 4 dernières : {rate:+.2f}."),
            "action": ("Un palier de 1 à 3 semaines est courant (eau retenue par les "
                       "séances, le sel, le cycle du sommeil). Ne change rien encore ; "
                       "si ça dure au-delà de 3 semaines, les raisons ci-dessous comptent."),
        })

    intake = _intake(conn, user_id, window)
    full = {d: k for d, k in intake.items() if k >= PARTIAL_DAY_KCAL}
    partial = [d for d, k in intake.items() if k < PARTIAL_DAY_KCAL]
    missing = [d for d in window if d not in intake]

    if target and full:
        avg = sum(full.values()) / len(full)
        over_days = sum(1 for k in full.values() if k > target)
        if avg - target >= OVER_TARGET_KCAL:
            reasons.append({
                "key": "over_target", "good": False, "kcal": round(avg - target),
                "title": "Tu manges au-dessus de ton objectif",
                "evidence": (f"{round(avg)} kcal notées par jour en moyenne pour un objectif "
                             f"de {target}, soit {round(avg - target):+d} ; {over_days} jours "
                             f"sur {len(full)} au-dessus."),
                "action": (f"C'est {round(avg - target)} kcal de déficit en moins chaque jour. "
                           "Prépare le dîner en fonction de ce qui reste dans la journée "
                           "(page Repas)."),
            })

    unlogged = len(missing) + len(partial)
    if unlogged >= 4 and estimate and target:
        share = unlogged / WINDOW_DAYS
        reasons.append({
            "key": "unlogged", "good": False,
            "kcal": round(share * max(estimate - target, deficit)),
            "title": "Des jours pas notés, ou notés en partie",
            "evidence": (f"{len(missing)} jour{'s' if len(missing) > 1 else ''} sans rien et "
                         f"{len(partial)} sous {PARTIAL_DAY_KCAL} kcal sur les {WINDOW_DAYS} "
                         "derniers : ce sont souvent les jours où l'on mange le plus "
                         "(sorties, invitations, fatigue)."),
            "action": ("Note aussi ces jours-là, même approximativement : un repas au "
                       "restaurant noté « environ 1000 kcal » vaut mieux que rien."),
        })

    weekend = [k for d, k in full.items() if dt.date.fromisoformat(d).weekday() >= 5]
    weekday = [k for d, k in full.items() if dt.date.fromisoformat(d).weekday() < 5]
    if len(weekend) >= 2 and len(weekday) >= 5:
        gap = sum(weekend) / len(weekend) - sum(weekday) / len(weekday)
        if gap >= WEEKEND_GAP_KCAL:
            reasons.append({
                "key": "weekends", "good": False, "kcal": round(gap * 2 / 7),
                "title": "Les week-ends défont la semaine",
                "evidence": (f"Le samedi et le dimanche : {round(gap):+d} kcal par rapport à la "
                             "semaine, en moyenne."),
                "action": (f"Sur 7 jours, ça efface environ {round(gap * 2 / 7)} kcal de "
                           "déficit par jour. Garde un repas libre, pas deux jours."),
            })

    if observed and observed["precise"] and estimate:
        gap = estimate - observed["tdee_kcal"]
        if gap >= LOG_GAP_KCAL:
            reasons.append({
                "key": "log_gap", "good": False, "kcal": round(gap),
                "title": "Le journal oublie des choses, ou la montre compte large",
                "evidence": (f"La montre (sans le sport) estime ta dépense à {estimate} kcal ; "
                             f"ta balance dit {observed['tdee_kcal']}, tels que tu notes : "
                             f"{round(gap)} kcal d'écart chaque jour."),
                "action": ("Deux semaines à tout peser (balance de cuisine) et tout noter, "
                           "huile de cuisson (90 kcal la cuillère), sauces, boissons, "
                           "grignotages compris : si le poids baisse, l'écart était dans le "
                           "journal."),
            })

    before, now = _avg_steps(conn, user_id, date, WINDOW_DAYS), _avg_steps(conn, user_id, date, 0)
    weight_row = conn.execute(
        "SELECT kg FROM weight WHERE user_id = ? AND local_date <= ? ORDER BY "
        "local_date DESC LIMIT 1", (user_id, date)).fetchone()
    if before and now and before - now >= STEPS_DROP and weight_row:
        drop = before - now
        reasons.append({
            "key": "steps_down", "good": False,
            "kcal": round(drop * KCAL_PER_STEP_PER_KG * weight_row["kg"]),
            "title": "Tu bouges moins au quotidien",
            "evidence": (f"{round(now):,} pas par jour ces 4 semaines contre "
                         f"{round(before):,} les 4 d'avant.".replace(",", " ")),
            "action": "Une marche de 15 min après le dîner rattrape l'essentiel.",
        })

    sleep = _avg_sleep(conn, user_id, date)
    if sleep is not None and sleep < SHORT_SLEEP_H:
        reasons.append({
            "key": "short_sleep", "good": False, "kcal": 60,
            "title": "Des nuits courtes",
            "evidence": f"{sleep:.1f} h de sommeil en moyenne ces 2 semaines.".replace(".", ",", 1),
            "action": ("Le manque de sommeil augmente la faim, surtout le soir : vise 7 h, "
                       "et un dîner prévu à l'avance les jours de fatigue."),
        })

    reasons.sort(key=lambda r: r["kcal"], reverse=True)
    out = {
        "weekly_kg": round(rate, 2), "goal_kg": goal, "weigh_days": weigh_days,
        "few_weigh_ins": weigh_days < FEW_WEIGH_INS, "reasons": reasons,
        "deficit_kcal": deficit,
    }
    out["weeks"] = observed["weeks"] if observed else WINDOW_DAYS // 7
    if observed:
        out["observed"] = observed
        # No figure to aim for from weigh-ins too sparse to give one: it
        # moved by 250 kcal with the luck of the mornings.
        if observed["precise"]:
            out["logged_target_kcal"] = max(progress.CALORIE_FLOOR_KCAL,
                                            observed["tdee_kcal"] - deficit)
    return out


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    conn = db.connect(Path(tempfile.mkdtemp()) / "stall.db")
    db.init_db(conn)
    uid = db.create_user(conn, "s", "pw-123456")
    db.set_setting(conn, uid, "weekly_weight_change_kg", "-0.4")
    db.set_setting(conn, uid, "calorie_target_fixed_kcal", "1850")
    today = dt.date(2026, 12, 7)
    for n in range(1, 57):
        day = today - dt.timedelta(days=n)
        d = day.isoformat()
        conn.execute("INSERT INTO total_calories_burned VALUES (?, ?, ?, ?, ?, 2500)",
                     (f"t{n}", uid, d + "T00:00:00+00:00", d + "T23:59:00+00:00", d))
        conn.execute("INSERT INTO weight VALUES (?, ?, ?, ?, 88.5)",
                     (f"w{n}", uid, d + "T06:00:00+00:00", d))
        if n <= 28 and n % 9 == 0:
            continue  # three days with nothing logged
        kcal = 2500 if day.weekday() >= 5 else 2000
        conn.execute("INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, "
                     "local_date, meal_type, calories, protein_g) VALUES "
                     "(?, ?, 'x', 'x', ?, 1, ?, 140)", (f"n{n}", uid, d, kcal))
    conn.commit()
    when = today.isoformat()
    found = diagnose(conn, uid, when)
    keys = [r["key"] for r in found["reasons"]]
    # Flat weight, 2000 logged in the week and 2500 at the weekend, a
    # 1850 target, the watch at 2500: the watch/scale gap, the target
    # overshoot and the weekends, ranked by their weight in kcal a day.
    assert found["weekly_kg"] == 0 and not found["few_weigh_ins"], found
    assert keys[0] == "log_gap", keys
    assert {"over_target", "weekends"} <= set(keys), keys
    assert "unlogged" not in keys  # three days only
    weekends = next(r for r in found["reasons"] if r["key"] == "weekends")
    assert weekends["kcal"] == round(500 * 2 / 7), weekends
    # What to log, as logged: what the scale says the day costs, less 440.
    assert found["logged_target_kcal"] == found["observed"]["tdee_kcal"] - 440, found
    assert all(r["title"] and r["action"] for r in found["reasons"])
    # A waist going down comes first, as good news.
    for n, cm in ((30, 98.0), (1, 96.5)):
        conn.execute("INSERT INTO waist_measurements VALUES (?, ?, ?, 'x')",
                     (uid, (today - dt.timedelta(days=n)).isoformat(), cm))
    conn.commit()
    first = diagnose(conn, uid, when)["reasons"][0]
    assert first["key"] == "waist_down" and first["good"], first
    # Losing, or not on a cut: nothing to explain.
    db.set_setting(conn, uid, "weekly_weight_change_kg", "0")
    assert diagnose(conn, uid, when) is None
    db.set_setting(conn, uid, "weekly_weight_change_kg", "-0.4")
    for n in range(1, 29):
        conn.execute("UPDATE weight SET kg = ? WHERE uuid = ?", (88.5 + n * 0.08, f"w{n}"))
    conn.commit()
    assert diagnose(conn, uid, when) is None  # -0.56 kg a week: it moves
    print("weight_stall.py: all checks passed")
