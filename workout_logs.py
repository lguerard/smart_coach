#!/usr/bin/env python3
"""Per-exercise load & rep logging (kg x reps or seconds) and PR detection.

Smart Coach tracks session levels globally (`treadmill`, `lower_body`, etc.),
while guided sessions (/seance) can now record the exact weight (kg) and reps
used per movement so progressive overload has real numbers behind it.
"""

import datetime as dt
import sqlite3
from typing import Iterable, Optional


def _epley_1rm(weight_kg: Optional[float], reps: Optional[int]) -> float:
    if not weight_kg or weight_kg <= 0:
        return 0.0
    r = max(1, int(reps or 1))
    if r == 1:
        return float(weight_kg)
    return float(weight_kg) * (1.0 + r / 30.0)


def _best_for_move(
    conn: sqlite3.Connection, user_id: int, move_key: str,
) -> Optional[dict]:
    rows = conn.execute(
        "SELECT weight_kg, reps, duration_sec, local_date FROM exercise_logs "
        "WHERE user_id = ? AND move_key = ? ORDER BY local_date ASC, id ASC",
        (user_id, move_key),
    ).fetchall()
    if not rows:
        return None
    best = None
    best_score = (-1.0, -1.0, -1, -1)
    for r in rows:
        w = float(r["weight_kg"] or 0.0)
        reps = int(r["reps"] or 0)
        dur = int(r["duration_sec"] or 0)
        score = (_epley_1rm(w, reps), w, reps, dur)
        if score > best_score:
            best_score = score
            best = {
                "weight_kg": r["weight_kg"],
                "reps": r["reps"],
                "duration_sec": r["duration_sec"],
                "local_date": r["local_date"],
                "est_1rm": round(_epley_1rm(w, reps), 2) if w > 0 else 0.0,
            }
    return best


def _beats(
    weight_kg: Optional[float], reps: Optional[int], duration_sec: Optional[int],
    prev: dict,
) -> bool:
    w = float(weight_kg or 0.0)
    pw = float(prev.get("weight_kg") or 0.0)
    r = int(reps or 0)
    pr = int(prev.get("reps") or 0)
    d = int(duration_sec or 0)
    pd = int(prev.get("duration_sec") or 0)
    if w > 0 or pw > 0:
        return (
            w > pw
            or (w == pw and r > pr)
            or _epley_1rm(w, r) > float(prev.get("est_1rm") or 0.0) + 0.05
        )
    if r > 0 and pr >= 0 and r > pr:
        return True
    if d > 0 and d > pd:
        return True
    return False


def log_sets(
    conn: sqlite3.Connection,
    user_id: int,
    local_date: str,
    session_type: Optional[str],
    entries: Iterable[dict],
) -> dict:
    """Persist performed sets for a session and flag newly broken PRs.

    Parameters:
        conn: smart_coach db connection.
        user_id (int): Owning user.
        local_date (str): ISO local date.
        session_type (str | None): Session key (e.g. ``lower_body``).
        entries (Iterable[dict]): Items with ``move_key``, optional ``move_name``,
            ``set_index``, ``weight_kg``, ``reps``, ``duration_sec``.

    Returns:
        dict: ``{"logged": int, "prs": list[dict]}``.
    """
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    logged = 0
    prs: list[dict] = []
    seen_best: dict[str, dict] = {}
    pr_by_move: dict[str, dict] = {}

    for idx, item in enumerate(entries or ()):
        if not isinstance(item, dict):
            continue
        move_key = str(item.get("move_key") or "").strip()[:80]
        if not move_key:
            continue
        move_name = str(item.get("move_name") or move_key).strip()[:120]

        weight_kg: Optional[float] = None
        if item.get("weight_kg") not in (None, "", 0, "0"):
            try:
                val = float(str(item["weight_kg"]).replace(",", "."))
                if 0 < val <= 500:
                    weight_kg = round(val, 2)
            except (TypeError, ValueError):
                pass

        reps: Optional[int] = None
        if item.get("reps") not in (None, "", 0, "0"):
            try:
                val_i = int(float(str(item["reps"]).replace(",", ".")))
                if 0 < val_i <= 1000:
                    reps = val_i
            except (TypeError, ValueError):
                pass

        duration_sec: Optional[int] = None
        if item.get("duration_sec") not in (None, "", 0, "0"):
            try:
                val_d = int(float(str(item["duration_sec"]).replace(",", ".")))
                if 0 < val_d <= 7200:
                    duration_sec = val_d
            except (TypeError, ValueError):
                pass

        if weight_kg is None and reps is None and duration_sec is None:
            continue

        set_index = max(1, int(item.get("set_index") or (idx + 1)))
        if move_key not in seen_best:
            prev = _best_for_move(conn, user_id, move_key)
        else:
            prev = seen_best[move_key]

        is_pr = 1 if (prev is not None and _beats(weight_kg, reps, duration_sec, prev)) else 0
        if is_pr or prev is None:
            cand = {
                "weight_kg": weight_kg, "reps": reps, "duration_sec": duration_sec,
                "local_date": local_date,
                "est_1rm": round(_epley_1rm(weight_kg, reps), 2) if weight_kg else 0.0,
            }
            if prev is None or is_pr:
                seen_best[move_key] = cand
            if is_pr:
                pr_by_move[move_key] = {
                    "move_key": move_key,
                    "move_name": move_name,
                    "weight_kg": weight_kg,
                    "reps": reps,
                    "duration_sec": duration_sec,
                    "local_date": local_date,
                }

        conn.execute(
            "INSERT INTO exercise_logs (user_id, local_date, session_type, "
            "move_key, move_name, set_index, weight_kg, reps, duration_sec, "
            "is_pr, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, local_date, session_type or None, move_key, move_name,
             set_index, weight_kg, reps, duration_sec, is_pr, now_iso),
        )
        logged += 1

    if logged:
        conn.commit()
    prs = list(pr_by_move.values())
    return {"logged": logged, "prs": prs}


def last_loads(
    conn: sqlite3.Connection, user_id: int, move_keys: Iterable[str],
) -> dict[str, dict]:
    """Latest recorded set + all-time best per movement key."""
    keys = [str(k) for k in move_keys if k]
    out: dict[str, dict] = {}
    for mk in dict.fromkeys(keys):
        latest = conn.execute(
            "SELECT move_name, weight_kg, reps, duration_sec, local_date "
            "FROM exercise_logs WHERE user_id = ? AND move_key = ? "
            "ORDER BY local_date DESC, id DESC LIMIT 1",
            (user_id, mk),
        ).fetchone()
        if latest is None:
            continue
        best = _best_for_move(conn, user_id, mk) or {}
        out[mk] = {
            "move_key": mk,
            "move_name": latest["move_name"],
            "weight_kg": latest["weight_kg"],
            "reps": latest["reps"],
            "duration_sec": latest["duration_sec"],
            "local_date": latest["local_date"],
            "pr_weight_kg": best.get("weight_kg"),
            "pr_reps": best.get("reps"),
            "pr_duration_sec": best.get("duration_sec"),
            "pr_date": best.get("local_date"),
        }
    return out


def personal_records(
    conn: sqlite3.Connection, user_id: int, limit: int = 20,
) -> list[dict]:
    """All-time best recorded performance per movement, most recent first."""
    rows = conn.execute(
        "SELECT DISTINCT move_key, move_name FROM exercise_logs "
        "WHERE user_id = ? ORDER BY id DESC",
        (user_id,),
    ).fetchall()
    seen: set[str] = set()
    records: list[dict] = []
    for r in rows:
        mk = r["move_key"]
        if mk in seen:
            continue
        seen.add(mk)
        best = _best_for_move(conn, user_id, mk)
        if not best:
            continue
        records.append({
            "move_key": mk,
            "move_name": r["move_name"],
            **best,
        })
    records.sort(key=lambda x: (x["local_date"], x.get("est_1rm") or 0), reverse=True)
    return records[:limit]


def recent_logs(
    conn: sqlite3.Connection, user_id: int, limit: int = 30,
) -> list[dict]:
    """Latest logged sets for inspection/history."""
    rows = conn.execute(
        "SELECT id, local_date, session_type, move_key, move_name, "
        "set_index, weight_kg, reps, duration_sec, is_pr FROM exercise_logs "
        "WHERE user_id = ? ORDER BY local_date DESC, id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def week_prs(
    conn: sqlite3.Connection, user_id: int, start_date: str, end_date: str,
) -> list[dict]:
    """New PRs beaten within ``[start_date, end_date]``."""
    rows = conn.execute(
        "SELECT local_date, move_key, move_name, weight_kg, reps, duration_sec "
        "FROM exercise_logs WHERE user_id = ? AND is_pr = 1 "
        "AND local_date BETWEEN ? AND ? ORDER BY local_date DESC, id DESC",
        (user_id, start_date, end_date),
    ).fetchall()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    import db

    conn = db.connect(Path(tempfile.mkdtemp()) / "logs.db")
    db.init_db(conn)
    uid = db.create_user(conn, "alice", "pw-123456")
    other = db.create_user(conn, "bob", "pw-123456")

    # Day 1: establishes initial record without throwing a beaten-PR badge
    res1 = log_sets(conn, uid, "2026-11-01", "lower_body", [
        {"move_key": "kb_goblet_squat", "move_name": "Squat gobelet", "weight_kg": 12, "reps": 10},
        {"move_key": "plank", "move_name": "Gainage", "duration_sec": 45},
    ])
    assert res1["logged"] == 2 and res1["prs"] == [], res1

    # Day 2: heavier kettlebell -> new PR flagged
    res2 = log_sets(conn, uid, "2026-11-04", "lower_body", [
        {"move_key": "kb_goblet_squat", "move_name": "Squat gobelet", "weight_kg": 16, "reps": 10},
    ])
    assert res2["logged"] == 1 and len(res2["prs"]) == 1, res2
    assert res2["prs"][0]["weight_kg"] == 16.0

    # Day 3: same weight, more reps -> new PR flagged
    res3 = log_sets(conn, uid, "2026-11-07", "lower_body", [
        {"move_key": "kb_goblet_squat", "move_name": "Squat gobelet", "weight_kg": 16, "reps": 12},
    ])
    assert len(res3["prs"]) == 1 and res3["prs"][0]["reps"] == 12

    loads = last_loads(conn, uid, ["kb_goblet_squat", "plank"])
    assert loads["kb_goblet_squat"]["pr_weight_kg"] == 16.0
    assert loads["kb_goblet_squat"]["pr_reps"] == 12
    assert len(week_prs(conn, uid, "2026-11-01", "2026-11-07")) == 2
    assert personal_records(conn, uid)[0]["move_key"] == "kb_goblet_squat"

    # Multi-user isolation
    assert last_loads(conn, other, ["kb_goblet_squat"]) == {}
    assert personal_records(conn, other) == []
    print("workout_logs.py: all checks passed")
