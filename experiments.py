#!/usr/bin/env python3
"""N=1 Self-Experiments, Personal Playbook & 2-Second Quick Capture."""

from __future__ import annotations

import datetime as dt
import re
import secrets
import sqlite3
import statistics
import uuid as uuid_mod
from typing import Any, Optional

import db
import joint_prehab
import life_modes
import meds
import sleep_feedback

PRESETS: tuple[dict[str, Any], ...] = (
    {
        "key": "caffeine_14h",
        "title": "Zéro caféine après 14h00",
        "target_days": 14,
        "hint": "Mesure sommeil profond, VFC nocturne et FC repos",
    },
    {
        "key": "post_dinner_walk",
        "title": "Marche 10 min post-dîner",
        "target_days": 14,
        "hint": "Lissage glycémie & FC nadir nocturne",
    },
    {
        "key": "magnesium_evening",
        "title": "Magnésium 1h avant coucher",
        "target_days": 14,
        "hint": "Micro-éveils nocturnes & ressenti matinal",
    },
    {
        "key": "cold_shower_morning",
        "title": "Douche fraîche matin 90 s",
        "target_days": 14,
        "hint": "Vigilance & récupération nerveuse VFC",
    },
)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _log_adapt(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    trigger: str,
    effects: str,
    undo_kind: Optional[str] = None,
) -> None:
    conn.execute(
        "INSERT INTO adaptation_log (user_id, created_at, local_date, "
        "trigger_label, effects, undo_kind) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, _now_iso(), date, trigger, effects, undo_kind),
    )


# --- N=1 Self-Experiments ---------------------------------------------------

def start_experiment(
    conn: sqlite3.Connection,
    user_id: int,
    title: str,
    today: str,
    *,
    protocol_key: str = "",
    target_days: int = 14,
) -> int:
    """Start a new N=1 experiment, retiring any currently active one."""
    dt.date.fromisoformat(today)
    clean_title = (title or "").strip()[:140]
    if not clean_title:
        raise ValueError("Nom d'expérience requis.")
    conn.execute(
        "UPDATE experiments SET status = 'abandoned' WHERE user_id = ? AND status = 'active'",
        (user_id,),
    )
    days_n = max(3, min(60, int(target_days)))
    cur = conn.execute(
        "INSERT INTO experiments (user_id, title, protocol_key, target_days, "
        "start_date, status, created_at) VALUES (?, ?, ?, ?, ?, 'active', ?)",
        (user_id, clean_title, (protocol_key or "").strip()[:48] or None, days_n, today, _now_iso()),
    )
    _log_adapt(conn, user_id, today, f"Expérience N=1 : {clean_title}", f"Durée cible {days_n} jours")
    conn.commit()
    return cur.lastrowid


def log_day(
    conn: sqlite3.Connection,
    user_id: int,
    experiment_id: int,
    date: str,
    adhered: bool,
    note: str = "",
) -> dict:
    """Record daily adherence (1=followed, 0=deviation) for an owned experiment."""
    dt.date.fromisoformat(date)
    row = conn.execute(
        "SELECT id, title, target_days FROM experiments WHERE id = ? AND user_id = ?",
        (experiment_id, user_id),
    ).fetchone()
    if not row:
        raise ValueError("Expérience introuvable.")
    conn.execute(
        "INSERT INTO experiment_logs (experiment_id, local_date, adhered, note) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(experiment_id, local_date) "
        "DO UPDATE SET adhered = excluded.adhered, note = excluded.note",
        (experiment_id, date, 1 if adhered else 0, (note or "").strip()[:160]),
    )
    _log_adapt(
        conn, user_id, date,
        f"Expérience N=1 : {'jour respecté' if adhered else 'écart noté'}",
        row["title"],
    )
    conn.commit()
    return active_experiment(conn, user_id, date) or {"id": experiment_id}


def _window_biometrics(
    conn: sqlite3.Connection, user_id: int, start_date: str, end_date: str,
) -> dict[str, Optional[float]]:
    """Average deep sleep (min), overnight HRV (ms), and resting HR (bpm)."""
    deep_rows = conn.execute(
        "SELECT s.uuid, SUM( "
        "  (julianday(st.stage_end_utc) - julianday(st.stage_start_utc)) * 1440.0 "
        ") AS deep_min "
        "FROM sleep_sessions s "
        "JOIN sleep_stages st ON st.parent_uuid = s.uuid AND st.stage_type = 5 "
        "WHERE s.user_id = ? AND substr(s.end_utc, 1, 10) BETWEEN ? AND ? "
        "GROUP BY s.uuid",
        (user_id, start_date, end_date),
    ).fetchall()
    deep_avg = round(statistics.mean(float(r["deep_min"]) for r in deep_rows), 1) if deep_rows else None

    hrv_rows = conn.execute(
        "SELECT COALESCE(last_night_avg, weekly_avg) AS v FROM garmin_hrv "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND COALESCE(last_night_avg, weekly_avg) IS NOT NULL",
        (user_id, start_date, end_date),
    ).fetchall()
    hrv_avg = round(statistics.mean(float(r["v"]) for r in hrv_rows), 1) if hrv_rows else None

    rhr_rows = conn.execute(
        "SELECT bpm FROM resting_heart_rate WHERE user_id = ? AND local_date BETWEEN ? AND ?",
        (user_id, start_date, end_date),
    ).fetchall()
    rhr_avg = round(statistics.mean(float(r["bpm"]) for r in rhr_rows), 1) if rhr_rows else None

    return {"deep_min": deep_avg, "hrv_ms": hrv_avg, "rhr_bpm": rhr_avg}


def active_experiment(
    conn: sqlite3.Connection, user_id: int, today: str,
) -> Optional[dict]:
    """Return active experiment with Before (14d pre) vs During comparison metrics."""
    row = conn.execute(
        "SELECT id, title, protocol_key, target_days, start_date, status, summary "
        "FROM experiments WHERE user_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
        (user_id,),
    ).fetchone()
    if not row:
        return None
    exp = dict(row)
    start_d = dt.date.fromisoformat(exp["start_date"])
    today_d = dt.date.fromisoformat(today)
    day_num = max(1, min(exp["target_days"], (today_d - start_d).days + 1))

    logs = conn.execute(
        "SELECT local_date, adhered, note FROM experiment_logs "
        "WHERE experiment_id = ? ORDER BY local_date ASC",
        (exp["id"],),
    ).fetchall()
    adhered_days = sum(1 for l in logs if l["adhered"])
    today_row = next((l for l in logs if l["local_date"] == today), None)

    pre_end = (start_d - dt.timedelta(days=1)).isoformat()
    pre_start = (start_d - dt.timedelta(days=14)).isoformat()
    before = _window_biometrics(conn, user_id, pre_start, pre_end)
    during = _window_biometrics(conn, user_id, exp["start_date"], today)

    comparisons = [
        {"label": "Sommeil profond", "unit": "min", "good": "up",
         "before": before["deep_min"], "during": during["deep_min"]},
        {"label": "VFC nocturne", "unit": "ms", "good": "up",
         "before": before["hrv_ms"], "during": during["hrv_ms"]},
        {"label": "FC repos", "unit": "bpm", "good": "down",
         "before": before["rhr_bpm"], "during": during["rhr_bpm"]},
    ]
    for item in comparisons:
        if item["before"] is not None and item["during"] is not None:
            item["delta"] = round(item["during"] - item["before"], 1)
        else:
            item["delta"] = None

    return {
        **exp,
        "day_num": day_num,
        "adhered_days": adhered_days,
        "today_logged": None if not today_row else bool(today_row["adhered"]),
        "metrics": comparisons,
    }


def graduate_experiment(
    conn: sqlite3.Connection, user_id: int, experiment_id: int, today: str,
) -> dict:
    """Graduate an experiment into Playbook + Coach permanent memory."""
    row = conn.execute(
        "SELECT * FROM experiments WHERE id = ? AND user_id = ?",
        (experiment_id, user_id),
    ).fetchone()
    if not row:
        raise ValueError("Expérience introuvable.")
    exp = active_experiment(conn, user_id, today) if row["status"] == "active" else None
    impacts = []
    if exp:
        for m in exp["metrics"]:
            if m.get("delta") is not None and abs(m["delta"]) >= 0.5:
                sign = "+" if m["delta"] > 0 else ""
                impacts.append(f"{sign}{m['delta']:g} {m['unit']} {m['label'].split()[0].lower()}")
    impact_str = " · ".join(impacts[:2]) if impacts else "Protocole adopté"
    month_label = today[:7]

    conn.execute(
        "UPDATE experiments SET status = 'graduated', summary = ? WHERE id = ?",
        (impact_str, experiment_id),
    )
    conn.execute(
        "INSERT INTO playbook_rules (user_id, rule, impact, source, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (user_id, row["title"], impact_str, f"N=1 validé · {month_label}", _now_iso()),
    )
    life_modes.add_memory(conn, user_id, f"Règle N=1 validée : {row['title']}", today=today)
    _log_adapt(
        conn, user_id, today,
        f"N=1 validé : {row['title']}",
        f"Ajouté au Playbook ({impact_str}) & Mémoire Coach",
    )
    conn.commit()
    return {"ok": True, "rule": row["title"], "impact": impact_str}


def list_playbook(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, rule, impact, source, created_at FROM playbook_rules "
        "WHERE user_id = ? ORDER BY id DESC",
        (user_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def delete_playbook_rule(conn: sqlite3.Connection, user_id: int, rule_id: int) -> bool:
    cur = conn.execute(
        "DELETE FROM playbook_rules WHERE id = ? AND user_id = ?",
        (rule_id, user_id),
    )
    conn.commit()
    return bool(cur.rowcount)


# --- 2-Second Quick Capture & Shortcuts Webhook -----------------------------

def ensure_capture_token(
    conn: sqlite3.Connection, user_id: int, *, regenerate: bool = False,
) -> str:
    if not regenerate:
        existing = (db.get_setting(conn, user_id, "quick_capture_token") or "").strip()
        if existing:
            return existing
    tok = "sc_cap_" + secrets.token_urlsafe(18)
    db.set_setting(conn, user_id, "quick_capture_token", tok)
    conn.commit()
    return tok


def _stamp_utc(date: str) -> str:
    return f"{date}T12:00:00+00:00"


def _set_coffee_signal(conn: sqlite3.Connection, user_id: int, date: str, hhmm: str) -> None:
    now_iso = _now_iso()
    conn.execute(
        "INSERT INTO day_signals (user_id, local_date, last_coffee_hhmm, updated_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(user_id, local_date) DO UPDATE SET "
        "last_coffee_hhmm = excluded.last_coffee_hhmm, updated_at = excluded.updated_at",
        (user_id, date, hhmm, now_iso),
    )
    hour = int(hhmm.split(":", 1)[0])
    active_tags = set(life_modes.tags_for_date(conn, user_id, date))
    if hour >= 14 and "cafe_tard" not in active_tags:
        life_modes.toggle_tag(conn, user_id, date, "cafe_tard")
    elif hour < 14 and "cafe_tard" in active_tags:
        life_modes.toggle_tag(conn, user_id, date, "cafe_tard")


def parse_and_apply(
    conn: sqlite3.Connection,
    user_id: int,
    raw_text: str,
    date: str,
    *,
    source: str = "Web",
) -> dict:
    """Parse natural French shorthand (2-second capture) and apply to DB."""
    dt.date.fromisoformat(date)
    raw = (raw_text or "").strip()[:240]
    if not raw:
        raise ValueError("Saisie vide.")
    lo = raw.lower()
    stamp = _stamp_utc(date)
    uid_hex = uuid_mod.uuid4().hex[:10]

    parsed_kind = "note"
    parsed_summary = raw
    adapt_effects = raw

    if m := re.match(r"^(?:m[ée]morise|retiens)\s*:?\s*(.+)$", raw, re.IGNORECASE):
        note_txt = m.group(1).strip()
        life_modes.add_memory(conn, user_id, note_txt, today=date)
        parsed_kind = "memory"
        parsed_summary = f"Mémoire ajoutée : {note_txt}"
        adapt_effects = parsed_summary

    elif (ml_m := re.search(r"(\d{2,4})\s*ml\b", lo)) or "eau" in lo:
        vol = max(50, min(3000, int(ml_m.group(1)) if ml_m else 250))
        conn.execute(
            "INSERT INTO hydration (uuid, user_id, start_utc, end_utc, local_date, volume_ml) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (f"smartcoach-water-{uid_hex}", user_id, stamp, stamp, date, float(vol)),
        )
        parsed_kind = "hydration"
        parsed_summary = f"+{vol} ml eau enregistrés"
        adapt_effects = f"Hydratation +{vol} ml"

    elif step_m := re.search(r"(\+?)\s*(\d{2,5})\s*pas\b", lo):
        is_add = bool(step_m.group(1)) or int(step_m.group(2)) < 4000
        count = max(50, min(40000, int(step_m.group(2))))
        if not is_add:
            conn.execute(
                "DELETE FROM steps WHERE user_id = ? AND local_date = ? AND uuid LIKE 'smartcoach-steps-%'",
                (user_id, date),
            )
        conn.execute(
            "INSERT INTO steps (uuid, user_id, start_utc, end_utc, local_date, count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (f"smartcoach-steps-{uid_hex}", user_id, stamp, stamp, date, count),
        )
        parsed_kind = "steps"
        parsed_summary = f"{'+' if is_add else ''}{count} pas enregistrés"
        adapt_effects = f"Activité +{count} pas · NEAT recalculé"

    elif any(k in lo for k in ("café", "cafe", "espresso", "coffee")):
        tm = re.search(r"(\d{1,2})\s*[:h]\s*(\d{2})?", lo)
        if tm:
            hh = max(0, min(23, int(tm.group(1))))
            mm = max(0, min(59, int(tm.group(2) or 0)))
            hhmm = f"{hh:02d}:{mm:02d}"
        else:
            now_l = dt.datetime.now()
            hhmm = now_l.strftime("%H:%M")
        _set_coffee_signal(conn, user_id, date, hhmm)
        parsed_kind = "caffeine"
        parsed_summary = f"Caféine notée à {hhmm}"
        adapt_effects = f"Demi-vie 5h dès {hhmm} · Coucher & hydratation ajustés"

    elif any(k in lo for k in ("genou", "épaule", "epaule", "lombaire", "dos", "hanche")):
        jkey = (
            "knee_l" if "genou" in lo else
            "shoulder_r" if ("épaule" in lo or "epaule" in lo) else
            "hip_r" if "hanche" in lo else "lower_back"
        )
        vm = re.search(r"([0-3])", lo)
        sev = int(vm.group(1)) if vm else 2
        joint_prehab.set_joint(conn, user_id, date, jkey, sev, note=raw)
        parsed_kind = "joint"
        parsed_summary = f"{joint_prehab.JOINT_META[jkey][0]} = {sev}/3"
        adapt_effects = "Préhab & substitutions mises à jour"

    elif any(k in lo for k in ("bien dormi", "mal dormi", "nuit normale")):
        rating = "good" if "bien dormi" in lo else "bad" if "mal dormi" in lo else "ok"
        sleep_feedback.record(conn, user_id, date, rating)
        parsed_kind = "sleep"
        parsed_summary = f"Ressenti nuit : {rating}"
        adapt_effects = f"Ressenti sommeil ({rating}) pris en compte"

    elif "magnésium" in lo or "magnesium" in lo or "vitamine" in lo or "oméga" in lo or "omega" in lo:
        matched = None
        for m_row in meds.list_meds(conn, user_id):
            if m_row["active"] and any(w in m_row["name"].lower() for w in lo.split() if len(w) >= 4):
                matched = m_row
                break
        if matched and matched["times"]:
            meds.mark(conn, user_id, matched["id"], date, matched["times"][0], "taken")
            parsed_summary = f"{matched['name']} marqué pris"
        else:
            parsed_summary = f"Prise notée : {raw}"
        parsed_kind = "med"
        adapt_effects = parsed_summary

    else:
        kcal_m = re.search(r"(\d{2,4})\s*kcal", lo)
        prot_m = re.search(r"(\d{1,3})\s*g(?:\b|\s|prot)", lo)
        kcal = float(kcal_m.group(1)) if kcal_m else 350.0
        prot = float(prot_m.group(1)) if prot_m else 22.0
        name = re.sub(r"(\d+\s*(?:kcal|g))", "", raw, flags=re.IGNORECASE).strip(" ·,-") or raw
        conn.execute(
            "INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, local_date, "
            "meal_type, calories, protein_g, carbs_g, fat_g) VALUES (?, ?, ?, ?, ?, 4, ?, ?, 25, 10)",
            (f"smartcoach-quick-{uid_hex}", user_id, stamp, stamp, date, kcal, prot),
        )
        parsed_kind = "meal"
        parsed_summary = f"Repas {name} (+{round(kcal)} kcal, +{round(prot)} g prot.)"
        adapt_effects = parsed_summary

    now_iso = _now_iso()
    conn.execute(
        "INSERT INTO quick_captures (user_id, created_at, local_date, source, "
        "raw_text, parsed_kind, parsed_summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, now_iso, date, source[:40], raw, parsed_kind, parsed_summary),
    )
    if parsed_kind != "joint":
        _log_adapt(conn, user_id, date, f"Capture ({source}) : {raw}", adapt_effects)
    conn.commit()
    return {
        "ok": True,
        "kind": parsed_kind,
        "summary": parsed_summary,
        "raw": raw,
        "source": source,
    }


def recent_captures(conn: sqlite3.Connection, user_id: int, limit: int = 8) -> list[dict]:
    rows = conn.execute(
        "SELECT id, created_at, local_date, source, raw_text, parsed_kind, parsed_summary "
        "FROM quick_captures WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp()) / "exp_test.db"
    c = db.connect(tmp)
    db.init_db(c)
    uid = db.create_user(c, "laurent", "pw-123456", approved=True)

    # Seed pre vs during HRV to test live comparison
    for i in range(1, 5):
        c.execute(
            "INSERT INTO garmin_hrv (user_id, local_date, last_night_avg) VALUES (?, ?, 60.0)",
            (uid, f"2026-12-0{i}"),
        )
    c.execute(
        "INSERT INTO garmin_hrv (user_id, local_date, last_night_avg) VALUES (?, '2026-12-16', 68.0)",
        (uid,),
    )
    c.commit()

    eid = start_experiment(c, uid, "Zéro caféine après 14h00", "2026-12-10", protocol_key="caffeine_14h")
    st = log_day(c, uid, eid, "2026-12-16", adhered=True)
    assert st["day_num"] == 7 and st["adhered_days"] == 1
    hrv_m = next(m for m in st["metrics"] if m["label"] == "VFC nocturne")
    assert hrv_m["before"] == 60.0 and hrv_m["during"] == 68.0 and hrv_m["delta"] == 8.0

    grad = graduate_experiment(c, uid, eid, "2026-12-17")
    assert grad["ok"] and len(list_playbook(c, uid)) == 1
    assert any("cafe" in m["note"].lower() or "café" in m["note"].lower() for m in life_modes.active_memories(c, uid, "2026-12-17"))

    # Quick capture across intents
    assert parse_and_apply(c, uid, "+250 ml eau", "2026-12-17", source="iOS")["kind"] == "hydration"
    assert parse_and_apply(c, uid, "+1500 pas", "2026-12-17")["kind"] == "steps"
    assert parse_and_apply(c, uid, "Café 15:10", "2026-12-17")["kind"] == "caffeine"
    assert "cafe_tard" in life_modes.tags_for_date(c, uid, "2026-12-17")
    assert parse_and_apply(c, uid, "Genou 2/3", "2026-12-17")["kind"] == "joint"
    assert "quads" in joint_prehab.today_status(c, uid, "2026-12-17")["protected_muscles"]
    assert parse_and_apply(c, uid, "Skyr Avoine 380 kcal 30g", "2026-12-17")["kind"] == "meal"
    assert parse_and_apply(c, uid, "Mémorise: repos dimanche", "2026-12-17")["kind"] == "memory"
    assert len(recent_captures(c, uid, limit=10)) == 6
    tok = ensure_capture_token(c, uid)
    assert tok.startswith("sc_cap_") and ensure_capture_token(c, uid) == tok

    print("experiments.py: all checks passed")
