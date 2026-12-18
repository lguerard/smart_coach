#!/usr/bin/env python3
"""NutriTrace REST API & signed webhook ingestion (food, water, body stats).

Replaces waiting on Health Connect's once-daily Drive export for food
logging: NutriTrace (self-hosted alongside smart_coach in Docker
Compose) pushes signed webhooks the instant a meal, water or body stat
is saved, and smart_coach pulls the authoritative diary day via
``GET /api/v1/diary/:date`` + ``/totals`` (plus ``/body-composition``).

Every row smart_coach writes from NutriTrace uses the ``nutritrace-``
UUID prefix so:
- re-syncing a day (webhook or daily cron catch-up) is idempotent;
- deletions/edits in NutriTrace remove deleted calories cleanly;
- Health Connect reconciliation leaves NutriTrace-owned days alone and
  avoids double-counting MyFitnessPal on days NutriTrace already covers;
- smart_coach photo estimates (``smartcoach-meal-``) and manual fixes
  (``nutrition_fixes``) deduplicate automatically via ``meals.match_logged``
  and ``nutrition_fixes.apply``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import math
import os
import re
import secrets
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

import requests

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import db
import meals
import metrics
import nutrition_fixes
import waist

NUTRITRACE_UUID_PREFIX = "nutritrace-"
DEFAULT_LOOKBACK_DAYS = 3
HTTP_TIMEOUT_SEC = 10
_MEAL_HOURS = {1: 8, 2: 13, 3: 20, 4: 16, 0: 12}
_KJ_PER_KCAL = 4.184
# A NutriTrace API token: "nt_pat_" + 32 random bytes in base64url (43
# characters). Anything else pasted in the field -- a password the
# browser filled in, the webhook secret, a token cut short -- is refused
# with 401 by NutriTrace, and the day then only follows the webhooks.
TOKEN_RE = re.compile(r"nt_pat_[A-Za-z0-9_-]{43}")
# Why the last API call was refused ("" once one succeeds), for Settings.
API_ERROR_SETTING = "nutritrace_api_error"
# When sync_today_if_stale last tried (UTC ISO), to pace its re-reads.
LAST_API_SYNC_SETTING = "nutritrace_last_api_sync"


def _to_num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    text = str(value).strip().replace(",", ".")
    if not text:
        return None
    try:
        v = float(text)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _to_float(value: Any, default: float = 0.0) -> float:
    parsed = _to_num(value)
    return parsed if parsed is not None else default


def effective_url(conn: sqlite3.Connection, user_id: int) -> str:
    """User's configured NutriTrace base URL, falling back to NUTRITRACE_URL."""
    val = (db.get_setting(conn, user_id, "nutritrace_url") or "").strip().rstrip("/")
    if val:
        return val
    return os.environ.get("NUTRITRACE_URL", "").strip().rstrip("/")


def api_token(conn: sqlite3.Connection, user_id: int) -> str:
    return (db.get_setting(conn, user_id, "nutritrace_api_token") or "").strip()


def check_token(
    base_url: str, token: str, *, session: Any = None,
) -> tuple[bool, str]:
    """Whether NutriTrace accepts ``token``, asked before it is saved.

    Returns:
        tuple[bool, str]: ``(True, "")`` when accepted or when NutriTrace
        cannot be reached (nothing tells the token is wrong: it is kept,
        with a warning), ``(False, why)`` when it is refused.
    """
    token = (token or "").strip()
    if not TOKEN_RE.fullmatch(token):
        return False, (
            "Ce n'est pas un jeton NutriTrace : il commence par nt_pat_ et "
            f"fait 50 caractères (reçu : {len(token)} caractères)."
        )
    client = session or requests
    try:
        resp = client.get(
            f"{base_url.rstrip('/')}/api/v1/goals",
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/json"},
            timeout=HTTP_TIMEOUT_SEC,
        )
    except requests.RequestException as error:
        return True, f"NutriTrace injoignable pour vérifier le jeton : {error}"
    if resp.status_code in (401, 403):
        return False, (
            "NutriTrace refuse ce jeton (supprimé, expiré ou sans mcp:read). "
            "Crées-en un nouveau et colle-le en entier."
        )
    if resp.status_code == 404:
        return False, "API NutriTrace désactivée (PUBLIC_API_ENABLED=1 manquant)."
    if resp.status_code >= 500:
        return True, (
            f"NutriTrace a répondu HTTP {resp.status_code} lors de la "
            "vérification ; jeton enregistré quand même."
        )
    if resp.status_code >= 400:
        return False, (
            f"Réponse inattendue de NutriTrace (HTTP {resp.status_code}) : "
            "vérifie l'URL."
        )
    headers = getattr(resp, "headers", None) or {}
    ctype = ""
    if hasattr(headers, "get"):
        ctype = str(headers.get("content-type") or headers.get("Content-Type") or "")
    if "text/html" in ctype.lower():
        return False, (
            "L'URL NutriTrace renvoie une page HTML au lieu de l'API JSON "
            "(vérifie l'URL ou le reverse proxy)."
        )
    try:
        payload = resp.json()
    except ValueError:
        return False, "Réponse non-JSON de NutriTrace : vérifie l'URL."
    if not isinstance(payload, dict):
        return False, "Réponse inattendue de NutriTrace : vérifie l'URL."
    return True, ""


def _note_api_result(
    conn: sqlite3.Connection, user_id: int, resp: Any,
) -> None:
    """Remember a refused token for Settings; forget it once one works."""
    status = getattr(resp, "status_code", 200)
    if status in (401, 403):
        db.set_setting(conn, user_id, API_ERROR_SETTING,
                       f"{dt.datetime.now(dt.timezone.utc).isoformat()} "
                       f"HTTP {status} : jeton refusé par NutriTrace")
        conn.commit()
    elif status < 400 and db.get_setting(conn, user_id, API_ERROR_SETTING):
        db.set_setting(conn, user_id, API_ERROR_SETTING, "")
        conn.commit()


def has_api_access(conn: sqlite3.Connection, user_id: int) -> bool:
    return bool(effective_url(conn, user_id) and api_token(conn, user_id))


def is_configured(conn: sqlite3.Connection, user_id: int) -> bool:
    """True when NutriTrace REST polling or webhook secret is set up."""
    if has_api_access(conn, user_id):
        return True
    return bool((db.get_setting(conn, user_id, "nutritrace_webhook_secret") or "").strip())


def ensure_webhook_secret(
    conn: sqlite3.Connection, user_id: int, *, regenerate: bool = False,
) -> str:
    """Return the user's webhook secret, generating one if absent or requested."""
    if not regenerate:
        existing = (db.get_setting(conn, user_id, "nutritrace_webhook_secret") or "").strip()
        if existing:
            return existing
    secret = secrets.token_urlsafe(24)
    db.set_setting(conn, user_id, "nutritrace_webhook_secret", secret)
    conn.commit()
    return secret


def verify_webhook_signature(
    raw_body: bytes, signature_header: str, secret: str,
) -> bool:
    """Verify ``X-NutriTrace-Signature: sha256=<hex>`` over raw request bytes."""
    secret_clean = (secret or "").strip()
    sig = (signature_header or "").strip()
    if not secret_clean or not sig:
        return False
    if sig.lower().startswith("sha256="):
        sig = sig[7:].strip()
    if not sig:
        return False
    expected = hmac.new(
        secret_clean.encode("utf-8"), raw_body, hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, sig.lower())


def map_meal_type(raw_meal: Any) -> int:
    """Map NutriTrace meal slot (0..3 or string name) to Health Connect int."""
    if raw_meal is None or isinstance(raw_meal, bool):
        return 0
    if isinstance(raw_meal, (int, float)):
        idx = int(raw_meal)
        return {0: 1, 1: 2, 2: 3, 3: 4}.get(idx, 0)
    text = str(raw_meal).strip().lower()
    if not text:
        return 0
    if text in ("0", "1", "2", "3"):
        return {0: 1, 1: 2, 2: 3, 3: 4}[int(text)]
    if any(k in text for k in ("breakfast", "petit", "matin")):
        return 1
    if any(k in text for k in ("lunch", "déjeuner", "dejeuner", "midi")):
        return 2
    if any(k in text for k in ("dinner", "dîner", "diner", "soir", "souper")):
        return 3
    if any(k in text for k in ("snack", "collation", "goûter", "gouter")):
        return 4
    return 0


def _extract_macros_from_dict(src: dict[str, Any]) -> dict[str, float]:
    kcal = _to_num(src.get("calories"))
    if kcal is None:
        kcal = _to_num(src.get("calories_kcal"))
    if kcal is None:
        kj = _to_num(src.get("kilojoules"))
        kcal = round(kj / _KJ_PER_KCAL, 2) if kj is not None else 0.0

    prot = _to_num(src.get("proteins"))
    if prot is None:
        prot = _to_num(src.get("protein"))

    carbs = _to_num(src.get("carbohydrates"))
    if carbs is None:
        carbs = _to_num(src.get("carbs"))

    fat = _to_num(src.get("fat"))
    if fat is None:
        fat = _to_num(src.get("fats"))

    return {
        "calories": max(0.0, float(kcal or 0.0)),
        "protein_g": max(0.0, float(prot or 0.0)),
        "carbs_g": max(0.0, float(carbs or 0.0)),
        "fat_g": max(0.0, float(fat or 0.0)),
    }


def item_macros(item: dict[str, Any]) -> dict[str, float]:
    """Compute a diary item's macros matching NutriTrace ``Nutrition.calculate``."""
    if not isinstance(item, dict):
        return {"calories": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0}
    split_items = item.get("_splitItems")
    if isinstance(split_items, list) and split_items:
        total = {"calories": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0}
        for child in split_items:
            cm = item_macros(child)
            for k in total:
                total[k] += cm[k]
        return total

    qty = _to_float(item.get("quantity"), 1.0)
    if qty <= 0:
        qty = 1.0
    nested = item.get("nutrition")
    src = nested if isinstance(nested, dict) and nested else item
    base = _extract_macros_from_dict(src)
    return {k: v * qty for k, v in base.items()}


def aggregate_items_by_meal(items: list[dict[str, Any]]) -> dict[int, dict[str, float]]:
    """Aggregate diary items into per-meal-slot macro dicts."""
    by_meal: dict[int, dict[str, float]] = {}
    for item in items or ():
        macros = item_macros(item)
        if not any(v > 0 for v in macros.values()):
            continue
        slot = map_meal_type(item.get("meal") if isinstance(item, dict) else None)
        bucket = by_meal.setdefault(
            slot, {"calories": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0},
        )
        for k in bucket:
            bucket[k] += macros[k]
    return by_meal


def _slot_utc(conn: sqlite3.Connection, user_id: int, date: str, hour: int) -> str:
    day = dt.date.fromisoformat(date)
    tz = metrics.local_tz(conn, user_id)
    local_dt = dt.datetime(day.year, day.month, day.day, hour, 0, tzinfo=tz)
    return local_dt.astimezone(dt.timezone.utc).isoformat()


def _record_ingest(
    conn: sqlite3.Connection, user_id: int, table_name: str, row_count: int,
) -> None:
    """Keep only the latest ingest_runs row per NutriTrace table for a user."""
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    conn.execute(
        "DELETE FROM ingest_runs WHERE user_id = ? AND table_name = ?",
        (user_id, table_name),
    )
    conn.execute(
        "INSERT INTO ingest_runs (user_id, ran_at, table_name, row_count) "
        "VALUES (?, ?, ?, ?)",
        (user_id, now_iso, table_name, row_count),
    )


def upsert_day_nutrition(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    items: list[dict[str, Any]],
    totals_payload: Optional[dict[str, Any]] = None,
) -> int:
    """Replace one date's NutriTrace nutrition rows idempotently."""
    dt.date.fromisoformat(date)
    conn.execute(
        "DELETE FROM nutrition WHERE user_id = ? AND local_date = ? AND uuid LIKE ?",
        (user_id, date, f"{NUTRITRACE_UUID_PREFIX}%"),
    )

    by_meal = aggregate_items_by_meal(items or [])
    if not by_meal and isinstance(totals_payload, dict):
        raw_totals = totals_payload.get("totals")
        if isinstance(raw_totals, dict):
            fallback = _extract_macros_from_dict(raw_totals)
            if any(v > 0 for v in fallback.values()):
                by_meal = {0: fallback}

    if by_meal:
        # Remove HC/MFP rows for this date so switching mid-week never double-counts.
        conn.execute(
            "DELETE FROM nutrition WHERE user_id = ? AND local_date = ? "
            "AND uuid NOT LIKE 'smartcoach-%' AND uuid NOT LIKE ?",
            (user_id, date, f"{NUTRITRACE_UUID_PREFIX}%"),
        )
        rows = []
        for meal_type, totals in sorted(by_meal.items()):
            stamp = _slot_utc(conn, user_id, date, _MEAL_HOURS.get(meal_type, 12))
            rows.append((
                f"{NUTRITRACE_UUID_PREFIX}{date}-m{meal_type}",
                user_id,
                stamp,
                stamp,
                date,
                meal_type,
                round(totals["calories"], 1),
                round(totals["protein_g"], 1),
                round(totals["carbs_g"], 1),
                round(totals["fat_g"], 1),
            ))
        conn.executemany(
            "INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, "
            "local_date, meal_type, calories, protein_g, carbs_g, fat_g) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    conn.commit()
    meals.match_logged(conn, user_id, date)
    nutrition_fixes.apply(conn, user_id, date)
    return len(by_meal)


def upsert_day_water(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    water_ml: Any,
) -> int:
    """Replace one date's NutriTrace hydration row idempotently."""
    dt.date.fromisoformat(date)
    water_uuid = f"{NUTRITRACE_UUID_PREFIX}water-{date}"
    conn.execute(
        "DELETE FROM hydration WHERE user_id = ? AND local_date = ? AND uuid = ?",
        (user_id, date, water_uuid),
    )
    ml = _to_num(water_ml)
    if ml is None or ml <= 0:
        conn.commit()
        return 0

    conn.execute(
        "DELETE FROM hydration WHERE user_id = ? AND local_date = ? "
        "AND uuid NOT LIKE 'smartcoach-%' AND uuid NOT LIKE ?",
        (user_id, date, f"{NUTRITRACE_UUID_PREFIX}%"),
    )
    stamp = _slot_utc(conn, user_id, date, 12)
    conn.execute(
        "INSERT INTO hydration (uuid, user_id, start_utc, end_utc, "
        "local_date, volume_ml) VALUES (?, ?, ?, ?, ?, ?)",
        (water_uuid, user_id, stamp, stamp, date, round(ml, 1)),
    )
    conn.commit()
    return 1


def upsert_body_stats(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    stats: dict[str, Any],
) -> dict[str, int]:
    """Upsert weight / body fat / lean mass / waist from NutriTrace."""
    dt.date.fromisoformat(date)
    counts = {"weight": 0, "body_fat": 0, "lean_body_mass": 0, "waist": 0}
    if not isinstance(stats, dict) or not stats:
        return counts

    stamp = _slot_utc(conn, user_id, date, 8)
    weight_unit = str(stats.get("weight_unit") or "").strip().lower()
    length_unit = str(stats.get("length_unit") or "").strip().lower()

    weight_kg = _to_num(stats.get("weight_kg"))
    if weight_kg is None:
        raw_w = _to_num(stats.get("weight"))
        if raw_w is not None:
            weight_kg = raw_w * 0.45359237 if weight_unit in ("lb", "lbs") else raw_w

    if weight_kg is not None and 20.0 <= weight_kg <= 400.0:
        conn.execute(
            "INSERT INTO weight (uuid, user_id, time_utc, local_date, kg) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(uuid) DO UPDATE SET "
            "time_utc = excluded.time_utc, local_date = excluded.local_date, "
            "kg = excluded.kg",
            (f"{NUTRITRACE_UUID_PREFIX}weight-{date}", user_id, stamp, date, round(weight_kg, 2)),
        )
        counts["weight"] = 1

    bf_pct = _to_num(stats.get("body_fat_pct"))
    if bf_pct is None:
        bf_pct = _to_num(stats.get("body_fat"))
    if bf_pct is not None and 2.0 <= bf_pct <= 75.0:
        conn.execute(
            "INSERT INTO body_fat (uuid, user_id, time_utc, local_date, percentage) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(uuid) DO UPDATE SET "
            "time_utc = excluded.time_utc, local_date = excluded.local_date, "
            "percentage = excluded.percentage",
            (f"{NUTRITRACE_UUID_PREFIX}bf-{date}", user_id, stamp, date, round(bf_pct, 2)),
        )
        counts["body_fat"] = 1

    lbm_kg = _to_num(stats.get("lean_mass_kg"))
    if lbm_kg is not None and 15.0 <= lbm_kg <= 250.0:
        conn.execute(
            "INSERT INTO lean_body_mass (uuid, user_id, time_utc, local_date, kg) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(uuid) DO UPDATE SET "
            "time_utc = excluded.time_utc, local_date = excluded.local_date, "
            "kg = excluded.kg",
            (f"{NUTRITRACE_UUID_PREFIX}lbm-{date}", user_id, stamp, date, round(lbm_kg, 2)),
        )
        counts["lean_body_mass"] = 1

    waist_cm = _to_num(stats.get("waist_cm"))
    if waist_cm is None:
        raw_waist = _to_num(stats.get("waist"))
        if raw_waist is not None:
            waist_cm = raw_waist * 2.54 if length_unit in ("in", "inch", "inches") else raw_waist
    if waist_cm is not None and waist.record(conn, user_id, date, round(waist_cm, 1)):
        counts["waist"] = 1

    conn.commit()
    return counts


def sync_date(
    conn: sqlite3.Connection,
    user_id: int,
    date: str,
    *,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    session: Any = None,
    timeout: float = HTTP_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Pull one day's diary items and totals from NutriTrace and store them."""
    dt.date.fromisoformat(date)
    url = (base_url or effective_url(conn, user_id)).rstrip("/")
    tok = (token or api_token(conn, user_id)).strip()
    if not url or not tok:
        raise RuntimeError("NutriTrace URL ou token API manquant.")

    client = session or requests
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}

    r_diary = client.get(
        f"{url}/api/v1/diary/{date}", headers=headers, timeout=timeout,
    )
    _note_api_result(conn, user_id, r_diary)
    r_diary.raise_for_status()
    diary_payload = r_diary.json() or {}

    r_totals = client.get(
        f"{url}/api/v1/diary/{date}/totals", headers=headers, timeout=timeout,
    )
    r_totals.raise_for_status()
    totals_payload = r_totals.json() or {}

    items = diary_payload.get("items") or []
    nutrition_rows = upsert_day_nutrition(
        conn, user_id, date, items, totals_payload=totals_payload,
    )
    water_ml = totals_payload.get("water_ml")
    water_rows = upsert_day_water(conn, user_id, date, water_ml)
    _record_ingest(conn, user_id, f"{NUTRITRACE_UUID_PREFIX}nutrition", nutrition_rows)
    _record_ingest(conn, user_id, f"{NUTRITRACE_UUID_PREFIX}hydration", water_rows)
    conn.commit()

    return {
        "date": date,
        "nutrition_rows": nutrition_rows,
        "water_rows": water_rows,
        "water_ml": water_ml or 0,
        "totals": totals_payload.get("totals") or {},
    }


def sync_today_if_stale(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    max_age_sec: float = 60,
    timeout: float = 3,
    session: Any = None,
    now: Optional[dt.datetime] = None,
) -> str:
    """Read today's diary again unless it was read under ``max_age_sec`` ago.

    NutriTrace's webhooks only announce additions: an item edited or
    deleted reaches Smart Coach at the next read. Opening a page and the
    5-minute cron (run_nutritrace.py) read it, so the figures follow
    NutriTrace without the Sync button. Never raises: a page must still
    render with NutriTrace down.

    Returns:
        str: ``synced``, ``fresh`` (read recently), ``off`` (no API
        token) or ``failed: ...``.
    """
    if not has_api_access(conn, user_id):
        return "off"
    now = now or dt.datetime.now(dt.timezone.utc)
    last = db.get_setting(conn, user_id, LAST_API_SYNC_SETTING) or ""
    try:
        age = (now - dt.datetime.fromisoformat(last)).total_seconds()
        if 0 <= age < max_age_sec:
            return "fresh"
    except ValueError:
        pass
    today = now.astimezone(metrics.local_tz(conn, user_id)).date().isoformat()
    # Paced on attempts, not successes: NutriTrace down must not cost
    # every page load a timeout.
    db.set_setting(conn, user_id, LAST_API_SYNC_SETTING, now.isoformat())
    conn.commit()
    try:
        sync_date(conn, user_id, today, session=session, timeout=timeout)
    except Exception as error:  # noqa: BLE001 -- the page renders anyway
        return f"failed: {error}"[:200]
    return "synced"


def sync_body_composition(
    conn: sqlite3.Connection,
    user_id: int,
    start_date: str,
    end_date: str,
    *,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    session: Any = None,
) -> dict[str, int]:
    """Pull body-composition rows over ``[start_date, end_date]`` from NutriTrace."""
    url = (base_url or effective_url(conn, user_id)).rstrip("/")
    tok = (token or api_token(conn, user_id)).strip()
    if not url or not tok:
        return {"weight": 0, "body_fat": 0, "lean_body_mass": 0, "waist": 0}

    client = session or requests
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
    resp = client.get(
        f"{url}/api/v1/body-composition",
        params={"start": start_date, "end": end_date},
        headers=headers,
        timeout=HTTP_TIMEOUT_SEC,
    )
    if getattr(resp, "status_code", None) == 404:
        return {"weight": 0, "body_fat": 0, "lean_body_mass": 0, "waist": 0}
    resp.raise_for_status()
    payload = resp.json() or {}

    totals = {"weight": 0, "body_fat": 0, "lean_body_mass": 0, "waist": 0}
    observations = payload.get("observations") or payload.get("items") or []
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        obs_date = str(obs.get("date") or "")[:10]
        if not obs_date:
            continue
        metrics_map = obs.get("metrics") or obs
        sub = upsert_body_stats(conn, user_id, obs_date, metrics_map)
        for k in totals:
            totals[k] += sub[k]
    return totals


def fetch_and_upsert(
    conn: sqlite3.Connection,
    user_id: int,
    days: int = DEFAULT_LOOKBACK_DAYS,
    *,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    session: Any = None,
) -> dict[str, int]:
    """Pull the last ``days`` local days of food, water, and body measurements."""
    span = max(1, min(60, int(days)))
    today = dt.datetime.now(metrics.local_tz(conn, user_id)).date()
    start_date = (today - dt.timedelta(days=span - 1)).isoformat()
    end_date = today.isoformat()

    total_nutrition = 0
    total_water = 0
    for offset in range(span):
        day = (today - dt.timedelta(days=offset)).isoformat()
        res = sync_date(
            conn, user_id, day, base_url=base_url, token=token, session=session,
        )
        total_nutrition += res["nutrition_rows"]
        total_water += res["water_rows"]

    body_counts = sync_body_composition(
        conn, user_id, start_date, end_date,
        base_url=base_url, token=token, session=session,
    )
    _record_ingest(conn, user_id, f"{NUTRITRACE_UUID_PREFIX}nutrition", total_nutrition)
    _record_ingest(conn, user_id, f"{NUTRITRACE_UUID_PREFIX}hydration", total_water)
    if body_counts.get("weight"):
        _record_ingest(conn, user_id, f"{NUTRITRACE_UUID_PREFIX}weight", body_counts["weight"])
    conn.commit()
    return {
        "nutrition": total_nutrition,
        "hydration": total_water,
        "weight": body_counts.get("weight", 0),
    }


def _upsert_webhook_items_fallback(
    conn: sqlite3.Connection, user_id: int, date: str, items: list[dict[str, Any]],
) -> int:
    """Fallback when webhook arrives without an API token configured: upsert added items."""
    dt.date.fromisoformat(date)
    if not items:
        return 0
    inserted = 0
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        macros = item_macros(item)
        if not any(v > 0 for v in macros.values()):
            continue
        meal_type = map_meal_type(item.get("meal"))
        raw_id = str(item.get("uuid") or "").strip()
        if not raw_id:
            raw_id = hashlib.sha1(
                f"{date}:{idx}:{item.get('name', '')}:{macros['calories']}".encode("utf-8")
            ).hexdigest()[:12]
        uuid = f"{NUTRITRACE_UUID_PREFIX}item-{date}-{raw_id}"
        stamp = _slot_utc(conn, user_id, date, _MEAL_HOURS.get(meal_type, 12))
        conn.execute(
            "DELETE FROM nutrition WHERE user_id = ? AND local_date = ? "
            "AND uuid NOT LIKE 'smartcoach-%' AND uuid NOT LIKE ?",
            (user_id, date, f"{NUTRITRACE_UUID_PREFIX}%"),
        )
        conn.execute(
            "INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, "
            "local_date, meal_type, calories, protein_g, carbs_g, fat_g) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(uuid) DO UPDATE SET "
            "meal_type = excluded.meal_type, calories = excluded.calories, "
            "protein_g = excluded.protein_g, carbs_g = excluded.carbs_g, "
            "fat_g = excluded.fat_g",
            (
                uuid, user_id, stamp, stamp, date, meal_type,
                round(macros["calories"], 1), round(macros["protein_g"], 1),
                round(macros["carbs_g"], 1), round(macros["fat_g"], 1),
            ),
        )
        inserted += 1
    conn.commit()
    meals.match_logged(conn, user_id, date)
    nutrition_fixes.apply(conn, user_id, date)
    return inserted


def handle_webhook(
    conn: sqlite3.Connection,
    user_id: int,
    event: str,
    data: Optional[dict[str, Any]],
    *,
    session: Any = None,
) -> dict[str, Any]:
    """Handle a verified NutriTrace webhook delivery for ``user_id``."""
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    db.set_setting(conn, user_id, "nutritrace_last_webhook", now_iso)
    conn.commit()

    ev = str(event or "").strip()
    payload = data if isinstance(data, dict) else {}
    if ev == "test":
        return {"ok": True, "event": "test"}

    today = dt.datetime.now(metrics.local_tz(conn, user_id)).date().isoformat()
    date = str(payload.get("date") or "")[:10] or today
    try:
        dt.date.fromisoformat(date)
    except ValueError:
        date = today

    if ev in ("meal.logged", "water.logged", "goal.achieved"):
        if has_api_access(conn, user_id):
            try:
                res = sync_date(conn, user_id, date, session=session)
                if date == today:
                    db.set_setting(conn, user_id, LAST_API_SYNC_SETTING, now_iso)
                    conn.commit()
                try:
                    import coach_brain
                    coach_brain.record_adaptation(
                        conn, user_id, date,
                        f"NutriTrace ({ev})",
                        f"{res.get('nutrition_rows', 0)} repas · {res.get('water_ml', 0)} ml eau",
                    )
                except Exception:
                    pass
                return {"ok": True, "event": ev, "mode": "api_sync", **res}
            except requests.RequestException:
                pass
        if ev == "meal.logged":
            count = _upsert_webhook_items_fallback(
                conn, user_id, date, payload.get("items") or [],
            )
            _record_ingest(conn, user_id, f"{NUTRITRACE_UUID_PREFIX}nutrition", count)
            conn.commit()
            try:
                import coach_brain
                coach_brain.record_adaptation(
                    conn, user_id, date, "NutriTrace (repas)", f"{count} créneau(x) synchronisé(s)",
                )
            except Exception:
                pass
            return {"ok": True, "event": ev, "mode": "payload", "date": date, "nutrition_rows": count}
        if ev == "water.logged":
            water_rows = upsert_day_water(conn, user_id, date, payload.get("water_ml"))
            _record_ingest(conn, user_id, f"{NUTRITRACE_UUID_PREFIX}hydration", water_rows)
            conn.commit()
            try:
                import coach_brain
                coach_brain.record_adaptation(
                    conn, user_id, date, "NutriTrace (eau)", f"{payload.get('water_ml') or 0} ml",
                )
            except Exception:
                pass
            return {"ok": True, "event": ev, "mode": "payload", "date": date, "water_rows": water_rows}
        return {"ok": True, "event": ev, "mode": "ack", "date": date}

    if ev == "body_stat.logged":
        stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else payload
        counts = upsert_body_stats(conn, user_id, date, stats)
        if counts.get("weight"):
            _record_ingest(conn, user_id, f"{NUTRITRACE_UUID_PREFIX}weight", counts["weight"])
            conn.commit()
        try:
            import coach_brain
            coach_brain.record_adaptation(
                conn, user_id, date, "NutriTrace (mesure)", "Poids / tour de taille mis à jour",
            )
        except Exception:
            pass
        return {"ok": True, "event": ev, "date": date, **counts}

    return {"ok": True, "event": ev, "mode": "ignored", "date": date}


if __name__ == "__main__":
    import json
    import tempfile

    # 1. HMAC verification
    body = b'{"event":"meal.logged","data":{"date":"2026-12-17"}}'
    secret = "my-super-secret"
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert verify_webhook_signature(body, sig, secret)
    assert not verify_webhook_signature(body, sig, "wrong")
    assert not verify_webhook_signature(body, "", secret)
    assert not verify_webhook_signature(body, "sha256=deadbeef", secret)

    # 2. Item macro extraction across all NutriTrace shapes
    assert item_macros({
        "quantity": 2,
        "nutrition": {"calories": 150, "proteins": 12, "carbohydrates": 8, "fat": 6},
    }) == {"calories": 300.0, "protein_g": 24.0, "carbs_g": 16.0, "fat_g": 12.0}
    assert item_macros({
        "quantity": 1, "kilojoules": 418.4, "protein": 10, "carbs": 5, "fat": 2,
    })["calories"] == 100.0
    split_m = item_macros({
        "_splitItems": [
            {"quantity": 1, "nutrition": {"calories": 200, "proteins": 20}},
            {"quantity": 1.5, "nutrition": {"calories": 100, "carbohydrates": 10}},
        ],
    })
    assert split_m == {"calories": 350.0, "protein_g": 20.0, "carbs_g": 15.0, "fat_g": 0.0}

    # 3. DB setup & idempotent anti-double-count checks
    tmp = Path(tempfile.mkdtemp()) / "nt_test.db"
    c = db.connect(tmp)
    db.init_db(c)
    uid = db.create_user(c, "laurent", "password1234", approved=True)

    # Seed an older HC day (must survive) and same-day HC + photo estimate rows
    c.execute(
        "INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, local_date, "
        "meal_type, calories, protein_g) VALUES "
        "('hc-old', ?, '2026-12-10T12:00:00+00:00', '2026-12-10T12:00:00+00:00', '2026-12-10', 2, 700, 40),"
        "('hc-today', ?, '2026-12-17T12:00:00+00:00', '2026-12-17T12:00:00+00:00', '2026-12-17', 2, 600, 35)",
        (uid, uid),
    )
    c.execute(
        "INSERT INTO meal_estimates (user_id, created_at, local_date, kind, analysis, added) "
        "VALUES (?, '2026-12-17T11:30:00+00:00', '2026-12-17', 'plate', ?, 1)",
        (uid, json.dumps({"usable": True, "total": {"kcal": 620, "protein_g": 45, "carbs_g": 50, "fat_g": 20}})),
    )
    est_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute(
        "INSERT INTO nutrition (uuid, user_id, start_utc, end_utc, local_date, meal_type, "
        "calories, protein_g, carbs_g, fat_g) VALUES (?, ?, '2026-12-17T11:30:00+00:00', "
        "'2026-12-17T11:30:00+00:00', '2026-12-17', 2, 620, 45, 50, 20)",
        (f"smartcoach-meal-{est_id}", uid),
    )
    c.commit()

    written = upsert_day_nutrition(c, uid, "2026-12-17", [
        {"meal": 1, "quantity": 1, "nutrition": {"calories": 650, "proteins": 48, "carbohydrates": 52, "fat": 22}},
    ])
    assert written == 1
    assert c.execute("SELECT COUNT(*) FROM nutrition WHERE uuid = 'hc-today'").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM nutrition WHERE uuid = 'hc-old'").fetchone()[0] == 1
    # meals.match_logged removed smartcoach-meal-* once NutriTrace lunch landed
    assert c.execute("SELECT added FROM meal_estimates WHERE id = ?", (est_id,)).fetchone()["added"] == meals.IN_DIARY
    assert c.execute("SELECT calories, protein_g FROM nutrition WHERE uuid = 'nutritrace-2026-12-17-m2'").fetchone()["calories"] == 650

    # Emptying items removes NutriTrace rows for that date cleanly
    assert upsert_day_nutrition(c, uid, "2026-12-17", []) == 0
    assert c.execute("SELECT COUNT(*) FROM nutrition WHERE user_id = ? AND local_date = '2026-12-17'", (uid,)).fetchone()[0] == 0

    # Water + body stats
    assert upsert_day_water(c, uid, "2026-12-17", 1750) == 1
    assert c.execute("SELECT volume_ml FROM hydration WHERE uuid = 'nutritrace-water-2026-12-17'").fetchone()[0] == 1750.0
    bstat = upsert_body_stats(c, uid, "2026-12-17", {"weight": 78.4, "body_fat": 14.2, "waist": 80.5})
    assert bstat["weight"] == 1 and bstat["body_fat"] == 1 and bstat["waist"] == 1
    bstat_imp = upsert_body_stats(c, uid, "2026-12-18", {"weight": 170.0, "weight_unit": "lbs", "waist": 32.0, "length_unit": "in"})
    assert bstat_imp["weight"] == 1 and bstat_imp["waist"] == 1
    assert round(c.execute("SELECT kg FROM weight WHERE uuid = 'nutritrace-weight-2026-12-18'").fetchone()[0], 1) == 77.1

    # Payload-only webhook test
    sec = ensure_webhook_secret(c, uid)
    assert len(sec) >= 20
    assert handle_webhook(c, uid, "test", {})["ok"]
    hw_meal = handle_webhook(c, uid, "meal.logged", {
        "date": "2026-12-16",
        "items": [{"uuid": "i1", "meal": 0, "quantity": 1, "nutrition": {"calories": 420, "proteins": 32, "carbohydrates": 40, "fat": 12}}],
    })
    assert hw_meal["nutrition_rows"] == 1 and hw_meal["mode"] == "payload"

    # Full API-backed sync via stub session
    class _StubResp:
        def __init__(self, data, status=200):
            self._data = data
            self.status_code = status
        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")
        def json(self):
            return self._data

    class _StubSession:
        def get(self, url, headers=None, params=None, timeout=10):
            if "/body-composition" in url:
                return _StubResp({"observations": [{"date": "2026-12-17", "metrics": {"weight_kg": 77.9, "lean_mass_kg": 66.2}}]})
            if url.endswith("/totals"):
                return _StubResp({"water_ml": 2100, "totals": {"calories": 2150, "proteins": 160}})
            return _StubResp({
                "items": [
                    {"meal": 0, "quantity": 1, "nutrition": {"calories": 550, "proteins": 35, "carbohydrates": 60, "fat": 15}},
                    {"meal": 2, "quantity": 1, "nutrition": {"calories": 850, "proteins": 65, "carbohydrates": 80, "fat": 25}},
                ],
            })

    db.set_setting(c, uid, "nutritrace_url", "http://nutritrace:3001")
    db.set_setting(c, uid, "nutritrace_api_token", "nt_pat_test")
    c.commit()

    # Token check before saving: format first, then NutriTrace's answer.
    good = "nt_pat_" + "A" * 43

    class _Answer:
        def __init__(self, status):
            self.status = status

        def get(self, url, headers=None, timeout=10):
            assert url.endswith("/api/v1/goals")
            return _StubResp({}, self.status)

    assert check_token("http://nt", "Motdepasse123!", session=_Answer(200))[0] is False
    assert "14 caract" in check_token("http://nt", "Motdepasse123!")[1]
    assert check_token("http://nt", good, session=_Answer(200)) == (True, "")
    assert check_token("http://nt", good, session=_Answer(401))[0] is False
    assert check_token("http://nt", good, session=_Answer(404))[0] is False
    assert check_token("http://nt", good, session=_Answer(400))[0] is False
    ok_502, why_502 = check_token("http://nt", good, session=_Answer(502))
    assert ok_502 and "502" in why_502

    class _HtmlResp:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        def json(self):
            return {}

    class _HtmlSess:
        def get(self, *a, **k):
            return _HtmlResp()

    class _BadJsonResp:
        status_code = 200
        headers = {"Content-Type": "application/json"}
        def json(self):
            raise ValueError("not json")

    class _BadJsonSess:
        def get(self, *a, **k):
            return _BadJsonResp()

    assert check_token("http://nt", good, session=_HtmlSess())[0] is False
    assert check_token("http://nt", good, session=_BadJsonSess())[0] is False

    class _Down:
        def get(self, *a, **k):
            raise requests.ConnectionError("refused")

    ok_down, why_down = check_token("http://nt", good, session=_Down())
    assert ok_down and "injoignable" in why_down
    # A refused sync is remembered for Settings, and forgotten once one works.
    class _Refused:
        def get(self, url, headers=None, params=None, timeout=10):
            return _StubResp({"error": "Invalid token"}, 401)

    try:
        sync_date(c, uid, "2026-12-17", session=_Refused())
        raise AssertionError("a refused token must fail the sync")
    except requests.HTTPError:
        pass
    assert "401" in db.get_setting(c, uid, API_ERROR_SETTING)

    hw_api = handle_webhook(c, uid, "meal.logged", {"date": "2026-12-17"}, session=_StubSession())
    assert hw_api["mode"] == "api_sync" and hw_api["nutrition_rows"] == 2 and hw_api["water_rows"] == 1
    assert db.get_setting(c, uid, API_ERROR_SETTING) == ""  # works again

    # Today re-read on page load / cron, paced.
    t0 = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.timezone.utc)
    db.set_setting(c, uid, LAST_API_SYNC_SETTING, "")
    calls = []

    class _Counting(_StubSession):
        def get(self, url, **kw):
            calls.append(url)
            return super().get(url, **kw)

    assert sync_today_if_stale(c, uid, session=_Counting(), now=t0) == "synced"
    assert sync_today_if_stale(c, uid, session=_Counting(),
                               now=t0 + dt.timedelta(seconds=30)) == "fresh"
    assert len(calls) == 2  # diary + totals, once
    assert sync_today_if_stale(c, uid, session=_Down(),
                               now=t0 + dt.timedelta(minutes=5)).startswith("failed")
    assert sync_today_if_stale(c, uid, session=_Down(),
                               now=t0 + dt.timedelta(minutes=5, seconds=10)) == "fresh"
    assert sync_today_if_stale(c, uid + 99) == "off"
    assert c.execute("SELECT SUM(calories) FROM nutrition WHERE user_id = ? AND local_date = '2026-12-17'", (uid,)).fetchone()[0] == 1400.0

    fetched = fetch_and_upsert(c, uid, days=2, session=_StubSession())
    assert fetched["nutrition"] == 4 and fetched["hydration"] == 2 and fetched["weight"] == 1
    assert db.get_setting(c, uid, "nutritrace_last_webhook") != ""

    # Multiple syncs keep a single latest ingest_runs row per NutriTrace table,
    # and a today webhook records LAST_API_SYNC_SETTING.
    assert c.execute(
        "SELECT COUNT(*) FROM ingest_runs WHERE user_id = ? AND table_name = 'nutritrace-nutrition'",
        (uid,),
    ).fetchone()[0] == 1
    db.set_setting(c, uid, LAST_API_SYNC_SETTING, "")
    c.commit()
    hw_today = handle_webhook(c, uid, "meal.logged", {}, session=_StubSession())
    assert hw_today["mode"] == "api_sync"
    assert db.get_setting(c, uid, LAST_API_SYNC_SETTING) != ""

    print("nutritrace_api.py: all self-checks passed")
