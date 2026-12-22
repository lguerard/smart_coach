#!/usr/bin/env python3
"""Self-check for run_coach.run_for_user with every outside world stubbed.

The pure decision is tested in training.py; this checks the part around
it -- that what plan_day decides is what the calendar, the watch, the
message payload and coach_log are actually given. The reported failure
was exactly there: a red morning at level 0 produced the same level-0
treadmill session on the calendar, the watch and the message every day.
"""

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import coach_payload  # noqa: E402
import db  # noqa: E402
import desk  # noqa: E402
import gcal  # noqa: E402
import llm  # noqa: E402
import metrics  # noqa: E402
import notify  # noqa: E402
import run_coach  # noqa: E402
import training  # noqa: E402
from ingest import garmin_api  # noqa: E402

calls: dict = {}


def _reset() -> None:
    calls.clear()
    calls.update(pushed=[], retired=[], calendar=[], titles=[], payloads=[], sent=[],
                 week=[])


def _install(wellness: dict) -> None:
    metrics.daily_wellness = lambda conn, uid, day: dict(wellness)
    llm.coach = lambda payload, local=None: (
        calls["payloads"].append(payload) or "message du coach"
    )
    notify.notify = lambda text, **kw: calls["sent"].append(text)

    def _service(username):
        raise RuntimeError("no calendar in tests")

    gcal.get_calendar_service = _service
    gcal.push_description = lambda username, name, day, template, desc, **kw: (
        calls["calendar"].append(desc), calls["titles"].append(kw.get("title"))
    )
    garmin_api.get_client = lambda username: object()

    def _sync(conn, uid, client, day, kind, level=0, values=None):
        if kind is None:
            calls["retired"].append(True)
            return "removed"
        calls["pushed"].append((kind, level, dict(values or {})))
        return "created"

    garmin_api.sync_planned_workout = _sync
    garmin_api.plan_week_ahead = lambda conn, uid, client, day: (
        calls["week"].append(day) or {"created": [], "removed": []}
    )
    # Every weekday the same treadmill slot: the check must not depend
    # on which day of the week it is run.
    all_days = {
        "session_type": "treadmill", "title": "Tapis", "start": "20:00",
        "duration_min": 30,
    }
    training.schedule_for_user = lambda conn, uid: {
        day: dict(all_days) for day in range(7)
    }


def _user():
    conn = db.connect(Path(tempfile.mkdtemp()) / "run.db")
    db.init_db(conn)
    uid = db.create_user(conn, "runner", "password1234")
    db.set_setting(conn, uid, "calendar_name", "Sport")
    return conn, {"id": uid, "username": "runner"}


def _logged(conn, uid):
    return conn.execute(
        "SELECT * FROM coach_log WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (uid,),
    ).fetchone()


if __name__ == "__main__":
    desk.DESK_WEEKDAYS = range(7)  # whatever day the check runs on
    # A red morning at level 0, no illness: an active uphill walk,
    # everywhere (watch, calendar, message, log).
    _reset()
    _install({"sleep_score": 40, "training_readiness_score": 20})
    conn, user = _user()
    run_coach.run_for_user(conn, user)
    stype, level, values = calls["pushed"][0]
    assert stype == "recovery" and values == \
        training.ACTIVE_RECOVERY_VALUES, calls  # 35 min, under the 40-min cap
    assert calls["retired"] == [], calls
    assert calls["week"], "the week ahead is planned every morning"
    assert calls["calendar"][0].startswith("RECUPERATION"), calls
    # The event title says it too: never "Tapis" above a walk.
    assert calls["titles"][0].startswith("Marche active 35 min"), calls
    assert "annulé" in calls["titles"][0], calls
    session = calls["payloads"][0]["today_session"]
    assert session["type"] == "recovery", session
    assert session["scheduled_type"] == "treadmill", session
    # Red day: the desk break is gentle (no strength set).
    brk = calls["payloads"][0]["desk_break"]
    assert brk["gentle_only"] and brk["items"], brk
    assert all(i["kind"] != "strength" for i in brk["items"]), brk
    row = _logged(conn, user["id"])
    assert row["tier"] == training.TIER_RECOVERY and row["tier_reason"], dict(row)
    assert row["recovery_kind"] == training.RECOVERY_ACTIVE, dict(row)
    # The walk is kept as asked, for the history per session.
    assert json.loads(row["values_json"])["speed_kmh"] == (
        training.ACTIVE_RECOVERY_VALUES["speed_kmh"]), dict(row)
    # The payload carries the same blocks a regenerated message gets.
    for key in ("activity_yesterday", "illness_watch", "today_remaining",
                "movement_yesterday"):
        assert key in calls["payloads"][0], key

    # Declared illness: rest. Nothing pushed, yesterday's workout taken
    # off the watch, the calendar says rest, the log says rest.
    _reset()
    _install({"sleep_score": 40, "training_readiness_score": 20})
    conn, user = _user()
    today = dt.datetime.now(metrics.local_tz(conn, user["id"])).date()
    training.set_sick(conn, user["id"], today.isoformat(), 3)
    run_coach.run_for_user(conn, user)
    assert calls["pushed"] == [] and calls["retired"] == [True], calls
    assert calls["calendar"][0].startswith("REPOS"), calls
    assert calls["titles"][0].startswith("Repos ("), calls
    assert calls["payloads"][0]["today_session"]["type"] == "rest"
    row = _logged(conn, user["id"])
    assert row["tier"] == training.TIER_REST, dict(row)
    assert row["values_json"] is None, dict(row)

    # A rest day is not a skipped session, and asks no feedback.
    snapshot = metrics.history_snapshot(conn, user["id"], today.isoformat())
    assert all(
        a["tier"] != "train" for a in snapshot["adherence_last_7_days"]
        if a["date"] == today.isoformat()
    ), snapshot["adherence_last_7_days"]

    # Regenerating from the log rebuilds the same plan, same payload
    # shape, and changes no level.
    plan = training.plan_from_log(
        conn, user["id"], today.isoformat(),
        training.schedule_for_user(conn, user["id"])[0], row,
    )
    assert plan["tier"] == training.TIER_REST, plan
    payload = coach_payload.build_payload(
        conn, user["id"], today.isoformat(), "fr",
        training.session_payload(plan, {"title": "Tapis"}, "fr"),
        training.illness_watch(conn, user["id"], today.isoformat()),
    )
    assert payload["today_session"]["type"] == "rest", payload
    assert "activity_yesterday" in payload and "illness_watch" in payload

    # The planning changed after the morning run (treadmill -> kettlebell
    # today): the day is redone for the new session -- watch, calendar,
    # message, a new log row -- and only once.
    _reset()
    _install({"sleep_score": 80, "training_readiness_score": 70})
    conn, user = _user()
    run_coach.run_for_user(conn, user)
    assert calls["pushed"][0][0] == "treadmill", calls
    assert run_coach.planned_change(conn, user["id"]) is None
    assert run_coach.replan_today(conn, user) is None
    kettlebell_day = {"session_type": "kettlebell", "title": "Kettlebell",
                      "start": "20:00", "duration_min": 30}
    training.schedule_for_user = lambda conn, uid: {
        day: dict(kettlebell_day) for day in range(7)}
    assert run_coach.planned_change(conn, user["id"]) == ("treadmill", "kettlebell")
    _reset()
    assert run_coach.replan_today(conn, user) == "Kettlebell a la maison"
    assert calls["pushed"][0][0] == "kettlebell", calls
    assert calls["sent"] and "Planning modifie : Kettlebell a la maison ce " \
        "soir au lieu de Tapis" in calls["sent"][-1], calls["sent"]
    assert _logged(conn, user["id"])["session_type"] == "kettlebell"
    # Kept for the Messages page, as a replan.
    kept = conn.execute(
        "SELECT kind, text FROM sent_messages WHERE user_id = ? ORDER BY "
        "id DESC LIMIT 1", (user["id"],)).fetchone()
    assert kept["kind"] == "replan" and "Planning modifie" in kept["text"], dict(kept)
    assert run_coach.planned_change(conn, user["id"]) is None
    assert run_coach.replan_today(conn, user) is None  # once

    # A bad night with one other red signal holds the session: it is not
    # replaced by a walk any more (it takes two real red signals).
    _reset()
    _install({"sleep_score": 82, "training_readiness_score": 20})
    conn, user = _user()
    import sleep_feedback

    today = dt.datetime.now(metrics.local_tz(conn, user["id"])).date().isoformat()
    sleep_feedback.record(conn, user["id"], today, "bad")
    metrics.daily_wellness = lambda c, uid, day: {
        "sleep_score": 82, "training_readiness_score": 20, "sleep_felt": "bad"}
    run_coach.run_for_user(conn, user)
    row = _logged(conn, user["id"])
    assert row["tier"] == training.TIER_TRAIN and row["status"] == "yellow", dict(row)

    # Yesterday's food corrected by hand: the message is written again
    # from the right figures and sent again, the decision unchanged.
    import nutrition_fixes

    yesterday = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    nutrition_fixes.set_fix(conn, user["id"], yesterday, "2327", "101")
    calls["sent"].clear()
    calls["payloads"].clear()
    llm.coach = lambda payload, local=None: (calls["payloads"].append(payload)
                                 or "message corrige")
    before = _logged(conn, user["id"])
    assert run_coach.rewrite_message(
        conn, user["id"], today, send_note="Message du matin corrige") == "message corrige"
    # The trial (--essai) shows the same message and stores nothing.
    stored = dict(_logged(conn, user["id"]))
    sent = len(calls["sent"])
    assert run_coach.try_message(conn, user["id"], today) == "message corrige"
    assert dict(_logged(conn, user["id"])) == stored and len(calls["sent"]) == sent
    after = _logged(conn, user["id"])
    assert after["message"] == "message corrige" and after["id"] == before["id"]
    assert (after["level"], after["tier"]) == (before["level"], before["tier"])
    assert "Message du matin corrige\n\nmessage corrige" in calls["sent"][-1], calls["sent"]
    food = calls["payloads"][-1]["weekly_progress"]["nutrition_yesterday"]["actual"]
    assert round(food["calories_kcal"]) == 2327, food
    # Without a note (Home's "Reecrire"): rewritten, not sent.
    calls["sent"].clear()
    run_coach.rewrite_message(conn, user["id"], today)
    assert calls["sent"] == []

    # The morning push's "Mauvaises donnees" button opens Home's form.
    assert run_coach.wrong_data_action(conn, user["id"]) is None  # no address
    db.set_setting(conn, user["id"], "public_url", "https://coach.example/")
    action = run_coach.wrong_data_action(conn, user["id"])
    assert action == [{"action": "view", "label": "Mauvaises donnees",
                       "url": "https://coach.example/#donnees-hier",
                       "clear": False}], action

    print("selfcheck_run_coach.py: all checks passed (no live call made)")
