#!/usr/bin/env python3
"""End-to-end Lumen Biometric OS & adaptive engines web integration self-check."""

import datetime as dt
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
TMP = Path(tempfile.mkdtemp())
os.environ["SMART_COACH_DB"] = str(TMP / "lumen_web.db")
os.environ["ASSISTANT_OLLAMA_URL"] = ""
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import db  # noqa: E402
import experiments  # noqa: E402
import metrics  # noqa: E402
from web import app as web_app  # noqa: E402


def main() -> None:
    conn = db.connect()
    db.init_db(conn)
    uid = db.create_user(conn, "laurent", "pw-lumen-1234", approved=True)
    db.set_setting(conn, uid, "height_cm", "180")
    db.set_setting(conn, uid, "age_years", "35")
    db.set_setting(conn, uid, "sex", "M")
    db.set_setting(conn, uid, "step_goal", "8500")

    tz = metrics.local_tz(conn, uid)
    today_d = dt.datetime.now(tz).date()
    today = today_d.isoformat()

    for i in range(10):
        d_date = today_d - dt.timedelta(days=i)
        d = d_date.isoformat()
        d_prev = (d_date - dt.timedelta(days=1)).isoformat()
        conn.execute(
            "INSERT INTO weight (uuid, user_id, time_utc, local_date, kg) VALUES (?, ?, ?, ?, ?)",
            (f"w-{i}", uid, f"{d}T07:30:00Z", d, 78.4 - i * 0.04),
        )
        conn.execute(
            "INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, local_date, meal_type, calories, protein_g, carbs_g, fat_g) "
            "VALUES (?, ?, ?, ?, ?, 'lunch', ?, ?, ?, ?)",
            (f"n-{i}", uid, f"{d}T12:30:00Z", f"{d}T12:50:00Z", d, 2100.0, 145.0, 210.0, 65.0),
        )
        conn.execute(
            "INSERT INTO sleep_sessions (uuid, user_id, start_utc, end_utc, local_date, sleep_score) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (f"s-{i}", uid, f"{d_prev}T22:30:00+00:00", f"{d}T06:00:00+00:00", d, 81),
        )
        conn.execute(
            "INSERT INTO sleep_stages (parent_uuid, user_id, stage_start_utc, stage_end_utc, stage_type) "
            "VALUES (?, ?, ?, ?, 5), (?, ?, ?, ?, 6), (?, ?, ?, ?, 4)",
            (
                f"s-{i}", uid, f"{d_prev}T22:45:00+00:00", f"{d_prev}T23:55:00+00:00",
                f"s-{i}", uid, f"{d}T03:00:00+00:00", f"{d}T04:10:00+00:00",
                f"s-{i}", uid, f"{d}T04:10:00+00:00", f"{d}T05:50:00+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO resting_heart_rate (uuid, user_id, time_utc, local_date, bpm) VALUES (?, ?, ?, ?, ?)",
            (f"rhr-{i}", uid, f"{d}T06:00:00Z", d, 52),
        )
        conn.execute(
            "INSERT INTO garmin_hrv (user_id, local_date, last_night_avg, weekly_avg, status) VALUES (?, ?, ?, ?, ?)",
            (uid, d, 64, 62, "BALANCED"),
        )
        conn.execute(
            "INSERT INTO garmin_training_readiness (user_id, local_date, score, level) VALUES (?, ?, ?, ?)",
            (uid, d, 78, "HIGH"),
        )

    conn.execute(
        "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, local_date, exercise_type, title) "
        "VALUES ('es-1', ?, ?, ?, ?, 56, 'Course Z2')",
        (uid, f"{today}T07:00:00+00:00", f"{today}T07:40:00+00:00", today),
    )
    conn.execute(
        "INSERT INTO exercise_hr_samples (exercise_uuid, user_id, epoch_utc, bpm) VALUES ('es-1', ?, ?, 134)",
        (uid, f"{today}T07:15:00+00:00"),
    )
    conn.execute(
        "INSERT INTO exercise_logs (user_id, local_date, session_type, move_key, move_name, set_index, weight_kg, reps, created_at) "
        "VALUES (?, ?, 'kettlebell', 'goblet_squat', 'Goblet Squat', 1, 16.0, 12, '2026-12-17T18:00:00Z')",
        (uid, today),
    )
    conn.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, session_type, level, message, tier) "
        "VALUES (?, ?, ?, 'green', 'kettlebell', 5, 'Bonne préparation aujourd''hui.', 'train')",
        (uid, f"{today}T06:45:00Z", today),
    )
    conn.commit()
    token = experiments.ensure_capture_token(conn, uid)
    conn.close()

    client = TestClient(web_app.app)

    # 1. Anonymous calls to JSON APIs get 401 JSON (never HTML login redirect)
    anon = client.get("/api/brain/state")
    assert anon.status_code == 401 and anon.json().get("error") == "login", anon.text

    # 2. Authenticate
    login = client.post(
        "/login",
        data={"username": "laurent", "password": "pw-lumen-1234"},
        follow_redirects=False,
    )
    assert login.status_code == 303, login.status_code

    # 3. Every main page renders 200 OK with Lumen chrome
    routes = (
        "/", "/sommeil", "/programme", "/sessions", "/muscles",
        "/repas", "/progress", "/body", "/trends", "/bilan",
        "/medicaments", "/rapport-medical", "/achievements",
        "/messages", "/data", "/settings",
    )
    for route in routes:
        resp = client.get(route)
        assert resp.status_code == 200, f"GET {route} -> {resp.status_code}"
        assert "lm-trust-drawer" in resp.text, f"Missing Lumen chrome on {route}"

    # Spot-check screen markers
    assert "cinema-hypno-svg" in client.get("/sommeil").text
    assert "periodization" in client.get("/programme").text
    assert "structural-balance" in client.get("/muscles").text
    assert "true-tdee" in client.get("/progress").text
    trends_html = client.get("/trends").text
    assert "biomarkers" in trends_html and "experiments" in trends_html
    assert "quickCaptureToken" in client.get("/settings").text

    # 4. Brain state, signals, overrides & sync approval
    st = client.get("/api/brain/state")
    assert st.status_code == 200
    st_json = st.json()
    assert "readiness" in st_json and "next_action" in st_json and "caffeine" in st_json

    sig = client.post(
        "/api/brain/signals",
        json={"storm_mode": "illness", "meeting_hours": 5, "desk_hours": 9, "tz_preset": "east3"},
    )
    assert sig.status_code == 200 and sig.json()["brain"]["storm"]["mode"] == "illness"

    ovr = client.post("/api/brain/override", json={"undo_kind": "illness"})
    assert ovr.status_code == 200 and ovr.json()["brain"]["overrides"].get("illness") is True

    app_sync = client.post("/api/brain/approve-sync", json={"sync_key": "watch-test"})
    assert app_sync.status_code == 200 and app_sync.json()["ok"] is True

    clr = client.post("/api/brain/overrides/clear", json={})
    assert clr.status_code == 200 and clr.json()["brain"]["overrides"] == {}

    # 5. Session Quick Capture & Bearer Webhook Quick Capture
    qc = client.post("/api/quick-capture", json={"text": "eau 500ml"})
    assert qc.status_code == 200 and qc.json()["ok"] is True

    bad_wh = client.post(
        "/api/quick-capture/laurent",
        headers={"Authorization": "Bearer wrong-token"},
        json={"text": "pas 1500"},
    )
    assert bad_wh.status_code == 401, bad_wh.status_code

    good_wh = client.post(
        "/api/quick-capture/laurent",
        headers={"Authorization": f"Bearer {token}"},
        json={"text": "pas 1500"},
    )
    assert good_wh.status_code == 200 and good_wh.json()["ok"] is True

    # 6. TDEE apply / reset
    tdee_res = client.post("/api/tdee/apply", json={"delta_kcal": 100, "force": True})
    assert tdee_res.status_code == 200 and tdee_res.json()["ok"] is True
    assert client.post("/api/tdee/reset", json={}).json()["ok"] is True

    # 7. Longevity Phase, Biomarkers, Blood Pressure & Medical Report render
    assert client.post("/api/longevity/phase", json={"phase": "cut", "weeks": 12}).json()["periodization"]["phase"] == "cut"
    bio_add = client.post("/api/longevity/biomarkers", json={"name": "ApoB", "value": 74.0, "unit": "mg/dL", "marker_key": "apob"})
    assert bio_add.status_code == 200 and len(bio_add.json()["biomarkers"]) == 1
    bid = bio_add.json()["id"]
    bp_add = client.post("/api/longevity/bp", json={"systolic": 118, "diastolic": 74, "pulse": 54})
    assert bp_add.status_code == 200 and bp_add.json()["latest_bp"]["status_fr"] == "Optimale"
    rep = client.get("/rapport-medical")
    assert rep.status_code == 200 and "ApoB" in rep.text and "118 / 74" in rep.text
    assert client.post(f"/api/longevity/biomarkers/{bid}/delete", json={}).json()["ok"] is True

    # 8. Joint Early-Warning & Form Cues
    j_res = client.post("/api/joints/set", json={"joint_key": "knee_l", "severity": 2, "note": "raide"})
    assert j_res.status_code == 200 and "quads" in j_res.json()["status"]["protected_muscles"]
    fc_res = client.post("/api/joints/form-cue", json={"exercise_key": "goblet_squat", "cue": "3s descente"})
    assert fc_res.status_code == 200 and "goblet_squat" in fc_res.json()["form_cues"]

    # 9. N=1 Experiments & Playbook lifecycle
    exp_start = client.post("/api/experiments/start", json={"protocol_key": "caffeine_14h", "target_days": 14})
    assert exp_start.status_code == 200
    eid = exp_start.json()["id"]
    assert client.post(f"/api/experiments/{eid}/log", json={"adhered": True}).json()["ok"] is True
    grad = client.post(f"/api/experiments/{eid}/graduate", json={}).json()
    assert grad["ok"] is True and len(grad["playbook"]) == 1
    rid = grad["playbook"][0]["id"]
    assert client.post(f"/api/playbook/{rid}/delete", json={}).json()["ok"] is True

    # 10. A session finished offline and sent after midnight counts for
    # the day it was done; a date out of range falls back to today.
    yday = (today_d - dt.timedelta(days=1)).isoformat()
    late = client.post("/seance/done", json={
        "session_type": "lower_body", "date": yday, "rpe": "right", "logs": []})
    assert late.status_code == 200 and late.json()["ok"], late.text
    conn = db.connect()
    rated = conn.execute(
        "SELECT local_date FROM session_feedback WHERE user_id = ? AND "
        "local_date = ?", (uid, yday)).fetchone()
    assert rated is not None, "offline session filed on the wrong day"
    client.post("/seance/done", json={
        "session_type": "lower_body", "date": "2001-01-01", "rpe": "easy", "logs": []})
    assert conn.execute(
        "SELECT 1 FROM session_feedback WHERE user_id = ? AND local_date = ?",
        (uid, today)).fetchone() is not None

    # 10b. Online form POST after midnight also preserves the page's date
    # within 2 days, and falls back to today when out of range.
    yday2 = (today_d - dt.timedelta(days=2)).isoformat()
    form_late = client.post("/seance/done", data={
        "session_type": "lower_body", "date": yday2,
        "rpe": "right", "logs_json": "[]"}, follow_redirects=False)
    assert form_late.status_code == 303
    assert conn.execute(
        "SELECT 1 FROM session_feedback WHERE user_id = ? AND local_date = ?",
        (uid, yday2)).fetchone() is not None
    client.post("/seance/done", data={
        "session_type": "lower_body", "date": "2001-01-01",
        "rpe": "hard", "logs_json": "[]"}, follow_redirects=False)
    row_today = conn.execute(
        "SELECT rating FROM session_feedback WHERE user_id = ? AND local_date = ?",
        (uid, today)).fetchone()
    assert row_today is not None and row_today["rating"] == "hard"

    # 11. A browser-filled password is never saved as the NutriTrace token,
    # and a refused token shows in Settings.
    bad = client.post("/settings/nutritrace", data={
        "action": "save", "nutritrace_url": "",
        "nutritrace_api_token": "Motdepasse123!"}, follow_redirects=False)
    assert bad.status_code == 303 and "Jeton+non+enregistr" in bad.headers["location"], bad.headers
    conn = db.connect()
    assert not (db.get_setting(conn, uid, "nutritrace_api_token") or "")
    db.set_setting(conn, uid, "nutritrace_api_token", "nt_pat_" + "B" * 43)
    db.set_setting(conn, uid, "nutritrace_api_error", "2026-12-18T09:00:00+00:00 HTTP 401")
    conn.commit()
    assert "refusé par NutriTrace" in client.get("/settings").text

    # 12. mental_stress >= 6 toggles valid stress_pro day tag.
    import life_modes

    stress_res = client.post("/api/brain/signals", json={"mental_stress": 8})
    assert stress_res.status_code == 200 and stress_res.json()["ok"] is True
    assert "stress_pro" in life_modes.tags_for_date(db.connect(), uid, today)

    print("selfcheck_lumen_web.py: all checks passed")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
