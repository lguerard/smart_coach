#!/usr/bin/env python3
"""Cron entrypoint: compute today's session + progress, get a
coaching message, update the calendar, push a notification -- for
every user account.

Run after run_ingest.py. Structurally the same pipeline as
garmin-coach's coach.py:main(), but every input now comes from
smart_coach's own db (Health Connect derived, plus Garmin API for
exercise/sleep/wellness -- see ingest/garmin_api.py) instead of live
Garmin Connect API calls at coaching time, and the payload
additionally carries progress.weekly_progress() so the message can
speak to actual weight/muscle-gain progress, not just today's
snapshot. Also applies the deload guardrail on top of the daily +-1
level adjustment, pushes tonight's session to the watch as a Garmin
workout, and checks/announces achievement unlocks. One user's failure
(e.g. an expired Calendar token) doesn't block the others.
"""

import datetime as dt
import json
import sys

import achievements
import coach_payload
import db
import gcal
import llm
import local_coach
import metrics
import missed_sessions
import progress
import sent_log
import session_history
import training
import watch_sync
import training_load
import weather
from ingest import garmin_api


def run_for_user(conn, user: dict, note: str | None = None) -> None:
    """Run the daily pipeline for a single user.

    Parameters:
        note (str | None): A line put before the message (a replan says
            why the day's session changed).
    """
    user_id = user["id"]
    username = user["username"]
    language = db.get_setting(conn, user_id, "language") or "fr"
    ntfy_topic = db.get_setting(conn, user_id, "ntfy_topic") or None
    today = dt.datetime.now(metrics.local_tz(conn, user_id)).date().isoformat()

    wellness = metrics.daily_wellness(conn, user_id, today)
    nutrition = metrics.nutrition_for_date(conn, user_id, today)
    weekly = progress.weekly_progress(conn, user_id, today)

    # Two-way watch sync: edits made in Garmin Connect to the planned
    # workouts go into the programme BEFORE today's session is built,
    # so this morning sends them back instead of overwriting them.
    # Best-effort: no Garmin, no import, the morning still runs.
    watch_client = None
    try:
        watch_client = garmin_api.get_client(username)
        watch_sync.import_watch_edits(conn, user_id, watch_client, today)
    except Exception as error:  # noqa: BLE001
        print(f"watch_sync: import skipped: {error}", file=sys.stderr)

    # The whole training decision (illness, level, deload, rest or
    # recovery instead of a session) lives in training.plan_day: this
    # pipeline only carries it out on the calendar, the watch and the
    # phone.
    illness = training.illness_watch(conn, user_id, today)
    # The plan's day, or a missed session moved onto this rest day.
    template = missed_sessions.day_template(conn, user_id, today)
    # Yesterday's TSB (today's isn't computed until after this pipeline
    # runs, see the training_load call below) -- lets the guardrail force
    # a deload on accumulated fatigue alone, not just 3 reds in a row.
    latest_load = training_load.latest_training_load(conn, user_id)
    plan = training.plan_day(
        conn, user_id, today, template, wellness, illness,
        tsb=latest_load["tsb"] if latest_load else None,
        language=language,
    )
    today_session = training.session_payload(plan, template, language)
    session_type = plan["session_type"]
    status, level, tier = plan["status"], plan["level"], plan["tier"]
    values = plan["values"]
    calendar_note = None
    workout_note = None

    if session_type is not None:
        # Calendar update happens this morning for tonight's session,
        # so it should reflect everything the coach knows today, not
        # just the workout numbers -- append a short, deterministic
        # nutrition/hydration nudge (no LLM call, so it's never blocked
        # on or delayed by the coaching-message step below).
        description = plan["description"]
        nudge = progress.format_nutrition_nudge(
            weekly["nutrition_yesterday"], language,
        )
        calendar_description = f"{description}\n{nudge}" if nudge else description
        calendar_name = db.get_setting(conn, user_id, "calendar_name")
        if not calendar_name:
            calendar_note = (
                "(Calendrier non configure: reglez calendar_name dans "
                "les Reglages)"
            )
        else:
            push_template = template
            if tier != training.TIER_REST:
                try:
                    # Real life first: if tonight's usual slot conflicts
                    # with something already on the user's day (a
                    # meeting, travel...), move the session rather than
                    # silently double-booking. Best-effort -- a failure
                    # here just keeps the original template time.
                    service = gcal.get_calendar_service(username)
                    busy_calendar = (
                        db.get_setting(conn, user_id, "busy_calendar_name")
                        or "primary"
                    )
                    new_start, moved = gcal.find_available_start(
                        service, busy_calendar,
                        dt.date.fromisoformat(today), template,
                        values.get("duration_min") or template["duration_min"],
                    )
                    if moved:
                        push_template = {**template, "start": new_start}
                        moved_note = (
                            f"(Horaire deplace a {new_start} -- journee "
                            "chargee)" if language == "fr"
                            else f"(Moved to {new_start} -- busy day)"
                        )
                        calendar_description = (
                            f"{calendar_description}\n{moved_note}"
                        )
                except Exception:
                    pass
            try:
                # A rest day keeps its slot with the rest note in it,
                # rather than leaving yesterday's prescription on the
                # calendar: the event must say what the message says.
                gcal.push_description(
                    username, calendar_name,
                    dt.date.fromisoformat(today), push_template,
                    calendar_description,
                    duration_min=values.get("duration_min"),
                    title=training.tier_event_title(
                        tier, template["title"], values,
                    ),
                )
            except Exception as error:
                calendar_note = f"(Calendrier non mis a jour: {error})"


    elif template.get("holiday") and template["cancelled"].get("session_type"):
        # The week's own event of the day says it is a holiday.
        calendar_name = db.get_setting(conn, user_id, "calendar_name")
        if calendar_name:
            try:
                gcal.push_description(
                    username, calendar_name, dt.date.fromisoformat(today),
                    template["cancelled"], "Vacances : pas de seance aujourd'hui.",
                    title=f"{template['title']} - {template['cancelled']['title']} annulé")
            except Exception as error:
                calendar_note = f"(Calendrier non mis a jour: {error})"

    # The watch carries the whole week. Today's workout is only replaced
    # when this morning's decision differs from what is already on it
    # (rest, a recovery walk, a level change); the coming days are each
    # pushed once, at their planned level, and wait for their own
    # morning.
    try:
        watch_client = watch_client or garmin_api.get_client(username)
        kind = (
            None if session_type is None or tier == training.TIER_REST
            else "recovery" if tier == training.TIER_RECOVERY
            else session_type
        )
        garmin_api.sync_planned_workout(
            conn, user_id, watch_client, today, kind, level or 0, values,
        )
        garmin_api.plan_week_ahead(conn, user_id, watch_client, today)
    except Exception as error:
        workout_note = f"(Entrainement non envoye a la montre: {error})"

    weather_today = None
    city = db.get_setting(conn, user_id, "city")
    if city:
        try:
            weather_today = weather.today_weather(
                city, tz=metrics.local_tz(conn, user_id).key,
            )
        except Exception:
            weather_today = None  # best-effort context only

    payload = coach_payload.build_payload(
        conn, user_id, today, language, today_session, illness,
        weekly=weekly, wellness=wellness, nutrition=nutrition,
        weather_today=weather_today,
    )

    message = llm.coach(payload, local=local_coach.Local(
        conn, user_id, username, today))
    writer = getattr(message, "writer", None)
    if calendar_note:
        message = f"{message}\n{calendar_note}"
    if workout_note:
        message = f"{message}\n{workout_note}"

    conn.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier, tier_reason, level_reason, "
        "recovery_kind, values_json, writer) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            user_id, dt.datetime.now(dt.timezone.utc).isoformat(), today,
            status, session_type, level, message, tier,
            "; ".join(plan["tier_reasons"]) or None, plan["level_reason"],
            plan.get("recovery_kind"),
            json.dumps(session_history.snapshot(values), ensure_ascii=False)
            if values and tier != training.TIER_REST else None, writer,
        ),
    )
    conn.commit()

    # Recomputed after today's coach_log/exercise rows land, since
    # today's level feeds today's daily_load.
    training_load.compute_training_load(conn, user_id, today)

    # Small continuous XP drip from today's status (idempotent, safe
    # even if this pipeline is ever re-run for the same date).
    achievements.grant_daily_status_xp(conn, user_id, today, status)

    # Daily quests: yesterday's done after the last look at the page
    # earn their XP now; today's three are picked now the day is planned.
    import quests

    yesterday = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    quests.award(conn, user_id, yesterday)
    quests.pick(conn, user_id, today, refresh=True)

    # Achievement checks read coach_log (streaks/comebacks), so this
    # runs after today's row is committed -- an Xbox-style toast pops
    # before the daily message, celebration first.
    unlocked = achievements.check_and_unlock(conn, user_id, today)
    title = "Succes debloque !" if language == "fr" else "Achievement Unlocked!"
    if len(unlocked) > 2:
        # Many at once (new trophies meeting a long history): one push,
        # not a burst of them.
        names = [f"{achievements.ACHIEVEMENTS[k]['icon']} "
                 f"{achievements.ACHIEVEMENTS[k]['name_fr' if language == 'fr' else 'name_en']}"
                 for k in unlocked]
        sent_log.send(
            conn, user_id, "achievement",
            (f"{len(unlocked)} trophees d'un coup : " if language == "fr"
             else f"{len(unlocked)} achievements at once: ") + ", ".join(names),
            title=title, topic=ntfy_topic,
        )
        unlocked = []
    for key in unlocked:
        definition = achievements.ACHIEVEMENTS[key]
        name = definition["name_fr" if language == "fr" else "name_en"]
        desc = definition["desc_fr" if language == "fr" else "desc_en"]
        sent_log.send(
            conn, user_id, "achievement",
            f"{definition['icon']} {name} -- {desc}", title=title,
            topic=ntfy_topic,
        )

    # The push always opens with the deterministic day budget, so the
    # numbers reach the phone even if the LLM phrases around them.
    header = progress.format_plan_header(payload["today_targets"], language)
    body = f"{note}\n\n{message}" if note else message
    sent_log.send(
        conn, user_id, "replan" if note else "morning",
        f"{header}\n{body}" if header else body, topic=ntfy_topic,
        actions=wrong_data_action(conn, user_id),
    )
    print(f"{username}: {message}")


def wrong_data_action(conn, user_id: int) -> list | None:
    """The morning message's "Mauvaises donnees" button: it opens Home's
    form for yesterday's food as MyFitnessPal shows it, which corrects
    the day and writes the message again (nutrition_fixes). None
    without a known dashboard address."""
    import run_checkin

    base = run_checkin.public_url(conn, user_id)
    if not base:
        return None
    return [{"action": "view", "label": "Mauvaises donnees",
             "url": f"{base.rstrip('/')}/#donnees-hier", "clear": False}]


def planned_change(conn, user_id: int) -> tuple[str | None, str | None] | None:
    """(this morning's session type, the planning's now) when the
    planning for today was changed after the morning run; else None."""
    today = dt.datetime.now(metrics.local_tz(conn, user_id)).date().isoformat()
    entry = conn.execute(
        "SELECT session_type FROM coach_log WHERE user_id = ? AND "
        "local_date = ? ORDER BY id DESC LIMIT 1", (user_id, today),
    ).fetchone()
    if entry is None:
        return None  # the morning has not run: it will use the planning
    now = missed_sessions.day_template(conn, user_id, today).get("session_type")
    return None if entry["session_type"] == now else (entry["session_type"], now)


def replan_today(conn, user: dict) -> str | None:
    """Redo today when its planned session changed after the morning run.

    Changing the planning in Settings used to leave this morning's
    decision in place -- the watch, the calendar and "Envoyer sur la
    montre" kept the old session. The whole day is decided again for
    the new session (its own level, the same morning signals): a new
    coach_log row replaces the morning's, the watch and the calendar
    follow, and the message is sent again. The old session's level is
    left as it is.

    Returns:
        str | None: The new session's label, or None when nothing had
        to change.
    """
    change = planned_change(conn, user["id"])
    if change is None:
        return None
    labels = training.SESSION_LABEL_FR
    old, new = (labels.get(t, "repos") if t else "pas de seance" for t in change)
    run_for_user(conn, user, note=f"Planning modifie : {new} ce soir au lieu "
                                  f"de {old}. Voici la journee mise a jour.")
    return new


def _write_again(conn, user_id: int, date: str):
    """The day's message written from the data as it is now, nothing
    stored: ``(message, payload, entry)``, or None before the morning run."""
    entry = conn.execute(
        "SELECT * FROM coach_log WHERE user_id = ? AND local_date = ? "
        "ORDER BY id DESC LIMIT 1", (user_id, date),
    ).fetchone()
    if entry is None:
        return None
    language = db.get_setting(conn, user_id, "language") or "fr"
    template = missed_sessions.day_template(conn, user_id, date)
    plan = training.plan_from_log(conn, user_id, date, template, entry)
    payload = coach_payload.build_payload(
        conn, user_id, date, language,
        training.session_payload(plan, template, language),
        training.illness_watch(conn, user_id, date),
    )
    owner = db.get_user(conn, user_id)
    message = llm.coach(payload, local=local_coach.Local(
        conn, user_id, owner["username"] if owner else "", date))
    return message, payload, entry


def try_message(conn, user_id: int, date: str) -> str | None:
    """What the message would read now (``--essai``): shown, never
    stored nor sent."""
    written = _write_again(conn, user_id, date)
    return written[0] if written else None


def rewrite_message(
    conn, user_id: int, date: str, send_note: str | None = None,
) -> str | None:
    """Write today's message again from the data as it is now, the
    morning's decision unchanged (no level, calendar or watch moves);
    with ``send_note``, push it again, that note first.

    Used by Home's "Reecrire" button and after a food day is corrected
    (nutrition_fixes): the morning message had been written from a day
    Health Connect had not received in full.

    Returns:
        str | None: The new message, or None before the morning run.
    """
    written = _write_again(conn, user_id, date)
    if written is None:
        return None
    message, payload, entry = written
    conn.execute(
        "UPDATE coach_log SET message = ?, writer = ?, created_at = ? WHERE "
        "id = ? AND user_id = ?",
        (message, getattr(message, "writer", None),
         dt.datetime.now(dt.timezone.utc).isoformat(), entry["id"], user_id),
    )
    conn.commit()
    if send_note is not None:
        language = db.get_setting(conn, user_id, "language") or "fr"
        header = progress.format_plan_header(payload["today_targets"], language)
        body = f"{send_note}\n\n{message}" if send_note else message
        sent_log.send(
            conn, user_id, "morning",
            f"{header}\n{body}" if header else body,
            topic=db.get_setting(conn, user_id, "ntfy_topic") or None,
        )
    return message


def main() -> None:
    """Run the daily pipeline for every user account.

    One user's failure (e.g. an expired Calendar token) doesn't block
    the others -- but a silent morning should still mean cron trouble,
    not a swallowed error, so failures are collected and re-raised
    together after every user has had their turn.
    """
    conn = db.connect()
    db.init_db(conn)
    failures = []
    for user in db.all_users(conn):
        username = user["username"]
        try:
            run_for_user(conn, dict(user))
        except Exception as error:
            try:
                ntfy_topic = db.get_setting(conn, user["id"], "ntfy_topic") or None
                sent_log.send(
                    conn, user["id"], "error",
                    f"Coach failed for {username}: {error}",
                    title="Smart Coach ERROR", topic=ntfy_topic,
                )
            except Exception:
                pass
            print(f"{username}: FAILED -- {error}")
            failures.append((username, error))
    if failures:
        names = ", ".join(name for name, _ in failures)
        raise RuntimeError(f"Coach failed for: {names}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--replan"]:
        # After changing today's planning: redo today for whoever's
        # planning no longer matches this morning's decision.
        connection = db.connect()
        db.init_db(connection)
        for account in db.all_users(connection):
            done = replan_today(connection, dict(account))
            print(f"{account['username']}: "
                  + (f"replanned -> {done}" if done else "nothing to replan"))
    elif sys.argv[1:2] == ["--essai"]:
        # Today's message, written now and only shown.
        connection = db.connect()
        db.init_db(connection)
        accounts = [dict(a) for a in db.all_users(connection)
                    if len(sys.argv) < 3 or a["username"] == sys.argv[2]]
        if not accounts:
            sys.exit("Compte inconnu.")
        account = accounts[0]
        day = dt.datetime.now(metrics.local_tz(connection, account["id"])).date().isoformat()
        text = try_message(connection, account["id"], day)
        if text is None:
            sys.exit(f"{account['username']} : le coach n'a pas encore tourne aujourd'hui.")
        print(f"[{account['username']}, ecrit par {llm.writer_name(text.writer)}]\n\n{text}")
    else:
        main()
