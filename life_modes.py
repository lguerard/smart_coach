#!/usr/bin/env python3
"""Contextual life modes & coach memory:
1. Temporary injuries / sensitive zones (adapt movements automatically).
2. Travel / vacation periods (bodyweight fallback, mute routine nudges, freeze streaks).
3. Daily 1-tap lifestyle/feeling tags (feeding correlations & morning context).
4. Coach memory notes (persistent or expiring reminders injected in coach + LLM chat).
"""

import datetime as dt
import sqlite3
from typing import Optional

TAG_CATALOG = (
    {"key": "cafe_tard", "label": "Café tardif", "tone": "warning",
     "desc": "Caféine après 15 h"},
    {"key": "alcool", "label": "Alcool", "tone": "warning",
     "desc": "Verre(s) le soir"},
    {"key": "stress_pro", "label": "Stress élevé", "tone": "warning",
     "desc": "Journée tendue ou chargée"},
    {"key": "courbatures", "label": "Courbatures", "tone": "muted",
     "desc": "Raideurs musculaires notables"},
    {"key": "ecran_tard", "label": "Écran tardif", "tone": "warning",
     "desc": "Écrans juste avant de dormir"},
    {"key": "repas_tard", "label": "Dîner tardif", "tone": "muted",
     "desc": "Repas peu avant le coucher"},
    {"key": "bonne_energie", "label": "Pleine forme", "tone": "good",
     "desc": "Sensation d'énergie nette"},
)
TAG_KEYS = {t["key"]: t for t in TAG_CATALOG}

_AVOID_WEIGHT = 0.6


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# --- Injuries / Sensitive Zones ---------------------------------------------

def add_injury(
    conn: sqlite3.Connection,
    user_id: int,
    muscle: str,
    end_date_or_days,
    note: str = "",
    today: Optional[str] = None,
) -> int:
    """Declare a temporary sensitive area for ``muscle`` (key of muscles.MUSCLES)."""
    import muscles

    if muscle not in muscles.MUSCLES:
        raise ValueError(f"Zone musculaire inconnue : {muscle}")
    start = today or dt.date.today().isoformat()
    if isinstance(end_date_or_days, int) or (
        isinstance(end_date_or_days, str) and end_date_or_days.isdigit()
    ):
        days = max(1, min(90, int(end_date_or_days)))
        end = (dt.date.fromisoformat(start) + dt.timedelta(days=days - 1)).isoformat()
    else:
        end = str(end_date_or_days).strip()
        dt.date.fromisoformat(end)
    if end < start:
        end = start
    clean_note = (note or "").strip()[:240]
    cur = conn.execute(
        "INSERT INTO injuries (user_id, muscle, note, start_date, end_date, "
        "active, created_at) VALUES (?, ?, ?, ?, ?, 1, ?)",
        (user_id, muscle, clean_note, start, end, _now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def active_injuries(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> list[dict]:
    """Active injuries covering ``date``."""
    import muscles

    rows = conn.execute(
        "SELECT id, muscle, note, start_date, end_date FROM injuries "
        "WHERE user_id = ? AND active = 1 AND start_date <= ? AND end_date >= ? "
        "ORDER BY end_date DESC, id DESC",
        (user_id, date, date),
    ).fetchall()
    return [
        {**dict(r), "label": muscles.MUSCLES.get(r["muscle"], r["muscle"])}
        for r in rows
    ]


def injured_muscles(conn: sqlite3.Connection, user_id: int, date: str) -> set[str]:
    return {row["muscle"] for row in active_injuries(conn, user_id, date)}


def clear_injury(conn: sqlite3.Connection, user_id: int, injury_id: int) -> bool:
    cur = conn.execute(
        "UPDATE injuries SET active = 0 WHERE id = ? AND user_id = ?",
        (injury_id, user_id),
    )
    conn.commit()
    return bool(cur.rowcount)


def filter_session_for_injuries(
    values: dict, injured_set: set[str], equipment: Optional[dict] = None,
) -> dict:
    """Substitute or flag session variants hitting any injured muscle."""
    if not values or not injured_set or not values.get("variants"):
        return values
    import exercise_library

    changed = values
    for slot, variant in list(values["variants"].items()):
        mus = variant.get("muscles") or {}
        hitting = [m for m, w in mus.items() if m in injured_set and w >= _AVOID_WEIGHT]
        if not hitting:
            continue
        # Look for an alternative in the same slot that avoids injured muscles
        replacement = None
        if slot in exercise_library.LADDERS:
            slot_muscles = (exercise_library.ladder(slot, equipment) or {}).get("muscles") or {}
            for cand in exercise_library.alternatives(slot, equipment):
                cmus = cand.get("muscles") or slot_muscles
                if cmus and not any(m in injured_set and w >= _AVOID_WEIGHT for m, w in cmus.items()):
                    replacement = {**cand, "muscles": dict(cmus)}
                    break
        if replacement is not None:
            replacement["injury_swapped_from"] = variant.get("name", "")
            if exercise_library.is_one_sided(slot, replacement["key"]):
                replacement["sides"] = True
            changed = exercise_library.put_move(changed, slot, replacement)
        else:
            flagged = dict(variant)
            flagged["injury_warning"] = True
            flagged["injury_muscles"] = hitting
            changed = exercise_library.put_move(changed, slot, flagged)
    return changed


# --- Travel / Vacations -----------------------------------------------------

def add_travel(
    conn: sqlite3.Connection,
    user_id: int,
    start_date: str,
    end_date: str,
    label: str = "",
    bodyweight_only: bool = True,
    mute_nudges: bool = True,
    freeze_streak: bool = True,
    rest_only: bool = False,
) -> int:
    """A trip or a holiday, both days included.

    ``rest_only``: no session at all over the period -- nothing planned,
    nothing asked in the evening, the streak kept. Otherwise the sessions
    go on, without equipment when ``bodyweight_only`` (the treadmill
    becomes a walk outside).
    """
    if rest_only:
        bodyweight_only = mute_nudges = freeze_streak = True
    start = dt.date.fromisoformat(str(start_date).strip()).isoformat()
    end = dt.date.fromisoformat(str(end_date).strip()).isoformat()
    if end < start:
        raise ValueError("La date de fin doit être postérieure au début.")
    cur = conn.execute(
        "INSERT INTO travel_periods (user_id, label, start_date, end_date, "
        "rest_only, bodyweight_only, mute_nudges, freeze_streak, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, (label or "Déplacement").strip()[:120], start, end,
         int(bool(rest_only)), int(bool(bodyweight_only)), int(bool(mute_nudges)),
         int(bool(freeze_streak)), _now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def active_travel(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM travel_periods WHERE user_id = ? AND "
        "start_date <= ? AND end_date >= ? ORDER BY id DESC LIMIT 1",
        (user_id, date, date),
    ).fetchone()
    return dict(row) if row else None


def holiday(conn: sqlite3.Connection, user_id: int, date: str) -> Optional[dict]:
    """The holiday without sessions covering ``date``, or None."""
    trip = active_travel(conn, user_id, date)
    return trip if trip and trip["rest_only"] else None


def without_equipment(conn: sqlite3.Connection, user_id: int, date: str) -> bool:
    """Whether that day's session was the one without equipment: it says
    little about being ready for more at home."""
    trip = active_travel(conn, user_id, date)
    return bool(trip and trip["bodyweight_only"])


def list_travel(
    conn: sqlite3.Connection, user_id: int, limit: int = 10,
) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM travel_periods WHERE user_id = ? "
        "ORDER BY start_date DESC, id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def delete_travel(conn: sqlite3.Connection, user_id: int, period_id: int) -> bool:
    cur = conn.execute(
        "DELETE FROM travel_periods WHERE id = ? AND user_id = ?",
        (period_id, user_id),
    )
    conn.commit()
    return bool(cur.rowcount)


def is_streak_frozen(conn: sqlite3.Connection, user_id: int, date: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM travel_periods WHERE user_id = ? AND freeze_streak = 1 "
        "AND start_date <= ? AND end_date >= ? LIMIT 1",
        (user_id, date, date),
    ).fetchone()
    return row is not None


# --- Daily Context Tags -----------------------------------------------------

def toggle_tag(conn: sqlite3.Connection, user_id: int, date: str, tag: str) -> bool:
    """Toggle a daily tag; returns True if now active, False if removed."""
    if tag not in TAG_KEYS:
        raise ValueError(f"Tag inconnu : {tag}")
    dt.date.fromisoformat(date)
    exists = conn.execute(
        "SELECT 1 FROM day_tags WHERE user_id = ? AND local_date = ? AND tag = ?",
        (user_id, date, tag),
    ).fetchone()
    if exists:
        conn.execute(
            "DELETE FROM day_tags WHERE user_id = ? AND local_date = ? AND tag = ?",
            (user_id, date, tag),
        )
        conn.commit()
        return False
    conn.execute(
        "INSERT INTO day_tags (user_id, local_date, tag, created_at) "
        "VALUES (?, ?, ?, ?)",
        (user_id, date, tag, _now_iso()),
    )
    conn.commit()
    return True


def tags_for_date(conn: sqlite3.Connection, user_id: int, date: str) -> list[str]:
    rows = conn.execute(
        "SELECT tag FROM day_tags WHERE user_id = ? AND local_date = ? ORDER BY created_at",
        (user_id, date),
    ).fetchall()
    return [r["tag"] for r in rows]


def tags_in_range(
    conn: sqlite3.Connection, user_id: int, start_date: str, end_date: str,
) -> dict[str, set[str]]:
    rows = conn.execute(
        "SELECT local_date, tag FROM day_tags "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ?",
        (user_id, start_date, end_date),
    ).fetchall()
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(r["local_date"], set()).add(r["tag"])
    return out


# --- Coach Memory -----------------------------------------------------------

def add_memory(
    conn: sqlite3.Connection,
    user_id: int,
    note: str,
    expires_at: Optional[str] = None,
    days: Optional[int] = None,
    today: Optional[str] = None,
) -> int:
    clean = (note or "").strip()[:300]
    if not clean:
        raise ValueError("La note ne peut pas être vide.")
    exp = None
    if days is not None:
        base = dt.date.fromisoformat(today or dt.date.today().isoformat())
        exp = (base + dt.timedelta(days=max(1, min(365, int(days))) - 1)).isoformat()
    elif expires_at:
        exp = dt.date.fromisoformat(str(expires_at).strip()).isoformat()
    cur = conn.execute(
        "INSERT INTO coach_memory (user_id, note, expires_at, created_at) "
        "VALUES (?, ?, ?, ?)",
        (user_id, clean, exp, _now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def active_memories(
    conn: sqlite3.Connection, user_id: int, date: str, limit: int = 12,
) -> list[dict]:
    rows = conn.execute(
        "SELECT id, note, expires_at, created_at FROM coach_memory "
        "WHERE user_id = ? AND (expires_at IS NULL OR expires_at >= ?) "
        "ORDER BY id DESC LIMIT ?",
        (user_id, date, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def delete_memory(conn: sqlite3.Connection, user_id: int, memory_id: int) -> bool:
    cur = conn.execute(
        "DELETE FROM coach_memory WHERE id = ? AND user_id = ?",
        (memory_id, user_id),
    )
    conn.commit()
    return bool(cur.rowcount)


if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    import db

    conn = db.connect(Path(tempfile.mkdtemp()) / "life.db")
    db.init_db(conn)
    uid = db.create_user(conn, "alice", "pw-123456")
    other = db.create_user(conn, "bob", "pw-123456")

    inj_id = add_injury(conn, uid, "shoulders", 5, "Douleur épaule droite", today="2026-11-10")
    assert injured_muscles(conn, uid, "2026-11-12") == {"shoulders"}
    assert injured_muscles(conn, uid, "2026-11-20") == set()
    assert injured_muscles(conn, other, "2026-11-12") == set()
    assert not clear_injury(conn, other, inj_id)
    assert clear_injury(conn, uid, inj_id) and injured_muscles(conn, uid, "2026-11-12") == set()

    # Session filter flags or swaps shoulder move
    fake_values = {
        "variants": {
            "standing_press": {"key": "standing_press", "name": "développé debout",
                               "muscles": {"shoulders": 1.0}},
            "squat": {"key": "goblet_squat", "name": "squat", "muscles": {"quads": 1.0}},
        }
    }
    filtered = filter_session_for_injuries(fake_values, {"shoulders"}, {})
    assert filtered["variants"]["standing_press"].get("injury_warning") or (
        "injury_swapped_from" in filtered["variants"]["standing_press"]
    )
    assert not filtered["variants"]["squat"].get("injury_warning")
    import exercise_library
    kb_vals = training_vals = {"variants": exercise_library.session_variants(
        exercise_library.ladder("kb_goblet_squat_sec") and {"kb_goblet_squat_sec": 30}, 4
    )}
    kb_filtered = filter_session_for_injuries(training_vals, {"quads"}, {})
    assert isinstance(kb_filtered["variants"]["kb_goblet_squat_sec"].get("muscles"), dict)
    assert exercise_library.session_muscles(kb_filtered)

    tid = add_travel(conn, uid, "2026-11-10", "2026-11-15", "Tokyo")
    assert active_travel(conn, uid, "2026-11-12")["label"] == "Tokyo"
    assert is_streak_frozen(conn, uid, "2026-11-12")
    assert not is_streak_frozen(conn, other, "2026-11-12")
    assert delete_travel(conn, uid, tid)

    assert toggle_tag(conn, uid, "2026-11-10", "cafe_tard") is True
    assert tags_for_date(conn, uid, "2026-11-10") == ["cafe_tard"]
    assert toggle_tag(conn, uid, "2026-11-10", "cafe_tard") is False
    assert tags_for_date(conn, uid, "2026-11-10") == []

    mid = add_memory(conn, uid, "Objectif 10 km en mai", days=10, today="2026-11-10")
    assert len(active_memories(conn, uid, "2026-11-12")) == 1
    assert active_memories(conn, other, "2026-11-12") == []
    assert delete_memory(conn, uid, mid)
    print("life_modes.py: all checks passed")
