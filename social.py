#!/usr/bin/env python3
"""Opt-in household friendly challenges between approved users on the same server.

STRICT PRIVACY CONTRACT:
This module ONLY reads and shares:
  - account id & username (opted-in approved users only)
  - active session streak (count)
  - 7-day total steps
  - 7-day completed daily quests count
  - player level (number)
It NEVER queries weight, calories, nutrition, medications, sleep, injuries,
sick status, body photos, or coach messages.
"""

import datetime as dt
import sqlite3
from typing import Optional

import achievements
import db
import missed_sessions
import sent_log

MAX_NUDGES_PER_DAY = 3


def is_opted_in(conn: sqlite3.Connection, user_id: int) -> bool:
    return db.get_setting(conn, user_id, "social_opt_in") == "1"


def set_opt_in(conn: sqlite3.Connection, user_id: int, enabled: bool) -> None:
    db.set_setting(conn, user_id, "social_opt_in", "1" if enabled else "0")


def _week_steps(conn: sqlite3.Connection, user_id: int, start: str, end: str) -> int:
    # Prefer garmin_daily_summary where present per day, falling back to steps table
    by_day = {
        r["local_date"]: int(r["total_steps"])
        for r in conn.execute(
            "SELECT local_date, total_steps FROM garmin_daily_summary "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND total_steps IS NOT NULL",
            (user_id, start, end),
        )
    }
    for r in conn.execute(
        "SELECT local_date, SUM(count) AS total FROM steps "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? GROUP BY local_date",
        (user_id, start, end),
    ):
        if r["total"] is not None:
            by_day.setdefault(r["local_date"], int(r["total"]))
    return sum(by_day.values())


def _week_quests(conn: sqlite3.Connection, user_id: int, start: str, end: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM xp_ledger WHERE user_id = ? "
        "AND date BETWEEN ? AND ? AND source LIKE 'quest:%' AND source != 'quest:bonus'",
        (user_id, start, end),
    ).fetchone()
    return int(row["n"]) if row and row["n"] else 0


def household_board(
    conn: sqlite3.Connection, viewer_id: int, date: str,
) -> dict:
    """Leaderboard of opted-in approved users. Empty list if viewer has not opted in."""
    if not is_opted_in(conn, viewer_id):
        return {"opted_in": False, "members": []}

    start = (dt.date.fromisoformat(date) - dt.timedelta(days=6)).isoformat()
    members = []
    for user in db.all_users(conn):
        uid = user["id"]
        if not is_opted_in(conn, uid):
            continue
        lvl = achievements.player_level(conn, uid)["level"]
        members.append({
            "user_id": uid,
            "username": user["username"],
            "is_self": uid == viewer_id,
            "streak": missed_sessions.streak(conn, uid, date),
            "week_steps": _week_steps(conn, uid, start, date),
            "week_quests": _week_quests(conn, uid, start, date),
            "level": lvl,
        })
    members.sort(key=lambda m: (m["streak"], m["week_quests"], m["week_steps"]), reverse=True)
    return {"opted_in": True, "members": members}


def send_nudge(
    conn: sqlite3.Connection,
    from_user_id: int,
    to_user_id: int,
    kind: str = "cheer",
    message: Optional[str] = None,
    today: Optional[str] = None,
    send_push: bool = True,
) -> dict:
    """Send a friendly cheer to another opted-in household member."""
    if from_user_id == to_user_id:
        raise ValueError("Tu ne peux pas t'encourager toi-même.")
    if not is_opted_in(conn, from_user_id) or not is_opted_in(conn, to_user_id):
        raise ValueError("Les deux comptes doivent avoir activé les défis du foyer.")
    approved = {u["id"]: u for u in db.all_users(conn)}
    target = approved.get(to_user_id)
    sender = approved.get(from_user_id)
    if not target or not sender:
        raise ValueError("Compte introuvable.")

    day = today or dt.date.today().isoformat()
    cnt = conn.execute(
        "SELECT COUNT(*) AS n FROM social_nudges WHERE from_user_id = ? "
        "AND to_user_id = ? AND substr(created_at, 1, 10) = ?",
        (from_user_id, to_user_id, day),
    ).fetchone()["n"]
    if cnt >= MAX_NUDGES_PER_DAY:
        raise ValueError("Déjà 3 encouragements envoyés aujourd'hui.")

    text = (message or "").strip()[:140] or "Bravo pour la régularité !"
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO social_nudges (from_user_id, to_user_id, kind, message, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (from_user_id, to_user_id, kind[:24], text, now),
    )
    conn.commit()
    if send_push:
        topic = db.get_setting(conn, to_user_id, "ntfy_topic") or None
        if topic:
            try:
                sent_log.send(
                    conn, to_user_id, "achievement",
                    f"{sender['username'].capitalize()} t'envoie un encouragement : {text}",
                    title="Défi du foyer", topic=topic,
                )
            except Exception:
                pass
    return {"id": cur.lastrowid, "to": target["username"], "message": text}


def recent_nudges(
    conn: sqlite3.Connection, user_id: int, limit: int = 10,
) -> list[dict]:
    rows = conn.execute(
        "SELECT s.id, s.from_user_id, u.username AS from_username, s.kind, "
        "s.message, s.created_at FROM social_nudges s "
        "JOIN users u ON u.id = s.from_user_id "
        "WHERE s.to_user_id = ? ORDER BY s.id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    conn = db.connect(Path(tempfile.mkdtemp()) / "social.db")
    db.init_db(conn)
    u1 = db.create_user(conn, "alice", "pw-123456")
    u2 = db.create_user(conn, "bob", "pw-123456")
    u3 = db.create_user(conn, "charlie", "pw-123456")

    # Private by default
    assert household_board(conn, u1, "2026-11-08") == {"opted_in": False, "members": []}

    set_opt_in(conn, u1, True)
    set_opt_in(conn, u2, True)
    # u3 stays opted out -> invisible
    board = household_board(conn, u1, "2026-11-08")
    assert board["opted_in"] and {m["username"] for m in board["members"]} == {"alice", "bob"}

    try:
        send_nudge(conn, u1, u3, today="2026-11-08", send_push=False)
        raise AssertionError("must refuse nudge to opted-out user")
    except ValueError:
        pass

    send_nudge(conn, u1, u2, message="Bien joué !", today="2026-11-08", send_push=False)
    assert len(recent_nudges(conn, u2)) == 1
    assert recent_nudges(conn, u3) == []
    print("social.py: all checks passed")
