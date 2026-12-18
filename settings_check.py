#!/usr/bin/env python3
"""What the Settings form may store, checked before it is.

The numbers there are typed in plain text boxes, and a French "-0,4"
or a stray letter used to be stored as is: every page reading the
setting with ``float()`` then failed with a server error, not just the
Settings page. A timezone that does not exist broke the save itself.
Here a value is normalised (decimal comma, sex as M/F, ...) or refused,
and a refused value keeps the previous one, with a note saying so.
"""

import datetime as dt
from typing import Optional
from zoneinfo import ZoneInfo

# key: (label, low, high, integer, may be left empty)
NUMBERS = {
    "step_goal": ("Objectif de pas", 0, 100_000, True, False),
    "floors_goal": ("Objectif d'étages", 0, 500, True, False),
    "intensity_weekly_goal_min": ("Minutes d'intensité", 0, 3000, True, False),
    "kettlebell_kg": ("Kettlebell", 1, 100, False, True),
    "protein_target_g_per_kg": ("Protéines", 0, 4, False, True),
    "fat_target_g_per_kg": ("Lipides", 0, 3, False, True),
    "hydration_target_ml_per_kg": ("Hydratation", 0, 100, False, True),
    "target_weight_kg": ("Poids cible", 30, 300, False, True),
    "calorie_target_fixed_kcal": ("Objectif calories fixe", 1200, 5000, True, True),
    "weekly_weight_change_kg": ("Rythme visé", -1.5, 1, False, False),
    "session_cap_min": ("Durée maximale", 10, 240, True, False),
    "treadmill_max_incline_pct": ("Pente maximale du tapis", 0, 30, True, False),
    "bmr_manual_kcal": ("Métabolisme de base", 800, 4000, True, True),
    "height_cm": ("Taille", 100, 250, False, True),
    "age_years": ("Âge", 10, 110, True, True),
    "activity_factor": ("Facteur d'activité", 1.1, 1.9, False, False),
}
LEVEL_RANGE = (0, 10)


def _number(raw: str) -> Optional[float]:
    try:
        value = float(raw.replace(",", ".").replace(" ", "").replace(" ", ""))
    except ValueError:
        return None
    return value if value == value and abs(value) != float("inf") else None


def clean(key: str, raw: str) -> tuple[Optional[str], Optional[str]]:
    """``(value to store, None)``, or ``(None, note)`` to keep the old
    value. Keys this module does not know pass through unchanged."""
    raw = (raw or "").strip()
    if key in NUMBERS:
        label, low, high, integer, may_be_empty = NUMBERS[key]
        if not raw:
            return ("", None) if may_be_empty else (None, f"{label} : vide, ancienne valeur gardée.")
        value = _number(raw)
        if value is None or not low <= value <= high:
            return None, (f"{label} : « {raw} » refusé (entre {low:g} et {high:g}), "
                          "ancienne valeur gardée.")
        return (str(round(value)) if integer else f"{value:g}"), None
    if key == "timezone":
        try:
            ZoneInfo(raw)
        except (ValueError, KeyError, OSError):
            return None, f"Fuseau horaire « {raw} » inconnu (ex. Europe/Paris), ancien gardé."
        return raw, None
    if key == "language":
        if raw.lower()[:2] in ("fr", "en"):
            return raw.lower()[:2], None
        return None, f"Langue « {raw} » inconnue (fr ou en), ancienne gardée."
    if key == "sex":
        first = raw.upper()[:1]
        if not raw:
            return "", None
        if first in ("M", "H"):
            return "M", None
        if first == "F":
            return "F", None
        return None, f"Sexe « {raw} » non reconnu (M ou F), ancien gardé."
    if key == "sick_until":
        if not raw:
            return "", None
        try:
            return dt.date.fromisoformat(raw).isoformat(), None
        except ValueError:
            return None, f"Date de fin de maladie « {raw} » illisible (AAAA-MM-JJ), ancienne gardée."
    if key == "nutritrace_url":
        if not raw:
            return "", None
        if any(c.isspace() for c in raw) or not (raw.startswith("http://") or raw.startswith("https://")):
            return None, f"URL NutriTrace « {raw} » invalide (http:// ou https:// attendu), ancienne gardée."
        return raw.rstrip("/"), None
    if key == "periodization_phase":
        val = raw.lower()
        if val in ("cut", "recomp", "bulk", "deload", "maint"):
            return val, None
        return None, f"Phase « {raw} » inconnue, ancienne gardée."
    if key == "tz_shift_preset":
        val = raw.lower()
        if val in ("home", "east3", "west6"):
            return val, None
        return None, f"Préset horaire « {raw} » inconnu, ancien gardé."
    if key == "desk_hours_default":
        v = _number(raw)
        if v is None or not 0 <= v <= 16:
            return None, f"Heures assises « {raw} » invalides (0 à 16 h), ancienne gardée."
        return str(round(v)), None
    if key == "tdee_manual_offset_kcal":
        v = _number(raw)
        if v is None or not -400 <= v <= 400:
            return None, f"Ajustement TDEE « {raw} » refusé (-400 à +400 kcal), ancien gardé."
        return str(round(v)), None
    return raw, None


def level(raw: str) -> Optional[int]:
    """A level typed in Settings, or None when it is not one."""
    value = _number((raw or "").strip())
    if value is None or value != int(value):
        return None
    low, high = LEVEL_RANGE
    return int(value) if low <= value <= high else None


if __name__ == "__main__":
    assert clean("weekly_weight_change_kg", "-0,4") == ("-0.4", None)
    assert clean("weekly_weight_change_kg", " -0.25 ") == ("-0.25", None)
    assert clean("weekly_weight_change_kg", "abc")[0] is None
    assert clean("weekly_weight_change_kg", "-4")[0] is None  # not a safe pace
    assert clean("weekly_weight_change_kg", "")[0] is None  # needed, keep old
    assert clean("weekly_weight_change_kg", "nan")[0] is None
    assert clean("weekly_weight_change_kg", "1e309")[0] is None
    assert clean("target_weight_kg", "") == ("", None)
    assert clean("target_weight_kg", "82,5") == ("82.5", None)
    assert clean("calorie_target_fixed_kcal", "1 850") == ("1850", None)
    assert clean("calorie_target_fixed_kcal", "900")[0] is None
    assert clean("step_goal", "10000.0") == ("10000", None)
    assert clean("timezone", "Europe/Paris") == ("Europe/Paris", None)
    assert clean("timezone", "abc")[0] is None and clean("timezone", "-1")[0] is None
    assert clean("timezone", "../../etc/passwd")[0] is None
    assert clean("sex", "Homme") == ("M", None) and clean("sex", "f") == ("F", None)
    assert clean("sex", "x")[0] is None and clean("sex", "") == ("", None)
    assert clean("language", "FR") == ("fr", None) and clean("language", "de")[0] is None
    assert clean("sick_until", "2026-12-01") == ("2026-12-01", None)
    assert clean("sick_until", "2026-02-30")[0] is None
    assert clean("nutritrace_url", "http://nutritrace:3001/") == ("http://nutritrace:3001", None)
    assert clean("nutritrace_url", "ftp://bad")[0] is None
    assert clean("nutritrace_url", "") == ("", None)
    assert clean("periodization_phase", "RECOMP") == ("recomp", None)
    assert clean("periodization_phase", "nope")[0] is None
    assert clean("tz_shift_preset", "east3") == ("east3", None)
    assert clean("tz_shift_preset", "mars")[0] is None
    assert clean("desk_hours_default", "8") == ("8", None)
    assert clean("desk_hours_default", "25")[0] is None
    assert clean("tdee_manual_offset_kcal", "-60") == ("-60", None)
    assert clean("tdee_manual_offset_kcal", "900")[0] is None
    assert clean("city", " Lyon ") == ("Lyon", None)  # free text passes
    note = clean("weekly_weight_change_kg", "abc")[1]
    assert "Rythme visé" in note and "abc" in note
    assert level("4") == 4 and level("4.0") == 4
    assert level("abc") is None and level("4.5") is None and level("99") is None
    assert level("inf") is None and level("") is None
    print("settings_check.py: all checks passed")
