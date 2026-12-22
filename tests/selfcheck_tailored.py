#!/usr/bin/env python3
"""The tailored session end to end, through the web pages: answers given
move by move change the next session and not today's, an avoided move
gives way, the short version, and the day that keeps being skipped.
Nothing is sent anywhere (no Garmin login, no calendar)."""

import datetime as dt
import json
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ["SMART_COACH_DB"] = str(Path(tempfile.mkdtemp()) / "tailored.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
import habits  # noqa: E402
import metrics  # noqa: E402
import move_memory  # noqa: E402
import training  # noqa: E402

conn = db.connect()
db.init_db(conn)
UID = db.create_user(conn, "t", "pw-123456")
db.create_user(conn, "autre", "pw-123456")
db.set_setting(conn, UID, "kettlebell_kg", "8")

from fastapi.testclient import TestClient  # noqa: E402

from web.app import app  # noqa: E402

web = TestClient(app)
web.post("/login", data={"username": "t", "password": "pw-123456"})
TODAY = dt.datetime.now(metrics.local_tz(conn, UID)).date()
D = TODAY.isoformat()
NEXT = (TODAY + dt.timedelta(days=14)).isoformat()  # the same weekly alternatives


def log(day, kind="lower_body", level=4):
    conn.execute("INSERT INTO coach_log (user_id, created_at, local_date, status, "
                 "session_type, level, message, tier) VALUES (?, ?, ?, 'green', ?, ?, "
                 "'m', 'train')", (UID, f"{day}T07:45:00+00:00", day, kind, level))
    conn.commit()


# The plan of today agrees with the log: a leg day.
schedule = {str(k): {**v, "session_type": None, "title": "Repos"}
            for k, v in training.schedule_for_user(conn, UID).items()}
schedule[str(TODAY.weekday())].update(session_type="lower_body", title="Jambes")
db.set_setting(conn, UID, "schedule", json.dumps(schedule))
training.set_level(conn, UID, "lower_body", 4)
log(D)


def session(day):
    return training.user_session_values(conn, UID, "lower_body", 4, day)


before, coming = session(D), session(NEXT)
page = web.get("/seance").text
assert "Exercice par exercice" in page and 'data-fb-slot="squats"' in page
squat = before["variants"]["squats"]["key"]
hinge = before["variants"]["single_leg_deadlift_per_leg"]["key"]

# Done, squat easy, one move to avoid; nonsense is ignored.
done = web.post("/seance/done", data={
    "session_type": "lower_body", "date": D, "rpe": "right",
    "logs_json": json.dumps([{"move_key": squat, "slot": "squats", "asked": 8, "reps": 8,
                              "set_index": 1, "weight_kg": 8}]),
    "moves_json": json.dumps([
        {"slot": "squats", "planned": squat, "done": squat, "verdict": "easy"},
        {"slot": "single_leg_deadlift_per_leg", "planned": hinge, "done": hinge, "avoid": True},
        {"slot": "../x", "planned": squat}, 7, None])}, follow_redirects=False)
assert done.status_code == 303
assert session(D) == before
after = session(NEXT)
assert after["squats"] > coming["squats"], (after, coming)
assert after["variants"]["single_leg_deadlift_per_leg"]["key"] != hinge
programme = web.get("/programme").text
assert "au-dessus" in programme and "Exercices que tu évites" in programme
assert "à la place de" in programme

# The same answers for a session done with the watch, then taken back.
form = web.get(f"/seance/ressenti?date={D}")
assert form.status_code == 200 and 'name="v:squats"' in form.text
web.post("/seance/ressenti", data={"date": D, "rating": "right", "v:squats": "hard"})
assert move_memory.offsets(conn, UID, "lower_body") == {"squats": -1}
assert move_memory.avoided(conn, UID) == []
web.post("/programme/forget", data={"session_type": "lower_body", "slot": "squats"})
assert move_memory.offsets(conn, UID, "lower_body") == {}
for bad in ("nope", "1999-01-01", (TODAY + dt.timedelta(days=3)).isoformat()):
    assert web.get(f"/seance/ressenti?date={bad}", follow_redirects=False).status_code == 303
    assert web.post("/seance/ressenti", data={"date": bad}, follow_redirects=False).status_code == 303

# The short version, on Home and in the guided session, and back.
assert "Version courte" in web.get("/").text
web.post("/today/short", data={"on": "1"})
assert habits.is_short(conn, UID, D) and session(D)["rounds"] < before["rounds"]
home = web.get("/").text
assert "Séance complète" in home
assert re.search(rf"environ {session(D)['duration_min']} min", web.get("/seance").text)
web.post("/today/short", data={"on": "0"})
assert session(D) == before

# The same weekday skipped for weeks: said on Home, moved in one click.
for week in range(1, 7):
    log((TODAY - dt.timedelta(weeks=week)).isoformat())
one = (TODAY - dt.timedelta(weeks=6)).isoformat()
conn.execute("INSERT INTO session_done (user_id, local_date, session_type, created_at) "
             "VALUES (?, ?, 'lower_body', 'x')", (UID, one))
conn.commit()
wd = TODAY.weekday()
home = web.get("/").text
assert f"Le {habits.DAYS_FR[wd]} ne te va pas" in home and "a sauté 5 fois sur 6" in home
for data in ({"from": "x"}, {"from": "9", "to": "1"}, {}):
    assert web.post("/habits/move", data=data, follow_redirects=False).status_code == 303
web.post("/habits/keep", data={"from": str(wd)})
assert "ne te va pas" not in web.get("/").text
db.set_setting(conn, UID, habits.KEEP_KEY, "")
to = habits.skipped_day(conn, UID, D)["to"]["weekday"]
assert habits.move_day(conn, UID, wd, to)
plan = training.schedule_for_user(conn, UID)
assert plan[to]["session_type"] == "lower_body" and plan[wd]["session_type"] is None

# The other account learned nothing.
other = TestClient(app)
other.post("/login", data={"username": "autre", "password": "pw-123456"})
for path in ("/", "/programme", "/seance", "/sessions", "/progress"):
    assert other.get(path).status_code == 200, path
    assert web.get(path).status_code == 200, path
print("selfcheck_tailored.py: all checks passed")
