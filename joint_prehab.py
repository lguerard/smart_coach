#!/usr/bin/env python3
"""Joint Early-Warning, Auto-Prehab Routine Synthesis & Biomechanical Cues."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from typing import Any, Optional

import db

JOINTS: tuple[tuple[str, str, str], ...] = (
    ("knee_l", "Genou gauche", "quads"),
    ("shoulder_r", "Épaule droite", "shoulders"),
    ("lower_back", "Lombaires", "lower_back"),
    ("hip_r", "Hanche droite", "glutes"),
)

EXTRA_JOINTS: dict[str, tuple[str, str]] = {
    "knee_r": ("Genou droit", "quads"),
    "shoulder_l": ("Épaule gauche", "shoulders"),
    "ankle": ("Cheville", "calves"),
    "wrist": ("Poignet", "forearms"),
}

JOINT_META: dict[str, tuple[str, str]] = {
    **{k: (lbl, mus) for k, lbl, mus in JOINTS},
    **EXTRA_JOINTS,
}

# Substitutions shown immediately on Today / Sport & Focus when severity >= 2
SLOT_SWAPS: dict[str, dict[str, str]] = {
    "knee_l": {"slot": "squat", "alt": "Pont fessier isométrique (genou préservé)", "tag": "Préhab Genou"},
    "knee_r": {"slot": "squat", "alt": "Pont fessier isométrique (genou préservé)", "tag": "Préhab Genou"},
    "shoulder_r": {"slot": "press", "alt": "Floor Press amplitude réduite", "tag": "Préhab Épaule"},
    "shoulder_l": {"slot": "press", "alt": "Floor Press amplitude réduite", "tag": "Préhab Épaule"},
    "lower_back": {"slot": "hinge", "alt": "Extension hanche contrôlée au sol", "tag": "Préhab Dos"},
    "hip_r": {"slot": "squat", "alt": "Squat tempo box (hanche protégée)", "tag": "Préhab Hanche"},
}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def set_joint(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    joint_key: str,
    severity: int,
    note: str = "",
) -> dict:
    """Set today's stiffness level (0..3) for ``joint_key``."""
    dt.date.fromisoformat(date)
    clean_k = (joint_key or "").strip().lower()
    if clean_k not in JOINT_META:
        raise ValueError(f"Articulation inconnue : {joint_key}")
    sev = max(0, min(3, int(severity)))
    clean_note = (note or "").strip()[:200]
    now_iso = _now_iso()
    conn.execute(
        "INSERT INTO joint_signals (user_id, local_date, joint_key, severity, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, local_date, joint_key) "
        "DO UPDATE SET severity = excluded.severity, note = excluded.note, created_at = excluded.created_at",
        (user_id, date, clean_k, sev, clean_note, now_iso),
    )
    label, _ = JOINT_META[clean_k]
    if sev >= 2:
        eff = "Substitution préhab active · Protéines +10 g · Sync Garmin prête"
        undo = (
            "joint_knee" if "knee" in clean_k else
            "joint_shoulder" if "shoulder" in clean_k else
            "joint_back" if clean_k == "lower_back" else None
        )
    else:
        eff = f"Niveau {sev}/3 · Articulation normale"
        undo = None
    conn.execute(
        "INSERT INTO adaptation_log (user_id, created_at, local_date, "
        "trigger_label, effects, undo_kind) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, now_iso, date, f"{label} ({sev}/3)", eff, undo),
    )
    conn.commit()
    return today_status(conn, user_id, date)


def today_status(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    """Per-joint status + 10-day early-warning flags and protected muscles."""
    end_d = dt.date.fromisoformat(date)
    start_10 = (end_d - dt.timedelta(days=9)).isoformat()
    start_recent = (end_d - dt.timedelta(days=1)).isoformat()

    rows = conn.execute(
        "SELECT local_date, joint_key, severity, note FROM joint_signals "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? "
        "ORDER BY local_date DESC",
        (user_id, start_10, date),
    ).fetchall()

    by_joint: dict[str, list[dict]] = {}
    for r in rows:
        by_joint.setdefault(r["joint_key"], []).append(dict(r))

    joints_out: dict[str, dict] = {}
    protected_muscles: set[str] = set()
    alerts: list[dict] = []
    swaps: list[dict] = []

    for jkey, label, muscle in JOINTS:
        hist = by_joint.get(jkey, [])
        recent = next((x for x in hist if x["local_date"] >= start_recent), None)
        sev = int(recent["severity"]) if recent else 0
        count_10d = sum(1 for x in hist if int(x["severity"]) >= 1)
        early_warning = count_10d >= 3 or sev >= 2
        if sev >= 2:
            protected_muscles.add(muscle)
            sw = SLOT_SWAPS.get(jkey)
            if sw:
                swaps.append({"joint_key": jkey, "label": label, **sw})
        if early_warning:
            alerts.append({
                "joint_key": jkey,
                "label": label,
                "severity": sev,
                "count_10d": count_10d,
                "reason": (
                    f"{label} sensible ({sev}/3)"
                    if sev >= 2
                    else f"Tendance {label} : {count_10d}× / 10 j (pré-alerte)"
                ),
            })
        joints_out[jkey] = {
            "key": jkey,
            "label": label,
            "muscle": muscle,
            "severity": sev,
            "count_10d": count_10d,
            "early_warning": early_warning,
            "note": recent["note"] if recent else "",
        }

    return {
        "joints": joints_out,
        "protected_muscles": sorted(protected_muscles),
        "alerts": alerts,
        "swaps": swaps,
    }


# "Garder le plan initial" on a joint (coach_brain.apply_override) sets
# one of these for the day: that joint's muscles are then left alone.
OVERRIDE_JOINTS: dict[str, tuple[str, ...]] = {
    "joint_knee": ("knee_l", "knee_r"),
    "joint_shoulder": ("shoulder_r", "shoulder_l"),
    "joint_back": ("lower_back",),
    "joint_hip": ("hip_r",),
}


def session_protected_muscles(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> set[str]:
    """Muscles tonight's session must spare because of a sore joint.

    The joints at 2/3 or worse (``today_status``), minus the ones the
    person chose to train anyway for that day. ``training.
    user_session_values`` swaps the moves that load them, as it does
    for a declared injury, so the substitution the Home page announces
    is the session the watch and the calendar actually get.
    """
    status = today_status(conn, user_id, date)
    row = conn.execute(
        "SELECT overrides_json FROM day_signals WHERE user_id = ? AND "
        "local_date = ?", (user_id, date),
    ).fetchone()
    try:
        overrides = json.loads(row["overrides_json"] or "{}") if row else {}
    except (TypeError, ValueError):
        overrides = {}
    kept = {
        joint for key, joints in OVERRIDE_JOINTS.items()
        if overrides.get(key) for joint in joints
    }
    return {
        info["muscle"] for key, info in status["joints"].items()
        if info["severity"] >= 2 and key not in kept
    }


def build_prehab_routine(status: dict, desk_hours: int = 8) -> list[dict]:
    """Synthesize a crisp ~4-minute prehab routine tailored to signals."""
    joints = status.get("joints") or {}
    routine: list[dict] = []

    knee = (joints.get("knee_l") or {}).get("severity", 0)
    knee_ew = (joints.get("knee_l") or {}).get("early_warning", False)
    if knee >= 1 or knee_ew:
        routine.append({
            "move": "Pont fessier unilatéral + élévations tibiales",
            "duration": "75 s",
            "why": f"Genou G ({knee}/3)" if knee else "Pré-alerte genou 10 j",
        })

    back = (joints.get("lower_back") or {}).get("severity", 0)
    if back >= 1 or desk_hours >= 7:
        routine.append({
            "move": "Couch stretch fléchisseurs de hanche + Cat-Cow",
            "duration": "60 s",
            "why": f"Assise {desk_hours}h/j" if desk_hours >= 7 else f"Lombaires ({back}/3)",
        })

    sh = (joints.get("shoulder_r") or {}).get("severity", 0)
    if sh >= 1 or len(routine) < 2:
        routine.append({
            "move": "Rotations scapulaires murales Y-T-W",
            "duration": "60 s",
            "why": f"Épaule D ({sh}/3)" if sh else "Stabilité scapulaire",
        })

    hip = (joints.get("hip_r") or {}).get("severity", 0)
    if hip >= 1:
        routine.append({
            "move": "90/90 ouverture hanches active",
            "duration": "60 s",
            "why": f"Hanche D ({hip}/3)",
        })

    routine.append({
        "move": "Rotations thoraciques à 4 pattes × 10 / côté",
        "duration": "60 s",
        "why": "Mobilité rachis & Kettlebell",
    })
    return routine[:4]


def set_form_cue(
    conn: sqlite3.Connection,
    user_id: int,
    exercise_key: str,
    cue: str,
    analysis: Optional[dict] = None,
) -> None:
    key = (exercise_key or "").strip()[:80]
    clean_cue = (cue or "").strip()[:240]
    if not key or not clean_cue:
        raise ValueError("Exercice et consigne technique requis.")
    conn.execute(
        "INSERT INTO form_cues (user_id, exercise_key, cue, analysis_json, updated_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, exercise_key) DO UPDATE SET "
        "cue = excluded.cue, analysis_json = COALESCE(excluded.analysis_json, form_cues.analysis_json), "
        "updated_at = excluded.updated_at",
        (
            user_id, key, clean_cue,
            json.dumps(analysis) if analysis is not None else None,
            _now_iso(),
        ),
    )
    conn.commit()


def list_form_cues(conn: sqlite3.Connection, user_id: int) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT exercise_key, cue, analysis_json, updated_at FROM form_cues WHERE user_id = ?",
        (user_id,),
    ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        parsed_analysis = None
        if r["analysis_json"]:
            try:
                parsed_analysis = json.loads(r["analysis_json"])
            except json.JSONDecodeError:
                parsed_analysis = None
        out[r["exercise_key"]] = {
            "exercise_key": r["exercise_key"],
            "cue": r["cue"],
            "analysis": parsed_analysis,
            "updated_at": r["updated_at"],
        }
    return out


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp()) / "joint_test.db"
    c = db.connect(tmp)
    db.init_db(c)
    uid = db.create_user(c, "laurent", "pw-123456", approved=True)

    # 3 days of mild knee stiffness triggers early warning over 10d
    for d in ("2026-12-12", "2026-12-14", "2026-12-17"):
        set_joint(c, uid, d, "knee_l", 1)
    st1 = today_status(c, uid, "2026-12-17")
    assert st1["joints"]["knee_l"]["count_10d"] == 3 and st1["joints"]["knee_l"]["early_warning"]
    assert "quads" not in st1["protected_muscles"]

    # Escalate to severity 2 -> protects quads & yields squat swap
    st2 = set_joint(c, uid, "2026-12-17", "knee_l", 2, "Tiraillement descente")
    assert "quads" in st2["protected_muscles"]
    assert any(sw["slot"] == "squat" for sw in st2["swaps"])
    routine = build_prehab_routine(st2, desk_hours=9)
    assert len(routine) >= 3

    set_form_cue(c, uid, "goblet_squat", "Tempo 3-1-1 · Genoux alignés", {"knee_deg": 94})
    cues = list_form_cues(c, uid)
    assert cues["goblet_squat"]["cue"].startswith("Tempo")

    print("joint_prehab.py: all checks passed")
