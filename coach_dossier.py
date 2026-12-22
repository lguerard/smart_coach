#!/usr/bin/env python3
"""Everything the app knows, small enough for a local model to read.

The brief (``coach_brief``) says what the morning message must say. The
dossier is what a coach who had read the whole file would have in mind:
the last days one by one, the weight against the plate, the links found
in the person's own data, what their answers taught, the days ahead, the
last messages so as not to repeat them. It is only given to the model on
the person's own server (``local_coach``).

Plain French lines, figures already computed and worded: the model has
nothing to calculate. Each section stands on its own -- one that fails or
has nothing to say is left out -- and they come most useful first, cut to
the room there is.

Left out on purpose: medicines, blood pressure and lab results (the
message goes out as a phone notification, through ntfy), and the body
photos, which no text model is ever given.
"""

import datetime as dt
import sqlite3
import sys
from typing import Optional

import db

DAYS = 10
MESSAGES = 3
MESSAGE_CHARS = 280
WEEKDAYS = ("lun", "mar", "mer", "jeu", "ven", "sam", "dim")
RATINGS = {"easy": "trop facile", "right": "bien", "hard": "trop dure"}
FELT = {"good": "bien dormi", "ok": "nuit normale", "bad": "mal dormi"}


def hours(minutes: float) -> str:
    minutes = round(minutes)
    return f"{minutes // 60} h {minutes % 60:02d}"


def _day(iso: str) -> str:
    return f"{WEEKDAYS[dt.date.fromisoformat(iso).weekday()]} {iso[8:10]}/{iso[5:7]}"


def _back(date: str, days: int) -> str:
    return (dt.date.fromisoformat(date) - dt.timedelta(days=days)).isoformat()


def _days(conn, user_id: int, date: str) -> str:
    """One line a day: food, steps, night, session."""
    import done_sessions
    import metrics
    import training

    yesterday = _back(date, 1)
    steps = metrics.steps_for_range(conn, user_id, yesterday, DAYS)
    lines = []
    for n in range(1, DAYS + 1):
        day = _back(date, n)
        food = conn.execute(
            "SELECT SUM(calories) AS kcal, SUM(protein_g) AS p FROM nutrition "
            "WHERE user_id = ? AND local_date = ?", (user_id, day)).fetchone()
        parts = []
        if food["kcal"]:
            parts.append(f"{round(food['kcal'])} kcal, {round(food['p'] or 0)} g de protéines")
        if steps.get(day):
            parts.append(f"{steps[day]} pas")
        slept = metrics.sleep_for_date(conn, user_id, day).get("sleep_hours")
        if slept:
            parts.append(f"nuit de {hours(slept * 60)}")
        log = conn.execute(
            "SELECT session_type, tier FROM coach_log WHERE user_id = ? AND "
            "local_date = ? ORDER BY id DESC LIMIT 1", (user_id, day)).fetchone()
        known = done_sessions.done_on(conn, user_id, day)
        planned = (training.SESSION_LABEL_FR.get(log["session_type"]) if log
                   and (log["tier"] or "train") == "train" else None)
        if known and known["session_type"] in training.SESSION_LABEL_FR:
            parts.append(f"fait : {training.SESSION_LABEL_FR[known['session_type']]}")
        elif known and known["source"] == "activity" and planned and not known.get("activity"):
            parts.append(f"fait : {planned}")
        elif planned:
            parts.append(f"pas fait : {planned}")
        others = done_sessions.other_activities(conn, user_id, day)
        if others:
            parts.append("autres activités : " + ", ".join(
                f"{a['name']} {a['minutes']} min" for a in others))
        if parts:
            lines.append(f"{_day(day)} : " + " ; ".join(parts))
    return "\n".join(lines)


def _weight(conn, user_id: int, date: str) -> str:
    import progress
    import waist
    import weight_stall

    observed = progress.observed_tdee(conn, user_id, date)
    targets = progress.macro_targets(conn, user_id, date)
    lines = []
    if targets.get("calorie_target_kcal"):
        lines.append(f"objectif : {targets['calorie_target_kcal']} kcal et "
                     f"{targets.get('protein_target_g', '?')} g de protéines par jour")
    if observed:
        lines.append(
            f"sur {observed['weeks']} semaines : {observed['intake_kcal']} kcal notées par "
            f"jour, poids {observed['weekly_kg']:+.2f} kg par semaine"
            + (f", dépense réelle environ {observed['tdee_kcal']} kcal"
               if observed["precise"] else " (trop peu de pesées pour en dire plus)"))
    stall = weight_stall.diagnose(conn, user_id, date)
    if stall:
        lines.append("le poids ne bouge pas ; causes probables : " + " / ".join(
            f"{r['title']} ({r['evidence']})" for r in stall["reasons"][:2]))
    measure = waist.trend(conn, user_id, date)
    if measure:
        lines.append(f"tour de taille {measure['latest_cm']:g} cm, "
                     f"{measure['change_cm']:+.1f} cm en {measure['days']} jours")
    return "\n".join(lines)


def _links(conn, user_id: int, date: str) -> str:
    import correlations

    found = correlations.analyze(conn, user_id, date, days=90).get("insights") or []
    return "\n".join(i["summary_fr"] for i in found[:3])


def _learned(conn, user_id: int, date: str) -> str:
    import move_memory
    import training

    lines = []
    for kind, label in training.SESSION_LABEL_FR.items():
        steps = move_memory.offsets(conn, user_id, kind, date)
        if not steps:
            continue
        values = training.user_session_values(
            conn, user_id, kind, training.get_level(conn, user_id, kind), date)
        for slot, step in steps.items():
            name = (values.get("variants") or {}).get(slot, {}).get("name")
            if name:
                lines.append(f"{name} ({label}) : trouvé {'facile' if step > 0 else 'dur'}, "
                             f"{'monte' if step > 0 else 'allégé'} à part")
    avoided = move_memory.avoided(conn, user_id)
    if avoided:
        lines.append("exercices qu'il évite : " + ", ".join(m["name"] for m in avoided[:5]))
    return "\n".join(lines)


def _sessions(conn, user_id: int, date: str) -> str:
    import missed_sessions
    import training
    import workout_logs

    lines = []
    # Known done, or rated: a planned one nobody did is in the days above.
    rows = [r for r in training.rateable_sessions(conn, user_id, _back(date, 1), days=14)
            if r["done"] or r["rating"]]
    for row in rows[:5]:
        rating = RATINGS.get(row["rating"])
        lines.append(f"{_day(row['date'])} : "
                     f"{training.SESSION_LABEL_FR.get(row['session_type'], row['session_type'])}"
                     f", niveau {row['level']}" + (f", notée « {rating} »" if rating else ""))
    streak = missed_sessions.streak(conn, user_id, _back(date, 1))
    if streak > 1:
        lines.append(f"{streak} séances prévues faites d'affilée")
    for pr in workout_logs.week_prs(conn, user_id, _back(date, 14), date)[:3]:
        done = (f"{pr['weight_kg']:g} kg × {pr['reps']}" if pr["weight_kg"] and pr["reps"]
                else f"{pr['reps'] or pr['duration_sec']}")
        lines.append(f"record le {_day(pr['local_date'])} : {pr['move_name']}, {done}")
    return "\n".join(lines)


def _ahead(conn, user_id: int, date: str) -> str:
    import missed_sessions
    import training

    lines = []
    for n in range(1, 4):
        day = (dt.date.fromisoformat(date) + dt.timedelta(days=n)).isoformat()
        kind = missed_sessions.day_template(conn, user_id, day).get("session_type")
        lines.append(f"{_day(day)} : {training.SESSION_LABEL_FR.get(kind, 'repos') if kind else 'repos'}")
    return "\n".join(lines)


def _shape(conn, user_id: int, date: str) -> str:
    import muscles
    import training_load

    lines = []
    for table, column, label, unit in (
            ("resting_heart_rate", "bpm", "pouls au repos", "bpm"),
            ("garmin_hrv", "last_night_avg", "variabilité cardiaque", "ms")):
        rows = [r["v"] for r in conn.execute(
            f"SELECT AVG({column}) AS v FROM {table} WHERE user_id = ? AND "
            f"local_date BETWEEN ? AND ? AND {column} IS NOT NULL GROUP BY "
            "local_date ORDER BY local_date DESC", (user_id, _back(date, 28), date))]
        if len(rows) >= 7:
            lines.append(f"{label} : {round(rows[0])} {unit}, "
                         f"{round(sum(rows) / len(rows))} en moyenne sur 4 semaines")
    load = training_load.latest_training_load(conn, user_id)
    if load and load["local_date"] >= _back(date, 3):
        lines.append("charge des dernières semaines : " + (
            "fatigue accumulée" if load["tsb"] < -10 else
            "bien reposé" if load["tsb"] > 10 else "équilibrée"))
    tired = [muscles.MUSCLES.get(k, k) for k, m in muscles.muscle_fatigue(
        conn, user_id, date)["muscles"].items() if m["state"] == "fatigued"]
    if tired:
        lines.append("muscles encore fatigués : " + ", ".join(tired))
    return "\n".join(lines)


def _tags(conn, user_id: int, date: str) -> str:
    import life_modes

    names = {key: tag["label"].lower() for key, tag in life_modes.TAG_KEYS.items()}
    lines = []
    for n in range(0, 4):
        tags = life_modes.tags_for_date(conn, user_id, _back(date, n))
        if tags:
            lines.append(f"{_day(_back(date, n))} : " + ", ".join(names.get(t, t) for t in tags))
    for row in conn.execute(
        "SELECT local_date, rating FROM sleep_feedback WHERE user_id = ? AND "
        "local_date >= ? ORDER BY local_date DESC", (user_id, _back(date, 4))):
        lines.append(f"{_day(row['local_date'])} : {FELT.get(row['rating'], row['rating'])}")
    return "\n".join(lines)


def _said(conn, user_id: int, date: str) -> str:
    rows = conn.execute(
        "SELECT local_date, message FROM coach_log WHERE user_id = ? AND "
        "local_date < ? AND message IS NOT NULL AND id IN (SELECT MAX(id) FROM "
        "coach_log WHERE user_id = ? GROUP BY local_date) ORDER BY local_date "
        "DESC LIMIT ?", (user_id, date, user_id, MESSAGES)).fetchall()
    return "\n".join(f"{_day(r['local_date'])} : {' '.join(r['message'].split())[:MESSAGE_CHARS]}…"
                     for r in rows)


SECTIONS = (
    ("poids_et_assiette", _weight), ("jour_par_jour", _days),
    ("seances_recentes", _sessions), ("deja_dit_ces_jours_ci", _said),
    ("forme", _shape), ("liens_dans_ses_donnees", _links),
    ("ce_que_ses_retours_ont_appris", _learned), ("ressenti_et_evenements", _tags),
    ("jours_a_venir", _ahead),
)


def build(
    conn: sqlite3.Connection, user_id: int, date: str, room: Optional[int] = None,
) -> str:
    """The dossier's text, in at most ``room`` characters: whole lines
    only, the first sections first."""
    out, used = [], 0
    for name, section in SECTIONS:
        try:
            text = section(conn, user_id, date).strip()
        except Exception as error:  # noqa: BLE001 -- the rest still helps
            print(f"dossier: {name} skipped -- {type(error).__name__}: {error}",
                  file=sys.stderr)
            continue
        if not text:
            continue
        kept = [f"## {name}"]
        for line in text.splitlines():
            if room is not None and used + len(line) + len(kept[0]) + 3 > room:
                break
            kept.append(line)
            used += len(line) + 1
        if len(kept) > 1:
            used += len(kept[0]) + 1
            out += kept
    return "\n".join(out)


if __name__ == "__main__":
    import contextlib
    import io
    import tempfile
    from pathlib import Path

    conn = db.connect(Path(tempfile.mkdtemp()) / "dossier.db")
    db.init_db(conn)
    uid = db.create_user(conn, "d", "pw-123456")
    other = db.create_user(conn, "o", "pw-123456")
    errors = io.StringIO()
    with contextlib.redirect_stderr(errors):
        assert isinstance(build(conn, uid, "2026-12-22"), str)  # an empty account
    assert errors.getvalue() == "", errors.getvalue()
    for n in range(1, 40):
        d = _back("2026-12-22", n)
        conn.execute("INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, local_date, "
                     "meal_type, calories, protein_g) VALUES (?, ?, 'x', 'x', ?, 1, 2087, 113)",
                     (f"n{n}", uid, d))
        conn.execute("INSERT INTO weight VALUES (?, ?, ?, ?, 88.4)",
                     (f"w{n}", uid, d + "T06:00:00+00:00", d))
        conn.execute("INSERT INTO resting_heart_rate VALUES (?, ?, ?, ?, 57)",
                     (f"r{n}", uid, d + "T06:00:00+00:00", d))
        conn.execute("INSERT INTO sleep_sessions (uuid, user_id, start_utc, end_utc, local_date) "
                     "VALUES (?, ?, ?, ?, ?)", (f"s{n}", uid, _back(d, 1) + "T22:17:00+00:00",
                                               d + "T05:00:00+00:00", d))
        conn.execute("INSERT INTO sleep_stages VALUES (?, ?, ?, ?, 4)",
                     (f"s{n}", uid, _back(d, 1) + "T22:17:00+00:00", d + "T05:00:00+00:00"))
    conn.execute("INSERT INTO coach_log (user_id, created_at, local_date, status, session_type, "
                 "level, message, tier) VALUES (?, 'x', '2026-12-21', 'green', 'kettlebell', 3, "
                 "'Couche-toi vers 22:38.', 'train')", (uid,))
    conn.execute("INSERT INTO coach_log (user_id, created_at, local_date, status, session_type, "
                 "level, message, tier) VALUES (?, 'x', '2026-12-20', 'green', 'kettlebell', 3, "
                 "'SECRET DE L AUTRE', 'train')", (other,))
    conn.execute("INSERT INTO session_done (user_id, local_date, session_type, created_at) "
                 "VALUES (?, '2026-12-21', 'kettlebell', 'x')", (uid,))
    conn.commit()
    with contextlib.redirect_stderr(errors):
        text = build(conn, uid, "2026-12-22")
    assert errors.getvalue() == "", errors.getvalue()
    for wanted in ("2087 kcal, 113 g", "nuit de 6 h 4", "fait : Kettlebell", "le poids ne bouge pas",
                   "pouls au repos : 57 bpm", "22:38", "## jours_a_venir"):
        assert wanted in text, (wanted, text)
    assert "SECRET" not in text and "medic" not in text.lower(), text
    short = build(conn, uid, "2026-12-22", room=500)
    assert len(short) <= 520 and short.startswith("## poids_et_assiette"), len(short)
    print("coach_dossier.py: all checks passed")
