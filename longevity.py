#!/usr/bin/env python3
"""Multi-month Periodization, 80/20 Polarized Cardio, Structural Balance,
North Star Longevity Radar, and Clinical Biomarker & Blood Pressure Vault.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Any, Optional

import db
import exercise_library
import muscles

PHASES: dict[str, dict[str, Any]] = {
    "cut": {
        "label": "Sèche",
        "target": "Déficit −350 kcal/j · Maintien intensité force",
        "auto_exit": "Auto-sortie : Tour de taille cible ou VFC basse × 4 j",
        "kcal_delta": -350,
        "step_base": 9500,
    },
    "recomp": {
        "label": "Recomposition",
        "target": "Déficit léger −180 kcal/j · Protéines prioritaires",
        "auto_exit": "Benchmark S8 · Réévaluation S12",
        "kcal_delta": -180,
        "step_base": 8500,
    },
    "bulk": {
        "label": "Prise sèche",
        "target": "Surplus +200 kcal/j · Progression volume force",
        "auto_exit": "Plafond taille +1,5 cm · Deload toutes les 5 sem.",
        "kcal_delta": 200,
        "step_base": 7500,
    },
    "deload": {
        "label": "Deload S8",
        "target": "Volume −45 % · Qualité nerveuse & Benchmark",
        "auto_exit": "Retour phase nominale semaine suivante",
        "kcal_delta": 0,
        "step_base": 7000,
    },
    "maint": {
        "label": "Maintien",
        "target": "Équilibre TDEE exact · 80/20 cardio + 2× force",
        "auto_exit": "Zéro contrainte calorique · Santé articulaire",
        "kcal_delta": 0,
        "step_base": 8000,
    },
}

MARKER_PRESETS: dict[str, dict[str, Any]] = {
    "apob": {"name": "ApoB", "unit": "mg/dL", "min": 40.0, "max": 130.0, "opt_low": 45.0, "opt_high": 80.0},
    "hba1c": {"name": "HbA1c", "unit": "%", "min": 4.2, "max": 6.5, "opt_low": 4.6, "opt_high": 5.3},
    "fasting_insulin": {"name": "Insuline à jeun", "unit": "µUI/mL", "min": 1.5, "max": 16.0, "opt_low": 2.0, "opt_high": 6.0},
    "vit_d": {"name": "Vitamine D (25-OH)", "unit": "ng/mL", "min": 10.0, "max": 85.0, "opt_low": 35.0, "opt_high": 60.0},
    "ferritin": {"name": "Ferritine", "unit": "ng/mL", "min": 15.0, "max": 240.0, "opt_low": 60.0, "opt_high": 140.0},
    "hs_crp": {"name": "hs-CRP", "unit": "mg/L", "min": 0.0, "max": 5.0, "opt_low": 0.0, "opt_high": 1.0},
    "ldl": {"name": "LDL-C", "unit": "mg/dL", "min": 40.0, "max": 180.0, "opt_low": 50.0, "opt_high": 100.0},
    "hdl": {"name": "HDL-C", "unit": "mg/dL", "min": 25.0, "max": 100.0, "opt_low": 50.0, "opt_high": 90.0},
    "triglycerides": {"name": "Triglycérides", "unit": "mg/dL", "min": 30.0, "max": 200.0, "opt_low": 40.0, "opt_high": 100.0},
}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def periodization_state(conn: sqlite3.Connection, user_id: int, today: str) -> dict:
    """Return active multi-month phase and week progress."""
    raw_phase = (db.get_setting(conn, user_id, "periodization_phase") or "recomp").strip().lower()
    phase = raw_phase if raw_phase in PHASES else "recomp"
    meta = PHASES[phase]

    try:
        total_weeks = max(4, min(24, int(db.get_setting(conn, user_id, "periodization_weeks") or 12)))
    except ValueError:
        total_weeks = 12

    start_raw = (db.get_setting(conn, user_id, "periodization_start") or "").strip()
    week = 1
    if start_raw:
        try:
            days_in = (dt.date.fromisoformat(today) - dt.date.fromisoformat(start_raw)).days
            week = max(1, min(total_weeks, days_in // 7 + 1))
        except ValueError:
            start_raw = today
    else:
        start_raw = today

    if phase == "deload":
        week = min(8, total_weeks)

    return {
        "phase": phase,
        "label": meta["label"],
        "target": meta["target"],
        "auto_exit": meta["auto_exit"],
        "kcal_delta": meta["kcal_delta"],
        "step_base": meta["step_base"],
        "week": week,
        "total_weeks": total_weeks,
        "benchmark_week": 8,
        "start_date": start_raw,
        "phases": PHASES,
    }


def set_phase(
    conn: sqlite3.Connection, user_id: int, phase: str, today: str, weeks: int = 12,
) -> dict:
    """Switch active periodization phase and record in adaptation_log."""
    clean = (phase or "").strip().lower()
    if clean not in PHASES:
        raise ValueError(f"Phase inconnue : {phase}")
    span = max(4, min(24, int(weeks)))
    db.set_setting(conn, user_id, "periodization_phase", clean)
    if not (db.get_setting(conn, user_id, "periodization_start") or "").strip():
        db.set_setting(conn, user_id, "periodization_start", today)
    db.set_setting(conn, user_id, "periodization_weeks", str(span))
    conn.execute(
        "INSERT INTO adaptation_log (user_id, created_at, local_date, "
        "trigger_label, effects, undo_kind) VALUES (?, ?, ?, ?, ?, NULL)",
        (user_id, _now_iso(), today,
         f"Phase : {PHASES[clean]['label']}",
         PHASES[clean]["target"]),
    )
    conn.commit()
    return periodization_state(conn, user_id, today)


def _hrr_zone(bpm: float, rhr: float, hrr: float) -> str:
    frac = (bpm - rhr) / max(40.0, hrr)
    if frac < 0.70:
        return "z2"
    if frac < 0.82:
        return "z3"
    return "z45"


def polarized_cardio(
    conn: sqlite3.Connection, user_id: int, today: str, days: int = 14,
) -> dict:
    """Compute Seiler 80/20 HR zone distribution from recorded workouts."""
    import training

    try:
        age = max(16, min(95, int(db.get_setting(conn, user_id, "age_years") or 36)))
    except ValueError:
        age = 36
    hr_max = 220 - age
    rhr = float(training.rhr_baseline(conn, user_id, today) or 55.0)
    hrr = max(50.0, hr_max - rhr)

    end_d = dt.date.fromisoformat(today)
    start_d = (end_d - dt.timedelta(days=days - 1)).isoformat()

    def _session_zones(sess_row) -> Optional[dict[str, float]]:
        samples = conn.execute(
            "SELECT epoch_utc, bpm FROM exercise_hr_samples WHERE exercise_uuid = ? "
            "ORDER BY epoch_utc ASC",
            (sess_row["uuid"],),
        ).fetchall()
        if not samples:
            return None
        zones = {"z2": 0.0, "z3": 0.0, "z45": 0.0}
        if len(samples) == 1:
            dur_min = max(
                0.0,
                (dt.datetime.fromisoformat(sess_row["end_utc"])
                 - dt.datetime.fromisoformat(sess_row["start_utc"])).total_seconds() / 60.0,
            )
            zones[_hrr_zone(float(samples[0]["bpm"]), rhr, hrr)] += dur_min
            return zones
        for i in range(len(samples) - 1):
            t0 = dt.datetime.fromisoformat(samples[i]["epoch_utc"])
            t1 = dt.datetime.fromisoformat(samples[i + 1]["epoch_utc"])
            dt_min = max(0.0, min(10.0, (t1 - t0).total_seconds() / 60.0))
            zones[_hrr_zone(float(samples[i]["bpm"]), rhr, hrr)] += dt_min
        last_t = dt.datetime.fromisoformat(samples[-1]["epoch_utc"])
        end_t = dt.datetime.fromisoformat(sess_row["end_utc"])
        if end_t > last_t:
            tail = min(5.0, (end_t - last_t).total_seconds() / 60.0)
            zones[_hrr_zone(float(samples[-1]["bpm"]), rhr, hrr)] += tail
        return zones

    sessions = conn.execute(
        "SELECT uuid, start_utc, end_utc, local_date "
        "FROM exercise_sessions WHERE user_id = ? AND local_date BETWEEN ? AND ? "
        "ORDER BY start_utc ASC",
        (user_id, start_d, today),
    ).fetchall()

    totals_min = {"z2": 0.0, "z3": 0.0, "z45": 0.0}
    has_data = False
    for sess in sessions:
        sz = _session_zones(sess)
        if sz:
            has_data = True
            for k in totals_min:
                totals_min[k] += sz[k]

    z2_min = round(totals_min["z2"])
    z3_min = round(totals_min["z3"])
    z45_min = round(totals_min["z45"])
    tot = z2_min + z3_min + z45_min
    if tot > 0:
        z2_pct = round(100 * z2_min / tot)
        z3_pct = round(100 * z3_min / tot)
        z45_pct = max(0, 100 - z2_pct - z3_pct)
    else:
        z2_pct = z3_pct = z45_pct = 0

    weekly_z2_min = round(z2_min * (7.0 / max(1, days)))
    if not has_data:
        status_fr = "Aucune séance cardio avec FC sur la fenêtre"
        tone = "muted"
    elif z3_pct > 25:
        status_fr = "Alerte Zone 3 grise : trop d'efforts modérés (ralentir l'endurance)"
        tone = "warning"
    elif z2_pct >= 72:
        status_fr = "Distribution polarisée 80/20 saine — base aérobie solide"
        tone = "good"
    else:
        status_fr = "Renforcer le socle Zone 2 (< 70 % FC réserve)"
        tone = "muted"

    # 6-week Zone 2 trend
    weekly_series: list[int] = []
    for wk_back in range(5, -1, -1):
        w_end = end_d - dt.timedelta(days=wk_back * 7)
        w_start = w_end - dt.timedelta(days=6)
        wk_sessions = conn.execute(
            "SELECT uuid, start_utc, end_utc FROM exercise_sessions "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ?",
            (user_id, w_start.isoformat(), w_end.isoformat()),
        ).fetchall()
        m_sum = 0.0
        for row in wk_sessions:
            sz = _session_zones(row)
            if sz:
                m_sum += sz["z2"]
        weekly_series.append(round(m_sum))

    return {
        "has_data": has_data,
        "z2_pct": z2_pct,
        "z3_pct": z3_pct,
        "z45_pct": z45_pct,
        "z2_min": z2_min,
        "z3_min": z3_min,
        "z45_min": z45_min,
        "total_min": tot,
        "weekly_z2_min": weekly_z2_min,
        "z2_ceil_bpm": round(rhr + 0.70 * hrr),
        "status_fr": status_fr,
        "tone": tone,
        "weekly_series": weekly_series,
    }


def structural_balance(
    conn: sqlite3.Connection, user_id: int, today: str, days: int = 14,
) -> list[dict]:
    """Compute Push/Pull and Quads/Posterior muscle volume balance."""
    start = (dt.date.fromisoformat(today) - dt.timedelta(days=days - 1)).isoformat()
    logs = conn.execute(
        "SELECT move_key, COUNT(*) AS sets FROM exercise_logs "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? "
        "GROUP BY move_key",
        (user_id, start, today),
    ).fetchall()

    move_muscles = {
        v["key"]: (v["muscles"] or {})
        for v in exercise_library.catalogue({"kettlebell_kg": 16})
    }
    scores = {k: 0.0 for k in muscles.MUSCLES}
    for row in logs:
        mkey = row["move_key"]
        w_map = move_muscles.get(mkey) or (exercise_library.LADDERS.get(mkey) or {}).get("muscles") or {}
        if not w_map:
            key = mkey.lower()
            if "squat" in key or "lunge" in key:
                w_map = {"quads": 1.0, "glutes": 0.5}
            elif "swing" in key or "hinge" in key or "rdl" in key:
                w_map = {"hamstrings": 0.8, "glutes": 0.8}
            elif "press" in key or "push" in key:
                w_map = {"chest": 0.7, "shoulders": 0.7}
            elif "row" in key or "pull" in key:
                w_map = {"back": 1.0, "biceps": 0.5}
        for m, w in w_map.items():
            if m in scores:
                scores[m] += float(row["sets"]) * float(w)

    push = scores["chest"] + scores["shoulders"]
    pull = scores["back"] + scores["biceps"] * 0.5
    quads = scores["quads"]
    post = scores["hamstrings"] + scores["glutes"]

    def _pair(label: str, a: float, b: float, ideal: tuple[float, float], hint_ok: str, hint_low: str, hint_high: str) -> dict:
        if a + b < 1.0:
            return {
                "label": label, "ratio_text": "—", "left_pct": 50, "right_pct": 50,
                "tone": "muted", "note": "Pas assez de séries enregistrées sur 14 j",
            }
        ratio = a / max(0.5, b)
        left_pct = max(20, min(80, round(100 * a / (a + b))))
        if ratio < ideal[0]:
            tone, note = "warning", hint_low
        elif ratio > ideal[1]:
            tone, note = "warning", hint_high
        else:
            tone, note = "good", hint_ok
        return {
            "label": label,
            "ratio_text": f"{ratio:.2f} : 1".replace(".", ","),
            "left_pct": left_pct,
            "right_pct": 100 - left_pct,
            "tone": tone,
            "note": note,
        }

    return [
        _pair(
            "Poussée / Tirage", push, pull, (0.85, 1.2),
            "Équilibré (cible 0,85 – 1,20)",
            "Renforcer développé / pompes",
            "Ajouter du tirage dorsal (rowing)",
        ),
        _pair(
            "Quadriceps / Chaîne post.", quads, post, (0.75, 1.25),
            "Équilibré (cible 0,75 – 1,25)",
            "Chaîne post. dominante · ok pour le dos",
            "Ajouter Swing KB ou fentes / RDL",
        ),
    ]


def north_star_pillars(conn: sqlite3.Connection, user_id: int, today: str) -> list[dict]:
    """Build 5-pillar North Star longevity radar directly from user metrics."""
    import joint_prehab
    import training
    import waist

    cardio = polarized_cardio(conn, user_id, today, days=7)
    z2_score = max(35, min(98, round(100 * cardio["z2_min"] / 180))) if cardio["has_data"] else 50

    vo2_row = conn.execute(
        "SELECT value FROM garmin_vo2max WHERE user_id = ? AND value IS NOT NULL "
        "ORDER BY local_date DESC LIMIT 1",
        (user_id,),
    ).fetchone()
    vo2_val = float(vo2_row["value"]) if vo2_row else None
    vo2_score = max(35, min(98, round((vo2_val / 55.0) * 100))) if vo2_val else 50

    lvls = [training.get_level(conn, user_id, t) for t in training.SESSION_LABEL_FR]
    avg_lvl = sum(lvls) / len(lvls) if lvls else 1.0
    str_score = max(35, min(98, round(35 + avg_lvl * 6.3)))

    j_stat = joint_prehab.today_status(conn, user_id, today)
    max_j = max((j["severity"] for j in j_stat["joints"].values()), default=0)
    mob_score = max(45, 92 - max_j * 16)

    w_hist = waist.history(conn, user_id, limit=1)
    w_cm = w_hist[0] if w_hist else None
    try:
        h_cm = float((db.get_setting(conn, user_id, "height_cm") or "").replace(",", "."))
    except ValueError:
        h_cm = 0.0
    if w_cm is not None and h_cm > 100:
        whr = w_cm["cm"] / h_cm
        waist_score = max(40, min(98, round(100 - max(0.0, (whr - 0.43) * 320))))
        waist_val = f"Ratio {whr:.2f}".replace(".", ",")
        waist_star = f"Tour de taille / hauteur ≤ 0,45 ({w_cm['cm']:g} cm)"
    elif w_cm is not None:
        waist_score = 78
        waist_val = f"{w_cm['cm']:g} cm"
        waist_star = "Renseigne ta taille (Réglages) pour le ratio WHR"
    else:
        waist_score = 55
        waist_val = "Non saisi"
        waist_star = "Mesurer tour de taille sur /body ou NutriTrace"

    return [
        {
            "key": "zone2",
            "label": "Zone 2",
            "score": z2_score,
            "val": f"{cardio['z2_min']} / 180 min",
            "star": f"Socle aérobie 180 min/sem. ≤ {cardio['z2_ceil_bpm']} bpm",
        },
        {
            "key": "vo2",
            "label": "VO₂ Max",
            "score": vo2_score,
            "val": f"{vo2_val:.0f} ml/kg" if vo2_val else "Garmin",
            "star": "Cap longévité Top 10 % âge (VO₂ ≥ 50 ml/kg/min)",
        },
        {
            "key": "strength",
            "label": "Force",
            "score": str_score,
            "val": f"Niv. moy. {f'{avg_lvl:.1f}'.replace('.', ',')} / 10",
            "star": "Progression polyarticulaire équilibrée sur 12 semaines",
        },
        {
            "key": "mobility",
            "label": "Mobilité",
            "score": mob_score,
            "val": f"{mob_score} / 100",
            "star": "Zéro raideur articulaire persistante + préhab régulière",
        },
        {
            "key": "waist",
            "label": "Taille",
            "score": waist_score,
            "val": waist_val,
            "star": waist_star,
        },
    ]


# --- Biomarker & Blood Pressure Vault ---------------------------------------

def _slug_marker(name: str) -> str:
    clean = "".join(c.lower() if c.isalnum() else "_" for c in (name or "").strip()).strip("_")
    while "__" in clean:
        clean = clean.replace("__", "_")
    return clean or "custom_marker"


def add_biomarker(
    conn: sqlite3.Connection,
    user_id: int,
    local_date: str,
    name: str,
    value: float,
    unit: str = "",
    *,
    marker_key: str = "",
    opt_low: Optional[float] = None,
    opt_high: Optional[float] = None,
    note: str = "",
) -> int:
    """Record a blood or longevity lab biomarker measurement."""
    dt.date.fromisoformat(local_date)
    clean_name = (name or "").strip()[:80]
    if not clean_name:
        raise ValueError("Nom de biomarqueur requis.")
    mkey = (marker_key or "").strip().lower() or _slug_marker(clean_name)
    preset = MARKER_PRESETS.get(mkey, {})
    val = float(value)
    final_unit = (unit or preset.get("unit") or "u").strip()[:24]
    lo = opt_low if opt_low is not None else preset.get("opt_low")
    hi = opt_high if opt_high is not None else preset.get("opt_high")
    cur = conn.execute(
        "INSERT INTO biomarkers (user_id, local_date, marker_key, name, value, "
        "unit, opt_low, opt_high, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, local_date, mkey, clean_name, val, final_unit, lo, hi,
         (note or "").strip()[:200], _now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def list_biomarkers(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    """Latest observation per biomarker key with delta vs previous reading."""
    rows = conn.execute(
        "SELECT id, local_date, marker_key, name, value, unit, opt_low, opt_high, note "
        "FROM biomarkers WHERE user_id = ? ORDER BY local_date DESC, id DESC",
        (user_id,),
    ).fetchall()
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(r["marker_key"], []).append(dict(r))

    out: list[dict] = []
    for mkey, items in grouped.items():
        latest = items[0]
        prev = items[1] if len(items) > 1 else None
        preset = MARKER_PRESETS.get(mkey, {})
        val = float(latest["value"])
        lo = latest["opt_low"] if latest["opt_low"] is not None else preset.get("opt_low")
        hi = latest["opt_high"] if latest["opt_high"] is not None else preset.get("opt_high")
        if lo is not None and hi is not None:
            in_opt = lo <= val <= hi
            mn = preset.get("min", min(lo * 0.6, val * 0.8))
            mx = preset.get("max", max(hi * 1.4, val * 1.25))
        else:
            in_opt = True
            mn = preset.get("min", 0.0)
            mx = preset.get("max", max(100.0, val * 1.5))
        span = max(0.01, mx - mn)
        opt_left_pct = max(0.0, min(92.0, ((lo - mn) / span) * 100)) if lo is not None else 15.0
        opt_width_pct = (
            max(8.0, min(100.0 - opt_left_pct, ((hi - lo) / span) * 100))
            if (lo is not None and hi is not None) else 70.0
        )
        cur_pct = max(2.0, min(98.0, ((val - mn) / span) * 100))
        delta = round(val - float(prev["value"]), 2) if prev else None
        out.append({
            **latest,
            "prev_value": round(float(prev["value"]), 2) if prev else None,
            "delta": delta,
            "in_optimal": in_opt,
            "opt_left_pct": round(opt_left_pct, 1),
            "opt_width_pct": round(opt_width_pct, 1),
            "cur_pct": round(cur_pct, 1),
        })
    return out


def delete_biomarker(conn: sqlite3.Connection, user_id: int, marker_id: int) -> bool:
    cur = conn.execute(
        "DELETE FROM biomarkers WHERE id = ? AND user_id = ?",
        (marker_id, user_id),
    )
    conn.commit()
    return bool(cur.rowcount)


def add_blood_pressure(
    conn: sqlite3.Connection,
    user_id: int,
    local_date: str,
    systolic: int,
    diastolic: int,
    pulse: Optional[int] = None,
    note: str = "",
) -> int:
    dt.date.fromisoformat(local_date)
    sys_v = int(systolic)
    dia_v = int(diastolic)
    if not (70 <= sys_v <= 240 and 40 <= dia_v <= 140 and sys_v > dia_v):
        raise ValueError("Valeurs tension artérielle hors plage.")
    cur = conn.execute(
        "INSERT INTO blood_pressure (user_id, local_date, systolic, diastolic, "
        "pulse, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, local_date, sys_v, dia_v,
         int(pulse) if pulse is not None else None,
         (note or "").strip()[:200], _now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def latest_blood_pressure(conn: sqlite3.Connection, user_id: int) -> Optional[dict]:
    rows = conn.execute(
        "SELECT id, local_date, systolic, diastolic, pulse, note "
        "FROM blood_pressure WHERE user_id = ? ORDER BY local_date DESC, id DESC LIMIT 2",
        (user_id,),
    ).fetchall()
    if not rows:
        return None
    cur = dict(rows[0])
    prev = dict(rows[1]) if len(rows) > 1 else None
    s, d = cur["systolic"], cur["diastolic"]
    if s < 120 and d < 80:
        status_fr, tone = "Optimale", "good"
    elif s < 130 and d < 85:
        status_fr, tone = "Normale", "good"
    elif s < 140 and d < 90:
        status_fr, tone = "Élevée", "warning"
    else:
        status_fr, tone = "Haute", "critical"
    return {
        **cur,
        "prev_systolic": prev["systolic"] if prev else None,
        "prev_diastolic": prev["diastolic"] if prev else None,
        "status_fr": status_fr,
        "tone": tone,
    }


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp()) / "long_test.db"
    c = db.connect(tmp)
    db.init_db(c)
    uid = db.create_user(c, "laurent", "pw-123456", approved=True)
    db.set_setting(c, uid, "age_years", "35")
    db.set_setting(c, uid, "height_cm", "180")

    p_st = set_phase(c, uid, "cut", "2026-12-17", weeks=12)
    assert p_st["phase"] == "cut" and p_st["week"] == 1

    # Seed Polarized Cardio sessions (80% Z2, 20% Z4) via exercise_hr_samples
    for i, avg in enumerate((132, 134, 135, 131, 174)):
        d = f"2026-12-{10 + i:02d}"
        c.execute(
            "INSERT INTO exercise_sessions (uuid, user_id, start_utc, end_utc, local_date, exercise_type) "
            "VALUES (?, ?, ?, ?, ?, 56)",
            (f"es-{i}", uid, f"{d}T18:00:00+00:00", f"{d}T18:40:00+00:00", d),
        )
        c.execute(
            "INSERT INTO exercise_hr_samples (exercise_uuid, user_id, epoch_utc, bpm) "
            "VALUES (?, ?, ?, ?)",
            (f"es-{i}", uid, f"{d}T18:10:00+00:00", avg),
        )
    c.commit()
    pc = polarized_cardio(c, uid, "2026-12-17", days=14)
    assert pc["has_data"] and pc["z2_pct"] == 80 and pc["z45_pct"] == 20 and pc["tone"] == "good", pc

    for idx, (mkey, mname) in enumerate([
        ("push_up", "Pompes"), ("push_up", "Pompes"),
        ("row_kb", "Rowing KB"), ("row_kb", "Rowing KB"),
        ("goblet_squat", "Goblet Squat"), ("goblet_squat", "Goblet Squat"),
        ("kb_swing", "Swing KB"), ("kb_swing", "Swing KB"),
    ], start=1):
        c.execute(
            "INSERT INTO exercise_logs (user_id, local_date, session_type, move_key, move_name, set_index, created_at) "
            "VALUES (?, ?, 'kettlebell', ?, ?, ?, '2026-12-16T18:00:00Z')",
            (uid, "2026-12-16", mkey, mname, idx),
        )
    c.commit()
    sb = structural_balance(c, uid, "2026-12-17", days=14)
    assert len(sb) == 2 and all(item["tone"] != "muted" for item in sb), sb

    pillars = north_star_pillars(c, uid, "2026-12-17")
    assert len(pillars) == 5 and pillars[0]["key"] == "zone2"
    strength_p = next(p for p in pillars if p["key"] == "strength")
    assert strength_p["val"].startswith("Niv. moy. "), strength_p

    # Biomarkers + BP vault
    add_biomarker(c, uid, "2026-10-01", "ApoB", 84.0, "mg/dL", marker_key="apob")
    bid = add_biomarker(c, uid, "2026-12-15", "ApoB", 74.0, "mg/dL", marker_key="apob")
    markers = list_biomarkers(c, uid)
    assert len(markers) == 1 and markers[0]["delta"] == -10.0 and markers[0]["in_optimal"] is True
    assert delete_biomarker(c, uid, bid)

    add_blood_pressure(c, uid, "2026-10-01", 126, 80)
    add_blood_pressure(c, uid, "2026-12-15", 118, 74, pulse=54)
    bp = latest_blood_pressure(c, uid)
    assert bp["systolic"] == 118 and bp["prev_systolic"] == 126 and bp["status_fr"] == "Optimale"

    print("longevity.py: all checks passed")
