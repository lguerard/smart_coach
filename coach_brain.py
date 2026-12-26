#!/usr/bin/env python3
"""Deterministic Intra-Day Adaptation & Trust Engine (coach_brain.py).

Every metric entered by the user or received via webhook (NutriTrace meals,
water, caffeine timestamp, joint stiffness, calendar meeting load, travel,
illness shield, wake feeling) recalculates in real time:
- Itemized Readiness breakdown (deterministic point attribution, never opaque)
- Residual caffeine at bedtime (5h half-life physics -> sleep latency & wind-down)
- Cross-domain Calorie / Protein / Hydration / NEAT step targets
- Auto-adapted tonight mission + explicit Garmin/Calendar approval diff with 1-tap Undo
- Time-of-day contextual Next Best Action ("Prochaine action maintenant")
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from typing import Any, Optional

import db
import experiments
import joint_prehab
import life_modes
import longevity
import meds
import metrics
import progress
import sleep_analysis
import sleep_feedback
import tdee_engine
import training

TZ_PRESETS: dict[str, dict[str, str]] = {
    "home": {
        "label": "Quotidien · Domicile",
        "light": "07:15",
        "caf": "14:00",
        "meal": "20:30",
        "screen": "22:15",
        "note": "Lumière du matin + coucher régulier limitent la dérive du week-end.",
    },
    "east3": {
        "label": "Vol Est (+3h décalage)",
        "light": "06:30 (20 min dehors)",
        "caf": "12:00 heure locale",
        "meal": "19:00",
        "screen": "21:15",
        "note": "Lumière matinale précoce indispensable pour avancer l'horloge biologique.",
    },
    "west6": {
        "label": "Vol Ouest (−6h décalage)",
        "light": "16:30 lumière fin d'aprem",
        "caf": "14:30 max",
        "meal": "21:00",
        "screen": "23:00",
        "note": "Éviter le soleil trop tôt le J1 · retarder progressivement l'endormissement.",
    },
}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def get_day_signals(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    """Fetch per-day intra-day signals (coffee, meetings, storm, overrides)."""
    row = conn.execute(
        "SELECT last_coffee_hhmm, meeting_hours, storm_mode, overrides_json, approved_sync_key "
        "FROM day_signals WHERE user_id = ? AND local_date = ?",
        (user_id, date),
    ).fetchone()
    if not row:
        return {
            "last_coffee_hhmm": None,
            "meeting_hours": 2,
            "storm_mode": "normal",
            "overrides": {},
            "approved_sync_key": "",
        }
    overrides: dict[str, bool] = {}
    if row["overrides_json"]:
        try:
            loaded = json.loads(row["overrides_json"])
            if isinstance(loaded, dict):
                overrides = {str(k): bool(v) for k, v in loaded.items()}
        except json.JSONDecodeError:
            overrides = {}
    return {
        "last_coffee_hhmm": row["last_coffee_hhmm"],
        "meeting_hours": int(row["meeting_hours"]) if row["meeting_hours"] is not None else 2,
        "storm_mode": (row["storm_mode"] or "normal").strip().lower(),
        "overrides": overrides,
        "approved_sync_key": row["approved_sync_key"] or "",
    }


def update_day_signals(
    conn: sqlite3.Connection, user_id: int, date: str, **fields: Any,
) -> dict:
    """Upsert any subset of day_signals fields for ``date``."""
    dt.date.fromisoformat(date)
    cur = get_day_signals(conn, user_id, date)
    if "last_coffee_hhmm" in fields:
        cur["last_coffee_hhmm"] = fields["last_coffee_hhmm"]
    if "meeting_hours" in fields and fields["meeting_hours"] is not None:
        cur["meeting_hours"] = max(0, min(14, int(fields["meeting_hours"])))
    if "storm_mode" in fields and fields["storm_mode"] in ("normal", "cognitive", "illness"):
        cur["storm_mode"] = fields["storm_mode"]
    if "overrides" in fields and isinstance(fields["overrides"], dict):
        cur["overrides"] = fields["overrides"]
    if "approved_sync_key" in fields:
        cur["approved_sync_key"] = str(fields["approved_sync_key"] or "")

    conn.execute(
        "INSERT INTO day_signals (user_id, local_date, last_coffee_hhmm, meeting_hours, "
        "storm_mode, overrides_json, approved_sync_key, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, local_date) DO UPDATE SET "
        "last_coffee_hhmm = excluded.last_coffee_hhmm, "
        "meeting_hours = excluded.meeting_hours, "
        "storm_mode = excluded.storm_mode, "
        "overrides_json = excluded.overrides_json, "
        "approved_sync_key = excluded.approved_sync_key, "
        "updated_at = excluded.updated_at",
        (
            user_id, date,
            cur["last_coffee_hhmm"], cur["meeting_hours"], cur["storm_mode"],
            json.dumps(cur["overrides"]), cur["approved_sync_key"], _now_iso(),
        ),
    )
    conn.commit()
    return get_day_signals(conn, user_id, date)


def record_adaptation(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    trigger_label: str,
    effects: str,
    undo_kind: Optional[str] = None,
) -> int:
    """Append an entry to the user's Trust & Live Adaptation Audit Log."""
    cur = conn.execute(
        "INSERT INTO adaptation_log (user_id, created_at, local_date, "
        "trigger_label, effects, undo_kind) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, _now_iso(), date, trigger_label[:140], effects[:240], undo_kind),
    )
    conn.commit()
    return cur.lastrowid


def recent_adaptations(
    conn: sqlite3.Connection, user_id: int, limit: int = 12,
) -> list[dict]:
    rows = conn.execute(
        "SELECT id, created_at, local_date, trigger_label, effects, undo_kind, undone "
        "FROM adaptation_log WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _push(conn: sqlite3.Connection, user_id: int, date: str,
          username: Optional[str]) -> tuple[str, Optional[dict]]:
    """Send the day as it now stands to the watch and the calendar."""
    if not username:
        return "", None
    import day_actions

    pushed = day_actions.push_today(conn, user_id, username, date)
    return day_actions.push_summary(pushed), pushed


def apply_override(
    conn: sqlite3.Connection, user_id: int, date: str, undo_kind: str,
    username: Optional[str] = None,
) -> dict:
    """1-tap Undo / Keep Original Plan override for an automatic adaptation.

    The morning's session goes back on the day (``day_actions.
    restore_today``) and, with ``username``, to the watch and the
    calendar. Returns the day's signals plus ``pushed`` (what was sent).
    """
    import day_actions

    sig = get_day_signals(conn, user_id, date)
    overrides = dict(sig["overrides"])
    kind = (undo_kind or "").strip().lower()
    if kind in ("illness", "cognitive", "joint_knee", "joint_shoulder", "joint_back", "joint_hip"):
        overrides[kind] = True
    elif kind == "travel":
        tr = life_modes.active_travel(conn, user_id, date)
        if tr:
            life_modes.delete_travel(conn, user_id, tr["id"])
    update_day_signals(conn, user_id, date, overrides=overrides, approved_sync_key="")
    if kind in ("illness", "cognitive"):
        day_actions.restore_today(conn, user_id, date)
    pushed, _ = _push(conn, user_id, date, username)
    record_adaptation(
        conn, user_id, date,
        f"Plan maintenu ({kind or 'manuel'})",
        "Substitution automatique levée pour aujourd'hui"
        + (f" · {pushed}" if pushed else ""),
        undo_kind=None,
    )
    return {**get_day_signals(conn, user_id, date), "pushed": pushed}


def clear_overrides(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    update_day_signals(conn, user_id, date, overrides={}, approved_sync_key="")
    record_adaptation(conn, user_id, date, "Protections réactivées", "Règles automatiques rétablies")
    return get_day_signals(conn, user_id, date)


def approve_sync(
    conn: sqlite3.Connection, user_id: int, date: str, sync_key: str,
    username: Optional[str] = None,
) -> dict:
    """Apply the adaptation ``compute`` proposed (``pending_sync``) and,
    with ``username``, send the day to the watch and the calendar.

    ``sync_key`` is the proposal's ``key``: ``illness`` (no session),
    ``cognitive`` (Zone 2 walk instead), ``restore`` (back to the
    morning's plan) or ``refresh`` (same plan, rebuilt for a sore joint,
    an injury or a trip). Returns the day's signals plus ``pushed``.
    """
    import day_actions

    sig = get_day_signals(conn, user_id, date)
    key = (sync_key or "").strip().lower()
    undo_kind = None
    stored_key = key
    if key == "illness":
        day_actions.adapt_today(
            conn, user_id, date, day_actions.ADAPT_ILLNESS,
            "malade, signale dans la journee")
        undo_kind = "illness"
    elif key == "cognitive":
        day_actions.adapt_today(
            conn, user_id, date, day_actions.ADAPT_COGNITIVE,
            f"{sig['meeting_hours']} h de reunions : cardio doux a la place")
        undo_kind = "cognitive"
    elif key == "restore":
        day_actions.restore_today(conn, user_id, date)
    pushed, push_res = _push(conn, user_id, date, username)
    if key == "refresh":
        from ingest import garmin_api

        cal_err = (push_res or {}).get("calendar") or ""
        if cal_err and "non configure" not in cal_err:
            stored_key = ""
        else:
            wanted = day_actions.target(conn, user_id, date)
            if wanted and wanted["kind"] is not None:
                stored_key = "refresh:" + garmin_api.workout_signature(
                    wanted["kind"], wanted["values"] or {},
                )[:12]
    res = update_day_signals(conn, user_id, date, approved_sync_key=stored_key)
    record_adaptation(
        conn, user_id, date, "Synchronisation approuvée",
        f"Plan aligné ({key})" + (f" · {pushed}" if pushed else ""),
        undo_kind=undo_kind,
    )
    return {**res, "pushed": pushed}


def _coffee_hours(hhmm: Optional[str]) -> Optional[float]:
    if not hhmm:
        return None
    parts = str(hhmm).strip().replace("h", ":").split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 and parts[1] else 0
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h + m / 60.0
    except ValueError:
        return None
    return None


def _fmt_dur(minutes: int) -> str:
    return f"{minutes // 60} h {minutes % 60:02d}"


def compute(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    *,
    now_hour: Optional[int] = None,
) -> dict:
    """Compute the unified cross-domain coaching brain state for ``date``."""
    tz = metrics.local_tz(conn, user_id)
    now_local = dt.datetime.now(tz)
    cur_hour = now_local.hour if now_hour is None else int(now_hour)

    wellness = metrics.daily_wellness(conn, user_id, date)
    nut_today = metrics.nutrition_for_date(conn, user_id, date)
    targets = progress.macro_targets(conn, user_id, date)
    tdee_state = tdee_engine.compute_tdee(conn, user_id, date)
    night_today = sleep_analysis.night(conn, user_id, date)
    felt = sleep_feedback.felt(conn, user_id, date)
    rhr_base = training.rhr_baseline(conn, user_id, date)
    illness_auto = training.illness_watch(conn, user_id, date)
    self_sick = training.is_self_reported_sick(conn, user_id, date)
    tags = set(life_modes.tags_for_date(conn, user_id, date))
    travel = life_modes.active_travel(conn, user_id, date)
    injuries = life_modes.active_injuries(conn, user_id, date)
    period = longevity.periodization_state(conn, user_id, date)
    j_stat = joint_prehab.today_status(conn, user_id, date)
    sig = get_day_signals(conn, user_id, date)
    overrides = sig["overrides"]

    # Check medication status (first dose taken adds small readiness/recovery confirmation)
    meds_today = meds.day(conn, user_id, now_local)
    mag_taken = any(
        m["status"] == "taken" and ("magn" in m["name"].lower() or len(meds_today) > 0)
        for m in meds_today
    )

    # 1. Caffeine Half-Life & Sleep Physics (5h half-life -> bedtime 23:12 = 23.2h)
    coffee_str = sig["last_coffee_hhmm"]
    c_hr = _coffee_hours(coffee_str)
    if c_hr is None and "cafe_tard" in tags:
        c_hr = 15.25
        coffee_str = "15:15"
    if c_hr is not None:
        dt_bed = max(0.5, 23.2 - c_hr)
        caf_bed_mg = round(110.0 * (0.5 ** (dt_bed / 5.0)))
        late_coffee = ("cafe_tard" in tags) or (c_hr >= 14.0)
    else:
        caf_bed_mg = 0
        late_coffee = "cafe_tard" in tags

    # 2. Joint & Storm Flags (with 1-tap override guards)
    joints = j_stat["joints"]
    knee_lv = joints.get("knee_l", {}).get("severity", 0)
    sh_lv = joints.get("shoulder_r", {}).get("severity", 0)
    back_lv = joints.get("lower_back", {}).get("severity", 0)
    hip_lv = joints.get("hip_r", {}).get("severity", 0)
    max_joint = max(knee_lv, sh_lv, back_lv, hip_lv)

    knee_swap = knee_lv >= 2 and not overrides.get("joint_knee")
    sh_swap = sh_lv >= 2 and not overrides.get("joint_shoulder")
    back_swap = back_lv >= 2 and not overrides.get("joint_back")
    hip_swap = hip_lv >= 2 and not overrides.get("joint_hip")

    illness_active = (
        self_sick
        or bool(illness_auto.get("suspected"))
        or sig["storm_mode"] == "illness"
    )
    illness_swap = illness_active and not overrides.get("illness")
    cog_active = (sig["storm_mode"] == "cognitive") or (sig["meeting_hours"] >= 6)
    cog_swap = (not illness_swap) and cog_active and not overrides.get("cognitive")

    # 3. Itemized Deterministic Readiness Score (35..98)
    breakdown: list[dict[str, Any]] = []
    hrv = wellness.get("hrv_last_night_avg")
    rhr = wellness.get("resting_hr")
    tr_score = wellness.get("training_readiness_score")

    base_pts = round(tr_score) if tr_score is not None else 76
    base_label = "Base Garmin Readiness" if tr_score is not None else "Base physiologique"
    if hrv is not None or rhr is not None:
        parts = []
        if hrv is not None:
            parts.append(f"VFC {round(hrv)} ms")
        if rhr is not None:
            parts.append(f"FC {round(rhr)} bpm")
        base_label += f" ({' · '.join(parts)})"
    breakdown.append({"label": base_label, "delta": base_pts})

    sleep_sc = wellness.get("sleep_score") or (night_today.get("score") if night_today else None)
    if sleep_sc is not None:
        s_delta = round((float(sleep_sc) - 70.0) * 0.35)
        if s_delta != 0:
            breakdown.append({"label": f"Sommeil réel (score {round(sleep_sc)})", "delta": s_delta})

    if rhr is not None and rhr_base is not None:
        r_diff = round(float(rhr) - float(rhr_base))
        if r_diff >= 4:
            breakdown.append({"label": f"FC repos +{r_diff} bpm vs base", "delta": -min(12, r_diff * 2)})
        elif r_diff <= -2:
            breakdown.append({"label": f"FC repos calme ({r_diff} bpm)", "delta": 3})

    if felt == "good":
        breakdown.append({"label": "Ressenti réveil : En forme", "delta": 4})
    elif felt == "bad":
        breakdown.append({"label": "Ressenti réveil : Fatigué", "delta": -8})
    if mag_taken:
        breakdown.append({"label": "Supplémentation prise", "delta": 2})

    tag_impacts = {
        "alcool": ("Facteur : Alcool", -9),
        "stress_pro": ("Facteur : Stress élevé", -5),
        "courbatures": ("Facteur : Courbatures", -4),
        "ecran_tard": ("Facteur : Écran tardif", -3),
        "repas_tard": ("Facteur : Dîner tardif", -2),
        "bonne_energie": ("Facteur : Pleine forme", 4),
    }
    for tk, (lbl, dlt) in tag_impacts.items():
        if tk in tags:
            breakdown.append({"label": lbl, "delta": dlt})

    if caf_bed_mg > 32:
        breakdown.append({"label": f"Caféine à 23h12 (~{caf_bed_mg} mg)", "delta": -3})
    if max_joint >= 2:
        breakdown.append({"label": f"Raideur articulaire ({max_joint}/3)", "delta": -4})
    if sig["meeting_hours"] >= 6:
        breakdown.append({"label": f"Charge mentale ({sig['meeting_hours']}h agenda)", "delta": -7})
    if illness_active:
        breakdown.append({"label": "Bouclier Maladie actif", "delta": -18})

    readiness = max(35, min(98, sum(x["delta"] for x in breakdown)))

    # 4. Hydration, Calories, Protein, and Activity NEAT Targets
    base_hyd = targets.get("hydration_target_ml") or 2500
    hyd_goal = (
        int(base_hyd)
        + (500 if illness_swap else 0)
        + (400 if "alcool" in tags else 0)
        + (250 if late_coffee else 0)
    )
    hyd_ml = int(wellness.get("hydration_ml_today") or 0)
    hyd_rem = max(0, hyd_goal - hyd_ml)
    if cur_hour >= 21:
        hyd_pace_hint = (
            "Limiter à petites gorgées après 21h (sommeil)"
            if hyd_rem > 300 else "Cible hydrique atteinte · repos nocturne"
        )
    elif cur_hour >= 16 and hyd_rem >= 600:
        hyd_pace_hint = f"+{hyd_rem} ml à boire avant 20h00"
    elif hyd_rem > 0:
        hyd_pace_hint = f"Reste {hyd_rem} ml sur cible du jour"
    else:
        hyd_pace_hint = "Hydratation du jour complète ✓"

    base_kcal_goal = targets.get("calorie_target_kcal") or tdee_state.get("true_tdee_kcal") or 2200
    kcal_goal = (tdee_state.get("true_tdee_kcal") or base_kcal_goal) if illness_swap else base_kcal_goal
    kcal_logged = round(nut_today.get("calories_kcal") or 0)
    rem_kcal = max(0, int(kcal_goal) - kcal_logged)
    surplus_kcal = kcal_logged - int(kcal_goal)

    base_prot = targets.get("protein_target_g") or 140
    prot_bonus = 10 if (max_joint >= 2 or "courbatures" in tags) else 0
    prot_goal = int(base_prot) + prot_bonus
    prot_logged = round(nut_today.get("protein_g") or 0)
    rem_prot = max(0, prot_goal - prot_logged)

    try:
        user_step_goal = int(db.get_setting(conn, user_id, "step_goal") or period["step_base"])
    except ValueError:
        user_step_goal = period["step_base"]
    try:
        desk_h = int(db.get_setting(conn, user_id, "desk_hours_default") or 8)
    except ValueError:
        desk_h = 8

    step_goal = user_step_goal
    if illness_swap:
        step_goal = min(4500, user_step_goal)
    else:
        if surplus_kcal > 200:
            step_goal += 1200
        if desk_h >= 8 and db.get_setting(conn, user_id, "desk_job") != "0":
            step_goal += 800
        if felt == "bad" or "courbatures" in tags:
            step_goal -= 1000
    step_goal = max(4000, step_goal)
    steps_today = int(tdee_state.get("steps_today") or 0)
    steps_rem = max(0, step_goal - steps_today)

    # 5. Sleep Window & Bedtime Target
    sleep_target_min = 450 + (45 if illness_swap else 0) + (25 if felt == "bad" else 0) + (20 if "alcool" in tags else 0)
    wind_down = "22:15" if (late_coffee or "stress_pro" in tags or sig["meeting_hours"] >= 6) else "22:35"

    # 6. Tonight's Adapted Mission & Sync Diff Guardrail
    rec_level = (
        0 if illness_swap else
        4 if cog_swap else
        5 if ("alcool" in tags or felt == "bad") else
        6 if late_coffee else 8
    )

    log_entry = conn.execute(
        "SELECT * FROM coach_log WHERE user_id = ? AND local_date = ? ORDER BY created_at DESC LIMIT 1",
        (user_id, date),
    ).fetchone()
    base_title = "Séance du soir"
    base_level = None
    if log_entry:
        stype = log_entry["session_type"]
        if log_entry["tier"] == training.TIER_REST:
            base_title = "Repos planifié"
        elif log_entry["tier"] == training.TIER_RECOVERY:
            base_title = "Marche de récupération"
        else:
            base_title = training.SESSION_LABEL_FR.get(stype, stype or "Séance du soir")
        base_level = log_entry["level"]

    joint_swap_tags = [
        sw["label"] for sw in j_stat["swaps"]
        if not (
            ("knee" in sw["joint_key"] and overrides.get("joint_knee"))
            or ("shoulder" in sw["joint_key"] and overrides.get("joint_shoulder"))
            or (sw["joint_key"] == "lower_back" and overrides.get("joint_back"))
            or (sw["joint_key"] == "hip_r" and overrides.get("joint_hip"))
        )
    ]

    if illness_swap:
        mission_title = "Repos & Mobilité Douce (Bouclier Actif)"
        mission_sub = "Streaks gelés sans pénalité · Garmin allégé · Reprise J+1 → J+5"
    elif cog_swap:
        mission_title = "Zone 2 Décompression · Cardio Doux"
        mission_sub = f"{sig['meeting_hours']}h de réunions · Swap cardio léger 35 min"
    elif travel and travel.get("rest_only"):
        mission_title = f"Vacances ({travel['label']}) · Repos"
        mission_sub = "Aucune séance prévue · série protégée"
    elif travel and travel.get("bodyweight_only"):
        mission_title = f"Voyage ({travel['label']}) · Poids du corps"
        mission_sub = "Équipement absent · circuit complet sans matériel"
    elif joint_swap_tags:
        mission_title = f"{base_title} (Adapté Articulations)"
        mission_sub = f"Substitution auto : {', '.join(joint_swap_tags)} protégés"
    elif injuries:
        inj_names = ", ".join(x["label"] for x in injuries)
        mission_title = f"{base_title} (Zones ménagées)"
        mission_sub = f"Adapté pour : {inj_names}"
    else:
        mission_title = base_title + (f" · niv. {base_level}" if base_level is not None else "")
        mission_sub = f"Préhab {desk_h}h bureau prête · ~35–40 min"

    # The proposal only appears when approving it would change what the
    # watch and the calendar carry (day_actions.push_today), and it goes
    # away once they do -- not because a key was stored.
    pending_sync: Optional[dict[str, Any]] = None
    if log_entry:
        import day_actions

        tier_now = log_entry["tier"] or training.TIER_TRAIN
        orig_tier = day_actions.original_tier(log_entry)
        adapted = bool(log_entry["adapted_from"])
        anyway = day_actions.anyway_for(conn, user_id, date) is not None
        if anyway:
            pass
        elif illness_swap and tier_now != training.TIER_REST:
            pending_sync = {
                "key": "illness",
                "before": base_title,
                "after": "Repos (séance retirée de la montre)",
                "reason": "Bouclier Maladie / détresse détectée",
                "undo_kind": "illness",
            }
        elif (cog_swap and log_entry["session_type"]
              and tier_now != training.TIER_RECOVERY
              and (tier_now == training.TIER_TRAIN
                   or orig_tier == training.TIER_TRAIN)):
            pending_sync = {
                "key": "cognitive",
                "before": base_title,
                "after": "Zone 2 Décompression : marche active 35 min",
                "reason": f"{sig['meeting_hours']}h de réunions consécutives",
                "undo_kind": "cognitive",
            }
        elif adapted and not illness_swap and not cog_swap:
            pending_sync = {
                "key": "restore",
                "before": base_title,
                "after": "Séance prévue ce matin",
                "reason": "Le bouclier n'est plus actif",
                "undo_kind": None,
            }
        else:
            watch_match = day_actions.watch_signature_matches(conn, user_id, date)
            need_cal_refresh = (
                watch_match is None
                and day_actions.calendar_needs_refresh(
                    conn, user_id, date,
                    approved_sync_key=sig["approved_sync_key"],
                )
            )
            if watch_match is False or need_cal_refresh:
                ukind = (
                    "joint_knee" if knee_swap else
                    "joint_shoulder" if sh_swap else
                    "joint_back" if back_swap else
                    "joint_hip" if hip_swap else None
                )
                reason = (
                    f"{', '.join(joint_swap_tags)} — substitution protectrice auto"
                    if joint_swap_tags else
                    "Zones ménagées : " + ", ".join(x["label"] for x in injuries)
                    if injuries else
                    f"Voyage ({travel['label']}) : sans matériel"
                    if travel and travel.get("bodyweight_only") else
                    "Programme modifié depuis ce matin"
                )
                pending_sync = {
                    "key": "refresh",
                    "before": (
                        "Séance actuellement sur l'agenda"
                        if watch_match is None
                        else "Séance actuellement sur la montre"
                    ),
                    "after": mission_title,
                    "reason": reason,
                    "undo_kind": ukind,
                }

    # 7. Time-of-Day Contextual Next Best Action
    if illness_swap:
        next_action = {
            "tag": "Bouclier Immunitaire",
            "headline": f"Priorité repos : hydrate +{hyd_rem} ml et vise {_fmt_dur(sleep_target_min)} de sommeil.",
            "body": f"Séries protégées sans pénalité · calories relevées à {kcal_goal} kcal · pas plafonnés à {step_goal}.",
            "cta": "+250 ml Eau" if hyd_rem > 0 else "Voir Bouclier",
            "cta_type": "hyd_250" if hyd_rem > 0 else "storm",
        }
    elif cur_hour < 11:
        next_action = {
            "tag": "Matin · Lancement",
            "headline": "Lumière naturelle 15 min + hydratation matinale 500 ml.",
            "body": f"Préparation à {readiness}/100. {f'Protéines +10 g ({prot_goal} g) pour soutenir les tissus.' if prot_bonus else 'Rythme métabolique nominal.'}",
            "cta": "+500 ml Eau",
            "cta_type": "hyd_500",
        }
    elif cur_hour < 16:
        next_action = {
            "tag": "Mi-Journée · Caféine & Bureau",
            "headline": (
                "Caféine tardive détectée : stop café & boire +250 ml."
                if late_coffee else
                f"Limite caféine à 14h00 + objectif {step_goal:,}".replace(",", " ") + " pas."
            ),
            "body": f"Bureau ({desk_h}h) : il reste {steps_rem:,}".replace(",", " ") + " pas aujourd'hui.",
            "cta": "+1 500 Pas" if steps_rem > 1000 else "+250 ml Eau",
            "cta_type": "steps" if steps_rem > 1000 else "hyd_250",
        }
    elif cur_hour < 20:
        next_action = {
            "tag": "Fin d'après-midi · Pont Sport & Dîner",
            "headline": (
                f"Avant 20h : +{hyd_rem} ml d'eau et {steps_rem} pas avant/après séance."
                if steps_rem > 1200 and hyd_rem > 500 else
                f"Dîner cible : {rem_prot} g prot. / {rem_kcal} kcal restants."
            ),
            "body": f"Préparation à {readiness}/100 · {mission_title} ({mission_sub}).",
            "cta": "Voir Préhab" if joint_swap_tags else "Démarrer Séance",
            "cta_type": "prehab" if joint_swap_tags else "focus",
        }
    else:
        next_action = {
            "tag": f"Soir · Sas Sommeil {wind_down}",
            "headline": (
                f"Lumière tamisée & écrans coupés à {wind_down}."
                if mag_taken else
                f"Prendre ton traitement du soir et couper les écrans à {wind_down}."
            ),
            "body": (
                f"Caféine restante à 23h12 : ~{caf_bed_mg} mg · objectif {_fmt_dur(sleep_target_min)}."
                if caf_bed_mg else f"Aucun résidu caféine · objectif sommeil {_fmt_dur(sleep_target_min)}."
            ),
            "cta": "Voir Sommeil",
            "cta_type": "sleep",
        }

    tz_key = (db.get_setting(conn, user_id, "tz_shift_preset") or "home").strip().lower()
    if tz_key not in TZ_PRESETS:
        tz_key = "home"
    try:
        streak_freezes = int(db.get_setting(conn, user_id, "streak_freezes_left") or 2)
    except ValueError:
        streak_freezes = 2

    return {
        "readiness": readiness,
        "breakdown": breakdown,
        "confidence_pct": tdee_state["confidence_pct"],
        "tdee_locked": tdee_state["locked"],
        "caffeine": {
            "last_coffee": coffee_str or "Aucun",
            "caffeine_at_bed_mg": caf_bed_mg,
            "late_coffee": late_coffee,
            "latency_delta": "+12 min" if late_coffee else "Normal",
            "wind_down": wind_down,
            "sleep_target_min": sleep_target_min,
        },
        "fuel": {
            "hyd_goal_ml": hyd_goal,
            "hyd_ml": hyd_ml,
            "hyd_rem_ml": hyd_rem,
            "hyd_pace_hint": hyd_pace_hint,
            "kcal_goal": int(kcal_goal),
            "kcal_logged": kcal_logged,
            "rem_kcal": rem_kcal,
            "surplus_kcal": surplus_kcal,
            "prot_goal": prot_goal,
            "prot_logged": prot_logged,
            "rem_prot": rem_prot,
        },
        "activity": {
            "step_goal": step_goal,
            "steps": steps_today,
            "steps_remaining": steps_rem,
            "neat_delta_kcal": tdee_state["neat_delta_kcal"],
            "desk_hours": desk_h,
        },
        "storm": {
            "mode": "illness" if illness_active else "cognitive" if cog_active else "normal",
            "illness_auto": bool(illness_auto.get("suspected")),
            "illness_signals": illness_auto.get("signals") or [],
            "illness_active": illness_active,
            "cognitive_active": cog_active,
            "meeting_hours": sig["meeting_hours"],
            "streak_freezes": streak_freezes,
            "return_ramp": [
                {"day": "J+1 · 50%", "label": "Mobilité"},
                {"day": "J+3 · 75%", "label": "Zone 2"},
                {"day": "J+5 · 100%", "label": "Force complète"},
            ],
        },
        "sport": {
            "mission_title": mission_title,
            "mission_sub": mission_sub,
            "rec_level": rec_level,
            "joint_swaps": joint_swap_tags,
            "pending_sync": pending_sync,
        },
        "circadian": {
            "preset": tz_key,
            "spec": TZ_PRESETS[tz_key],
            "presets": TZ_PRESETS,
        },
        "next_action": next_action,
        "adapt_log": recent_adaptations(conn, user_id, limit=12),
        "overrides": overrides,
    }


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp()) / "brain_test.db"
    c = db.connect(tmp)
    db.init_db(c)
    uid = db.create_user(c, "laurent", "pw-123456", approved=True)
    day = "2026-12-17"

    c.execute(
        "INSERT INTO weight (uuid, user_id, time_utc, local_date, kg) VALUES "
        "('w1', ?, '2026-12-17T07:00:00+00:00', ?, 77.5)", (uid, day),
    )
    c.execute(
        "INSERT INTO garmin_training_readiness (user_id, local_date, score) VALUES (?, ?, 84)",
        (uid, day),
    )
    c.execute(
        "INSERT INTO sleep_sessions (uuid, user_id, start_utc, end_utc, local_date, sleep_score) VALUES "
        "('s1', ?, '2026-12-16T23:00:00+00:00', '2026-12-17T06:00:00+00:00', ?, 80)", (uid, day),
    )
    c.commit()

    b0 = compute(c, uid, day, now_hour=17)
    assert 60 <= b0["readiness"] <= 98 and b0["caffeine"]["caffeine_at_bed_mg"] == 0

    # Late coffee triggers half-life caffeine calculation & hyd bump
    update_day_signals(c, uid, day, last_coffee_hhmm="15:30")
    b_caf = compute(c, uid, day, now_hour=17)
    assert b_caf["caffeine"]["caffeine_at_bed_mg"] > 32 and b_caf["caffeine"]["late_coffee"]
    assert b_caf["fuel"]["hyd_goal_ml"] > b0["fuel"]["hyd_goal_ml"]

    import day_actions
    from ingest import garmin_api

    # No morning run: nothing to send, so nothing to approve.
    joint_prehab.set_joint(c, uid, day, "knee_l", 2)
    assert compute(c, uid, day, now_hour=17)["sport"]["pending_sync"] is None
    joint_prehab.set_joint(c, uid, day, "knee_l", 0)

    # The morning run logged a leg day and sent it to the watch.
    c.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, 'x', ?, 'green', "
        "'lower_body', 4, 'm', 'train')", (uid, day))
    morning = day_actions.target(c, uid, day)
    c.execute(
        "INSERT INTO garmin_planned_workouts (user_id, local_date, workout_id, "
        "signature, kind) VALUES (?, ?, '1', ?, 'lower_body')",
        (uid, day, garmin_api.workout_signature("lower_body", morning["values"])))
    c.commit()
    assert compute(c, uid, day, now_hour=17)["sport"]["pending_sync"] is None

    # Knee stiffness >= 2: the session is rebuilt without the knees, the
    # watch no longer matches -> a "refresh" to approve; +10 g protein.
    # Undo keeps the original session and the proposal goes away.
    joint_prehab.set_joint(c, uid, day, "knee_l", 2)
    b_j = compute(c, uid, day, now_hour=17)
    assert b_j["sport"]["pending_sync"]["key"] == "refresh", b_j["sport"]["pending_sync"]
    assert b_j["sport"]["pending_sync"]["undo_kind"] == "joint_knee"
    assert b_j["fuel"]["prot_goal"] == b0["fuel"]["prot_goal"] + 10
    apply_override(c, uid, day, "joint_knee")
    b_u = compute(c, uid, day, now_hour=17)
    assert b_u["sport"]["pending_sync"] is None

    # Approving pushes; once the watch has the rebuilt session, no proposal.
    clear_overrides(c, uid, day)
    sent = []
    garmin_api.has_tokens = lambda username: True
    garmin_api.get_client = lambda username: object()

    def fake_sync(conn_, uid_, client, date_, kind, level, values):
        sent.append(kind)
        if kind is None:  # as the real one: the workout and its row go
            conn_.execute(
                "DELETE FROM garmin_planned_workouts WHERE user_id = ? AND "
                "local_date = ?", (uid_, date_))
            return "removed"
        conn_.execute(
            "INSERT INTO garmin_planned_workouts (user_id, local_date, "
            "workout_id, signature, kind) VALUES (?, ?, '1', ?, ?) "
            "ON CONFLICT (user_id, local_date) DO UPDATE SET "
            "signature = excluded.signature, kind = excluded.kind",
            (uid_, date_, garmin_api.workout_signature(kind, values or {}), kind))
        return "updated"

    garmin_api.sync_planned_workout = fake_sync
    res = approve_sync(c, uid, day, "refresh", username="laurent")
    assert sent == ["lower_body"] and "synchronise" in res["pushed"], res["pushed"]
    assert compute(c, uid, day, now_hour=17)["sport"]["pending_sync"] is None
    joint_prehab.set_joint(c, uid, day, "knee_l", 0)
    approve_sync(c, uid, day, "refresh", username="laurent")

    # Meeting overload >= 6h proposes Zone 2 decompression swap
    clear_overrides(c, uid, day)
    joint_prehab.set_joint(c, uid, day, "knee_l", 0)
    update_day_signals(c, uid, day, meeting_hours=7)
    b_cog = compute(c, uid, day, now_hour=17)
    assert b_cog["storm"]["cognitive_active"] and "Zone 2" in b_cog["sport"]["mission_title"]

    assert b_cog["sport"]["pending_sync"]["key"] == "cognitive"
    sent.clear()
    approve_sync(c, uid, day, "cognitive", username="laurent")
    assert sent == ["recovery"]
    assert day_actions.coach_entry(c, uid, day)["tier"] == "recovery"
    assert compute(c, uid, day, now_hour=17)["sport"]["pending_sync"] is None
    # Undo: the leg day is back on the row and on the watch.
    sent.clear()
    apply_override(c, uid, day, "cognitive", username="laurent")
    assert sent == ["lower_body"]
    assert day_actions.coach_entry(c, uid, day)["tier"] == "train"
    clear_overrides(c, uid, day)

    # Illness shield shifts to maintenance & caps steps; approving takes
    # the session off the watch, and the end of the shield offers it back.
    update_day_signals(c, uid, day, storm_mode="illness")
    b_ill = compute(c, uid, day, now_hour=17)
    assert b_ill["storm"]["illness_active"] and b_ill["activity"]["step_goal"] <= 4500
    assert b_ill["sport"]["pending_sync"]["key"] == "illness"
    sent.clear()
    approve_sync(c, uid, day, "illness", username="laurent")
    assert sent == [None]
    assert day_actions.coach_entry(c, uid, day)["tier"] == "rest"
    assert compute(c, uid, day, now_hour=17)["sport"]["pending_sync"] is None
    # Lifting illness while meetings >= 6h offers the cognitive walk directly.
    update_day_signals(c, uid, day, storm_mode="normal")
    b_cog2 = compute(c, uid, day, now_hour=17)
    assert b_cog2["sport"]["pending_sync"]["key"] == "cognitive", b_cog2["sport"]["pending_sync"]
    sent.clear()
    approve_sync(c, uid, day, "cognitive", username="laurent")
    assert sent == ["recovery"]
    assert day_actions.coach_entry(c, uid, day)["tier"] == "recovery"
    update_day_signals(c, uid, day, storm_mode="normal", meeting_hours=0)
    b_end = compute(c, uid, day, now_hour=17)
    assert b_end["sport"]["pending_sync"]["key"] == "restore", b_end["sport"]["pending_sync"]
    sent.clear()
    approve_sync(c, uid, day, "restore", username="laurent")
    assert sent == ["lower_body"]
    assert day_actions.coach_entry(c, uid, day)["adapted_from"] is None

    # Calendar-only account (no Garmin workout sent): sore joint triggers refresh,
    # approval updates the agenda, clearing the joint offers refresh back.
    import gcal
    import session_history

    cal_uid = db.create_user(c, "calonly", "pw-123456", approved=True)
    db.set_setting(c, cal_uid, "calendar_name", "Sport")
    cal_morning_vals = training.user_session_values(c, cal_uid, "upper_body", 4, day)
    c.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier, values_json) VALUES (?, 'x', ?, "
        "'green', 'upper_body', 4, 'm', 'train', ?)",
        (cal_uid, day, json.dumps(session_history.snapshot(cal_morning_vals))),
    )
    c.commit()
    cal_pushed = []
    gcal.push_description = lambda *a, **k: cal_pushed.append(k)
    garmin_api.has_tokens = lambda username: username != "calonly"

    assert compute(c, cal_uid, day, now_hour=17)["sport"]["pending_sync"] is None
    joint_prehab.set_joint(c, cal_uid, day, "shoulder_r", 2)
    b_cal = compute(c, cal_uid, day, now_hour=17)
    assert b_cal["sport"]["pending_sync"]["key"] == "refresh"
    assert "agenda" in b_cal["sport"]["pending_sync"]["before"]
    approve_sync(c, cal_uid, day, "refresh", username="calonly")
    assert len(cal_pushed) == 1
    assert compute(c, cal_uid, day, now_hour=17)["sport"]["pending_sync"] is None
    joint_prehab.set_joint(c, cal_uid, day, "shoulder_r", 0)
    b_cal2 = compute(c, cal_uid, day, now_hour=17)
    assert b_cal2["sport"]["pending_sync"]["key"] == "refresh"
    approve_sync(c, cal_uid, day, "refresh", username="calonly")
    assert len(cal_pushed) == 2
    assert compute(c, cal_uid, day, now_hour=17)["sport"]["pending_sync"] is None

    print("coach_brain.py: all checks passed")
