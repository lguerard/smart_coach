#!/usr/bin/env python3
"""What each move is like for this person: too easy, too hard, not liked.

The programme had one level per session: a squat that had become easy and
a split squat still shaky moved up together, and a move replaced every
single time came back the next week. Two things are remembered here, from
the guided session (its end screen, the sets logged, "Autre exercice"):

* **How hard** (``move_feedback``): a move called easy goes one level up
  on its own, one called hard one level down, within ``OFFSET_MAX`` of
  the session's level. Without an answer, the reps really done against
  those asked say it.
* **Whether it is wanted** (``move_taste``): replaced, skipped or marked
  "à éviter". Past ``AVOID_SCORE`` it gives way to another move of its
  family, at the same difficulty or easier -- never harder.

Both are read from the raw answers every time, up to the day before the
session being built: today's session never changes under one's feet, and
sending an answer twice counts once. The Programme page shows what was
learned and takes it back. A move chosen on that page always wins
(``custom_moves``).
"""

import datetime as dt
import re
import sqlite3
from functools import lru_cache
from typing import Optional

import exercise_library

OFFSET_MAX = 3
VERDICTS = {"easy": 1, "ok": 0, "hard": -1}
# Under this share of the reps asked, on half of the sets: too hard.
HARD_SHARE = 0.8
# This much over, on every set: too easy.
EASY_SHARE = 1.2
# A step on a timed kettlebell interval, whose level says little (the
# work time starts again at each band).
INTERVAL_STEP_SEC = 3
INTERVAL_RANGE = (15, 45)

TASTE_DAYS = 90
AVOID_SCORE = -2
SIGNALS = {"dislike": -3, "swapped_out": -1, "skipped": -1, "swapped_in": 1}


def _verdict_from_sets(sets: list[dict]) -> Optional[str]:
    """What the sets logged say of a move, None when they say nothing."""
    shares = []
    for item in sets:
        try:
            asked = float(item.get("asked") or 0)
            did = float(item.get("reps") or item.get("duration_sec") or 0)
        except (TypeError, ValueError):
            continue
        if asked > 0 and did > 0:
            shares.append(did / asked)
    if not shares:
        return None
    if 2 * sum(s < HARD_SHARE for s in shares) >= len(shares):
        return "hard"
    if all(s >= EASY_SHARE for s in shares):
        return "easy"
    return "ok"


_KITS = ({}, {"kettlebell_kg": 8}, {"low_ceiling": True},
         {"kettlebell_kg": 8, "low_ceiling": True})


@lru_cache(maxsize=1)
def _names() -> dict[str, str]:
    """Every move the programme can show, by key, whatever the kit."""
    out: dict[str, str] = {}
    for kit in _KITS:
        for slot in exercise_library.LADDERS:
            for v in exercise_library.alternatives(slot, kit):
                out.setdefault(v["key"], v["name"])
        for v in exercise_library.catalogue(kit):
            out.setdefault(v["key"], re.sub(r" \(8 kg\)$", "", v["name"]))
    return out


def record(
    conn: sqlite3.Connection, user_id: int, date: str, session_type: str,
    moves: list, logs: Optional[list] = None, session_rating: str = "",
) -> int:
    """Store one guided session's answers (the same day sent again
    replaces them).

    Parameters:
        moves (list[dict]): ``slot``, ``planned`` (the move's key as
            built), ``done`` (the key done in its place, or the same),
            ``verdict`` (``easy``/``ok``/``hard`` or ""), ``skipped`` and
            ``avoid`` (booleans).
        logs (list[dict]): The sets logged, with ``slot`` and ``asked``.
        session_rating (str): The whole session's rating: when it is
            "easy" the session's own level goes up, so a move easy with
            the rest does not go up twice.

    Returns:
        int: Moves stored (unknown places and moves are ignored).
    """
    known = set(_names())
    sets: dict[str, list] = {}
    for item in logs or []:
        if isinstance(item, dict) and item.get("slot"):
            sets.setdefault(str(item["slot"]), []).append(item)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    rows = []
    for item in moves if isinstance(moves, list) else []:
        if not isinstance(item, dict):
            continue
        slot, planned = str(item.get("slot") or ""), str(item.get("planned") or "")
        done = str(item.get("done") or planned)
        if slot not in exercise_library.LADDERS or planned not in known or done not in known:
            continue
        rows.append((slot, planned, done, item))
    if not rows:
        return 0
    for table in ("move_feedback", "move_taste"):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ? AND local_date = ? "
                     "AND session_type = ?", (user_id, date, session_type))
    # Everything skipped is a session not done, not a dislike of it all.
    skipped = [r for r in rows if r[3].get("skipped")]
    skips_count = 2 * len(skipped) < len(rows)
    # Easy with half of the tours (habits) is not easy.
    import habits

    short = habits.is_short(conn, user_id, date)
    for slot, planned, done, item in rows:
        verdict = str(item.get("verdict") or "")
        if verdict not in VERDICTS:
            verdict = _verdict_from_sets(sets.get(slot, [])) or ""
        # The verdict is on the move done: another one done in its place
        # says nothing of the place's level.
        if verdict and done == planned and not item.get("skipped") and not (
                verdict == "easy" and (short or session_rating == "easy")):
            conn.execute(
                "INSERT INTO move_feedback (user_id, local_date, session_type, "
                "slot, move_key, verdict, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, date, session_type, slot, planned, verdict, now))
        signals = []
        if item.get("avoid"):
            signals.append((done, "dislike"))
        if done != planned:
            signals += [(planned, "swapped_out"), (done, "swapped_in")]
        elif item.get("skipped") and skips_count:
            signals.append((planned, "skipped"))
        for key, signal in signals:
            conn.execute(
                "INSERT OR REPLACE INTO move_taste (user_id, local_date, "
                "session_type, slot, move_key, signal, created_at) VALUES "
                "(?, ?, ?, ?, ?, ?, ?)",
                (user_id, date, session_type, slot, key, signal, now))
    conn.commit()
    return len(rows)


def offsets(
    conn: sqlite3.Connection, user_id: int, session_type: str,
    before: Optional[str] = None,
) -> dict[str, int]:
    """``{slot: levels above (+) or below (-) the session's}``, from the
    answers given before ``before`` (all of them without it)."""
    out: dict[str, int] = {}
    for row in conn.execute(
        "SELECT slot, verdict FROM move_feedback WHERE user_id = ? AND "
        "session_type = ? AND local_date < ? ORDER BY local_date",
        (user_id, session_type, before or "9999"),
    ):
        step = out.get(row["slot"], 0) + VERDICTS.get(row["verdict"], 0)
        out[row["slot"]] = max(-OFFSET_MAX, min(OFFSET_MAX, step))
    return {slot: step for slot, step in out.items() if step}


def tastes(
    conn: sqlite3.Connection, user_id: int, before: Optional[str] = None,
) -> dict[str, int]:
    """``{move key: score}`` over the last ``TASTE_DAYS`` days."""
    end = before or (dt.date.today() + dt.timedelta(days=1)).isoformat()
    start = (dt.date.fromisoformat(end) - dt.timedelta(days=TASTE_DAYS)).isoformat()
    out: dict[str, int] = {}
    for row in conn.execute(
        "SELECT move_key, signal FROM move_taste WHERE user_id = ? AND "
        "local_date >= ? AND local_date < ?", (user_id, start, end),
    ):
        out[row["move_key"]] = out.get(row["move_key"], 0) + SIGNALS.get(row["signal"], 0)
    return out


def apply_offsets(
    conn: sqlite3.Connection, user_id: int, session_type: str, level: int,
    values: dict, cap_min: int, date: Optional[str], equipment: dict,
    today_too: bool = False,
) -> dict:
    """``values`` with each move at its own level (:func:`offsets`), from
    the answers before ``date`` -- all of them with ``today_too``, for
    the Programme page, which shows what comes next."""
    import training

    steps = {slot: step for slot, step in
             offsets(conn, user_id, session_type, None if today_too else date).items()
             if slot in (values.get("variants") or {})}
    if not steps:
        return values
    out = {**values, "variants": dict(values["variants"])}
    for slot, step in steps.items():
        if session_type == "kettlebell":
            sides = 2 if values["variants"][slot].get("sides") else 1
            low, high = INTERVAL_RANGE
            work = sides * max(low, min(
                high, values[slot] // sides + step * INTERVAL_STEP_SEC))
            out["duration_min"] = out["duration_min"] + (
                (values.get("rounds") or 1) * (work - values[slot]) / 60)
            out[slot] = work
            continue
        own = max(training.LEVEL_MIN, min(training.LEVEL_MAX, level + step))
        at = training.session_values(session_type, own, cap_min, date, equipment)
        if slot not in at or slot not in at.get("variants", {}):
            continue
        out[slot] = at[slot]
        variant = dict(at["variants"][slot])
        if variant.get("next"):
            # Told in the session's levels, the ones the page shows.
            variant["next"] = re.sub(
                r"niveau (\d+)", lambda m: f"niveau {int(m[1]) - (own - level)}",
                variant["next"])
        out["variants"][slot] = variant
    if "duration_min" in out:
        out["duration_min"] = round(out["duration_min"])
    return out


def _replacement(
    slot: str, current: str, scores: dict[str, int], used: set[str],
    equipment: dict,
) -> Optional[str]:
    """The move that takes an avoided one's place: the most often chosen
    first, then the closest in difficulty, never a harder one."""
    family = exercise_library.alternatives(slot, equipment)
    rung = next((v["rung"] for v in family if v["key"] == current), 0)
    options = [
        v for v in family
        if v["key"] != current and v["key"] not in used
        and scores.get(v["key"], 0) > AVOID_SCORE
        # One already done in its place is known to be within reach.
        and (v["rung"] <= rung or scores.get(v["key"], 0) > 0)]
    if not options:
        return None
    return max(options, key=lambda v: (scores.get(v["key"], 0), v["rung"]))["key"]


def apply_tastes(
    conn: sqlite3.Connection, user_id: int, values: dict,
    date: Optional[str], equipment: dict,
) -> dict:
    """``values`` without the moves this person keeps away from, when
    their family has another one to offer."""
    variants = values.get("variants") or {}
    scores = tastes(conn, user_id, date) if variants else {}
    avoided = [slot for slot, v in variants.items()
               if scores.get(v.get("key"), 0) <= AVOID_SCORE]
    if not avoided:
        return values
    for slot in avoided:
        out = values["variants"]
        used = {v.get("key") for v in out.values()}
        key = _replacement(slot, out[slot]["key"], scores, used, equipment)
        chosen = key and exercise_library.variant_by_key(slot, key, equipment)
        if chosen:
            chosen = {k: v for k, v in chosen.items() if k != "swapped"}
            values = exercise_library.put_move(values, slot, {
                **{k: v for k, v in out[slot].items() if k in ("per", "range")},
                **chosen, "instead_of": out[slot]["name"]})
    return values


def learned(conn: sqlite3.Connection, user_id: int, session_type: str) -> dict:
    """What the Programme page shows: ``{slot: offset}`` of the type."""
    return offsets(conn, user_id, session_type)


def avoided(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    """The moves kept away from: ``{key, name}``, most avoided first."""
    names = _names()
    return [{"key": key, "name": names.get(key, key)}
            for key, score in sorted(tastes(conn, user_id).items(), key=lambda kv: kv[1])
            if score <= AVOID_SCORE]


def forget(
    conn: sqlite3.Connection, user_id: int, move_key: str = "",
    session_type: str = "", slot: str = "",
) -> None:
    """Take back what was learned: a move avoided (``move_key``), or a
    place's own level (``session_type`` and ``slot``)."""
    if move_key:
        conn.execute("DELETE FROM move_taste WHERE user_id = ? AND move_key = ?",
                     (user_id, move_key))
    if session_type and slot:
        conn.execute("DELETE FROM move_feedback WHERE user_id = ? AND "
                     "session_type = ? AND slot = ?", (user_id, session_type, slot))
    conn.commit()


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    import db
    import training

    conn = db.connect(Path(tempfile.mkdtemp()) / "moves.db")
    db.init_db(conn)
    uid = db.create_user(conn, "m", "pw-123456")
    other = db.create_user(conn, "o", "pw-123456")
    db.set_setting(conn, uid, "kettlebell_kg", "8")

    def legs(date, level=4, who=uid):
        return training.user_session_values(conn, who, "lower_body", level, date)

    d1, d2, d3 = "2026-12-03", "2026-12-10", "2026-12-17"
    base = legs(d1)
    squat, split = base["variants"]["squats"]["key"], base["variants"]["split_squat_per_leg"]["key"]

    # Squat easy, split squat hard: each moves on its own, the rest stays.
    record(conn, uid, d1, "lower_body", [
        {"slot": "squats", "planned": squat, "done": squat, "verdict": "easy"},
        {"slot": "split_squat_per_leg", "planned": split, "done": split, "verdict": "hard"},
        {"slot": "nope", "planned": "x", "verdict": "easy"}])
    assert offsets(conn, uid, "lower_body") == {"squats": 1, "split_squat_per_leg": -1}
    assert legs(d1) == base  # the day itself never changes
    after = legs(d2)
    up, down = training.session_values("lower_body", 5, 40, d2, {"kettlebell_kg": 8}), \
        training.session_values("lower_body", 3, 40, d2, {"kettlebell_kg": 8})
    plain = training.session_values("lower_body", 4, 40, d2, {"kettlebell_kg": 8})
    assert after["squats"] == up["squats"] > plain["squats"], after
    assert after["split_squat_per_leg"] == down["split_squat_per_leg"], after
    assert (after["variants"]["split_squat_per_leg"]["key"]
            == down["variants"]["split_squat_per_leg"]["key"] != split), after
    assert after["glute_bridge"] == plain["glute_bridge"]
    assert offsets(conn, other, "lower_body") == {}
    # Sent twice (offline replay): counted once.
    for _ in range(2):
        record(conn, uid, d1, "lower_body", [
            {"slot": "squats", "planned": squat, "done": squat, "verdict": "easy"}])
    assert offsets(conn, uid, "lower_body") == {"squats": 1}
    # No answer: the reps done say it. Bounded either way.
    assert _verdict_from_sets([{"asked": 10, "reps": 6}, {"asked": 10, "reps": 10}]) == "hard"
    assert _verdict_from_sets([{"asked": 10, "reps": 12}] * 3) == "easy"
    assert _verdict_from_sets([{"asked": 10, "reps": 10}]) == "ok"
    assert _verdict_from_sets([{"asked": "x"}]) is None
    for n in range(6):
        record(conn, uid, f"2026-11-{n + 10}", "lower_body", [
            {"slot": "glute_bridge", "planned": base["variants"]["glute_bridge"]["key"],
             "verdict": "hard"}])
    assert offsets(conn, uid, "lower_body")["glute_bridge"] == -OFFSET_MAX
    assert legs(d2, level=1)["glute_bridge"] > 0  # never under the first level
    # The whole session easy: its level goes up, not the move on top.
    record(conn, uid, d1, "lower_body", [
        {"slot": "squats", "planned": squat, "done": squat, "verdict": "easy"}],
        session_rating="easy")
    assert "squats" not in offsets(conn, uid, "lower_body")
    # The kettlebell interval: a few seconds on that move alone.
    kb = training.user_session_values(conn, uid, "kettlebell", 3, d1)
    slot = next(iter(kb["variants"]))
    record(conn, uid, d1, "kettlebell", [
        {"slot": slot, "planned": kb["variants"][slot]["key"], "verdict": "hard"}])
    kb2 = training.user_session_values(conn, uid, "kettlebell", 3, d2)
    assert kb2[slot] == kb[slot] - INTERVAL_STEP_SEC, kb2

    # Replaced twice by the same move: that one comes instead, from then on.
    conn.execute("DELETE FROM move_feedback")
    lunge = legs(d2)["variants"]["lunges_per_leg"]["key"]
    instead = next(v["key"] for v in exercise_library.alternatives(
        "lunges_per_leg", {"kettlebell_kg": 8}) if v["key"] != lunge)
    for day in (d1, d2):
        record(conn, uid, day, "lower_body", [
            {"slot": "lunges_per_leg", "planned": lunge, "done": instead},
            {"slot": "squats", "planned": squat, "done": squat}])
    assert legs(d2)["variants"]["lunges_per_leg"]["key"] == lunge
    same_week = "2026-12-24"  # the same weekly alternative as d2
    swapped = legs(same_week)["variants"]["lunges_per_leg"]
    assert swapped["key"] == instead and swapped["instead_of"], swapped
    assert [m["key"] for m in avoided(conn, uid)] == [lunge]
    forget(conn, uid, move_key=lunge)
    assert avoided(conn, uid) == []
    # "À éviter" once is enough; nothing harder comes in its place.
    record(conn, uid, d3, "lower_body", [
        {"slot": "split_squat_per_leg", "planned": split, "done": split, "avoid": True},
        {"slot": "squats", "planned": squat, "done": squat}])
    now = legs(same_week)["variants"]["split_squat_per_leg"]
    ranks = {v["key"]: v["rung"] for v in exercise_library.alternatives(
        "split_squat_per_leg", {"kettlebell_kg": 8})}
    assert now["key"] != split and ranks[now["key"]] <= ranks[split], now
    # A session given up half-way is not a dislike of every move.
    conn.execute("DELETE FROM move_taste")
    record(conn, uid, d3, "lower_body", [
        {"slot": s, "planned": base["variants"][s]["key"], "skipped": True}
        for s in ("squats", "split_squat_per_leg")])
    assert tastes(conn, uid) == {}
    print("move_memory.py: all checks passed")
