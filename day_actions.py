#!/usr/bin/env python3
"""The day's edits the dashboard offers, in one place.

Tonight's level and "J'ai fait : ..." used to live inside their web
routes. The in-app assistant (assistant.py) can make the same edits on
request, and an edit made from the chat must go through exactly the
code path, and the checks, of the button that makes it on the page --
so both call these functions instead of carrying two copies.
"""

import datetime as dt
import json
import sqlite3
from typing import Optional

import db
import done_sessions
import missed_sessions
import training


def coach_entry(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> Optional[sqlite3.Row]:
    """That day's coach_log row (the latest one), if the morning run ran."""
    return conn.execute(
        "SELECT * FROM coach_log WHERE user_id = ? AND local_date = ? "
        "ORDER BY id DESC LIMIT 1", (user_id, date),
    ).fetchone()


def editable_level(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> Optional[sqlite3.Row]:
    """Today's coach_log row when its level can be edited, else None.

    A rest or recovery day has no level to edit: the Home form is not
    shown for it, and a crafted post (or a chat request) must not turn
    the rest back into a session behind the coach's back.
    """
    entry = coach_entry(conn, user_id, date)
    if (
        not entry or not entry["session_type"]
        or (entry["tier"] or training.TIER_TRAIN) != training.TIER_TRAIN
    ):
        return None
    return entry


def set_today_level(
    conn: sqlite3.Connection, user_id: int, username: str, date: str,
    level: int,
) -> Optional[dict]:
    """Set tonight's level (clamped 0-10) and sync the calendar event.

    The ``levels`` row is updated too, so tomorrow's daily +-1 starts
    from the edit. The DB write is committed before the calendar push: a
    gcal failure (missing token, calendar renamed) comes back as a note,
    never as a lost edit.

    Returns:
        dict | None: ``session_type``, ``previous`` and ``level``, plus
        ``note`` (calendar problem) or None; None when today has no
        editable level (see ``editable_level``). ``watch`` says what
        happened on the watch (``push_today``).
    """
    entry = editable_level(conn, user_id, date)
    if entry is None:
        return None
    level = max(training.LEVEL_MIN, min(training.LEVEL_MAX, int(level)))
    session_type = entry["session_type"]
    training.set_level(conn, user_id, session_type, level)
    conn.execute(
        "UPDATE coach_log SET level = ?, level_reason = ? WHERE id = ? "
        "AND user_id = ?",
        (level, f"niveau regle a la main a {level}", entry["id"], user_id),
    )
    conn.commit()

    pushed = push_today(conn, user_id, username, date)
    return {"session_type": session_type, "previous": entry["level"],
            "level": level, "note": pushed["calendar"],
            "watch": pushed["watch"]}


# --- The day as it stands now, sent to the watch and the calendar ---
#
# The morning run decides the day and sends it. What changes it later --
# tonight's level edited, "faire quand meme", an adaptation approved on
# the Home page (illness, a day of meetings, a sore joint, an injury, a
# trip) -- goes through ``push_today``, so the watch and the calendar
# always carry the session the page shows, never the morning's copy.

ADAPT_ILLNESS, ADAPT_COGNITIVE = "illness", "cognitive"


def target(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> Optional[dict]:
    """What the day's watch workout and calendar event should be now.

    "Faire quand meme" first, then the day's coach_log row as it stands
    (adaptations approved during the day included), rebuilt with the
    current programme: injuries, sore joints and travel equipment as
    they are now (``training.user_session_values``).

    Returns:
        dict | None: ``kind`` (a session type, ``recovery`` or None for
        no workout), ``level``, ``values``, ``tier``, ``description``
        (None on an ordinary off-system day), ``title`` and
        ``template``; None when the morning run has not logged the day.
    """
    template = missed_sessions.day_template(conn, user_id, date)
    anyway = anyway_for(conn, user_id, date)
    if anyway:
        session_type, level = anyway["session_type"], anyway["level"]
        values = training.user_session_values(
            conn, user_id, session_type, level, date)
        entry = coach_entry(conn, user_id, date)
        return {
            "kind": session_type, "level": level, "values": values,
            "tier": training.TIER_TRAIN, "template": template,
            "title": template.get("title"),
            "description": training.format_description_fr(
                session_type, level, values, entry["status"] if entry else None),
        }
    entry = coach_entry(conn, user_id, date)
    if entry is None:
        return None
    plan = training.plan_from_log(conn, user_id, date, template, entry)
    tier = plan["tier"]
    kind = (
        None if plan["session_type"] is None or tier == training.TIER_REST
        else "recovery" if tier == training.TIER_RECOVERY
        else plan["session_type"]
    )
    return {
        "kind": kind, "level": plan["level"] or 0, "values": plan["values"],
        "tier": tier, "template": template, "description": plan["description"],
        "title": (training.tier_event_title(
            tier, template.get("title", ""), plan["values"])
            or template.get("title")),
    }


def watch_signature_matches(
    conn: sqlite3.Connection, user_id: int, date: str,
    wanted: Optional[dict] = None,
) -> Optional[bool]:
    """Whether the watch already has the day as ``target`` describes it.

    Returns:
        bool | None: None when nothing tells (no morning run, or no
        workout ever sent for the day while one is wanted -- the person
        may not use a watch), else whether what was last sent matches.
    """
    import watch_sync
    from ingest import garmin_api

    wanted = wanted if wanted is not None else target(conn, user_id, date)
    if wanted is None:
        return None
    sent = conn.execute(
        "SELECT signature FROM garmin_planned_workouts WHERE user_id = ? "
        "AND local_date = ?", (user_id, date),
    ).fetchone()
    if sent is not None and sent["signature"] == watch_sync.USER_DELETED:
        return None  # deleted in Garmin Connect on purpose: never re-sent
    if wanted["kind"] is None:
        return sent is None
    if sent is None:
        return None
    return sent["signature"] == garmin_api.workout_signature(
        wanted["kind"], wanted["values"] or {})


def push_today(
    conn: sqlite3.Connection, user_id: int, username: str, date: str,
) -> dict:
    """Send the day as it stands (``target``) to the watch and the calendar.

    Each side fails on its own and comes back as a note: a Garmin outage
    still updates the calendar, a missing calendar still updates the
    watch. Nothing is sent to Garmin for an account with no Garmin login.

    Returns:
        dict: ``watch`` (``sync_planned_workout``'s outcome, ``no_garmin``,
        ``no_log`` or an error note) and ``calendar`` (None when updated,
        else why not).
    """
    import gcal
    from ingest import garmin_api

    wanted = target(conn, user_id, date)
    if wanted is None:
        return {"watch": "no_log", "calendar": None}
    if not garmin_api.has_tokens(username):
        watch = "no_garmin"
    else:
        try:
            client = garmin_api.get_client(username)
            watch = garmin_api.sync_planned_workout(
                conn, user_id, client, date, wanted["kind"], wanted["level"],
                wanted["values"],
            )
        except Exception as error:  # noqa: BLE001 -- shown, never a 500
            watch = f"Montre non mise a jour : {error}"
    calendar = None
    calendar_name = db.get_setting(conn, user_id, "calendar_name")
    if not calendar_name:
        calendar = "Calendrier non configure (reglez calendar_name)."
    elif wanted["description"]:
        try:
            gcal.push_description(
                username, calendar_name, dt.date.fromisoformat(date),
                wanted["template"], wanted["description"],
                duration_min=(wanted["values"] or {}).get("duration_min"),
                title=wanted["title"],
            )
        except Exception as error:  # noqa: BLE001 -- shown, never lost
            calendar = f"Calendrier non mis a jour: {error}"
    return {"watch": watch, "calendar": calendar}


def push_summary(pushed: dict) -> str:
    """One French sentence on what ``push_today`` did, for the page."""
    watch = pushed.get("watch")
    parts = []
    if watch in ("created", "updated"):
        parts.append("Montre à jour : synchronise-la.")
    elif watch == "removed":
        parts.append("Séance retirée de la montre.")
    elif watch in ("unchanged", "none"):
        parts.append("La montre avait déjà la bonne séance.")
    elif watch == "user_deleted":
        parts.append("Séance supprimée par toi dans Garmin Connect : pas renvoyée.")
    elif watch and watch not in ("no_garmin", "no_log"):
        parts.append(watch)
    if pushed.get("calendar") and "non configure" not in pushed["calendar"]:
        parts.append(pushed["calendar"])
    elif not pushed.get("calendar"):
        parts.append("Agenda à jour.")
    return " ".join(parts)


def original_tier(entry: sqlite3.Row) -> str:
    """Morning's tier before any intra-day adaptation (or current tier)."""
    if entry["adapted_from"]:
        try:
            original = json.loads(entry["adapted_from"])
            return original.get("tier") or training.TIER_TRAIN
        except (TypeError, ValueError):
            pass
    return entry["tier"] or training.TIER_TRAIN


def calendar_needs_refresh(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    wanted: Optional[dict] = None,
    approved_sync_key: str = "",
) -> bool:
    """Whether a calendar-only day differs from what was pushed to the agenda."""
    if not (db.get_setting(conn, user_id, "calendar_name") or "").strip():
        return False
    wanted = wanted if wanted is not None else target(conn, user_id, date)
    if wanted is None or wanted["kind"] is None or not wanted["values"]:
        return False
    entry = coach_entry(conn, user_id, date)
    if entry is None or not entry["values_json"]:
        return False
    import session_history
    from ingest import garmin_api

    sig_tag = "refresh:" + garmin_api.workout_signature(
        wanted["kind"], wanted["values"],
    )[:12]
    if approved_sync_key == sig_tag:
        return False
    if approved_sync_key.startswith("refresh:"):
        return True
    try:
        morning_snapshot = json.loads(entry["values_json"])
    except (TypeError, ValueError):
        return False
    return session_history.snapshot(wanted["values"]) != morning_snapshot


def adapt_today(
    conn: sqlite3.Connection, user_id: int, date: str, kind: str,
    reason: str,
) -> bool:
    """Apply an adaptation approved during the day to its coach_log row.

    ``illness``: no session (rest). ``cognitive``: the session becomes
    the active recovery walk (Zone 2, ~35 min) -- only on a day whose
    morning plan was a training session (including after ``illness``), a
    rest day stays a rest. The morning's tier is kept in ``adapted_from``
    so ``restore_today`` can put it back; levels and streaks are not
    touched (the morning decision is not re-made).

    Returns:
        bool: Whether the day changed.
    """
    entry = coach_entry(conn, user_id, date)
    if entry is None:
        return False
    tier = entry["tier"] or training.TIER_TRAIN
    if kind == ADAPT_ILLNESS:
        if tier == training.TIER_REST:
            return False
        new = (training.TIER_REST, reason, None)
    elif kind == ADAPT_COGNITIVE:
        if (
            not entry["session_type"]
            or tier == training.TIER_RECOVERY
            or (tier != training.TIER_TRAIN
                and original_tier(entry) != training.TIER_TRAIN)
        ):
            return False
        new = (training.TIER_RECOVERY, reason, training.RECOVERY_ACTIVE)
    else:
        raise ValueError(f"unknown adaptation: {kind}")
    original = entry["adapted_from"] or json.dumps({
        "tier": entry["tier"], "tier_reason": entry["tier_reason"],
        "recovery_kind": entry["recovery_kind"],
    })
    conn.execute(
        "UPDATE coach_log SET tier = ?, tier_reason = ?, recovery_kind = ?, "
        "adapted_from = ? WHERE id = ? AND user_id = ?",
        (*new, original, entry["id"], user_id),
    )
    conn.commit()
    return True


def restore_today(conn: sqlite3.Connection, user_id: int, date: str) -> bool:
    """Undo ``adapt_today``: the morning's decision back on the row.

    Returns:
        bool: Whether there was an adaptation to undo.
    """
    entry = coach_entry(conn, user_id, date)
    if entry is None or not entry["adapted_from"]:
        return False
    original = json.loads(entry["adapted_from"])
    conn.execute(
        "UPDATE coach_log SET tier = ?, tier_reason = ?, recovery_kind = ?, "
        "adapted_from = NULL WHERE id = ? AND user_id = ?",
        (original.get("tier"), original.get("tier_reason"),
         original.get("recovery_kind"), entry["id"], user_id),
    )
    conn.commit()
    return True


def anyway_offer(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> Optional[dict]:
    """The session the person may still do on a day the coach cancelled
    (rest), replaced (a recovery walk) or lightened (a red morning, a
    lighter week, or a lower level than last time), or None.

    The coach's call stands -- it is not re-made or overridden -- but it
    is a recommendation: the person may feel fine and want the planned
    session anyway, and before this the watch then had nothing to follow.

    Returns:
        dict | None: ``kind`` (``rest`` / ``recovery`` / ``lighter``),
        ``session_type``, ``label``, ``level`` (the one to send: the
        current level, or last time's for a lightened day) and
        ``coach_level`` (the coach's, for a lightened day).
    """
    entry = coach_entry(conn, user_id, date)
    if not entry or not entry["session_type"]:
        return None
    session_type = entry["session_type"]
    tier = entry["tier"] or training.TIER_TRAIN
    base = {"session_type": session_type,
            "label": training.SESSION_LABEL_FR.get(session_type, session_type)}
    if tier in (training.TIER_REST, training.TIER_RECOVERY):
        return {**base, "kind": tier,
                "level": training.get_level(conn, user_id, session_type)}
    if training.is_light(conn, user_id, session_type, date):
        return {**base, "kind": "lighter", "level": entry["level"],
                "coach_level": entry["level"]}
    last = conn.execute(
        "SELECT level FROM coach_log WHERE user_id = ? AND session_type = ? "
        "AND local_date < ? AND COALESCE(tier, 'train') = 'train' AND "
        "level IS NOT NULL ORDER BY local_date DESC, id DESC LIMIT 1",
        (user_id, session_type, date),
    ).fetchone()
    if last and entry["level"] is not None and last["level"] > entry["level"]:
        return {**base, "kind": "lighter", "level": last["level"],
                "coach_level": entry["level"]}
    return None


def anyway_for(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> Optional[sqlite3.Row]:
    """The session sent "anyway" for that day, if one was."""
    return conn.execute(
        "SELECT session_type, level FROM day_overrides WHERE user_id = ? AND "
        "local_date = ?", (user_id, date),
    ).fetchone()


def send_anyway(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> Optional[dict]:
    """Keep the planned session for the day despite the coach's call;
    ``push_today`` then sends it to the watch and the calendar.

    Returns:
        dict | None: The ``anyway_offer`` taken, or None when there is
        nothing to send anyway that day.
    """
    offer = anyway_offer(conn, user_id, date)
    if offer is None:
        return None
    conn.execute(
        "INSERT INTO day_overrides (user_id, local_date, session_type, level, "
        "created_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT (user_id, local_date) "
        "DO UPDATE SET session_type = excluded.session_type, "
        "level = excluded.level, created_at = excluded.created_at",
        (user_id, date, offer["session_type"], offer["level"],
         dt.datetime.now(dt.timezone.utc).isoformat()),
    )
    conn.commit()
    return offer


def cancel_anyway(conn: sqlite3.Connection, user_id: int, date: str) -> bool:
    """Back to the coach's call for the day."""
    deleted = conn.execute(
        "DELETE FROM day_overrides WHERE user_id = ? AND local_date = ?",
        (user_id, date),
    ).rowcount
    conn.commit()
    return bool(deleted)


def declare_done(
    conn: sqlite3.Connection, user_id: int, date: str, choice: str,
    today: str,
) -> None:
    """"J'ai fait : ..." -- the session actually done on a day.

    ``choice`` is a session type, ``done_sessions.OTHER``,
    ``done_sessions.NOTHING`` or ``"planned"`` (back to what was planned
    or recorded). A rating already given for that day follows the new
    type, or is dropped when nothing countable was done.

    Raises:
        ValueError: Unknown type, a date in the future or too old
            (``done_sessions.declare``'s own checks).
    """
    if choice == "planned":
        done_sessions.clear(conn, user_id, date)
    else:
        done_sessions.declare(conn, user_id, date, choice, today=today)
    rated = rated_type(conn, user_id, date)
    if rated:
        conn.execute(
            "UPDATE session_feedback SET session_type = ? WHERE user_id = ? "
            "AND local_date = ?", (rated, user_id, date),
        )
    else:
        conn.execute(
            "DELETE FROM session_feedback WHERE user_id = ? AND local_date = ?",
            (user_id, date),
        )
    conn.commit()


def rated_type(conn: sqlite3.Connection, user_id: int, date: str):
    """The session type a rating for ``date`` belongs to, or None."""
    plan = conn.execute(
        "SELECT session_type, tier FROM coach_log WHERE user_id = ? AND "
        "local_date = ? ORDER BY id DESC LIMIT 1", (user_id, date),
    ).fetchone()
    return done_sessions.actual_type(
        conn, user_id, date, plan["session_type"] if plan else None,
        plan["tier"] if plan else None,
    )


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    import gcal

    conn = db.connect(Path(tempfile.mkdtemp()) / "actions.db")
    db.init_db(conn)
    uid = db.create_user(conn, "a", "pw-123456")
    other = db.create_user(conn, "b", "pw-123456")
    today = "2026-10-20"

    def log(user, tier="train", session_type="lower_body", level=4):
        conn.execute(
            "INSERT INTO coach_log (user_id, created_at, local_date, status, "
            "session_type, level, message, tier) VALUES (?, 'x', ?, 'yellow', "
            "?, ?, 'm', ?)", (user, today, session_type, level, tier))
        conn.commit()

    pushed = []
    gcal.push_description = lambda *a, **k: pushed.append(a)
    # No coach run yet: nothing to edit.
    assert set_today_level(conn, uid, "a", today, 6) is None
    log(uid)
    done = set_today_level(conn, uid, "a", today, 42)
    assert done["level"] == 10 and done["previous"] == 4, done
    assert training.get_level(conn, uid, "lower_body") == 10
    assert coach_entry(conn, uid, today)["level"] == 10
    assert "calendar_name" in done["note"] and not pushed
    db.set_setting(conn, uid, "calendar_name", "Sport")
    assert set_today_level(conn, uid, "a", today, 5)["note"] is None
    assert len(pushed) == 1
    # The other account's day is untouched, and a rest day is not edited.
    assert coach_entry(conn, other, today) is None
    log(other, tier="rest")
    assert set_today_level(conn, other, "b", today, 7) is None
    assert training.get_level(conn, other, "lower_body") != 7

    # Declared nothing: the day's rating goes with it.
    conn.execute(
        "INSERT INTO session_feedback VALUES (?, ?, 'lower_body', 'hard', 'x')",
        (uid, today))
    declare_done(conn, uid, today, done_sessions.NOTHING, today)
    assert conn.execute(
        "SELECT COUNT(*) FROM session_feedback WHERE user_id = ?",
        (uid,)).fetchone()[0] == 0
    declare_done(conn, uid, today, "planned", today)
    assert done_sessions.done_on(conn, uid, today) is None
    try:
        declare_done(conn, uid, "2026-10-21", "treadmill", today)
        raise AssertionError("a future day must be refused")
    except ValueError:
        pass
    # "Do it anyway": a rest day offers the planned session at its level.
    training.set_level(conn, other, "lower_body", 5)
    offer = anyway_offer(conn, other, today)
    assert offer == {"session_type": "lower_body", "label": "Muscu bas du corps",
                     "kind": "rest", "level": 5}, offer
    assert send_anyway(conn, other, today) == offer
    assert dict(anyway_for(conn, other, today)) == {"session_type": "lower_body",
                                                    "level": 5}
    assert coach_entry(conn, other, today)["tier"] == "rest"  # the coach's call stays
    assert cancel_anyway(conn, other, today) and anyway_for(conn, other, today) is None
    # A lightened day offers last time's level; a normal one offers nothing.
    conn.execute(
        "INSERT INTO coach_log (user_id, created_at, local_date, status, "
        "session_type, level, message, tier) VALUES (?, 'x', '2026-10-18', "
        "'green', 'lower_body', 7, 'm', 'train')", (uid,))
    conn.commit()
    lighter = anyway_offer(conn, uid, today)  # today's level is 5, last time 7
    assert lighter["kind"] == "lighter" and lighter["level"] == 7, lighter
    assert lighter["coach_level"] == 5, lighter
    # A red morning: same level, lighter session -- the full one offered.
    training._record_level_decision(conn, uid, "lower_body", "2026-10-18", {
        "level": 7, "reason": "x", "light": True})
    red_day = anyway_offer(conn, uid, "2026-10-18")
    assert red_day["kind"] == "lighter" and red_day["level"] == 7, red_day
    full = training.user_session_values(conn, uid, "lower_body", 7, "2026-10-25")
    eased = training.user_session_values(conn, uid, "lower_body", 7, "2026-10-18")
    assert eased["rounds"] == full["rounds"] - 1, (eased, full)
    assert send_anyway(conn, uid, "2026-10-18")
    assert target(conn, uid, "2026-10-18")["values"]["rounds"] == full["rounds"]
    set_today_level(conn, uid, "a", today, 7)
    assert anyway_offer(conn, uid, today) is None and send_anyway(conn, uid, today) is None

    # Intra-day adaptations: the row changes, the morning's call is kept
    # for the undo, and the push sends what the row now says.
    from ingest import garmin_api

    sent = []
    garmin_api.has_tokens = lambda username: True
    garmin_api.get_client = lambda username: object()
    garmin_api.sync_planned_workout = (
        lambda c, u, cl, d, kind, level, values: sent.append(kind) or "updated")
    pushed.clear()
    assert target(conn, uid, today)["kind"] == "lower_body"
    assert adapt_today(conn, uid, today, ADAPT_ILLNESS, "malade")
    assert coach_entry(conn, uid, today)["tier"] == "rest"
    assert target(conn, uid, today)["kind"] is None
    assert not adapt_today(conn, uid, today, ADAPT_ILLNESS, "encore")  # already rest
    out = push_today(conn, uid, "a", today)
    assert out == {"watch": "updated", "calendar": None}, out
    assert sent == [None] and len(pushed) == 1  # workout removed, event rewritten
    assert "synchronise" in push_summary(out) and "Agenda" in push_summary(out)
    assert restore_today(conn, uid, today)
    entry = coach_entry(conn, uid, today)
    assert entry["tier"] == "train" and entry["adapted_from"] is None
    assert not restore_today(conn, uid, today)
    assert adapt_today(conn, uid, today, ADAPT_COGNITIVE, "7 h de reunions")
    assert target(conn, uid, today)["kind"] == "recovery"
    assert restore_today(conn, uid, today)
    # A rest day stays a rest under the meetings swap.
    assert not adapt_today(conn, other, today, ADAPT_COGNITIVE, "x")
    # The watch check: nothing sent yet tells nothing; a stale signature
    # is a mismatch; the right one matches.
    assert watch_signature_matches(conn, uid, today) is None
    conn.execute(
        "INSERT INTO garmin_planned_workouts (user_id, local_date, workout_id, "
        "signature, kind) VALUES (?, ?, '1', 'stale', 'lower_body')", (uid, today))
    assert watch_signature_matches(conn, uid, today) is False
    wanted = target(conn, uid, today)
    conn.execute(
        "UPDATE garmin_planned_workouts SET signature = ? WHERE user_id = ?",
        (garmin_api.workout_signature(wanted["kind"], wanted["values"]), uid))
    assert watch_signature_matches(conn, uid, today) is True
    import watch_sync

    conn.execute("UPDATE garmin_planned_workouts SET signature = ?",
                 (watch_sync.USER_DELETED,))
    assert watch_signature_matches(conn, uid, today) is None
    # Transitioning from illness rest to cognitive recovery preserves the
    # morning's train tier in adapted_from, while a morning rest day stays rest.
    assert adapt_today(conn, uid, today, ADAPT_ILLNESS, "malade")
    assert adapt_today(conn, uid, today, ADAPT_COGNITIVE, "reunions")
    cog_row = coach_entry(conn, uid, today)
    assert cog_row["tier"] == "recovery" and original_tier(cog_row) == "train"
    assert restore_today(conn, uid, today)
    assert coach_entry(conn, uid, today)["tier"] == "train"
    assert adapt_today(conn, other, today, ADAPT_COGNITIVE, "x") is False

    # Calendar-only refresh detection when no watch workout is tracked.
    import joint_prehab
    import session_history

    conn.execute("DELETE FROM garmin_planned_workouts WHERE user_id = ?", (uid,))
    conn.execute(
        "UPDATE coach_log SET session_type = 'upper_body' WHERE user_id = ? "
        "AND local_date = ?", (uid, today),
    )
    morning_vals = target(conn, uid, today)["values"]
    conn.execute(
        "UPDATE coach_log SET values_json = ? WHERE user_id = ? AND local_date = ?",
        (json.dumps(session_history.snapshot(morning_vals)), uid, today),
    )
    conn.commit()
    assert not calendar_needs_refresh(conn, other, today)  # no calendar_name
    assert not calendar_needs_refresh(conn, uid, today)
    joint_prehab.set_joint(conn, uid, today, "shoulder_r", 2)
    assert calendar_needs_refresh(conn, uid, today)
    swapped = target(conn, uid, today)
    tag = "refresh:" + garmin_api.workout_signature(
        swapped["kind"], swapped["values"],
    )[:12]
    assert not calendar_needs_refresh(conn, uid, today, approved_sync_key=tag)
    joint_prehab.set_joint(conn, uid, today, "shoulder_r", 0)
    assert calendar_needs_refresh(conn, uid, today, approved_sync_key=tag)

    # No Garmin login: the calendar is still updated.
    garmin_api.has_tokens = lambda username: False
    assert push_today(conn, uid, "a", today)["watch"] == "no_garmin"
    assert push_today(conn, uid, "a", "2026-10-25") == {"watch": "no_log",
                                                         "calendar": None}
    print("day_actions.py: all checks passed")
