#!/usr/bin/env python3
"""Holidays and trips end to end: the form, the days without a session,
the walk outside, the watch, the evening, and the way back. No live
call: no Garmin login, no calendar, no model, notifications caught."""

import datetime as dt
import os
import sys
import tempfile
from pathlib import Path

os.environ["SMART_COACH_DB"] = str(Path(tempfile.mkdtemp()) / "holiday.db")
os.environ["GARMIN_TOKEN_DIR"] = tempfile.mkdtemp()
os.environ["LLM_PROVIDER"] = "template"
os.environ.pop("ASSISTANT_OLLAMA_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
import exercise_library  # noqa: E402
import gcal  # noqa: E402
import habits  # noqa: E402
import life_modes  # noqa: E402
import metrics  # noqa: E402
import missed_sessions  # noqa: E402
import notify  # noqa: E402
import run_checkin  # noqa: E402
import run_coach  # noqa: E402
import training  # noqa: E402
from ingest import garmin_api  # noqa: E402

sent, events = [], []
notify.notify = lambda text, **kw: sent.append(text)
gcal.push_description = lambda username, name, day, template, desc, **kw: events.append(
    (day.isoformat(), template.get("title"), kw.get("title"), desc))


def _no_garmin(username):
    raise RuntimeError("no Garmin in tests")


garmin_api.get_client = _no_garmin

conn = db.connect()
db.init_db(conn)
UID = db.create_user(conn, "v", "pw-123456")
db.set_setting(conn, UID, "kettlebell_kg", "8")
db.set_setting(conn, UID, "calendar_name", "Sport")
USER = dict(db.get_user(conn, UID))
TODAY = dt.datetime.now(metrics.local_tz(conn, UID)).date()


def day(n):
    return (TODAY + dt.timedelta(days=n)).isoformat()


# Every day has a session: treadmill and legs in turn, treadmill today.
import json  # noqa: E402

plan = {}
for n in range(7):
    d = TODAY + dt.timedelta(days=n)
    kind = "treadmill" if n % 2 == 0 else "lower_body"
    plan[str(d.weekday())] = {"session_type": kind, "title": training.SESSION_LABEL_FR[kind],
                              "start": "20:00", "duration_min": 30}
db.set_setting(conn, UID, "schedule", json.dumps(plan))
training.set_level(conn, UID, "treadmill", 4)

from fastapi.testclient import TestClient  # noqa: E402

from web.app import app  # noqa: E402

web = TestClient(app)
web.post("/login", data={"username": "v", "password": "pw-123456"})
run_coach.run_for_user(conn, USER)
assert "Tapis" in sent[-1], sent[-1]
page = web.get("/").text
assert "Indiquer mes dates" in page and "Repos complet" in web.get("/programme").text

# A holiday from today: today is decided again, nothing is asked tonight.
sent.clear(), events.clear()
saved = web.post("/travel/add", data={"start_date": day(0), "end_date": day(3),
                                      "label": "Noël", "mode": "rest"}, follow_redirects=False)
assert saved.status_code == 303
assert [missed_sessions.day_template(conn, UID, day(n)).get("session_type") for n in range(6)] == [
    None, None, None, None, "treadmill", "lower_body"]
message = conn.execute("SELECT session_type, message FROM coach_log ORDER BY id DESC").fetchone()
assert message["session_type"] is None and "Vacances (Noël)" in message["message"], dict(message)
assert "Tapis" not in message["message"].split("Noël")[1], message["message"]
assert events and events[-1][1] == plan[str(TODAY.weekday())]["title"], events
assert events[-1][2].startswith("Vacances (Noël)"), events
sent.clear()
run_checkin.evening_checkin(conn, USER)
assert sent == [], sent
page = web.get("/").text
assert "Vacances (Noël)" in page and "repos complet" in page
assert "Faire la séance guidée" not in page
for path in ("/programme", "/seance", "/sessions", "/progress", "/settings", "/bilan"):
    assert web.get(path).status_code == 200, path
assert not missed_sessions.can_postpone(conn, UID, day(-1))
assert missed_sessions.evening_question(conn, UID, day(0)) is None


# The watch: the holiday's workouts go, the others stay.
class Watch:
    def __init__(self):
        self.on, self.n = {}, 0

    def upload_workout(self, workout):
        self.n += 1
        self.on[str(self.n)] = workout["workoutName"]
        return {"workoutId": self.n}

    def schedule_workout(self, workout_id, date):
        pass

    def delete_workout(self, workout_id):
        self.on.pop(str(workout_id), None)

    def get_scheduled_workouts(self, year, month):
        return {}


def on_watch():
    return [r["local_date"] for r in conn.execute(
        "SELECT local_date FROM garmin_planned_workouts WHERE user_id = ? ORDER BY 1", (UID,))]


trip = life_modes.active_travel(conn, UID, day(0))["id"]
life_modes.delete_travel(conn, UID, trip)
watch = Watch()
garmin_api.plan_week_ahead(conn, UID, watch, day(0))
assert day(1) in on_watch() and day(4) in on_watch(), on_watch()
life_modes.add_travel(conn, UID, day(0), day(3), "Noël", rest_only=True)
garmin_api.plan_week_ahead(conn, UID, watch, day(0))
assert on_watch() and min(on_watch()) == day(4), on_watch()
assert len(watch.on) == len(on_watch())

# Taken back: today's session comes back.
web.post(f"/travel/{life_modes.active_travel(conn, UID, day(0))['id']}/delete")
assert run_coach.planned_change(conn, UID) is None
assert conn.execute("SELECT session_type FROM coach_log ORDER BY id DESC").fetchone()[0] == "treadmill"

# Staying active: no kettlebell, a walk outside instead of the treadmill.
web.post("/travel/add", data={"start_date": day(0), "end_date": day(1), "label": "Alpes",
                              "mode": "active", "bodyweight_only": "1", "freeze_streak": "1"})
walk = training.user_session_values(conn, UID, "treadmill", 4, day(0))
assert walk["outdoor"] and walk["incline_pct"] == 0 and walk["duration_min"] >= 30, walk
assert not training.user_session_values(conn, UID, "treadmill", 4, day(2)).get("outdoor")
legs = training.user_session_values(conn, UID, "lower_body", 4, day(1))
assert not any("kg)" in v["name"] for v in legs["variants"].values()), legs
assert "Marche rapide dehors" in events[-1][3] and "inclinaison" not in events[-1][3], events[-1]
page = web.get("/").text
assert "Marche rapide dehors" in page
assert "Marche rapide dehors" in web.get("/seance").text
run_coach.run_for_user(conn, USER)
assert "marche rapide dehors" in sent[-1].lower() and "pente" not in sent[-1], sent[-1]
assert "no_treadmill" not in exercise_library.equipment_for(conn, UID, day(2))
# The level waits for the usual equipment, there and on the way back.
assert "deplacement" in training.progression_gate(conn, UID, "treadmill", day(0))
assert "deplacement" in training.progression_gate(conn, UID, "treadmill", day(2))
assert training.progress_hint(conn, UID, "treadmill", day(0), 4) is None
assert habits.weekday_record(conn, UID, day(1)) == {}

# Dates the wrong way round are refused, another account sees nothing.
bad = web.post("/travel/add", data={"start_date": day(3), "end_date": day(1), "mode": "rest"},
               follow_redirects=False)
assert "error=" in bad.headers["location"]
other = db.create_user(conn, "autre", "pw-123456")
assert missed_sessions.day_template(conn, other, day(0)).get("holiday") is None
print("selfcheck_holiday.py: all checks passed")
