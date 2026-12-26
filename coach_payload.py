#!/usr/bin/env python3
"""The data the coaching message is written from, in one place.

The morning run (run_coach.py) and the dashboard's regenerate button
both feed the LLM. They used to build their payloads separately, so every
signal added to one was missing from the other: a regenerated message
silently lost yesterday's activity, the illness watch and the remaining
budget the morning one had. One builder means a regenerated message is
the same message with a different phrasing, not a poorer one.
"""

import day_review
import db
import desk
import life_modes
import metrics
import progress
import sleep_analysis
import training


def build_payload(
    conn, user_id: int, today: str, language: str, today_session: dict,
    illness: dict, weekly: dict | None = None, wellness: dict | None = None,
    nutrition: dict | None = None, weather_today: dict | None = None,
) -> dict:
    """Assemble everything ``llm.coach`` is given.

    Parameters:
        conn: smart_coach db connection.
        user_id (int): Owning user.
        today (str): ISO local date.
        language (str): ``fr`` or ``en``.
        today_session (dict): ``training.session_payload`` output.
        illness (dict): ``training.illness_watch`` output.
        weekly (dict | None): ``progress.weekly_progress``, when the
            caller already has it.
        wellness (dict | None): ``metrics.daily_wellness`` for today,
            when the caller already has it.
        nutrition (dict | None): ``metrics.nutrition_for_date`` for
            today, when the caller already has it.
        weather_today (dict | None): Best-effort weather context.

    Returns:
        dict: The payload, JSON-serialisable.
    """
    wellness = wellness if wellness is not None else metrics.daily_wellness(
        conn, user_id, today,
    )
    nutrition = nutrition if nutrition is not None else (
        metrics.nutrition_for_date(conn, user_id, today)
    )
    weekly = weekly if weekly is not None else progress.weekly_progress(
        conn, user_id, today,
    )
    # What would make tonight's session go up next -- so a session that
    # stays the same comes with a way forward, not just "maintained".
    scheduled = today_session.get("scheduled_type") or today_session.get("type")
    if (
        today_session.get("tier", "train") == "train"
        and scheduled in training.SESSION_LABEL_FR
        and today_session.get("level") is not None
        and "progress_hint" not in today_session
    ):
        hint = training.progress_hint(
            conn, user_id, scheduled, today, today_session["level"],
        )
        if hint:
            today_session = {**today_session, "progress_hint": hint}
    desk_break = desk.break_for_day(
        conn, user_id, today, today_session.get("tier", "train"),
        today_session.get("status"), language,
    )
    since_last = None
    if (
        today_session.get("tier", "train") == "train"
        and scheduled in training.SESSION_LABEL_FR
        and today_session.get("level") is not None
    ):
        since_last = day_review.since_last_session(
            conn, user_id, today, scheduled, today_session["level"],
            today_session.get("values") or {},
        )
    import coach_brain
    import experiments as exp_mod
    import habits
    import joint_prehab
    import longevity
    import tdee_engine

    injuries = life_modes.active_injuries(conn, user_id, today)
    travel = life_modes.active_travel(conn, user_id, today)
    tags = life_modes.tags_for_date(conn, user_id, today)
    memories = life_modes.active_memories(conn, user_id, today)
    brain = coach_brain.compute(conn, user_id, today)
    tdee_info = tdee_engine.compute_tdee(conn, user_id, today)
    period = longevity.periodization_state(conn, user_id, today)
    joints = joint_prehab.today_status(conn, user_id, today)
    active_exp = exp_mod.active_experiment(conn, user_id, today)
    playbook = exp_mod.list_playbook(conn, user_id)
    return {
        "date": today,
        "language": language,
        # Yesterday's session (planned, done, minutes, rating) and what
        # is different tonight from the last session of the same type.
        "yesterday_training": day_review.yesterday_training(conn, user_id, today),
        # Last night read from the heart rate, beyond the watch's score.
        **({"night": night} if (night := sleep_analysis.night(
            conn, user_id, today)) else {}),
        # The two weeks of nights (the Sommeil page), reduced to one or
        # two points for this morning.
        **({"sleep_trend": trend} if (trend := sleep_analysis.morning_trend(
            sleep_analysis.period(conn, user_id, today), today)) else {}),
        **({"since_last_session": since_last} if since_last else {}),
        # "texte" (written by the model, the default) or "fiche" (the
        # same points assembled without a model).
        "message_style": db.get_setting(conn, user_id, "message_style") or "texte",
        # Who writes it: "auto" (the local model when there is one),
        # "ollama" or "claude" (llm.provider_chain).
        "message_writer": db.get_setting(conn, user_id, "message_writer") or "auto",
        "wellness_today": wellness,
        # The morning run fires just after wake-up, so wellness_today's
        # movement counters are still ~0. Yesterday's are the ones that
        # actually say something at this hour -- same reason
        # weekly_progress.nutrition_yesterday exists.
        "activity_yesterday": metrics.activity_yesterday(
            conn, user_id, today,
        ),
        # Yesterday judged against the person's own goals, with the
        # verdicts already computed (see metrics.movement_summary).
        "movement_yesterday": metrics.movement_summary(
            conn, user_id, today,
        ),
        "nutrition_today": nutrition,
        "weekly_progress": weekly,
        "today_session": today_session,
        "today_targets": progress.macro_targets(conn, user_id, today),
        "illness_watch": illness,
        # Precomputed rather than left to the LLM: the message quotes
        # what is LEFT to eat today, and this project never asks the
        # model to do arithmetic on figures it is meant to repeat.
        "today_remaining": progress.remaining_today(conn, user_id, today),
        # Silent exercises for a shared office, picked from the same
        # movement flags; absent on weekends or with desk_job off.
        **({"desk_break": desk_break} if desk_break else {}),
        # The kettlebell has become too light (training.heavier_bell_hint).
        **({"heavier_bell": hint} if (hint := training.heavier_bell_hint(
            conn, user_id)) else {}),
        **({"weather_today": weather_today} if weather_today else {}),
        **({"active_injuries": [
            {"zone": x["label"], "note": x["note"], "jusqu_au": x["end_date"]}
            for x in injuries
        ]} if injuries else {}),
        **({"active_travel": {
            "label": travel["label"], "jusqu_au": travel["end_date"],
            "poids_du_corps": bool(travel.get("bodyweight_only")),
            "repos_complet": bool(travel.get("rest_only")),
        }} if travel else {}),
        **({"day_tags_today": tags} if tags else {}),
        **({"coach_memories": [m["note"] for m in memories]} if memories else {}),
        "live_brain": {
            "readiness": brain["readiness"],
            "confidence_pct": brain["confidence_pct"],
            "caffeine_at_bed_mg": brain["caffeine"]["caffeine_at_bed_mg"],
            "wind_down": brain["caffeine"]["wind_down"],
            "storm_mode": brain["storm"]["mode"],
        },
        **({"true_tdee": {
            "kcal": tdee_info["true_tdee_kcal"],
            "confidence_pct": tdee_info["confidence_pct"],
            "locked": tdee_info["locked"],
            "sensor_gap_kcal": tdee_info["sensor_gap_kcal"],
        }} if tdee_info.get("true_tdee_kcal") else {}),
        "periodization": {
            "phase": period["label"],
            "week": f"{period['week']}/{period['total_weeks']}",
        },
        **({"joint_alerts": [a["reason"] for a in joints["alerts"]]} if joints.get("alerts") else {}),
        **({"active_experiment": {
            "title": active_exp["title"],
            "day": f"{active_exp['day_num']}/{active_exp['target_days']}",
        }} if active_exp else {}),
        # A weekday whose session is skipped more often than not.
        **({"habit": habit} if today_session.get("tier", "train") == "train"
           and scheduled in training.SESSION_LABEL_FR
           and (habit := habits.for_morning(conn, user_id, today)) else {}),
        **({"playbook_rules": [r["rule"] for r in playbook[:5]]} if playbook else {}),
        **metrics.history_snapshot(conn, user_id, today),
    }
