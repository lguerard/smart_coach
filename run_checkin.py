#!/usr/bin/env python3
"""Cron entrypoint: a second and third daily touchpoint beyond the
morning coach run (run_coach.py) -- a morning "how did you sleep"
question, an afternoon hydration/steps pace check, and an evening
sleep-debt wind-down reminder.

Both stay SILENT when the user is on track: this is a nudge for a
real gap, not a running commentary that would just add notification
noise on top of the one guaranteed morning message.
"""

import datetime as dt
import sqlite3
import sys

import db
import desk
import metrics
import notify
import progress
import sent_log

# By this point in the afternoon, expect roughly this fraction of the
# daily hydration/step targets -- a tunable starting point, same
# posture as training.py's thresholds.
AFTERNOON_PACE_PCT = 0.6

# Sitting time by mid-afternoon that makes a desk break worth sending
# on its own, without a steps/hydration gap.
SEDENTARY_AFTERNOON_H = 7

SLEEP_DEBT_WINDOW_DAYS = 3
# Average sleep this far under target over the window triggers the
# evening nudge.
SLEEP_DEBT_HOURS_ALERT = 1.0


def _recent_avg_sleep_hours(
    conn: sqlite3.Connection, user_id: int, date: str,
    days: int = SLEEP_DEBT_WINDOW_DAYS,
) -> float | None:
    """Average sleep duration over the ``days`` nights before ``date``.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        date (str): ISO local date (today), excluded from the window.
        days (int): Window length.

    Returns:
        float | None: Average hours, or ``None`` if no night in the
        window has sleep data at all.
    """
    hours = []
    day = dt.date.fromisoformat(date) - dt.timedelta(days=1)
    for _ in range(days):
        sleep = metrics.sleep_for_date(conn, user_id, day.isoformat())
        if sleep.get("sleep_hours") is not None:
            hours.append(sleep["sleep_hours"])
        day -= dt.timedelta(days=1)
    return sum(hours) / len(hours) if hours else None


def _refresh_garmin_today(conn: sqlite3.Connection, user: dict) -> None:
    """Re-fetch today's Garmin rollups so the check-in reads this
    afternoon, not the 07:15 snapshot.

    The ingest runs once, in the morning, when today's steps and floors
    are close to zero -- so without this the 16:00 pace check compared a
    morning snapshot against an afternoon target and always found a gap.
    Best-effort: a Garmin failure leaves the check-in on what it has.
    """
    try:
        from ingest import garmin_api

        garmin_api.fetch_and_upsert(conn, user["id"], user["username"], days=1)
    except Exception as error:
        print(f"{user['username']}: garmin refresh skipped -- {error}")


def _desk_nudge(
    conn: sqlite3.Connection, user_id: int, today: str, language: str,
    behind: bool, wellness: dict,
) -> str:
    """One silent exercise for the afternoon message, or ``""``.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        today (str): ISO local date.
        language (str): ``fr`` or ``en``.
        behind (bool): Steps/hydration are behind pace.
        wellness (dict): Today's ``metrics.daily_wellness``.

    Returns:
        str: A line starting with a space-free label, or ``""`` when it
        is not a desk day or there is no reason to send one.
    """
    if not desk.desk_mode(conn, user_id, today):
        return ""
    flags = []
    if behind:
        flags.append("steps_low")
    sedentary = wellness.get("sedentary_seconds")
    if sedentary is not None and sedentary / 3600 >= SEDENTARY_AFTERNOON_H:
        flags.append("sedentary_high")
    if not flags:
        return ""
    entry = conn.execute(
        "SELECT status, tier FROM coach_log WHERE user_id = ? AND "
        "local_date = ? ORDER BY id DESC LIMIT 1", (user_id, today),
    ).fetchone()
    plan = desk.build_break(
        today, flags, (entry["tier"] if entry and entry["tier"] else "train"),
        entry["status"] if entry else None, language, items=1,
    )
    if not plan["items"]:
        return ""
    item = plan["items"][0]
    label = (
        "Pause bureau silencieuse" if language == "fr"
        else "Silent desk break"
    )
    return f"\n{label} : {item['name']} -- {item['how']}"


def afternoon_checkin(
    conn: sqlite3.Connection, user: dict, date: str | None = None,
) -> None:
    """Nudge if today's hydration or steps are meaningfully behind
    pace -- silent otherwise.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user (dict): Account row (needs ``id``).
        date (str | None): ISO local date to check; defaults to the
            real current date in the user's timezone. Overridable so
            this stays testable without a live clock.
    """
    user_id = user["id"]
    language = db.get_setting(conn, user_id, "language") or "fr"
    ntfy_topic = db.get_setting(conn, user_id, "ntfy_topic") or None
    if date is None:
        _refresh_garmin_today(conn, user)
    today = date or dt.datetime.now(
        metrics.local_tz(conn, user_id)
    ).date().isoformat()
    import life_modes
    travel = life_modes.active_travel(conn, user_id, today)
    if travel and travel.get("mute_nudges"):
        return
    wellness = metrics.daily_wellness(conn, user_id, today)
    targets = progress.macro_targets(conn, user_id, today)

    gaps_fr, gaps_en = [], []
    hydration_target = targets.get("hydration_target_ml")
    hydration_actual = wellness.get("hydration_ml_today") or 0
    if (
        hydration_target
        and hydration_actual < AFTERNOON_PACE_PCT * hydration_target
    ):
        missing_l = round(
            (AFTERNOON_PACE_PCT * hydration_target - hydration_actual)
            / 1000, 1,
        )
        gaps_fr.append(f"encore {missing_l}L d'eau pour etre au rythme")
        gaps_en.append(f"{missing_l}L water still needed to stay on pace")

    step_goal = wellness.get("step_goal")
    steps_actual = wellness.get("steps_today") or 0
    steps_behind = bool(
        step_goal and steps_actual < AFTERNOON_PACE_PCT * step_goal
    )
    if steps_behind:
        missing_steps = round(AFTERNOON_PACE_PCT * step_goal - steps_actual)
        gaps_fr.append(f"{missing_steps} pas de retard sur l'objectif")
        gaps_en.append(f"{missing_steps} steps behind goal")

    desk_line = _desk_nudge(
        conn, user_id, today, language,
        behind=steps_behind,
        wellness=wellness,
    )
    if not gaps_fr and not desk_line:
        return  # on track -- no nudge

    if gaps_fr:
        message = (
            "Point de 16h : " + ", ".join(gaps_fr) + "."
            if language == "fr" else
            "4pm check-in: " + ", ".join(gaps_en) + "."
        )
    else:
        message = (
            "Point de 16h : tu es reste assis longtemps." if language == "fr"
            else "4pm check-in: you have been sitting a long while."
        )
    message += desk_line
    sent_log.send(conn, user_id, "afternoon", message, topic=ntfy_topic)


def evening_checkin(
    conn: sqlite3.Connection, user: dict, date: str | None = None,
) -> None:
    """Nudge to wind down early if recent sleep is meaningfully short
    -- silent otherwise (including when there's not enough data yet).

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user (dict): Account row (needs ``id``).
        date (str | None): ISO local date to check from; defaults to
            the real current date in the user's timezone. Overridable
            so this stays testable without a live clock.
    """
    user_id = user["id"]
    language = db.get_setting(conn, user_id, "language") or "fr"
    ntfy_topic = db.get_setting(conn, user_id, "ntfy_topic") or None
    today = date or dt.datetime.now(
        metrics.local_tz(conn, user_id)
    ).date().isoformat()
    # Tonight's workout reaches the database only through Garmin: fetched
    # now, so a session done at 20:00 is not taken for a missed one.
    _refresh_garmin_today(conn, user)
    import life_modes

    # Away with the reminders off: no question about the session either.
    travel = life_modes.active_travel(conn, user_id, today)
    muted = bool(travel and travel.get("mute_nudges"))
    if not muted and not missed_prompt(conn, user, today):
        rating_prompt(conn, user, today)

    if not muted:
        lines = []
        avg_sleep = _recent_avg_sleep_hours(conn, user_id, today)
        if (
            avg_sleep is not None
            and avg_sleep < metrics.SLEEP_TARGET_HOURS - SLEEP_DEBT_HOURS_ALERT
        ):
            debt = round(metrics.SLEEP_TARGET_HOURS - avg_sleep, 1)
            lines.append(
                f"Dette de sommeil ~{debt}h sur les {SLEEP_DEBT_WINDOW_DAYS} "
                "derniers jours -- couche-toi tot ce soir."
                if language == "fr" else
                f"~{debt}h sleep debt over the last {SLEEP_DEBT_WINDOW_DAYS} "
                "days -- get to bed early tonight."
            )
        lines += _food_diary_lines(conn, user_id, today)
        if lines:
            sent_log.send(conn, user_id, "evening", "\n".join(lines),
                          topic=ntfy_topic)

    # Sunday evening weekly review summary (once per Sunday when enabled)
    if (
        dt.date.fromisoformat(today).weekday() == 6
        and db.get_setting(conn, user_id, "sunday_review_push") != "0"
    ):
        already = conn.execute(
            "SELECT 1 FROM sent_messages WHERE user_id = ? AND local_date = ? "
            "AND kind = 'weekly_review' LIMIT 1",
            (user_id, today),
        ).fetchone()
        if not already:
            import weekly_review

            rev = weekly_review.build_review(conn, user_id, today)
            msg = weekly_review.format_push_message(rev, language)
            sent_log.send(conn, user_id, "weekly_review", msg,
                          title="Smart Coach · Bilan", topic=ntfy_topic)


def _food_diary_lines(
    conn: sqlite3.Connection, user_id: int, today: str,
) -> list[str]:
    """Evening lines for someone who logs meals in a food diary app.

    MyFitnessPal hands the diary to Health Connect only when it syncs
    (opening the app does it), and Health Connect's nightly export runs
    at a time Android picks: a dinner logged but never synced before the
    export reaches the coach a day late, and the morning review counts
    the day short. Hence the reminder, unless ``remind_mfp_sync`` is
    "0" -- never with NutriTrace, read live. Either way, the goal to
    retype in the app when the coach's targets have moved.
    """
    import mfp_goals
    from ingest import nutritrace_api

    if not mfp_goals.logs_food(conn, user_id, today):
        return []
    lines = []
    if (not nutritrace_api.is_configured(conn, user_id)
            and db.get_setting(conn, user_id, "remind_mfp_sync") != "0"):
        lines.append("Après ton dernier repas, ouvre MyFitnessPal une fois : "
                     "il envoie ta journée à Health Connect avant l'export "
                     "de la nuit, sinon le bilan de demain sera incomplet.")
    drift = mfp_goals.drift_line(conn, user_id, today)
    if drift:
        lines.append(drift)
    return lines


RATING_LABELS = (("easy", "Trop facile"), ("right", "Bien"), ("hard", "Trop dure"))


def public_url(conn: sqlite3.Connection, user_id: int) -> str:
    """The address the phone reaches the dashboard at ('' if unknown)."""
    import os

    return (db.get_setting(conn, user_id, "public_url")
            or os.environ.get("PUBLIC_URL", "")).strip()


MISSED_LABELS = (("none", "Pas fait"), ("nowatch", "Fait sans montre"),
                 ("tomorrow", "Je la fais demain"))


def missed_prompt(
    conn: sqlite3.Connection, user: dict, today: str,
    now: dt.datetime | None = None,
) -> bool:
    """Evening question when tonight's session was planned and the watch
    recorded nothing once its slot is over: not done, done without the
    watch, or tomorrow (only when tomorrow is a rest day,
    missed_sessions.can_postpone). Replaces the rating question, which
    has nothing to rate.

    Returns:
        bool: Whether a notification was sent.
    """
    import missed_sessions
    import quick_links

    user_id = user["id"]
    question = missed_sessions.evening_question(conn, user_id, today)
    now = now or dt.datetime.now(metrics.local_tz(conn, user_id))
    if question is None or not missed_sessions.slot_over(conn, user_id, today, now):
        return False
    ntfy_topic = db.get_setting(conn, user_id, "ntfy_topic") or None
    label = question["label"].lower()
    text = (f"Pas de seance {label} enregistree ce soir. Qu'est-ce qui s'est "
            "passe ? Rien a rattraper si elle n'est pas faite : la prochaine "
            "reste au meme niveau.")
    base = public_url(conn, user_id)
    if not base:
        sent_log.send(conn, user_id, "missed",
                      text + " (Reponds dans Seances sur le site.)",
                      topic=ntfy_topic)
        return True
    choices = [(c, l) for c, l in MISSED_LABELS
               if c != "tomorrow" or question["can_postpone"]]
    actions = [
        {"action": "http", "label": label_fr, "method": "POST", "clear": True,
         "url": quick_links.missed_url(conn, user_id, base, today, choice)}
        for choice, label_fr in choices
    ]
    sent_log.send(conn, user_id, "missed", text, topic=ntfy_topic,
                  actions=actions, click=f"{base.rstrip('/')}/sessions#notes")
    return True


def rating_prompt(conn: sqlite3.Connection, user: dict, today: str) -> bool:
    """Evening question about tonight's session, with one-tap buttons.

    Sent once tonight's session can have happened (the evening check-in
    runs after the usual slot) and only when it is not rated yet. The
    three buttons are signed links (quick_links) to the dashboard, so
    rating needs no login and no app; without a known dashboard address
    the question still goes out, pointing to the Sessions page.

    Returns:
        bool: Whether a notification was sent.
    """
    import quick_links
    import training

    user_id = user["id"]
    row = next((
        r for r in training.rateable_sessions(conn, user_id, today, days=1)
        if r["date"] == today and r["rating"] is None
    ), None)
    if row is None:
        return False
    ntfy_topic = db.get_setting(conn, user_id, "ntfy_topic") or None
    label = training.SESSION_LABEL_FR.get(row["session_type"], row["session_type"])
    base = public_url(conn, user_id)
    text = (f"Comment etait ta seance {label.lower()} ce soir ? "
            "Ta note regle les prochaines : 'trop facile' la fait monter.")
    if not base:
        sent_log.send(conn, user_id, "rating",
                      text + " (Note-la dans Seances sur le site.)",
                      topic=ntfy_topic)
        return True
    actions = [
        {"action": "http", "label": label_fr, "method": "POST", "clear": True,
         "url": quick_links.rate_url(conn, user_id, base, today, rating)}
        for rating, label_fr in RATING_LABELS
    ]
    sent_log.send(
        conn, user_id, "rating", text, topic=ntfy_topic, actions=actions,
        click=f"{base.rstrip('/')}/sessions#notes",
    )
    return True


def sleep_prompt(conn: sqlite3.Connection, user: dict, today: str) -> bool:
    """Morning question: how was the night, with one-tap buttons.

    What the person says wins over the watch's score in the morning
    decision (training._sleep_vote) when it comes before the coach run.
    Off with "ask_sleep" = "0"; not sent once the night is rated.

    Returns:
        bool: Whether a notification was sent.
    """
    import quick_links
    import sleep_feedback

    user_id = user["id"]
    if db.get_setting(conn, user_id, "ask_sleep") == "0":
        return False
    if sleep_feedback.felt(conn, user_id, today):
        return False
    ntfy_topic = db.get_setting(conn, user_id, "ntfy_topic") or None
    text = ("Comment as-tu dormi ? Ta reponse compte plus que le score de "
            "la montre pour la seance du jour.")
    base = public_url(conn, user_id)
    if not base:
        sent_log.send(conn, user_id, "sleep",
                      text + " (Reponds sur l'accueil du site.)",
                      topic=ntfy_topic)
        return True
    actions = [
        {"action": "http", "label": sleep_feedback.BUTTON_FR[rating],
         "method": "POST", "clear": True,
         "url": quick_links.sleep_url(conn, user_id, base, today, rating)}
        for rating in sleep_feedback.RATINGS
    ]
    sent_log.send(
        conn, user_id, "sleep", text, topic=ntfy_topic, actions=actions,
        click=f"{base.rstrip('/')}/#sommeil",
    )
    return True


def morning_checkin(
    conn: sqlite3.Connection, user: dict, today: str | None = None,
) -> None:
    """The morning question about the night (``sleep_prompt``)."""
    import sleep_feedback

    today = today or dt.datetime.now(
        metrics.local_tz(conn, user["id"])).date().isoformat()
    # A line in the worker's log either way: a question that never
    # arrived has to be traceable to "sent", "answered" or "off".
    sent = sleep_prompt(conn, user, today)
    reason = ("sent" if sent
              else "off (ask_sleep)" if db.get_setting(
                  conn, user["id"], "ask_sleep") == "0"
              else "already answered"
              if sleep_feedback.felt(conn, user["id"], today) else "not sent")
    print(f"{user.get('username', user['id'])}: sleep question {reason}")


CHECKINS = {"morning": morning_checkin, "afternoon": afternoon_checkin,
            "evening": evening_checkin}


def main() -> None:
    """Run the requested check-in for every user account."""
    if len(sys.argv) < 2 or sys.argv[1] not in CHECKINS:
        sys.exit("Usage: run_checkin.py morning|afternoon|evening")
    checkin = CHECKINS[sys.argv[1]]

    conn = db.connect()
    db.init_db(conn)
    for user in db.all_users(conn):
        try:
            checkin(conn, dict(user))
        except Exception as error:
            print(f"{user['username']}: FAILED ({sys.argv[1]}) -- {error}")


if __name__ == "__main__" and sys.argv[1:] == ["--selfcheck"]:
    # The self-check runs only when asked: it used to be the whole
    # __main__, so cron's "run_checkin.py afternoon" ran these tests on a
    # scratch database and no check-in ever reached a phone.
    import subprocess
    import tempfile
    from pathlib import Path

    # A real run reaches main(): without a check-in name it says how to
    # call it, instead of silently passing tests.
    usage = subprocess.run([sys.executable, __file__], capture_output=True,
                           text=True, timeout=30)
    assert usage.returncode != 0 and "Usage" in usage.stderr, usage

    tmp = Path(tempfile.mkdtemp()) / "smart_coach.db"
    conn = db.connect(tmp)
    db.init_db(conn)
    uid = db.create_user(conn, "test", "password1234")
    user = dict(db.get_user(conn, uid))

    sent = []
    notify.notify = lambda text, title="Smart Coach", topic=None: sent.append(
        (text, topic),
    )
    buttons = []
    notify.notify_with_actions = (
        lambda text, actions, title="Smart Coach", topic=None, click=None:
        buttons.append((text, actions, click))
    )

    # Morning question about the night: three signed buttons, once.
    import quick_links
    import sleep_feedback

    assert sleep_prompt(conn, user, "2026-07-13")  # no address: plain text
    assert "accueil" in sent[-1][0] and buttons == [], sent
    db.set_setting(conn, uid, "public_url", "https://coach.example")
    assert sleep_prompt(conn, user, "2026-07-13")
    text, actions, click = buttons[-1]
    assert "dormi" in text and click == "https://coach.example/#sommeil", click
    assert [a["label"] for a in actions] == ["Mal", "Normal", "Bien"]
    sig = actions[0]["url"].rsplit("/", 1)[1]
    assert "/quick/sleep/" in actions[0]["url"] and quick_links.verify(
        conn, uid, "2026-07-13", "bad", sig, "2026-07-13", "sleep")
    sleep_feedback.record(conn, uid, "2026-07-13", "bad")
    assert not sleep_prompt(conn, user, "2026-07-13")  # answered already
    db.set_setting(conn, uid, "ask_sleep", "0")
    assert not sleep_prompt(conn, user, "2026-07-14")  # turned off
    db.set_setting(conn, uid, "ask_sleep", "1")
    db.set_setting(conn, uid, "public_url", "")
    sent.clear()
    buttons.clear()

    # Evening rating question: tonight's planned session, not rated yet.
    conn.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, 'x', '2026-07-13', "
        "'green', 'kettlebell', 2, 'm', 'train')", (uid,),
    )
    conn.commit()
    assert rating_prompt(conn, user, "2026-07-13")  # no address: plain text
    assert "Seances" in sent[-1][0] and buttons == [], sent
    db.set_setting(conn, uid, "public_url", "https://coach.example")
    assert rating_prompt(conn, user, "2026-07-13")
    text, actions, click = buttons[-1]
    assert [a["label"] for a in actions] == ["Trop facile", "Bien", "Trop dure"]
    assert all(a["method"] == "POST" and "/quick/rate/" in a["url"] for a in actions)
    assert click == "https://coach.example/sessions#notes", click
    # Rated already: nothing.
    conn.execute(
        "INSERT INTO session_feedback VALUES (?, '2026-07-13', 'kettlebell', "
        "'right', '')", (uid,),
    )
    conn.commit()
    assert not rating_prompt(conn, user, "2026-07-13")

    # Nothing recorded once the slot is over: "what happened?" instead,
    # with "tomorrow" only when tomorrow is a rest day in the plan.
    import missed_sessions

    late = dt.datetime(2026, 7, 15, 23, 30)
    conn.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, 'x', '2026-07-15', "
        "'green', 'lower_body', 3, 'm', 'train')", (uid,),
    )
    conn.commit()
    early = dt.datetime(2026, 7, 15, 6, 0)
    if not missed_sessions.slot_over(conn, uid, "2026-07-15", early):
        assert not missed_prompt(conn, user, "2026-07-15", now=early)  # not yet
    assert missed_prompt(conn, user, "2026-07-15", now=late)
    text, actions, click = buttons[-1]
    labels = [a["label"] for a in actions]
    assert labels[:2] == ["Pas fait", "Fait sans montre"], labels
    assert ("Je la fais demain" in labels) == missed_sessions.can_postpone(
        conn, uid, "2026-07-15"), labels
    assert all("/quick/missed/" in a["url"] for a in actions), actions
    assert "Pas de seance muscu bas du corps" in text, text
    # Answered: asked no more.
    missed_sessions.answer(conn, uid, "2026-07-15", "none", today="2026-07-15")
    assert not missed_prompt(conn, user, "2026-07-15", now=late)
    conn.execute("DELETE FROM session_done WHERE user_id = ?", (uid,))
    conn.execute("DELETE FROM coach_log WHERE user_id = ?", (uid,))
    conn.execute("DELETE FROM session_feedback WHERE user_id = ?", (uid,))
    conn.commit()
    sent.clear()

    # Afternoon: no data at all -- both targets unmet by definition,
    # but no crash, and a real gap message is sent.
    db.set_setting(conn, uid, "step_goal", "10000")
    db.set_setting(conn, uid, "hydration_target_ml_per_kg", "35")
    conn.execute(
        "INSERT INTO weight VALUES ('w1', ?, '2026-07-13T07:00:00+00:00', "
        "'2026-07-13', 80.0)", (uid,),
    )
    conn.commit()
    afternoon_checkin(conn, user, "2026-07-13")
    assert len(sent) == 1, sent
    assert "pas de retard" in sent[0][0] and "eau" in sent[0][0], sent

    # On pace -- silent.
    sent.clear()
    conn.execute(
        "INSERT INTO steps VALUES ('s1', ?, '2026-07-13T08:00:00+00:00', "
        "'2026-07-13T08:10:00+00:00', '2026-07-13', 8000)", (uid,),
    )
    conn.execute(
        "INSERT INTO hydration VALUES ('h1', ?, "
        "'2026-07-13T08:00:00+00:00', '2026-07-13T08:01:00+00:00', "
        "'2026-07-13', 2000)", (uid,),
    )
    conn.commit()
    afternoon_checkin(conn, user, "2026-07-13")
    assert sent == []

    # Evening: not enough sleep data yet -- silent.
    sent.clear()
    evening_checkin(conn, user, "2026-07-13")
    assert sent == []

    # 3 short nights -> sleep-debt nudge.
    for day_offset, hours in ((1, 5.0), (2, 5.5), (3, 5.0)):
        night = dt.date.fromisoformat("2026-07-13") - dt.timedelta(
            days=day_offset,
        )
        start = dt.datetime.combine(night, dt.time(23, 0))
        end = start + dt.timedelta(hours=hours)
        conn.execute(
            "INSERT INTO sleep_sessions (uuid, user_id, start_utc, "
            "end_utc, local_date) VALUES (?, ?, ?, ?, ?)",
            (
                f"night{day_offset}", uid, start.isoformat() + "+00:00",
                end.isoformat() + "+00:00", night.isoformat(),
            ),
        )
        conn.execute(
            "INSERT INTO sleep_stages VALUES (?, ?, ?, ?, 4)",
            (
                f"night{day_offset}", uid, start.isoformat() + "+00:00",
                end.isoformat() + "+00:00",
            ),
        )
    conn.commit()
    avg = _recent_avg_sleep_hours(conn, uid, "2026-07-13")
    assert avg is not None and 5.0 <= avg <= 5.5, avg
    evening_checkin(conn, user, "2026-07-13")
    assert len(sent) == 1, sent
    assert "Dette de sommeil" in sent[0][0], sent
    assert "MyFitnessPal" not in sent[0][0], sent  # no food diary yet

    # Meals come from MyFitnessPal: the same notification reminds to
    # open it so the day reaches Health Connect before the export.
    sent.clear()
    conn.execute(
        "INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, "
        "local_date, meal_type, calories, protein_g) VALUES ('n1', ?, 'x', "
        "'x', '2026-07-12', 3, 600, 30)", (uid,))
    conn.commit()
    evening_checkin(conn, user, "2026-07-13")
    assert len(sent) == 1 and "Dette de sommeil" in sent[0][0], sent
    assert "ouvre MyFitnessPal" in sent[0][0], sent
    sent.clear()
    db.set_setting(conn, uid, "remind_mfp_sync", "0")
    evening_checkin(conn, user, "2026-07-13")
    assert "ouvre MyFitnessPal" not in sent[0][0], sent
    db.set_setting(conn, uid, "remind_mfp_sync", "1")
    # Meals from NutriTrace (read live): no reminder to open MyFitnessPal,
    # but the goal to retype in the app still comes when it moved.
    import mfp_goals
    db.set_setting(conn, uid, "nutritrace_webhook_secret", "s")
    real_drift = mfp_goals.drift_line
    mfp_goals.drift_line = lambda *a: "Ton objectif a bougé : test"
    try:
        lines = _food_diary_lines(conn, uid, "2026-07-13")
    finally:
        mfp_goals.drift_line = real_drift
    assert lines == ["Ton objectif a bougé : test"], lines
    db.set_setting(conn, uid, "nutritrace_webhook_secret", "")
    conn.execute("DELETE FROM nutrition WHERE uuid = 'n1'")
    conn.commit()


    # Desk break in the afternoon message: a step gap on a weekday
    # carries one silent exercise; the same gap on a Sunday does not.
    sent.clear()
    db.set_setting(conn, uid, "step_goal", "10000")
    afternoon_checkin(conn, user, "2026-07-15")  # Wednesday, no steps
    assert "Pause bureau silencieuse" in sent[0][0], sent
    sent.clear()
    afternoon_checkin(conn, user, "2026-07-19")  # Sunday
    assert sent and "Pause bureau" not in sent[0][0], sent
    sent.clear()
    db.set_setting(conn, uid, "desk_job", "0")
    afternoon_checkin(conn, user, "2026-07-15")
    assert sent and "Pause bureau" not in sent[0][0], sent
    db.set_setting(conn, uid, "desk_job", "1")

    # Sitting all day alone is worth a message, with no pace gap at all.
    sent.clear()
    day = "2026-07-16"  # Thursday
    conn.execute(
        "INSERT INTO steps VALUES ('s16', ?, '2026-07-16T08:00:00+00:00', "
        "'2026-07-16T08:10:00+00:00', ?, 9000)", (uid, day),
    )
    conn.execute(
        "INSERT INTO hydration VALUES ('h16', ?, "
        "'2026-07-16T08:00:00+00:00', '2026-07-16T08:01:00+00:00', ?, 2500)",
        (uid, day),
    )
    conn.execute(
        "INSERT INTO garmin_daily_summary (user_id, local_date, "
        "sedentary_seconds) VALUES (?, ?, 9 * 3600)", (uid, day),
    )
    conn.commit()
    afternoon_checkin(conn, user, day)
    assert len(sent) == 1 and "assis" in sent[0][0], sent
    assert "Pause bureau silencieuse" in sent[0][0], sent
    # ...and little sitting with no gap stays silent.
    sent.clear()
    conn.execute(
        "UPDATE garmin_daily_summary SET sedentary_seconds = 3 * 3600 "
        "WHERE user_id = ?", (uid,),
    )
    conn.commit()
    afternoon_checkin(conn, user, day)
    assert sent == [], sent

    print("run_checkin.py: all checks passed (no live push sent)")


if __name__ == "__main__" and sys.argv[1:] != ["--selfcheck"]:
    main()
