#!/usr/bin/env python3
"""smart_coach dashboard: FastAPI + Jinja2 + HTMX + Chart.js (CDN).

Six pages -- Home (today), Progress (weight/calorie/protein +
plateau), Trends (steps/RHR/sleep/level history), Sessions (exercise
log), Achievements (Player Level/XP/Coach Score), Settings (goals +
ingestion health) -- behind a login. No build step: Tailwind and
Chart.js load from CDN, HTMX handles the one bit of interactivity
(the Home page's regenerate button).

Multi-user: a signed session cookie carries ``user_id``; every route
scopes its queries to that person's rows only via the modules'
user_id-aware functions. A lightweight ASGI middleware gates every
path except /login and /static behind having a valid session.
"""

import datetime as dt
import hashlib
import hmac
import itertools
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
from urllib.parse import urlencode
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import webauthn
from markupsafe import Markup
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import (
    HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
    ResidentKeyRequirement, UserVerificationRequirement,
)

import achievements
import assistant
import body
import bonus
import coach_brain
import correlations
import custom_moves
import day_actions
import doctor
import done_sessions
import experiments
import joint_prehab
import life_modes
import longevity
import meals
import meds
import mfp_goals
import nutrition_fixes
import missed_sessions
import move_memory
import sent_log
import session_history
import settings_check
import social
import tdee_engine
import weekly_review
import weight_stall
import sleep_analysis
import sleep_feedback
import quick_links
import waist
import watch_sync
import workout_logs
import bodymap
import coach_payload
import db
import desk
import exercise_library
import habits
import llm
import local_coach
import metrics
import muscles
import progress
import progression_choice
import training
import training_load
from ingest import garmin_api, nutritrace_api
from ingest.parse_health_connect import EXERCISE_TYPE_LABELS
from web.icons import SESSION_STYLE, icon, session_badge
from web.move_art import for_variant as move_art

APP_DIR = Path(__file__).parent
app = FastAPI(title="smart_coach")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
ACCENTS = ("teal", "blue", "coral")
ACCENT_META = (
    ("teal", "Émeraude", "--teal-fill"),
    ("blue", "Cobalt", "--brand-blue-fill"),
    ("coral", "Corail", "--coral-fill"),
)


# Every page in the menu: (path, icon, label). Settings > Modules hides
# any but the first and the last (setting "hidden_pages"): out of the
# menu, nothing deleted, the address still opens the page.
NAV = (
    ("/", "sun", "Aujourd'hui"),
    ("/programme", "kettlebell", "Programme"),
    ("/sessions", "calendar", "Journal"),
    ("/muscles", "activity", "Muscles & Charge"),
    ("/repas", "camera", "Repas"),
    ("/progress", "trending-up", "Poids & Bilan"),
    ("/body", "lock", "Corps"),
    ("/sommeil", "moon", "Sommeil"),
    ("/trends", "heart-pulse", "Biométrie"),
    ("/bilan", "bar-chart", "Bilan hebdo"),
    ("/medicaments", "pill", "Médicaments"),
    ("/achievements", "trophy", "Trophées"),
    ("/messages", "mail", "Messages"),
    ("/data", "database", "Données"),
    ("/settings", "sliders", "Réglages"),
)
ALWAYS_SHOWN = ("/", "/settings")

# Five core pillars shown in the Lumen floating dock, plus their grouped sub-tabs.
PILLARS = (
    {
        "id": "today",
        "label": "Aujourd'hui",
        "icon": "sun",
        "default_href": "/",
        "paths": ("/", "/seance"),
        "subtabs": (),
    },
    {
        "id": "sleep",
        "label": "Sommeil",
        "icon": "moon",
        "default_href": "/sommeil",
        "paths": ("/sommeil",),
        "subtabs": (),
    },
    {
        "id": "training",
        "label": "Sport",
        "icon": "dumbbell",
        "default_href": "/programme",
        "paths": ("/programme", "/sessions", "/muscles"),
        "subtabs": (
            ("/programme", "kettlebell", "Programme & Cap"),
            ("/muscles", "activity", "Muscles & Articulations"),
            ("/sessions", "calendar", "Journal"),
        ),
    },
    {
        "id": "nutrition",
        "label": "Repas",
        "icon": "flame",
        "default_href": "/repas",
        "paths": ("/repas", "/progress", "/body"),
        "subtabs": (
            ("/repas", "camera", "Repas"),
            ("/progress", "trending-up", "Métabolisme & Poids"),
            ("/body", "lock", "Corps"),
        ),
    },
    {
        "id": "health",
        "label": "Santé",
        "icon": "heart-pulse",
        "default_href": "/trends",
        "paths": (
            "/trends", "/bilan", "/medicaments", "/rapport-medical",
            "/achievements", "/achievements/history",
        ),
        "subtabs": (
            ("/trends", "activity", "Biométrie & Labo"),
            ("/medicaments", "pill", "Médicaments"),
            ("/bilan", "bar-chart", "Bilan hebdo"),
            ("/achievements", "trophy", "Trophées"),
        ),
    },
)


def hidden_pages(conn, user_id: int) -> set:
    raw = db.get_setting(conn, user_id, "hidden_pages") or ""
    return {p for p in raw.split(",") if p and p not in ALWAYS_SHOWN}


def _top_bar_summary(conn: sqlite3.Connection, user_id: int) -> tuple[dict | None, list[dict]]:
    """Lightweight top-bar readiness badge and recent sent coach messages."""
    try:
        date = today_str(conn, user_id)
        row = conn.execute(
            "SELECT status FROM coach_log WHERE user_id = ? AND local_date = ? "
            "ORDER BY id DESC LIMIT 1",
            (user_id, date),
        ).fetchone()
        rrow = conn.execute(
            "SELECT score FROM garmin_training_readiness WHERE user_id = ? "
            "AND local_date = ? ORDER BY id DESC LIMIT 1",
            (user_id, date),
        ).fetchone()
        readiness = None
        if row or rrow:
            status = row["status"] if row else None
            readiness = {
                "score": rrow["score"] if rrow else None,
                "status": status,
                "label": training.STATUS_LABEL_FR.get(status, "") if status else "",
                "tone": "good" if status == "green" else "warning" if status == "yellow" else "critical" if status == "red" else "muted",
            }
        days = sent_log.history(conn, user_id, 7, date)
        recent = []
        for day in days:
            for msg in day.get("messages", []):
                recent.append({
                    "date": day["date"],
                    "label": msg.get("label") or msg.get("title") or "Message",
                    "time": msg.get("time") or "",
                    "text": msg.get("text") or "",
                })
                if len(recent) >= 6:
                    break
            if len(recent) >= 6:
                break
        return readiness, recent
    except Exception:
        return None, []


def _ui_context(request: Request) -> dict:
    """Per-viewer look, given to every template: the accent colour picked
    in Settings (``<html data-accent>``, see static/theme.css). Pages
    rendered before login get the default; the login page itself reuses
    the last accent the browser saw (base.html caches it locally).
    """
    accent, language, hidden = ACCENTS[0], "fr", set()
    top_readiness, recent_messages = None, []
    top_brain: dict = {}
    recent_captures: list[dict] = []
    user_id = request.session.get("user_id") if "session" in request.scope else None
    if user_id:
        conn = db.connect()
        try:
            accent = db.get_setting(conn, user_id, "accent") or accent
            language = db.get_setting(conn, user_id, "language") or language
            hidden = hidden_pages(conn, user_id)
            top_readiness, recent_messages = _top_bar_summary(conn, user_id)
            try:
                date = today_str(conn, user_id)
                top_brain = coach_brain.compute(conn, user_id, date)
                recent_captures = experiments.recent_captures(conn, user_id, limit=6)
            except Exception:
                top_brain = {}
                recent_captures = []
        finally:
            conn.close()

    path = request.url.path
    visible_pillars = []
    active_pillar = None
    active_subtabs = []
    for p in PILLARS:
        if p["subtabs"]:
            subs = []
            for href, ic, label in p["subtabs"]:
                # /achievements/history inherits visibility of /achievements
                gate = "/achievements" if href == "/achievements/history" else href
                if gate not in hidden:
                    subs.append({"href": href, "icon": ic, "label": label})
            if not subs:
                continue
            item = {
                "id": p["id"],
                "label": p["label"],
                "icon": p["icon"],
                "href": subs[0]["href"],
                "subtabs": subs,
                "active": path in p["paths"],
            }
        else:
            if p["default_href"] not in ALWAYS_SHOWN and p["default_href"] in hidden:
                continue
            subs = []
            item = {
                "id": p["id"],
                "label": p["label"],
                "icon": p["icon"],
                "href": p["default_href"],
                "subtabs": subs,
                "active": path in p["paths"],
            }
        if item["active"]:
            active_pillar = item["id"]
            active_subtabs = subs
        visible_pillars.append(item)

    return {
        "accent": accent if accent in ACCENTS else ACCENTS[0],
        "accents": ACCENT_META,
        "nav": [item for item in NAV if item[0] not in hidden],
        "all_nav": NAV,
        "always_shown": ALWAYS_SHOWN,
        "hidden_pages": hidden,
        "pillars": visible_pillars,
        "active_pillar": active_pillar,
        "active_subtabs": active_subtabs,
        "show_messages": "/messages" not in hidden,
        "show_data": "/data" not in hidden,
        "top_readiness": top_readiness,
        "recent_messages": recent_messages,
        "top_brain": top_brain,
        "recent_captures": recent_captures,
        # The chat panel (base.html -> _assistant.html): its language,
        # whether a local model is configured, and whose conversation
        # the browser keeps.
        "assistant": {
            "enabled": assistant.enabled(),
            "user_id": user_id,
            "lang": language if language in ("fr", "en") else "fr",
            "disabled_text": assistant.text(language, "disabled"),
        },
    }


templates = Jinja2Templates(
    directory=APP_DIR / "templates", context_processors=[_ui_context],
)
# theme.css's address changes with its content, so a browser holding an
# old copy fetches the new one after an update instead of keeping it.
THEME_VERSION = hashlib.sha256(
    (APP_DIR / "static" / "theme.css").read_bytes()).hexdigest()[:10]
templates.env.globals.update(session_style=SESSION_STYLE)
templates.env.globals.update(message_writer_name=llm.writer_name)
templates.env.globals.update(icon=icon, session_badge=session_badge,
                             move_art=move_art, theme_version=THEME_VERSION)

# /quick/: one-tap links from phone notifications, signed (quick_links)
# instead of logged in.
_PUBLIC_PREFIXES = (
    "/login", "/static", "/sw.js", "/signup", "/passkey/login",
    "/quick/", "/api/webhooks/", "/api/quick-capture/",
)


@app.get("/sw.js")
def service_worker() -> Response:
    return Response(
        (APP_DIR / "static" / "sw.js").read_text(),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Gate every path except /login and /static behind a session."""
    if request.url.path.startswith(_PUBLIC_PREFIXES):
        return await call_next(request)
    if not request.session.get("user_id"):
        if request.url.path.startswith(("/assistant/", "/api/")):
            # fetch() would follow a redirect to the login page's HTML.
            return JSONResponse({"error": "login"}, status_code=401)
        return RedirectResponse("/login")
    return await call_next(request)


# Registered AFTER require_login: Starlette middlewares wrap in LIFO
# order (last-added = outermost = runs first), so SessionMiddleware
# must be added after the custom middleware to actually run before it
# -- otherwise require_login sees a scope with no "session" key yet.
# ponytail: if SESSION_SECRET isn't set, sessions won't survive a
# container restart (everyone gets logged out) -- fine for dev, but
# set it explicitly in .env for a real deployment so logins persist.
# COOKIE_SECURE=1 (set it whenever the app is served over HTTPS, e.g.
# behind the compose file's caddy profile) marks the session cookie
# Secure so it is never sent over plain HTTP.
SESSION_SECRET = os.environ.get("SESSION_SECRET") or secrets.token_hex(32)
app.add_middleware(
    SessionMiddleware, secret_key=SESSION_SECRET, same_site="lax",
    https_only=os.environ.get("COOKIE_SECURE") == "1",
)


# The schema is ensured once, at import, instead of on every request:
# init_db() runs 60-odd CREATE TABLE/INDEX statements plus its migration
# probes, and paying that on each page load bought nothing -- the schema
# cannot change between two requests of the same process.
_schema_conn = db.connect()
db.init_db(_schema_conn)
_schema_conn.close()


def get_conn() -> sqlite3.Connection:
    """Open a request-scoped db connection.

    Returns:
        sqlite3.Connection: Ready-to-query connection.
    """
    return db.connect()


def current_user_id(request: Request) -> int:
    """The logged-in user's id (guaranteed present -- require_login
    already redirected anyone without one).
    """
    return request.session["user_id"]


def today_str(conn: sqlite3.Connection, user_id: int) -> str:
    """Today's date in the user's configured local timezone."""
    return dt.datetime.now(metrics.local_tz(conn, user_id)).date().isoformat()


_DAYS_FR = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi",
            "dimanche")
_MONTHS_FR = ("janvier", "février", "mars", "avril", "mai", "juin",
              "juillet", "août", "septembre", "octobre", "novembre",
              "décembre")


def date_label_fr(date: str) -> str:
    """``2026-10-13`` -> ``mardi 13 octobre``."""
    day = dt.date.fromisoformat(date)
    return f"{_DAYS_FR[day.weekday()]} {day.day} {_MONTHS_FR[day.month - 1]}"


def latest_coach_entry(
    conn: sqlite3.Connection, user_id: int, date: str,
) -> sqlite3.Row | None:
    """Today's coach_log row, if the daily cron has already run."""
    return day_actions.coach_entry(conn, user_id, date)


def last_ingest_status(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    """Most recent ingestion row count per table, for the Settings page."""
    rows = conn.execute(
        "SELECT table_name, row_count, MAX(ran_at) AS ran_at "
        "FROM ingest_runs WHERE user_id = ? GROUP BY table_name "
        "ORDER BY table_name", (user_id,),
    ).fetchall()
    return [dict(row) for row in rows]


# --- Auth ---

# Brute-force throttle for the public login form: after
# LOGIN_MAX_FAILURES failed attempts from the same client IP within
# LOGIN_WINDOW_SEC, further attempts are rejected until the window
# slides past. In-memory on purpose.
# ponytail: per-process state -- resets on restart and doesn't share
# across workers. The web service runs a single uvicorn process; move
# this to a db table if that ever changes.
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SEC = 900
_login_failures: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    """Best-effort client IP, proxy-aware.

    Behind the caddy profile the first X-Forwarded-For entry is the
    real client; without a proxy the header is absent and the socket
    peer is authoritative. (A direct attacker could forge the header,
    but then they control the source IP anyway -- per-key throttling
    still holds.)
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _throttled(key: str, now: float) -> bool:
    """True if this key has exhausted its failure budget."""
    attempts = [
        t for t in _login_failures.get(key, ())
        if now - t < LOGIN_WINDOW_SEC
    ]
    _login_failures[key] = attempts
    return len(attempts) >= LOGIN_MAX_FAILURES


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    """Login form. Also redirects home if already logged in."""
    if request.session.get("user_id"):
        return RedirectResponse("/")
    return templates.TemplateResponse(
        request, "login.html", {"error": request.query_params.get("error")},
    )


@app.post("/login")
async def login_submit(request: Request):
    """Verify credentials and start a session (rate-limited)."""
    key = _client_ip(request)
    now = time.monotonic()
    if _throttled(key, now):
        return RedirectResponse(
            "/login?error=Trop+de+tentatives+--+reessayez+dans+15+min",
            status_code=303,
        )
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    conn = get_conn()
    user = db.verify_login(conn, username, password)
    if user is None:
        _login_failures.setdefault(key, []).append(now)
        return RedirectResponse(
            "/login?error=Identifiants+incorrects", status_code=303,
        )
    if not user["approved"]:
        # Valid credentials, pending account: different message, and
        # no failure recorded (they typed the right password).
        return RedirectResponse(
            "/login?error=Compte+en+attente+d'approbation+par+l'admin",
            status_code=303,
        )
    _login_failures.pop(key, None)
    request.session["user_id"] = user["id"]
    request.session["username"] = username
    return RedirectResponse("/", status_code=303)


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request) -> HTMLResponse:
    """Self-signup form: account is created pending admin approval."""
    if request.session.get("user_id"):
        return RedirectResponse("/")
    return templates.TemplateResponse(
        request, "signup.html", {
            "error": request.query_params.get("error"),
            "created": request.query_params.get("created") is not None,
        },
    )


@app.post("/signup")
async def signup_submit(request: Request):
    """Create a pending account (rate-limited like the login form)."""
    key = "signup:" + _client_ip(request)
    now = time.monotonic()
    if _throttled(key, now):
        return RedirectResponse(
            "/signup?error=Trop+de+tentatives+--+reessayez+plus+tard",
            status_code=303,
        )
    _login_failures.setdefault(key, []).append(now)
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    if not (1 <= len(username) <= 40):
        return RedirectResponse(
            "/signup?error=Nom+d'utilisateur+invalide", status_code=303,
        )
    if len(password) < 8:
        return RedirectResponse(
            "/signup?error=Mot+de+passe+trop+court+(8+caracteres+min)",
            status_code=303,
        )
    conn = get_conn()
    try:
        db.create_user(conn, username, password, approved=False)
    except ValueError:
        return RedirectResponse(
            "/signup?error=Nom+d'utilisateur+deja+pris", status_code=303,
        )
    return RedirectResponse("/signup?created=1", status_code=303)


@app.post("/logout")
def logout(request: Request):
    """End the session."""
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --- Passkeys (WebAuthn) ---
# Requires a secure context in the browser (HTTPS, or localhost in
# dev) -- exactly what the compose 'public' profile provides.

def _relying_party(request: Request) -> tuple[str, str]:
    """(rp_id, expected_origin) derived from the request.

    Behind the caddy profile X-Forwarded-Proto is https; direct
    LAN/dev access falls back to the request's own scheme.
    """
    host_header = request.headers.get("host", "localhost")
    rp_id = host_header.split(":")[0]
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return rp_id, f"{proto}://{host_header}"


@app.get("/passkey/register/options")
def passkey_register_options(request: Request) -> Response:
    """WebAuthn creation options for the logged-in user."""
    conn = get_conn()
    user_id = current_user_id(request)
    rp_id, _ = _relying_party(request)
    options = webauthn.generate_registration_options(
        rp_id=rp_id, rp_name="Smart Coach",
        user_id=str(user_id).encode(),
        user_name=request.session.get("username", str(user_id)),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(
                id=base64url_to_bytes(row["credential_id"]),
            )
            for row in db.passkeys_for_user(conn, user_id)
        ],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
    )
    request.session["pk_challenge"] = bytes_to_base64url(options.challenge)
    return Response(
        webauthn.options_to_json(options), media_type="application/json",
    )


@app.post("/passkey/register")
async def passkey_register(request: Request):
    """Verify the authenticator's response and store the credential."""
    conn = get_conn()
    user_id = current_user_id(request)
    challenge = request.session.pop("pk_challenge", None)
    if not challenge:
        return JSONResponse({"error": "challenge expiree"}, status_code=400)
    body = await request.json()
    rp_id, origin = _relying_party(request)
    try:
        verification = webauthn.verify_registration_response(
            credential=body["credential"],
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=rp_id, expected_origin=origin,
        )
    except Exception as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    db.add_passkey(
        conn, user_id, bytes_to_base64url(verification.credential_id),
        verification.credential_public_key, verification.sign_count,
        str(body.get("label", ""))[:60],
    )
    return {"ok": True}


@app.post("/passkey/delete")
async def passkey_delete(request: Request):
    """Remove one of the logged-in user's passkeys."""
    conn = get_conn()
    form = await request.form()
    db.delete_passkey(
        conn, current_user_id(request),
        str(form.get("credential_id", "")),
    )
    return RedirectResponse("/settings", status_code=303)


@app.get("/passkey/login/options")
def passkey_login_options(request: Request) -> Response:
    """WebAuthn request options (discoverable credentials: the
    browser picks the passkey, no username typed)."""
    rp_id, _ = _relying_party(request)
    options = webauthn.generate_authentication_options(
        rp_id=rp_id,
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    request.session["pk_challenge"] = bytes_to_base64url(options.challenge)
    return Response(
        webauthn.options_to_json(options), media_type="application/json",
    )


@app.post("/passkey/login")
async def passkey_login(request: Request):
    """Verify a passkey assertion and start a session."""
    key = "pk:" + _client_ip(request)
    now = time.monotonic()
    if _throttled(key, now):
        return JSONResponse(
            {"error": "Trop de tentatives -- reessayez dans 15 min"},
            status_code=429,
        )
    challenge = request.session.pop("pk_challenge", None)
    if not challenge:
        return JSONResponse({"error": "challenge expiree"}, status_code=400)
    body = await request.json()
    credential = body.get("credential", {})
    conn = get_conn()
    row = db.passkey_by_credential(conn, str(credential.get("id", "")))
    if row is None:
        _login_failures.setdefault(key, []).append(now)
        return JSONResponse({"error": "passkey inconnue"}, status_code=400)
    rp_id, origin = _relying_party(request)
    try:
        verification = webauthn.verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=rp_id, expected_origin=origin,
            credential_public_key=row["public_key"],
            credential_current_sign_count=row["sign_count"],
        )
    except Exception as error:
        _login_failures.setdefault(key, []).append(now)
        return JSONResponse({"error": str(error)}, status_code=400)
    user = db.get_user(conn, row["user_id"])
    db.set_passkey_sign_count(
        conn, row["credential_id"], verification.new_sign_count,
    )
    _login_failures.pop(key, None)
    request.session["user_id"] = row["user_id"]
    request.session["username"] = user["username"]
    return {"ok": True}


# --- Admin: signup approvals ---

@app.post("/admin/users/{user_id}/approve")
def admin_approve(user_id: int, request: Request):
    """Approve a pending signup (admin only)."""
    conn = get_conn()
    if not db.is_admin(conn, current_user_id(request)):
        return RedirectResponse("/", status_code=303)
    db.approve_user(conn, user_id)
    return RedirectResponse("/settings", status_code=303)


@app.post("/admin/users/{user_id}/reject")
def admin_reject(user_id: int, request: Request):
    """Reject (delete) a pending signup (admin only; approved
    accounts are not deletable through this)."""
    conn = get_conn()
    if not db.is_admin(conn, current_user_id(request)):
        return RedirectResponse("/", status_code=303)
    db.reject_user(conn, user_id)
    return RedirectResponse("/settings", status_code=303)


_SYNC_PROC = None


@app.post("/admin/doctor/run")
async def admin_doctor_run(request: Request):
    """Run live doctor checks (including rclone & Calendar reachability) for admins."""
    conn = get_conn()
    if not db.is_admin(conn, current_user_id(request)):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    checks = await run_in_threadpool(doctor.run_all_checks, False)
    return JSONResponse({"ok": True, "checks": checks})


@app.post("/admin/sync")
def admin_sync(request: Request):
    """Trigger a background ingestion pass if none is already running (admin only)."""
    global _SYNC_PROC
    conn = get_conn()
    if not db.is_admin(conn, current_user_id(request)):
        return RedirectResponse("/", status_code=303)
    if _SYNC_PROC is not None and _SYNC_PROC.poll() is None:
        note = "Synchronisation déjà en cours."
    else:
        script = APP_DIR.parent / "run_ingest.py"
        _SYNC_PROC = subprocess.Popen(
            [sys.executable, str(script)],
            cwd=str(APP_DIR.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        note = "Synchronisation démarrée en arrière-plan."
    return RedirectResponse(
        "/settings?" + urlencode({"saved": 1, "note": note}) + "#security",
        status_code=303,
    )


# --- Home ---

def _week_strip(conn, user_id: int, date: str, today_entry, today_tier) -> list[dict]:
    """Monday to Sunday of this week, one chip per day: what was done,
    missed or rested, today, and what is planned next.

    ``state``: done, other (something else than the plan), missed,
    rest, recovery, today, planned, unknown (no morning run that day).
    """
    monday = dt.date.fromisoformat(date) - dt.timedelta(
        days=dt.date.fromisoformat(date).weekday())
    days = []
    for k in range(7):
        day = (monday + dt.timedelta(days=k)).isoformat()
        kind, label, state, actions = None, "Repos", "rest", []
        if day < date:
            log = conn.execute(
                "SELECT session_type, tier FROM coach_log WHERE user_id = ? AND "
                "local_date = ? ORDER BY id DESC LIMIT 1", (user_id, day)).fetchone()
            known = done_sessions.done_on(conn, user_id, day)
            done_type = known["session_type"] if known else None
            planned = log["session_type"] if log else None
            tier = (log["tier"] if log else None) or "train"
            if done_type in training.SESSION_LABEL_FR:
                kind, state = done_type, "done"
                label = training.SESSION_LABEL_FR[done_type]
            elif known and known["source"] == "activity" and planned and tier == "train":
                kind, state = planned, "done"
                label = training.SESSION_LABEL_FR.get(planned, planned)
            elif done_type == done_sessions.OTHER:
                kind, state = None, "other"
                label = (known.get("activity") or "autre activité").capitalize()
            elif log is None:
                template = missed_sessions.day_template(conn, user_id, day)
                if template.get("session_type"):
                    kind, state = template["session_type"], "unknown"
                    label = training.SESSION_LABEL_FR.get(kind, kind)
            elif tier == "rest" or not planned:
                kind, state = "rest", "rest"
            elif tier == "recovery":
                kind, state, label = "recovery", "recovery", "Marche"
            else:
                kind, state = planned, "missed"
                label = training.SESSION_LABEL_FR.get(planned, planned)
                # Said "done" after all; "not done" only when unsaid.
                actions = ["nowatch"] + ([] if known else ["none"])
        elif day == date:
            state = "today"
            if today_tier == "rest":
                kind = "rest"
            elif today_tier == "recovery":
                kind, label = "recovery", "Marche"
            elif today_entry and today_entry["session_type"]:
                kind = today_entry["session_type"]
                label = training.SESSION_LABEL_FR.get(kind, kind)
                known = done_sessions.done_on(conn, user_id, day)
                if known and known["session_type"] in training.SESSION_LABEL_FR:
                    state = "done"
                elif not known or known["session_type"] is None:
                    actions = ["nowatch", "none"] + (
                        ["tomorrow"] if missed_sessions.can_postpone(conn, user_id, day)
                        else [])
            else:
                template = missed_sessions.day_template(conn, user_id, day)
                kind = template.get("session_type") or "rest"
                label = training.SESSION_LABEL_FR.get(kind, "Repos")
        else:
            template = missed_sessions.day_template(conn, user_id, day)
            if template.get("session_type"):
                kind, state = template["session_type"], "planned"
                label = training.SESSION_LABEL_FR.get(kind, kind)
        ic, colour = SESSION_STYLE.get(kind or "", ("target", "accent"))
        days.append({
            "date": day, "letter": "LMMJVSD"[k], "num": int(day[8:10]),
            "name": _DAYS_FR[k], "label": label, "state": state,
            "icon": ic, "colour": colour, "actions": actions,
            "today": day == date,
        })
    return days


def _greeting(conn, user_id: int) -> str:
    hour = dt.datetime.now(metrics.local_tz(conn, user_id)).hour
    return "Bonsoir" if hour >= 18 or hour < 4 else "Bonjour"


def _day_word(day: Optional[str], today: str) -> Optional[str]:
    """``aujourd'hui`` / ``hier`` / ``lundi`` / ``le 03/11``."""
    if not day:
        return None
    gap = (dt.date.fromisoformat(today) - dt.date.fromisoformat(day)).days
    if gap <= 0:
        return "aujourd'hui"
    if gap == 1:
        return "hier"
    if gap < 7:
        return ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi",
                "dimanche"][dt.date.fromisoformat(day).weekday()]
    return f"le {day[8:10]}/{day[5:7]}"


# The "Données du jour" tiles: what each number is, and its last week.
# better: +1 when higher is better, -1 when lower is; compare: whether
# today's value is a whole day already (a night's reading) -- steps or
# water at 10:00 against yesterday's full day would always look bad.
TILE_INFO = {
    "steps_today": ("Pas comptés par la montre aujourd'hui.", 1, False),
    "resting_hr": ("Fréquence cardiaque au repos, mesurée pendant la nuit. "
                   "Plus basse = mieux récupéré ; une hausse de 5 bpm et plus "
                   "annonce souvent fatigue ou maladie.", -1, True),
    "sleep_score": ("Score de sommeil de la montre (durée, profondeur, réveils).",
                    1, True),
    "hydration_ml_today": ("Eau notée aujourd'hui (Health Connect).", 1, False),
    "training_readiness_score": ("Disponibilité à l'effort selon Garmin : "
                                 "sommeil, VFC, charge récente.", 1, True),
    "hrv_last_night_avg": ("Variabilité cardiaque de la nuit. Plus haute = "
                           "système nerveux reposé ; compare-la à toi-même, "
                           "pas aux autres.", 1, True),
    "body_battery_charged": ("Énergie rechargée cette nuit / dépensée "
                             "aujourd'hui (Body Battery).", 1, True),
    "stress_avg_level": ("Stress moyen de la journée selon la VFC "
                         "(0-25 repos, 26-50 bas, 51-75 moyen, 76+ élevé).",
                         -1, False),
}


_SVG_UID = itertools.count(1)


def _catmull_rom(pts: list[tuple[float, float]]) -> str:
    """Smooth Catmull-Rom cubic Bezier SVG path through ``pts``."""
    d = f"M {pts[0][0]:.1f} {pts[0][1]:.1f}"
    n = len(pts)
    for i in range(n - 1):
        p0 = pts[max(0, i - 1)]
        p1 = pts[i]
        p2 = pts[i + 1]
        p3 = pts[min(n - 1, i + 2)]
        cp1x = p1[0] + (p2[0] - p0[0]) / 6
        cp1y = p1[1] + (p2[1] - p0[1]) / 6
        cp2x = p2[0] - (p3[0] - p1[0]) / 6
        cp2y = p2[1] - (p3[1] - p1[1]) / 6
        d += f" C {cp1x:.1f} {cp1y:.1f}, {cp2x:.1f} {cp2y:.1f}, {p2[0]:.1f} {p2[1]:.1f}"
    return d


def _spark_pts(values: list) -> list[tuple[float, float]] | None:
    """Normalized ``(x, y)`` coordinates (100 x 28 box) skipping gaps."""
    known = [(i, float(v)) for i, v in enumerate(values)
             if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(known) < 2 or len(values) < 2:
        return None
    low = min(v for _, v in known)
    high = max(v for _, v in known)
    span = (high - low) or 1.0
    step = 100.0 / (len(values) - 1)
    return [(i * step, 24.0 - 20.0 * (v - low) / span) for i, v in known]


def _spark(values: list) -> Optional[str]:
    """Polyline string kept for truthy presence check in templates."""
    pts = _spark_pts(values)
    if not pts:
        return None
    return " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)


def sparkline(values: list) -> Markup:
    """Smooth Catmull-Rom area sparkline (oldest first) coloured by
    ``--metric-color``; empty with fewer than two known points."""
    pts = _spark_pts(list(values))
    if not pts:
        return Markup("")
    gid = f"sp{next(_SVG_UID)}"
    line_d = _catmull_rom(pts)
    x0, x_last = pts[0][0], pts[-1][0]
    y_last = pts[-1][1]
    area_d = f"{line_d} L {x_last:.1f} 28 L {x0:.1f} 28 Z"
    return Markup(
        '<svg class="spark" viewBox="0 0 100 28" preserveAspectRatio="none" aria-hidden="true">'
        f'<defs><linearGradient id="{gid}" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="var(--metric-color, var(--accent))" stop-opacity="0.28"/>'
        '<stop offset="100%" stop-color="var(--metric-color, var(--accent))" stop-opacity="0"/>'
        '</linearGradient></defs>'
        f'<path d="{area_d}" fill="url(#{gid})"/>'
        f'<path class="line" d="{line_d}"/>'
        f'<circle class="dot" cx="{x_last:.1f}" cy="{y_last:.1f}" r="2.6" vector-effect="non-scaling-stroke"/>'
        '</svg>'
    )


def dial_svg(
    pct: float,
    value_str,
    label_str: str = "",
    color_var: str = "--accent",
    size: int = 118,
    arc_id: str = "",
    value_id: str = "",
    unit_id: str = "",
) -> Markup:
    """60-tick precision radial watch dial (V2 flagship widget)."""
    clamped = max(0.0, min(100.0, float(pct or 0)))
    sz = int(size)
    cx = cy = sz / 2.0
    r = max(12.0, sz / 2.0 - 13.0)
    tick_r1 = r + 6.5
    tick_r2 = r + 10.5
    circ = 2.0 * math.pi * r
    offset = circ * (1.0 - clamped / 100.0)
    did = f"dl{next(_SVG_UID)}"
    ticks = []
    for t in range(60):
        ang = (t / 60.0) * math.tau - math.pi / 2.0
        major = t % 5 == 0
        r_start = tick_r1 - (1.5 if major else 0.0)
        x1 = cx + math.cos(ang) * r_start
        y1 = cy + math.sin(ang) * r_start
        x2 = cx + math.cos(ang) * tick_r2
        y2 = cy + math.sin(ang) * tick_r2
        opacity = "0.55" if major else "0.22"
        width = "1.4" if major else "0.9"
        ticks.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="var(--text-primary)" stroke-opacity="{opacity}" stroke-width="{width}" stroke-linecap="round"/>'
        )
    font_size = "1.85rem" if sz >= 110 else ("1.35rem" if sz >= 80 else "0.95rem")
    stroke_w = "7" if sz >= 80 else "5"
    val_attr = f' id="{value_id}"' if value_id else ""
    unit_attr = f' id="{unit_id}"' if unit_id else ""
    arc_attr = f' id="{arc_id}"' if arc_id else ""
    lbl_html = f'<span class="caption mt-0.5"{unit_attr} style="font-size: 0.62rem;">{label_str}</span>' if (label_str or unit_id) else ""
    return Markup(
        f'<div class="relative inline-flex items-center justify-center shrink-0" style="width:{sz}px;height:{sz}px;">'
        f'<svg width="{sz}" height="{sz}" viewBox="0 0 {sz} {sz}" class="overflow-visible" aria-hidden="true">'
        f'<defs><radialGradient id="{did}" cx="50%" cy="50%" r="50%">'
        f'<stop offset="0%" stop-color="var({color_var})" stop-opacity="0.18"/>'
        f'<stop offset="72%" stop-color="var({color_var})" stop-opacity="0"/>'
        '</radialGradient></defs>'
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r + 4:.1f}" fill="url(#{did})"/>'
        + "".join(ticks)
        + f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="none" stroke="var(--grid)" stroke-width="{stroke_w}"/>'
        f'<circle{arc_attr} class="g-dial-arc" cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="none" stroke="var({color_var})" '
        f'stroke-width="{stroke_w}" stroke-linecap="round" stroke-dasharray="{circ:.1f}" '
        f'stroke-dashoffset="{offset:.1f}" transform="rotate(-90 {cx:.1f} {cy:.1f})"/>'
        '</svg>'
        '<div class="absolute inset-0 flex flex-col items-center justify-center text-center pointer-events-none">'
        f'<span{val_attr} class="num font-bold leading-none" style="font-size:{font_size};color:var(--text-primary);">{value_str}</span>'
        f'{lbl_html}</div></div>'
    )


_MEDAL_PALETTES = {
    "bronze": ("#E5A464", "#945622"),
    "silver": ("#DCE3EC", "#7C8999"),
    "gold": ("#F8CF65", "#B98212"),
    "platinum": ("#C7D9FF", "#7B61E0"),
}


def trophy_icon_name(key: str) -> str:
    """Map any achievement key to a crisp monochrome icon from ``web.icons``."""
    k = key or ""
    if any(w in k for w in ("sleep", "night")):
        return "moon"
    if any(w in k for w in ("hrv", "rhr", "readiness", "resting")):
        return "heart-pulse"
    if any(w in k for w in ("protein", "nutrition", "photo_meal")):
        return "camera"
    if any(w in k for w in ("hydration", "water")):
        return "droplet"
    if any(w in k for w in ("meds_",)):
        return "pill"
    if any(w in k for w in ("steps", "distance", "elevation", "floors", "step_goal")):
        return "footprints"
    if any(w in k for w in ("weight_", "body_fat", "lean", "recomp", "weigh_in", "waist")):
        return "scale"
    if any(w in k for w in ("streak", "calories_burned", "flame")):
        return "flame"
    if any(w in k for w in ("quest_", "rater")):
        return "target"
    if any(w in k for w in ("level_", "_master", "training", "sessions_", "long_session", "epic_session", "early_bird", "night_owl", "weekend")):
        return "dumbbell"
    if "garmin:" in k:
        return "watch"
    if "player_level" in k:
        return "award"
    return "trophy"


def medal_svg(tier: str, icon_name: str = "trophy", won: bool = True, size: int = 56) -> Markup:
    """Brushed metallic medallion enclosing an inline SVG icon (no emoji)."""
    c1, c2 = _MEDAL_PALETTES.get(tier or "silver", _MEDAL_PALETTES["silver"])
    mid = f"md{next(_SVG_UID)}"
    sz = int(size)
    ic_sz = max(12, round(sz * 0.42))
    opacity = "1" if won else "0.45"
    flt = "none" if won else "grayscale(0.85)"
    inner = icon(icon_name if icon_name in ("trophy", "moon", "heart-pulse", "camera", "droplet", "pill", "footprints", "scale", "flame", "target", "dumbbell", "watch", "award", "sparkles", "zap", "check") else "trophy", ic_sz)
    return Markup(
        f'<div class="relative inline-flex items-center justify-center shrink-0" '
        f'style="width:{sz}px;height:{sz}px;opacity:{opacity};filter:{flt};">'
        f'<svg width="{sz}" height="{sz}" viewBox="0 0 64 64" aria-hidden="true">'
        f'<defs><linearGradient id="{mid}" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{c1}"/><stop offset="100%" stop-color="{c2}"/>'
        '</linearGradient></defs>'
        f'<circle cx="32" cy="32" r="29" fill="url(#{mid})"/>'
        '<circle cx="32" cy="32" r="24" fill="var(--surface-1-solid)" opacity="0.24"/>'
        '<circle cx="32" cy="32" r="21" fill="none" stroke="rgba(255,255,255,0.45)" stroke-width="1.5"/>'
        '</svg>'
        f'<span class="absolute inset-0 flex items-center justify-center" style="color:#FFFFFF;">{inner}</span>'
        '</div>'
    )


templates.env.globals.update(
    sparkline=sparkline,
    dial_svg=dial_svg,
    medal_svg=medal_svg,
    trophy_icon_name=trophy_icon_name,
)


def _tile_week(conn, user_id: int, date: str, today: dict) -> dict:
    """Per tile key: ``info``, ``spark`` (7 days, today last), ``avg``
    (the 6 days before) and, for night readings, ``delta`` and ``good``."""
    day = dt.date.fromisoformat(date)
    days = [metrics.daily_wellness(conn, user_id, (day - dt.timedelta(days=n)).isoformat())
            for n in range(6, 0, -1)] + [today]
    out = {}
    for key, (info, better, compare) in TILE_INFO.items():
        series = [w.get(key) for w in days]
        series = [float(v) if isinstance(v, (int, float)) else None for v in series]
        before = [v for v in series[:-1] if v is not None]
        avg = sum(before) / len(before) if before else None
        tile = {"info": info, "spark": _spark(series), "series": series, "avg": avg}
        now = series[-1]
        if compare and now is not None and avg is not None:
            delta = now - avg
            tile["delta"] = delta
            tile["good"] = (delta * better) >= 0
        out[key] = tile
    return out


def _freshness(ran_at: Optional[str], tz) -> dict:
    """One ingestion source's last run, ready to display.

    Ingestion stopping in silence is this project's worst failure mode:
    the dashboard keeps showing yesterday's numbers as if they were
    today's. Flagged past 30 h -- ingestion runs daily, so beyond that a
    run was missed.

    Parameters:
        ran_at (str | None): Last run, ISO UTC, or None if never.
        tz (ZoneInfo): The user's timezone.

    Returns:
        dict: ``{"when": str | None, "stale": bool}``.
    """
    if not ran_at:
        return {"when": None, "stale": True}
    when = dt.datetime.fromisoformat(ran_at)
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    age_h = (dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 3600
    return {
        "when": when.astimezone(tz).strftime("%d/%m à %H:%M"),
        "stale": age_h > 30,
    }


ROUND_REST_SEC = 60   # between two tours, in the guided session


def session_steps(values: dict, title: str, equipment: Optional[dict] = None) -> list[dict]:
    """The guided session's steps, in order: ``{kind: move|rest, name,
    cue, art, amount, unit (s|reps), seconds}``. A walk or the
    treadmill is one timed step; a circuit is every move of every tour,
    with the rest between moves and between tours, then the moves done
    once at the end."""
    if not values:
        return []
    if "speed_kmh" in values or not values.get("variants"):
        minutes = values.get("duration_min") or 30
        if values.get("outdoor"):
            title = "Marche rapide dehors"
        detail = ", ".join(x for x in (
            f"{values['speed_kmh']:g} km/h".replace(".", ",") if values.get("speed_kmh") else "",
            f"inclinaison {values['incline_pct']} %" if values.get("incline_pct") else "") if x)
        return [{"kind": "move", "name": title, "cue": detail, "art": None,
                 "amount": minutes * 60, "unit": "s", "seconds": minutes * 60}]
    variants = values["variants"]
    slots = [k for k in values if k in variants]
    rounds = values.get("rounds") or 1
    rest = values.get("rest_sec") or 0
    steps = []
    for r in range(rounds):
        for i, slot in enumerate(slots):
            v = variants[slot]
            timed = slot.endswith("_sec")
            alts = ([{"name": a["name"], "cue": a["cue"], "art": a["key"]}
                     for a in exercise_library.alternatives(slot, equipment)
                     if a["key"] != v.get("key")]
                    if slot in exercise_library.LADDERS else [])
            steps.append({"kind": "move", "name": v.get("name", slot), "cue": v.get("cue", ""),
                          "art": v.get("key"), "amount": values[slot],
                          "unit": "s" if timed else "reps",
                          "seconds": values[slot] if timed else None,
                          "round": r + 1, "rounds": rounds, "slot": slot, "alts": alts,
                          "sides": bool(timed and v.get("sides"))})
            if rest and i < len(slots) - 1:
                steps.append({"kind": "rest", "name": "Repos", "seconds": rest})
        if r < rounds - 1:
            steps.append({"kind": "rest", "name": f"Fin du tour {r + 1} : repos",
                          "seconds": ROUND_REST_SEC})
    for f in values.get("finisher") or []:
        timed = f.get("unit") == "sec"
        steps.append({"kind": "move", "name": f["name"], "cue": f.get("cue", ""),
                      "art": f.get("key"), "amount": f["amount"],
                      "unit": "s" if timed else "reps",
                      "seconds": f["amount"] if timed else None, "finisher": True})
    return steps


@app.get("/seance", response_class=HTMLResponse)
def guided_session(request: Request) -> HTMLResponse:
    """Today's session, step by step in the browser: for a day without
    the watch. The "anyway" session when one was asked for."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    entry = latest_coach_entry(conn, user_id, date)
    anyway = day_actions.anyway_for(conn, user_id, date)
    session_type, title, values, level = None, "Séance du jour", None, None
    if anyway:
        session_type, level = anyway["session_type"], anyway["level"]
        values = training.user_session_values(conn, user_id, session_type, level, date)
    elif entry and (entry["session_type"] or entry["tier"]):
        plan = training.plan_from_log(
            conn, user_id, date, missed_sessions.day_template(conn, user_id, date), entry)
        values = plan["values"]
        if plan["tier"] == training.TIER_TRAIN:
            session_type, level = entry["session_type"], entry["level"]
        elif plan["tier"] == "recovery":
            title = "Marche de récupération"
    if session_type:
        title = training.SESSION_LABEL_FR.get(session_type, title)
    equipment = exercise_library.equipment_for(conn, user_id, date)
    steps = session_steps(values or {}, title, equipment)
    move_keys = [s.get("art") or s.get("slot") for s in steps if s.get("kind") == "move" and (s.get("art") or s.get("slot"))]
    last_loads = workout_logs.last_loads(conn, user_id, move_keys)
    known = done_sessions.done_on(conn, user_id, date)
    return templates.TemplateResponse(
        request, "seance.html", {
            "title": title, "level": level, "session_type": session_type,
            "steps": steps, "date": date,
            "minutes": (values or {}).get("duration_min"),
            "already_done": bool(known and known["session_type"] in training.SESSION_LABEL_FR),
            "last_loads": last_loads,
            "fb_moves": _feedback_moves(values or {}) if session_type else [],
            "default_weight_kg": equipment.get("kettlebell_kg"),
            "active_injuries": life_modes.active_injuries(conn, user_id, date),
            "active_travel": life_modes.active_travel(conn, user_id, date),
            "arts": {art: move_art(art, 150, name) for art, name in
                     [(s["art"], s["name"]) for s in steps if s.get("art")]
                     + [(a["art"], a["name"]) for s in steps for a in s.get("alts", [])]},
        },
    )


@app.post("/seance/done")
async def guided_session_done(request: Request):
    """End of guided session: record done status, optional RPE, and optional load logs (form or JSON)."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    is_json = "application/json" in request.headers.get("content-type", "")
    if is_json:
        try:
            payload = await request.json()
        except ValueError:
            payload = {}
        session_type = str(payload.get("session_type") or "")
        rpe = str(payload.get("rpe") or "")
        raw_logs = payload.get("logs") or payload.get("logs_json") or []
        raw_moves = payload.get("moves") or []
        raw_date = payload.get("date")
    else:
        form = await request.form()
        session_type = str(form.get("session_type", ""))
        rpe = str(form.get("rpe", ""))
        raw_logs = form.get("logs_json") or "[]"
        raw_moves = form.get("moves_json") or "[]"
        raw_date = form.get("date")

    # A session finished offline or started before midnight is sent when
    # completed/replayed: keep the page's date within the last two days.
    try:
        done_day = dt.date.fromisoformat(str(raw_date or ""))
        if 0 <= (dt.date.fromisoformat(date) - done_day).days <= 2:
            date = done_day.isoformat()
    except ValueError:
        pass

    try:
        entries = raw_logs if isinstance(raw_logs, list) else json.loads(str(raw_logs or "[]"))
    except ValueError:
        entries = []

    log_res = {"logged": 0, "prs": []}
    if isinstance(entries, list) and entries:
        log_res = workout_logs.log_sets(conn, user_id, date, session_type or None, entries)
    try:
        moves = raw_moves if isinstance(raw_moves, list) else json.loads(str(raw_moves))
    except ValueError:
        moves = []
    if moves and session_type in training.SESSION_LABEL_FR:
        move_memory.record(conn, user_id, date, session_type, moves,
                           entries if isinstance(entries, list) else [], rpe)

    if rpe in ("easy", "right", "hard") and session_type in training.SESSION_LABEL_FR:
        conn.execute(
            "INSERT INTO session_feedback (user_id, local_date, session_type, rating, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, local_date) DO UPDATE SET "
            "rating = excluded.rating, created_at = excluded.created_at",
            (user_id, date, session_type, rpe, dt.datetime.now(dt.timezone.utc).isoformat()),
        )
        conn.commit()

    note = "Bravo, séance terminée !"
    if session_type in training.SESSION_LABEL_FR:
        try:
            done_sessions.declare(conn, user_id, date, session_type, today=date)
            note = f"Bravo : {training.SESSION_LABEL_FR[session_type]} notée faite."
        except ValueError as error:
            note = str(error)
    if log_res["prs"]:
        names = ", ".join(p["move_name"] for p in log_res["prs"][:3])
        note += f" Record personnel battu sur {names} !"

    if is_json:
        return JSONResponse({"ok": True, "note": note, **log_res})
    return RedirectResponse("/?" + urlencode({"note": note}), status_code=303)


def _feedback_moves(values: dict) -> list[dict]:
    """The session's library moves, for the move-by-move answers."""
    return [{"slot": slot, "name": v.get("name", slot), "key": v.get("key")}
            for slot, v in (values.get("variants") or {}).items()
            if slot in exercise_library.LADDERS and slot in values]


def _done_session(conn, user_id: int, date: str) -> tuple[str | None, dict]:
    """A recent day's session as it was done: its type and its values."""
    try:
        age = (dt.date.fromisoformat(today_str(conn, user_id))
               - dt.date.fromisoformat(date)).days
    except ValueError:
        return None, {}
    if not 0 <= age < training.RATEABLE_DAYS:
        return None, {}
    row = next((x for x in training.rateable_sessions(
        conn, user_id, date, days=1) if x["date"] == date), None)
    if row is None:
        return None, {}
    return row["session_type"], training.user_session_values(
        conn, user_id, row["session_type"], row["level"] or 0, date)


@app.get("/seance/ressenti", response_class=HTMLResponse)
def session_feeling(request: Request) -> HTMLResponse:
    """How a session done with the watch felt, move by move: the guided
    session's end screen for whoever did not use it."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = request.query_params.get("date") or today_str(conn, user_id)
    kind, values = _done_session(conn, user_id, date)
    if not kind:
        return RedirectResponse("/sessions", status_code=303)
    rated = conn.execute(
        "SELECT rating FROM session_feedback WHERE user_id = ? AND local_date = ?",
        (user_id, date)).fetchone()
    return templates.TemplateResponse(request, "ressenti.html", {
        "date": date, "title": training.SESSION_LABEL_FR[kind],
        "rating": rated["rating"] if rated else "right",
        "fb_moves": _feedback_moves(values)})


@app.post("/seance/ressenti")
async def session_feeling_save(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    date = str(form.get("date", ""))
    kind, values = _done_session(conn, user_id, date)
    if not kind:
        return RedirectResponse("/sessions", status_code=303)
    rating = str(form.get("rating", ""))
    if rating in ("easy", "right", "hard"):
        conn.execute(
            "INSERT INTO session_feedback (user_id, local_date, session_type, "
            "rating, created_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, "
            "local_date) DO UPDATE SET rating = excluded.rating, created_at = "
            "excluded.created_at",
            (user_id, date, kind, rating, dt.datetime.now(dt.timezone.utc).isoformat()))
        conn.commit()
    move_memory.record(conn, user_id, date, kind, [
        {"slot": m["slot"], "planned": m["key"],
         "verdict": str(form.get(f"v:{m['slot']}", "")),
         "avoid": form.get(f"avoid:{m['slot']}") == "1"}
        for m in _feedback_moves(values)], [], rating)
    return RedirectResponse("/?" + urlencode(
        {"note": "Noté : la prochaine séance en tient compte, exercice par exercice."}),
        status_code=303)


@app.post("/programme/forget")
async def programme_forget(request: Request):
    """Take back what was learned of a move (move_memory.forget)."""
    form = await request.form()
    move_memory.forget(
        get_conn(), current_user_id(request), str(form.get("move_key", "")),
        str(form.get("session_type", "")), str(form.get("slot", "")))
    return RedirectResponse("/programme?saved=1", status_code=303)


@app.post("/today/short")
async def today_short(request: Request):
    """Tonight's session in about fifteen minutes, or back to the full
    one; the watch and the calendar follow."""
    conn = get_conn()
    user_id = current_user_id(request)
    username = request.session["username"]
    date = today_str(conn, user_id)
    conn.close()
    form = await request.form()
    on = form.get("on") == "1"

    def _run():
        worker_conn = db.connect()
        try:
            wanted = day_actions.target(worker_conn, user_id, date)
            if not wanted or wanted["tier"] != training.TIER_TRAIN or not wanted["kind"]:
                return None
            habits.set_short(worker_conn, user_id, date, on)
            return day_actions.push_today(worker_conn, user_id, username, date)
        finally:
            worker_conn.close()

    pushed = await run_in_threadpool(_run)
    if pushed is None:
        return RedirectResponse("/", status_code=303)
    said = "Version courte ce soir." if on else "Séance complète ce soir."
    return RedirectResponse("/?" + urlencode(
        {"pushed": f"{said} {day_actions.push_summary(pushed)}".strip()}), status_code=303)


@app.post("/habits/{choice}")
async def habit_answer(choice: str, request: Request, background: BackgroundTasks):
    """The day that keeps being skipped: moved for good, or kept."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    try:
        source = int(str(form.get("from", "")))
        target = int(str(form.get("to") or -1))
    except ValueError:
        return RedirectResponse("/", status_code=303)
    note = None
    if choice == "move" and habits.move_day(conn, user_id, source, target):
        note = (f"Séance du {habits.DAYS_FR[source]} déplacée au "
                f"{habits.DAYS_FR[target]}, chaque semaine.")
        replanned = _schedule_replan(conn, user_id, background)
        note += f" {replanned}" if replanned else ""
    elif choice == "keep":
        habits.keep(conn, user_id, source, today_str(conn, user_id))
        note = "Noté : je garde ce jour et je n'en reparle pas avant 4 semaines."
    return RedirectResponse("/" + ("?" + urlencode({"note": note}) if note else ""),
                            status_code=303)


@app.post("/water/add")
async def add_water_quick(request: Request):
    """1-tap water logging from Today dashboard."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    wants_json = (
        "application/json" in request.headers.get("accept", "")
        or "application/json" in request.headers.get("content-type", "")
    )
    if "application/json" in request.headers.get("content-type", ""):
        try:
            body_data = await request.json()
        except ValueError:
            body_data = {}
        ml_raw = body_data.get("ml", 250)
    else:
        form = await request.form()
        ml_raw = form.get("ml", 250)
    try:
        res = meals.add_water(conn, user_id, date, int(ml_raw))
    except (ValueError, TypeError) as error:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return RedirectResponse("/?" + urlencode({"note": str(error)}), status_code=303)
    if wants_json:
        return JSONResponse({"ok": True, **res})
    return RedirectResponse("/?" + urlencode({"note": f"+{res['added_ml']} ml ajoutés."}), status_code=303)


@app.post("/tags/toggle")
async def toggle_day_tag(request: Request):
    """1-tap daily context tag toggle from Today dashboard."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    is_json = "application/json" in request.headers.get("content-type", "")
    if is_json:
        try:
            payload = await request.json()
        except ValueError:
            payload = {}
        tag = str(payload.get("tag") or "")
        target_date = str(payload.get("date") or date)
    else:
        form = await request.form()
        tag = str(form.get("tag") or "")
        target_date = str(form.get("date") or date)
    try:
        active = life_modes.toggle_tag(conn, user_id, target_date, tag)
    except ValueError as error:
        if is_json or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return RedirectResponse("/", status_code=303)
    if is_json or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": True, "tag": tag, "active": active})
    return RedirectResponse("/", status_code=303)


_HOME_CARDS = ("todo", "session", "biometrics", "tags", "bottom")


@app.post("/home/layout")
async def save_home_layout(request: Request):
    """Save personalized Today card order and collapsed/hidden cards."""
    conn = get_conn()
    user_id = current_user_id(request)
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    raw_order = [k for k in (payload.get("order") or []) if k in _HOME_CARDS]
    for k in _HOME_CARDS:
        if k not in raw_order:
            raw_order.append(k)
    hidden = [k for k in (payload.get("hidden") or []) if k in _HOME_CARDS]
    clean = {"order": raw_order, "hidden": list(dict.fromkeys(hidden))}
    db.set_setting(conn, user_id, "home_layout", json.dumps(clean))
    return JSONResponse({"ok": True, **clean})


def _muscle_map_context(conn: sqlite3.Connection, user_id: int, date: str) -> dict:
    """Shared per-muscle fatigue, volume, neglect figures and metadata."""
    fatigue = muscles.muscle_fatigue(
        conn, user_id, date, at=dt.datetime.now(dt.timezone.utc),
    )
    gender = bodymap.gender_for(db.get_setting(conn, user_id, "sex"))
    recovery_fig = bodymap.recovery_figure(fatigue, gender)
    last_worked = muscles.last_worked(conn, user_id, date)
    volume_fig = bodymap.volume_figure(fatigue, gender)
    neglect_fig = bodymap.neglect_figure(last_worked, date, gender)
    top_volume = max((i["week_volume"] for i in fatigue["muscles"].values()), default=0) or 1
    tired = [
        {"label": muscles.MUSCLES[m], "state": info["state"],
         "fatigue": info["fatigue"],
         "cause": training.SESSION_LABEL_FR.get(
             info.get("cause", ""), muscles.ACTIVITY_LABEL_FR.get(
                 info.get("cause", ""), (info.get("cause") or "").replace("_", " "))),
         "when": _day_word(info.get("cause_date"), date)}
        for m, info in sorted(
            fatigue["muscles"].items(), key=lambda kv: -kv[1]["fatigue"],
        ) if info["state"] != "ready"
    ]
    muscle_info = {}
    for m, info in fatigue["muscles"].items():
        hours = (muscles.HALF_LIFE_H * math.log2(info["fatigue"] / muscles.RECOVERING_AT)
                 if info["fatigue"] > muscles.RECOVERING_AT else 0)
        muscle_info[m] = {
            "label": muscles.MUSCLES[m], "state": info["state"],
            "pct": min(100, round(100 * info["fatigue"] / 1.5)),
            "cause": training.SESSION_LABEL_FR.get(
                info.get("cause", ""), muscles.ACTIVITY_LABEL_FR.get(
                    info.get("cause", ""), (info.get("cause") or "").replace("_", " "))),
            "when": _day_word(info.get("cause_date"), date),
            "ready_in": (None if not hours else
                         f"{round(hours)} h" if hours < 36 else f"{round(hours / 24)} jours"),
            "worked": info["week_volume"] > 0,
            "volume_pct": round(100 * info["week_volume"] / top_volume),
            "last": _day_word(last_worked.get(m), date),
            "gap": ((dt.date.fromisoformat(date)
                     - dt.date.fromisoformat(last_worked[m])).days
                    if last_worked.get(m) else None),
        }
    return {
        "fatigue": fatigue,
        "recovery_fig": recovery_fig,
        "volume_fig": volume_fig,
        "neglect_fig": neglect_fig,
        "tired": tired,
        "muscle_info": muscle_info,
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    """Today: readiness chip, tonight's session, the coaching message."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    # Edits and deletions in NutriTrace send no webhook: read the day again.
    nutritrace_api.sync_today_if_stale(conn, user_id, max_age_sec=30)
    entry = latest_coach_entry(conn, user_id, date)

    day_template = missed_sessions.day_template(conn, user_id, date)
    session_values = None
    description = None
    tier = training.TIER_TRAIN
    tier_reasons: list[str] = []
    if entry and (entry["session_type"] or entry["tier"]):
        # Rebuilt from the log, not recomputed: what the dashboard shows
        # is what the morning run decided (rest, recovery walk or the
        # session), including on a day the level system sat out.
        plan = training.plan_from_log(
            conn, user_id, date, day_template, entry,
        )
        session_values = plan["values"]
        description = plan["description"]
        tier = plan["tier"]
        tier_reasons = plan["tier_reasons"]
    # Per source, not one global date: the two feeds fail independently
    # -- Garmin tokens expire, the phone stops exporting to Drive -- and
    # a single "last sync" line hides whichever one is stuck behind the
    # one that still works.
    sync = conn.execute(
        "SELECT "
        "  MAX(CASE WHEN table_name LIKE 'garmin:%' THEN ran_at END) AS garmin, "
        "  MAX(CASE WHEN table_name LIKE 'nutritrace-%' THEN ran_at END) AS nutritrace, "
        "  MAX(CASE WHEN table_name NOT LIKE 'garmin:%' "
        "            AND table_name NOT LIKE 'nutritrace-%' THEN ran_at END) AS phone "
        "FROM ingest_runs WHERE user_id = ?", (user_id,),
    ).fetchone()
    wellness = metrics.daily_wellness(conn, user_id, date)
    # Why today is green/yellow/red. Same vote functions the decision
    # uses, so the two can never disagree.
    feedback = (
        training.recent_feedback(conn, user_id, entry["session_type"])
        if entry and entry["session_type"] else []
    )
    session_type_today = entry["session_type"] if entry else None
    status_signals = training.explain_status(
        wellness, training.rhr_baseline(conn, user_id, date), feedback,
        training.muscle_votes(conn, user_id, date, session_type_today),
    )
    # Yesterday's unrated session first, today's once it can have
    # happened; every other day is rated from the Sessions page.
    pending_feedback = training.pending_feedback(
        conn, user_id, date,
        dt.datetime.now(metrics.local_tz(conn, user_id)),
    )
    # Ingestion silently stopping is the failure mode that hurts most:
    # the dashboard keeps showing yesterday's numbers as if they were
    # today's. Shown in the user's own timezone, flagged past 30 h --
    # ingest runs daily, so 30 h means a run was missed.
    tz = metrics.local_tz(conn, user_id)
    source_pairs = [("Garmin", "garmin")]
    if nutritrace_api.is_configured(conn, user_id) or sync["nutritrace"]:
        source_pairs.append(("NutriTrace", "nutritrace"))
    source_pairs.append(("Téléphone", "phone"))
    sources = [
        {"label": label, **_freshness(sync[column], tz)}
        for label, column in source_pairs
    ]
    nutrition = metrics.nutrition_for_date(conn, user_id, date)
    targets = progress.macro_targets(conn, user_id, date)
    # Today's budget vs what's logged so far -- rows with no target
    # are omitted rather than shown empty.
    target_rows = [
        {"label": label, "actual": actual or 0, "target": target,
         "unit": unit}
        for label, actual, target, unit in (
            ("Calories", nutrition.get("calories_kcal"),
             targets.get("calorie_target_kcal"), "kcal"),
            ("Protéines", nutrition.get("protein_g"),
             targets.get("protein_target_g"), "g"),
            ("Lipides", nutrition.get("fat_g"),
             targets.get("fat_target_g"), "g"),
            ("Glucides", nutrition.get("carbs_g"),
             targets.get("carb_target_g"), "g"),
            ("Eau", wellness.get("hydration_ml_today"),
             targets.get("hydration_target_ml"), "ml"),
            ("Pas", wellness.get("steps_today"),
             wellness.get("step_goal"), ""),
            ("Étages", wellness.get("floors_climbed_today"),
             int(db.get_setting(conn, user_id, "floors_goal") or 0), ""),
        ) if target
    ]
    # Quests done since the last look earn their XP now, before the
    # level below is read, so the bar already shows them.
    import quests

    xp_granted = quests.award(conn, user_id, date)
    quest_day = quests.for_day(conn, user_id, date)
    coach_score = achievements.score(conn, user_id)
    player_level = achievements.player_level(conn, user_id)
    new_today = [
        {**achievements.ACHIEVEMENTS[row["key"]], "key": row["key"]}
        for row in conn.execute(
            "SELECT key FROM achievements WHERE user_id = ? AND "
            "unlocked_at = ?", (user_id, date),
        ).fetchall()
    ]
    deload_until = (
        training.get_deload_until(conn, user_id, entry["session_type"])
        if entry and entry["session_type"] else None
    )
    in_deload = bool(deload_until and deload_until >= date)
    off_title = day_template["title"]
    mctx = _muscle_map_context(conn, user_id, date)
    fatigue = mctx["fatigue"]
    now_local = dt.datetime.now(tz).replace(tzinfo=None)
    due_meds = [d for d in meds.day(conn, user_id, now_local) if d["status"] == "due"]
    movement = metrics.movement_summary(conn, user_id, date)
    desk_break = desk.break_for_day(
        conn, user_id, date, tier, entry["status"] if entry else None,
    )
    yesterday = (dt.date.fromisoformat(date) - dt.timedelta(days=1)).isoformat()
    y_plan = conn.execute(
        "SELECT session_type, tier FROM coach_log WHERE user_id = ? AND "
        "local_date = ? ORDER BY id DESC LIMIT 1", (user_id, yesterday),
    ).fetchone()
    y_done = done_sessions.done_on(conn, user_id, yesterday)
    y_actual = done_sessions.actual_type(
        conn, user_id, yesterday, y_plan["session_type"] if y_plan else None,
        y_plan["tier"] if y_plan else None,
    )
    y_planned_label = (
        None if not y_plan or not y_plan["session_type"]
        else "repos" if y_plan["tier"] == "rest"
        else "marche de récupération" if y_plan["tier"] == "recovery"
        else training.SESSION_LABEL_FR.get(y_plan["session_type"])
    )
    yesterday_session = {
        "done": training.SESSION_LABEL_FR.get(y_actual) if y_actual else None,
        "planned": y_planned_label,
        "changed": bool(y_actual and y_plan and (
            y_actual != y_plan["session_type"]
            or (y_plan["tier"] or "train") != "train")) or bool(y_actual and not y_plan),
        "recorded": y_done is not None,
        "missing": bool(
            y_plan and y_plan["session_type"]
            and (y_plan["tier"] or "train") == "train" and y_done is None
        ),
    }
    bonus_workouts = bonus.bonus_workouts(conn, user_id, date, tier, fatigue)
    period = {
        "week": metrics.period_stats(conn, user_id, date, 7),
        "month": metrics.period_stats(conn, user_id, date, 30),
    }
    try:
        raw_layout = json.loads(db.get_setting(conn, user_id, "home_layout") or "{}")
    except ValueError:
        raw_layout = {}
    home_layout = {
        "order": [k for k in (raw_layout.get("order") or _HOME_CARDS) if k in _HOME_CARDS]
        or list(_HOME_CARDS),
        "hidden": [k for k in (raw_layout.get("hidden") or []) if k in _HOME_CARDS],
    }
    for k in _HOME_CARDS:
        if k not in home_layout["order"]:
            home_layout["order"].append(k)

    tsb_sim = training_load.simulate_tomorrow_tsb(
        conn, user_id, (session_values or {}).get("duration_min") or 30, today=date,
    )
    brain = coach_brain.compute(conn, user_id, date)
    tdee = tdee_engine.compute_tdee(conn, user_id, date)
    joints = joint_prehab.today_status(conn, user_id, date)
    desk_h = int(brain.get("activity", {}).get("desk_hours") or 8)
    prehab = joint_prehab.build_prehab_routine(joints, desk_h)
    periodization = longevity.periodization_state(conn, user_id, date)

    return templates.TemplateResponse(
        request, "home.html", {
            "date": date, "date_label": date_label_fr(date),
            "entry": entry, "values": session_values,
            "off_title": off_title, "tier": tier,
            "movement": movement, "desk_break": desk_break,
            "period": period, "bonus_workouts": bonus_workouts,
            "steady_sessions": training.STEADY_SESSIONS,
            "heavier_bell": training.heavier_bell_hint(conn, user_id),
            "progress_offer": progression_choice.offer(conn, user_id, date),
            "habit": habits.skipped_day(conn, user_id, date),
            "short_today": habits.is_short(conn, user_id, date),
            "short_min": habits.SHORT_MIN,
            "due_meds": due_meds,
            "yesterday_session": yesterday_session,
            "recovery_fig": mctx["recovery_fig"], "tired": mctx["tired"],
            "muscle_info": mctx["muscle_info"],
            "volume_fig": mctx["volume_fig"], "neglect_fig": mctx["neglect_fig"],
            "level_reason": (
                entry["level_reason"] if entry and "level_reason" in entry.keys()
                else None
            ),
            "tier_reasons": tier_reasons,
            "sick_until": training.sick_until(conn, user_id),
            "sick_today": training.is_self_reported_sick(
                conn, user_id, date,
            ),
            "description": description,
            "session_label_fr": training.SESSION_LABEL_FR,
            "status_label_fr": training.STATUS_LABEL_FR,
            "sync_sources": sources,
            "status_signals": status_signals,
            "pending_feedback": pending_feedback,
            "pending_missed": (
                missed_sessions.evening_question(
                    conn, user_id, pending_feedback["date"], today=date)
                if pending_feedback else None),
            "planning_changed": _planning_changed(conn, user_id),
            "note": request.query_params.get("note"),
            "sleep_felt": sleep_feedback.felt(conn, user_id, date),
            "ask_sleep": db.get_setting(conn, user_id, "ask_sleep") != "0",
            "coach_time": os.environ.get("COACH_TIME", "07:45"),
            "session_label_fr_map": training.SESSION_LABEL_FR,
            "wellness": wellness,
            "tiles": _tile_week(conn, user_id, date, wellness),
            "week_strip": _week_strip(conn, user_id, date, entry, tier),
            "greeting": _greeting(conn, user_id),
            "streak": missed_sessions.streak(conn, user_id, date),
            "target_rows": target_rows,
            "coach_score": coach_score, "player_level": player_level,
            "quest_day": quest_day, "xp_granted": xp_granted,
            "new_achievements_today": new_today, "in_deload": in_deload,
            "cal_note": request.query_params.get("cal_note"),
            "pushed": request.query_params.get("pushed"),
            "anyway_offer": day_actions.anyway_offer(conn, user_id, date),
            "yesterday_date": (dt.date.fromisoformat(date)
                               - dt.timedelta(days=1)).isoformat(),
            "yesterday_food": progress.intake_for_date(
                conn, user_id,
                (dt.date.fromisoformat(date) - dt.timedelta(days=1)).isoformat()),
            "anyway": day_actions.anyway_for(conn, user_id, date),
            "username": request.session.get("username"),
            "tsb_sim": tsb_sim,
            "today_tags": life_modes.tags_for_date(conn, user_id, date),
            "tag_catalog": life_modes.TAG_CATALOG,
            "active_injuries": life_modes.active_injuries(conn, user_id, date),
            "active_travel": life_modes.active_travel(conn, user_id, date),
            "home_layout": home_layout,
            "is_sunday": dt.date.fromisoformat(date).weekday() == 6,
            "targets": targets,
            "brain": brain,
            "tdee": tdee,
            "joints": joints,
            "prehab": prehab,
            "periodization": periodization,
        },
    )



@app.post("/feedback")
async def submit_feedback(request: Request):
    """Record how a session felt: the loop's only human-sourced signal.

    Levels used to move on the morning's readiness alone and never
    learned whether the session that followed was too hard, too easy or
    right. Two identical answers in a row now weigh as much as a low HRV
    (``training._feedback_vote``).
    """
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    rating = str(form.get("rating", ""))
    date = str(form.get("date", ""))
    if rating not in ("easy", "right", "hard") or not date:
        return RedirectResponse(_feedback_return(form), status_code=303)

    session_type = _rated_type(conn, user_id, date)
    # No session that day means nothing to rate -- a crafted form post
    # should not be able to invent one. The type rated is the one
    # actually done when known (done_sessions), else the planned one.
    if session_type:
        conn.execute(
            "INSERT INTO session_feedback (user_id, local_date, "
            "session_type, rating, created_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, local_date) DO UPDATE SET "
            "rating = excluded.rating, created_at = excluded.created_at",
            (user_id, date, session_type, rating,
             dt.datetime.now(dt.timezone.utc).isoformat()),
        )
        conn.commit()
    return RedirectResponse(_feedback_return(form), status_code=303)


def _rated_type(conn: sqlite3.Connection, user_id: int, date: str):
    """The session type a rating for ``date`` belongs to, or None."""
    return day_actions.rated_type(conn, user_id, date)


@app.post("/quick/rate/{user_id}/{date}/{rating}/{signature}")
def quick_rate(user_id: int, date: str, rating: str, signature: str,
               background: BackgroundTasks):
    """A notification button: rate that day's session, no login needed.

    The signature (quick_links) only allows exactly this rating for
    this user and day, for a few days; anything else is refused. Same
    storage as the dashboard's rating (/feedback).
    """
    conn = get_conn()
    if not quick_links.verify(
        conn, user_id, date, rating, signature, today=today_str(conn, user_id),
    ):
        return PlainTextResponse("Lien invalide ou expire.", status_code=403)
    session_type = _rated_type(conn, user_id, date)
    if not session_type:
        return PlainTextResponse("Pas de seance a noter ce jour-la.", status_code=404)
    conn.execute(
        "INSERT INTO session_feedback (user_id, local_date, session_type, "
        "rating, created_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, "
        "local_date) DO UPDATE SET rating = excluded.rating, "
        "session_type = excluded.session_type, created_at = excluded.created_at",
        (user_id, date, session_type, rating,
         dt.datetime.now(dt.timezone.utc).isoformat()),
    )
    conn.commit()
    if rating == "easy":
        # A loaded session: the next notification asks heavier or longer.
        background.add_task(_send_progress_offer, user_id)
    label = {"easy": "trop facile", "right": "au bon niveau", "hard": "trop dure"}[rating]
    return PlainTextResponse(f"Note : {label}. Merci !")


def _send_progress_offer(user_id: int) -> None:
    import run_checkin

    conn = db.connect()
    try:
        progression_choice.send_offer(
            conn, user_id, today_str(conn, user_id),
            run_checkin.public_url(conn, user_id),
            db.get_setting(conn, user_id, "ntfy_topic") or None)
    except Exception as error:  # noqa: BLE001 -- the rating is saved anyway
        print(f"progress offer for user {user_id} failed: {error}")
    finally:
        conn.close()


@app.post("/quick/progress/{user_id}/{date}/{choice}/{signature}")
def quick_progress(user_id: int, date: str, choice: str, signature: str):
    """A notification button: heavier or longer after a session too easy
    (signed link, quick_links, kind "progress")."""
    conn = get_conn()
    today = today_str(conn, user_id)
    if not quick_links.verify(conn, user_id, date, choice, signature,
                              today=today, action="progress"):
        return PlainTextResponse("Lien invalide ou expire.", status_code=403)
    pending = progression_choice.offer(conn, user_id, today)
    note = pending and progression_choice.choose(
        conn, user_id, today, date, pending["type"], choice)
    if not note:
        return PlainTextResponse("Choix deja fait ou plus d'actualite.", status_code=404)
    return PlainTextResponse(note)


@app.post("/progression")
async def progression(request: Request):
    """Today's card: heavier or longer after a session too easy."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    note = progression_choice.choose(
        conn, user_id, today_str(conn, user_id), str(form.get("date", "")),
        str(form.get("type", "")), str(form.get("choice", "")))
    return RedirectResponse(
        "/?" + urlencode({"note": note or "Ce choix n'est plus d'actualité."}),
        status_code=303)


@app.post("/quick/missed/{user_id}/{date}/{choice}/{signature}")
def quick_missed(user_id: int, date: str, choice: str, signature: str):
    """A notification button: tonight's session not done, done without
    the watch, or tomorrow (signed link, quick_links, kind "missed")."""
    conn = get_conn()
    today = today_str(conn, user_id)
    if not quick_links.verify(conn, user_id, date, choice, signature,
                              today=today, action="missed"):
        return PlainTextResponse("Lien invalide ou expire.", status_code=403)
    note = missed_sessions.answer(conn, user_id, date, choice, today=today)
    if not note:
        return PlainTextResponse("Ce choix n'est plus possible.", status_code=409)
    return PlainTextResponse(note)


@app.post("/missed")
async def missed_from_site(request: Request):
    """The same three answers from the Today card."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    today = today_str(conn, user_id)
    try:
        note = missed_sessions.answer(conn, user_id, str(form.get("date", "")),
                                      str(form.get("choice", "")), today=today)
    except ValueError as error:
        note = str(error)
    return RedirectResponse(
        "/?" + urlencode({"note": note or "Ce choix n'est plus possible."}),
        status_code=303)


@app.post("/quick/med/{user_id}/{date}/{value}/{signature}")
def quick_med(user_id: int, date: str, value: str, signature: str):
    """A reminder's "Pris" / "Sauter" button (signed link, quick_links,
    kind "med"): records the dose, which stops its reminders."""
    conn = get_conn()
    if not quick_links.verify(conn, user_id, date, value, signature,
                              today=today_str(conn, user_id), action="med"):
        return PlainTextResponse("Lien invalide ou expire.", status_code=403)
    med_id, hhmm, status = value.split(".")
    slot = f"{hhmm[:2]}:{hhmm[2:]}"
    if not meds.mark(conn, user_id, int(med_id), date, slot, status):
        return PlainTextResponse("Ce rappel n'existe plus.", status_code=404)
    med = meds.get(conn, user_id, int(med_id))
    return PlainTextResponse(
        f"{med['name']} ({slot}) : {'pris' if status == 'taken' else 'saute'}. Merci !")


@app.get("/medicaments", response_class=HTMLResponse)
def meds_page(request: Request) -> HTMLResponse:
    """Medications and supplements: today's doses, the list, the week."""
    conn = get_conn()
    user_id = current_user_id(request)
    now = dt.datetime.now(metrics.local_tz(conn, user_id)).replace(tzinfo=None)
    doses = meds.day(conn, user_id, now)
    # The last 7 days per item, oldest first, one state a day: taken
    # (every dose), skipped (noted, some on purpose), missed (a dose
    # left unnoted), off (nothing planned that day).
    dots: dict = {}
    for k in range(7, 0, -1):
        day = now.date() - dt.timedelta(days=k)
        per_med: dict = {}
        for dose in meds.day(conn, user_id, dt.datetime.combine(day, dt.time(23, 59))):
            per_med.setdefault(dose["med_id"], []).append(dose["status"])
        for med in meds.list_meds(conn, user_id):
            statuses = per_med.get(med["id"])
            state = ("off" if not statuses
                     else "taken" if all(x == "taken" for x in statuses)
                     else "skipped" if all(x in ("taken", "skipped") for x in statuses)
                     else "missed")
            dots.setdefault(med["id"], []).append(
                {"state": state, "day": _DAYS_FR[day.weekday()][:3], "num": day.day})
    planned = [d for days in dots.values() for d in days if d["state"] != "off"]
    return templates.TemplateResponse(
        request, "meds.html", {
            "doses": doses,
            "dots": dots,
            "done_today": sum(d["status"] in ("taken", "skipped") for d in doses),
            "adherence": (round(100 * sum(d["state"] == "taken" for d in planned) / len(planned))
                          if planned else None),
            "meds_streak": achievements._meds_streak(conn, user_id, now.date().isoformat()),
            "items": meds.list_meds(conn, user_id),
            "week": {h["med_id"]: h for h in meds.history(
                conn, user_id, now.date().isoformat(), 7)},
            "today": now.date().isoformat(),
            "days_fr": _DAYS_FR,
            "note": request.query_params.get("note"),
        },
    )


def _meds_redirect(note: str | None = None) -> RedirectResponse:
    return RedirectResponse(
        "/medicaments" + ("?" + urlencode({"note": note}) if note else ""),
        status_code=303)


@app.post("/medicaments/save")
async def meds_save(request: Request):
    """Add an item (no id) or change one."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    days = "".join(str(d) for d in range(7) if form.get(f"day_{d}"))
    fields = {"name": form.get("name"), "dose": form.get("dose"),
              "times": form.get("times"), "weekdays": days or meds.ALL_DAYS,
              "repeat_min": form.get("repeat_min") or 15,
              "notes": form.get("notes")}
    try:
        if form.get("id"):
            meds.update(conn, user_id, int(form["id"]),
                        active=bool(form.get("active")), **fields)
            note = "Modifié."
        else:
            meds.add(conn, user_id, fields.pop("name"), fields.pop("times"), **fields)
            note = "Ajouté : les rappels partent à chaque heure de prise."
    except (ValueError, TypeError) as error:
        note = str(error)
    return _meds_redirect(note)


@app.post("/medicaments/{med_id}/delete")
def meds_delete(med_id: int, request: Request):
    conn = get_conn()
    meds.delete(conn, current_user_id(request), med_id)
    return _meds_redirect("Supprimé.")


@app.post("/medicaments/{med_id}/mark")
async def meds_mark(med_id: int, request: Request):
    """Today's dose taken, skipped, or back to not done."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    date = today_str(conn, user_id)
    slot, status = str(form.get("slot", "")), str(form.get("status", ""))
    back_home = form.get("next") == "home"
    if status == "undo":
        meds.unmark(conn, user_id, med_id, date, slot)
    elif not meds.mark(conn, user_id, med_id, date, slot, status):
        if back_home:
            return RedirectResponse("/?" + urlencode({"note": "Prise inconnue."}), status_code=303)
        return _meds_redirect("Prise inconnue.")
    if back_home:
        return RedirectResponse("/", status_code=303)
    return _meds_redirect()


@app.post("/quick/sleep/{user_id}/{date}/{rating}/{signature}")
def quick_sleep(user_id: int, date: str, rating: str, signature: str):
    """A notification button: how the night was, no login needed (signed
    link, quick_links, kind "sleep")."""
    conn = get_conn()
    if not quick_links.verify(
        conn, user_id, date, rating, signature,
        today=today_str(conn, user_id), action="sleep",
    ):
        return PlainTextResponse("Lien invalide ou expire.", status_code=403)
    sleep_feedback.record(conn, user_id, date, rating)
    return PlainTextResponse(
        f"Nuit notee : {sleep_feedback.LABEL_FR[rating]}. Merci !")


@app.post("/sleep")
async def submit_sleep(request: Request):
    """How last night was, from Today; it wins over the watch's score."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    sleep_feedback.record(conn, user_id, today_str(conn, user_id),
                          str(form.get("rating", "")))
    return RedirectResponse("/#sommeil", status_code=303)


@app.post("/sessions/done")
async def declare_done(request: Request):
    """"J'ai fait : ..." -- the session actually done on a day. A rating
    already given for that day follows the new type (or is dropped when
    nothing countable was done)."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    date, choice = str(form.get("date", "")), str(form.get("session_type", ""))
    try:
        day_actions.declare_done(
            conn, user_id, date, choice, today_str(conn, user_id),
        )
    except ValueError as error:
        return RedirectResponse(
            "/sessions?" + urlencode({"error": str(error)}) + "#notes",
            status_code=303,
        )
    return RedirectResponse("/sessions#notes", status_code=303)


def _feedback_return(form) -> str:
    """Where a rating sends the viewer back: the page it came from, from
    a fixed list -- never a URL taken from the form as is."""
    return "/sessions#notes" if form.get("next") == "sessions" else "/"


@app.post("/regenerate", response_class=HTMLResponse)
def regenerate(request: Request) -> HTMLResponse:
    """Re-run only the LLM phrasing step against today's persisted
    session/status (does not touch levels, calendar, or ntfy -- those
    are the daily cron's job, not a dashboard click's).
    """
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    entry = latest_coach_entry(conn, user_id, date)
    if not entry:
        return templates.TemplateResponse(
            request, "_message.html", {
                "entry": None,
                "error": "Le coach n'a pas encore tourne aujourd'hui.",
            },
        )

    # The same builder as the morning run: a regenerated message is the
    # same message rephrased, not one missing yesterday's activity, the
    # illness watch or what is left to eat.
    import run_coach

    run_coach.rewrite_message(conn, user_id, date)
    entry = latest_coach_entry(conn, user_id, date)
    return templates.TemplateResponse(
        request, "_message.html", {"entry": entry, "error": None},
    )


@app.post("/sick")
async def declare_sick(request: Request):
    """Self-report being ill (or being better), from the Home card.

    The person's word beats any inference from the sensors, so this
    sets ``sick_until`` (see ``training.set_sick``) and the next morning
    run rests accordingly; ``days=0`` clears it.
    """
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    try:
        days = max(0, min(14, int(form.get("days", ""))))
    except (TypeError, ValueError):
        return RedirectResponse("/", status_code=303)
    training.set_sick(conn, user_id, today_str(conn, user_id), days)
    return RedirectResponse("/", status_code=303)


@app.post("/today/anyway")
async def today_anyway(request: Request):
    """Today's "do it anyway": the planned session on the watch despite
    the coach cancelling or lightening it (action=send), or back to the
    coach's call (action=cancel). The coach's decision is left as is."""
    conn = get_conn()
    user_id = current_user_id(request)
    username = request.session.get("username", "")
    date = today_str(conn, user_id)
    conn.close()
    form = await request.form()
    action = form.get("action")

    def _run():
        worker_conn = db.connect()
        try:
            if action == "cancel":
                day_actions.cancel_anyway(worker_conn, user_id, date)
                summary = "Retour au choix du coach."
            else:
                offer = day_actions.send_anyway(worker_conn, user_id, date)
                if offer is None:
                    return "Rien à envoyer en plus aujourd'hui."
                summary = f"{offer['label']} niveau {offer['level']} gardée pour aujourd'hui."
            # Watch AND calendar: the event must not still read "Repos" above a
            # session the person chose to do.
            pushed = day_actions.push_today(worker_conn, user_id, username, date)
            return summary + " " + day_actions.push_summary(pushed)
        finally:
            worker_conn.close()

    done = await run_in_threadpool(_run)
    return RedirectResponse("/?" + urlencode({"pushed": done}), status_code=303)


@app.post("/today/level")
async def edit_today_level(request: Request):
    """Edit tonight's level from the Home card and sync the calendar.

    The ``levels`` row is updated too, so tomorrow's daily +-1 starts
    from the edit. The DB write is committed before the calendar
    push: a gcal failure (missing token, calendar renamed) surfaces
    as a note on the Home page, never as a lost edit or a 500.
    """
    conn = get_conn()
    user_id = current_user_id(request)
    username = request.session["username"]
    date = today_str(conn, user_id)
    conn.close()
    form = await request.form()
    try:
        level = int(form.get("level", ""))
    except (TypeError, ValueError):
        return RedirectResponse(url="/", status_code=303)

    # A rest or recovery day has no level to edit (day_actions.
    # editable_level): the form is not shown for it, and a crafted post
    # gets nothing done.
    def _run():
        worker_conn = db.connect()
        try:
            return day_actions.set_today_level(
                worker_conn, user_id, username, date, level,
            )
        finally:
            worker_conn.close()

    done = await run_in_threadpool(_run)
    if not done:
        return RedirectResponse(url="/", status_code=303)
    params = {"pushed": day_actions.push_summary(
        {"watch": done["watch"], "calendar": done["note"]})}
    if done["note"]:
        params["cal_note"] = done["note"]
    return RedirectResponse(url="/?" + urlencode(params), status_code=303)


# --- Assistant (local model) ---
# The chat runs on the local Ollama (assistant.py): nothing it reads
# leaves the server. Stateless here -- the browser keeps the
# conversation and sends it back -- except the one-answer-per-account
# slot.

def _assistant_language(user_id: int) -> str:
    conn = get_conn()
    try:
        language = db.get_setting(conn, user_id, "language") or "fr"
    finally:
        conn.close()
    return language if language in ("fr", "en") else "fr"


async def _assistant_json(request: Request):
    """The JSON body, or a ready error response (415 / 413 / 400)."""
    if "application/json" not in request.headers.get("content-type", ""):
        # A cross-site form cannot send this content type without a
        # preflight: the chat's writes are not reachable from elsewhere.
        return None, JSONResponse({"error": "json only"}, status_code=415)
    raw = await request.body()
    if len(raw) > assistant.MAX_BODY_BYTES:
        return None, JSONResponse(
            {"error": assistant.text(
                _assistant_language(current_user_id(request)), "too_long")},
            status_code=413)
    try:
        return json.loads(raw or b"{}"), None
    except ValueError:
        return None, JSONResponse({"error": "invalid json"}, status_code=400)


@app.post("/assistant/chat")
async def assistant_chat(request: Request):
    """Ask the coach: streams NDJSON events (assistant.chat_events).

    One line per event -- ``status``, ``tool``, ``card``, ``action``,
    ``delta``, ``error``, ``done``, first a ``job`` with its id, and a
    ``ping`` when the model is silent. The answer runs as a job
    (assistant.start_job): a dropped connection resumes with
    ``GET /assistant/chat/{id}?start=n``; the stop button calls
    ``/assistant/chat/{id}/stop``, which closes the Ollama call.
    """
    user_id = current_user_id(request)
    language = _assistant_language(user_id)
    if not assistant.enabled():
        return JSONResponse({"error": assistant.text(language, "disabled")},
                            status_code=503)
    data, error = await _assistant_json(request)
    if error:
        return error
    try:
        history = assistant.clean_history(data.get("messages"))
    except assistant.TooLong:
        return JSONResponse({"error": assistant.text(language, "too_long")},
                            status_code=413)
    except (ValueError, AttributeError):
        return JSONResponse({"error": "messages"}, status_code=400)
    try:
        assistant.trim(
            assistant.system_prompt(language, request.session.get("username", ""),
                                    dt.date.today().isoformat()),
            history, assistant.TOOLS)
    except assistant.TooLong:
        return JSONResponse({"error": assistant.text(language, "too_long")},
                            status_code=413)
    if not await assistant.take_over(user_id):
        return JSONResponse({"error": assistant.text(language, "busy")},
                            status_code=429)
    username = request.session.get("username", "")
    page = str(data.get("page") or "")[:64] or None
    job = assistant.start_job(
        user_id, assistant.chat_events(user_id, username, history, page=page), data.get("id"))
    return _follow_response(job, 0)


def _follow_response(job, start: int) -> StreamingResponse:
    async def lines():
        async for event in assistant.follow(job, start):
            yield json.dumps(event, ensure_ascii=False) + "\n"

    return StreamingResponse(
        lines(), media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/assistant/chat/{job_id}")
async def assistant_resume(request: Request, job_id: str, start: int = 0):
    """The rest of an answer after a dropped connection: its events from
    index ``start`` (``?start=``), live until it ends. 404 once gone."""
    job = assistant.get_job(current_user_id(request), job_id)
    if job is None:
        return JSONResponse({"error": "gone"}, status_code=404)
    return _follow_response(job, start)


@app.post("/assistant/chat/{job_id}/stop")
async def assistant_stop(request: Request, job_id: str):
    """The stop button: the answer runs on without a reader otherwise."""
    _, error = await _assistant_json(request)
    if error:
        return error
    job = assistant.get_job(current_user_id(request), job_id)
    if job is not None:
        job.stop()
    return JSONResponse({"ok": True})


@app.post("/assistant/undo")
async def assistant_undo(request: Request):
    """The action chip's "Annuler": the same write tool with the value
    it replaced (assistant.WRITERS), for this account only."""
    user_id = current_user_id(request)
    data, error = await _assistant_json(request)
    if error:
        return error
    name, args = data.get("tool"), data.get("args")
    if name not in assistant.WRITERS or not isinstance(args, dict):
        return JSONResponse({"error": "unknown action"}, status_code=400)
    result = await run_in_threadpool(
        assistant.run_tool, user_id, request.session.get("username", ""),
        name, args, undo=True)
    if not result["ok"]:
        return JSONResponse({"ok": False, "error": json.loads(result["result"])},
                            status_code=400)
    return JSONResponse({"ok": True, "label": assistant.action_label(
        name, result["data"], _assistant_language(user_id))})


# --- Progress ---

@app.get("/progress", response_class=HTMLResponse)
def progress_page(request: Request) -> HTMLResponse:
    """Weight/body-comp/calorie/protein trends + plateau callout."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    bundle = progress.weekly_progress(conn, user_id, date)

    start90 = (dt.date.fromisoformat(date) - dt.timedelta(days=90)).isoformat()
    weight_series = conn.execute(
        "SELECT local_date, AVG(kg) AS kg FROM weight WHERE user_id = ? "
        "AND local_date >= ? GROUP BY local_date ORDER BY local_date",
        (user_id, start90),
    ).fetchall()
    calorie_series = progress.daily_calorie_balance(
        conn, user_id, (dt.date.fromisoformat(date) - dt.timedelta(days=1)).isoformat(), 30)
    protein_series = conn.execute(
        "SELECT local_date, SUM(protein_g) AS protein_g FROM nutrition "
        "WHERE user_id = ? AND local_date >= ? GROUP BY local_date "
        "ORDER BY local_date",
        (user_id, (dt.date.fromisoformat(date) - dt.timedelta(days=30)).isoformat()),
    ).fetchall()

    # Every level decision with its reason: a level that moves without
    # a visible "why" is a level people stop trusting.
    level_history = conn.execute(
        "SELECT local_date, session_type, level, tier, level_reason, "
        "tier_reason FROM coach_log WHERE id IN (SELECT MAX(id) FROM "
        "coach_log WHERE user_id = ? GROUP BY local_date) AND "
        "session_type IS NOT NULL ORDER BY local_date DESC LIMIT 21",
        (user_id,),
    ).fetchall()

    # History per session type: what each session asked for, and the
    # latest against about four weeks before.
    history_types = session_history.types_with_history(conn, user_id, date)
    history_type = request.query_params.get("seance")
    if history_type not in history_types:
        history_type = history_types[0] if history_types else None
    history_rows = (
        session_history.history(conn, user_id, history_type, date)
        if history_type else []
    )

    return templates.TemplateResponse(
        request, "progress.html", {
            "bundle": bundle,
            "targets": progress.macro_targets(conn, user_id, date),
            "observed": progress.observed_tdee(conn, user_id, date),
            "tdee": tdee_engine.compute_tdee(conn, user_id, date),
            "periodization": longevity.periodization_state(conn, user_id, date),
            "stall": weight_stall.diagnose(conn, user_id, date),
            "by_method": progress.target_by_method(conn, user_id, date),
            "level_history": level_history,
            "history_types": history_types,
            "history_type": history_type,
            "history_rows": history_rows,
            "history_compare": session_history.compare(history_rows),
            "session_label_fr": training.SESSION_LABEL_FR,
            "weight_labels": [r["local_date"] for r in weight_series],
            "weight_values": [round(r["kg"], 1) for r in weight_series],
            "calorie_labels": [r["date"] for r in calorie_series],
            # The deficit the goal asks for, drawn across the balance.
            "planned_balance": round(
                (settings_check._number(db.get_setting(
                    conn, user_id, "weekly_weight_change_kg") or "0") or 0)
                * progress.KCAL_PER_KG_BODY_MASS / 7),
            "calorie_values": [r["balance_kcal"] for r in calorie_series],
            "protein_labels": [r["local_date"] for r in protein_series],
            "protein_values": [
                round(r["protein_g"], 1) for r in protein_series
            ],
            "target_weight": (
                db.get_setting(conn, user_id, "target_weight_kg") or None
            ),
        },
    )


# --- Trends ---

@app.get("/trends", response_class=HTMLResponse)
def trends(request: Request) -> HTMLResponse:
    """Steps, resting HR vs baseline, sleep score, level progression."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    days = 30
    dates = [
        (dt.date.fromisoformat(date) - dt.timedelta(days=n)).isoformat()
        for n in range(days - 1, -1, -1)
    ]
    steps_by_date = metrics.steps_for_range(conn, user_id, date, days)
    rhr_rows = conn.execute(
        "SELECT local_date, bpm FROM resting_heart_rate WHERE "
        "user_id = ? AND local_date >= ? ORDER BY local_date",
        (user_id, dates[0]),
    ).fetchall()
    rhr_by_date = {r["local_date"]: r["bpm"] for r in rhr_rows}
    baseline = training.rhr_baseline(conn, user_id, date)

    # One pass for the whole window: sleep_for_date() reads every sleep
    # session the account ever recorded, so calling it per day made the
    # chart cost thirty full scans of a table that only grows.
    scores_by_date = metrics.sleep_scores_for_range(conn, user_id, date, days)
    sleep_scores = [scores_by_date.get(d) for d in dates]
    felt_by_date = sleep_feedback.series(conn, user_id, dates[0], dates[-1])

    levels = conn.execute(
        "SELECT local_date, session_type, level FROM coach_log WHERE "
        "user_id = ? AND session_type IS NOT NULL ORDER BY local_date",
        (user_id,),
    ).fetchall()

    # Do the built-in thresholds describe this body? Empty until there is
    # enough history to answer honestly.
    calibration = training.calibration_report(conn, user_id, date)

    load_history = training_load.training_load_history(
        conn, user_id, days=days,
    )
    load_by_date = {r["local_date"]: r for r in load_history}
    latest_load = training_load.latest_training_load(conn, user_id)

    hrv_rows = conn.execute(
        "SELECT local_date, last_night_avg FROM garmin_hrv WHERE "
        "user_id = ? AND local_date >= ? ORDER BY local_date",
        (user_id, dates[0]),
    ).fetchall()
    hrv_by_date = {r["local_date"]: r["last_night_avg"] for r in hrv_rows}
    readiness_rows = conn.execute(
        "SELECT local_date, score FROM garmin_training_readiness WHERE "
        "user_id = ? AND local_date >= ? ORDER BY local_date",
        (user_id, dates[0]),
    ).fetchall()
    readiness_by_date = {r["local_date"]: r["score"] for r in readiness_rows}

    # Water, stress, Body Battery: the dashboard tiles link here too.
    # Water as the dashboard counts it: Garmin's total when it has one.
    def by_date(sql):
        return {r[0]: r[1] for r in conn.execute(sql, (user_id, dates[0]))}

    water = by_date("SELECT local_date, SUM(volume_ml) FROM hydration WHERE "
                    "user_id = ? AND local_date >= ? GROUP BY local_date")
    app_water = by_date("SELECT local_date, SUM(volume_ml) FROM hydration WHERE "
                        "user_id = ? AND local_date >= ? AND uuid LIKE 'smartcoach-water-%' "
                        "GROUP BY local_date")
    water.update({
        d: v + (app_water.get(d) or 0)
        for d, v in by_date(
            "SELECT local_date, volume_ml FROM garmin_hydration WHERE user_id = ? "
            "AND local_date >= ?",
        ).items() if v is not None
    })
    stress = by_date("SELECT local_date, avg_level FROM garmin_stress WHERE "
                     "user_id = ? AND local_date >= ?")
    battery = conn.execute(
        "SELECT local_date, charged, drained FROM garmin_body_battery WHERE "
        "user_id = ? AND local_date >= ?", (user_id, dates[0])).fetchall()
    charged = {r["local_date"]: r["charged"] for r in battery}
    drained = {r["local_date"]: r["drained"] for r in battery}
    corr = correlations.analyze(conn, user_id, date, days=90)

    return templates.TemplateResponse(
        request, "trends.html", {
            "correlations": corr,
            "water_values": [round(water[d] / 1000, 2) if water.get(d) else None
                             for d in dates],
            "water_target": (progress.macro_targets(conn, user_id, date)
                             .get("hydration_target_ml") or 0) / 1000,
            "stress_values": [stress.get(d) for d in dates],
            "charged_values": [charged.get(d) for d in dates],
            "drained_values": [-drained[d] if drained.get(d) is not None else None
                               for d in dates],
            "dates": dates,
            "steps_values": [steps_by_date.get(d) for d in dates],
            "step_goal": int(
                db.get_setting(conn, user_id, "step_goal") or 0
            ),
            "rhr_values": [rhr_by_date.get(d) for d in dates],
            "rhr_baseline": round(baseline, 1) if baseline else None,
            "sleep_values": sleep_scores,
            "sleep_felt": [felt_by_date.get(d) for d in dates],
            "calibration": calibration,
            "level_labels": [r["local_date"] for r in levels],
            "level_series": {
                session_type: [
                    r["level"] if r["session_type"] == session_type
                    else None for r in levels
                ]
                for session_type in training.SESSION_LABEL_FR
            },
            "session_label_fr": training.SESSION_LABEL_FR,
            "ctl_values": [
                round(load_by_date[d]["ctl"], 1) if d in load_by_date
                else None for d in dates
            ],
            "atl_values": [
                round(load_by_date[d]["atl"], 1) if d in load_by_date
                else None for d in dates
            ],
            "tsb_values": [
                round(load_by_date[d]["tsb"], 1) if d in load_by_date
                else None for d in dates
            ],
            "latest_load": latest_load,
            "hrv_values": [hrv_by_date.get(d) for d in dates],
            "readiness_values": [readiness_by_date.get(d) for d in dates],
            "biomarkers": longevity.list_biomarkers(conn, user_id),
            "marker_presets": longevity.MARKER_PRESETS,
            "latest_bp": longevity.latest_blood_pressure(conn, user_id),
            "active_exp": experiments.active_experiment(conn, user_id, date),
            "exp_presets": experiments.PRESETS,
            "playbook": experiments.list_playbook(conn, user_id),
            "brain": coach_brain.compute(conn, user_id, date),
            "recent_captures": experiments.recent_captures(conn, user_id, limit=8),
        },
    )


@app.get("/muscles", response_class=HTMLResponse)
def muscles_page(request: Request) -> HTMLResponse:
    """Consolidated Entraînement › Muscles & Charge view: 3-mode body map,
    CTL/ATL/TSB training load, level curves, effort progression, PRs, and
    per-session history."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    days = 30
    dates = [
        (dt.date.fromisoformat(date) - dt.timedelta(days=n)).isoformat()
        for n in range(days - 1, -1, -1)
    ]
    mctx = _muscle_map_context(conn, user_id, date)
    load_history = training_load.training_load_history(conn, user_id, days=days)
    load_by_date = {r["local_date"]: r for r in load_history}
    latest_load = training_load.latest_training_load(conn, user_id)
    levels = conn.execute(
        "SELECT local_date, session_type, level FROM coach_log WHERE "
        "user_id = ? AND session_type IS NOT NULL ORDER BY local_date",
        (user_id,),
    ).fetchall()
    bundle = progress.weekly_progress(conn, user_id, date)
    level_history = conn.execute(
        "SELECT local_date, session_type, level, tier, level_reason, "
        "tier_reason FROM coach_log WHERE id IN (SELECT MAX(id) FROM "
        "coach_log WHERE user_id = ? GROUP BY local_date) AND "
        "session_type IS NOT NULL ORDER BY local_date DESC LIMIT 21",
        (user_id,),
    ).fetchall()
    history_types = session_history.types_with_history(conn, user_id, date)
    history_type = request.query_params.get("seance")
    if history_type not in history_types:
        history_type = history_types[0] if history_types else None
    history_rows = (
        session_history.history(conn, user_id, history_type, date)
        if history_type else []
    )
    joints = joint_prehab.today_status(conn, user_id, date)
    day_sigs = coach_brain.get_day_signals(conn, user_id, date)
    desk_hours = int(day_sigs.get("desk_hours") or 8)
    return templates.TemplateResponse(
        request, "muscles.html", {
            "recovery_fig": mctx["recovery_fig"],
            "volume_fig": mctx["volume_fig"],
            "neglect_fig": mctx["neglect_fig"],
            "tired": mctx["tired"],
            "muscle_info": mctx["muscle_info"],
            "dates": dates,
            "ctl_values": [round(load_by_date[d]["ctl"], 1) if d in load_by_date else None for d in dates],
            "atl_values": [round(load_by_date[d]["atl"], 1) if d in load_by_date else None for d in dates],
            "tsb_values": [round(load_by_date[d]["tsb"], 1) if d in load_by_date else None for d in dates],
            "latest_load": latest_load,
            "level_labels": [r["local_date"] for r in levels],
            "level_series": {
                session_type: [
                    r["level"] if r["session_type"] == session_type else None
                    for r in levels
                ]
                for session_type in training.SESSION_LABEL_FR
            },
            "session_label_fr": training.SESSION_LABEL_FR,
            "effort_progression": bundle.get("effort_progression"),
            "level_history": level_history,
            "history_types": history_types,
            "history_type": history_type,
            "history_rows": history_rows,
            "history_compare": session_history.compare(history_rows),
            "personal_records": workout_logs.personal_records(conn, user_id, limit=15),
            "recent_logs": workout_logs.recent_logs(conn, user_id, limit=15),
            "active_injuries": life_modes.active_injuries(conn, user_id, date),
            "structural": longevity.structural_balance(conn, user_id, date, days=14),
            "joints": joints,
            "prehab": joint_prehab.build_prehab_routine(joints, desk_hours),
            "form_cues": joint_prehab.list_form_cues(conn, user_id),
            "cardio_8020": longevity.polarized_cardio(conn, user_id, date, days=14),
            "desk_hours": desk_hours,
        },
    )


# --- Sessions ---

def _route_svg_points(
    conn: sqlite3.Connection, user_id: int, uuid: str,
) -> str | None:
    """Normalized SVG polyline points for one session's GPS route.

    ponytail: a simple lat/long linear rescale, not a real map
    projection -- fine for a tiny route-shape preview (loop vs
    out-and-back), would distort at high latitudes or long routes;
    swap for a proper projection if that ever matters here.

    Parameters:
        conn (sqlite3.Connection): smart_coach db connection.
        user_id (int): Owning user.
        uuid (str): exercise_sessions uuid.

    Returns:
        str | None: ``"x,y x,y ..."`` for a 100x60 viewBox, or
        ``None`` if this session has fewer than 2 route points.
    """
    rows = conn.execute(
        "SELECT latitude, longitude FROM exercise_route_points WHERE "
        "user_id = ? AND exercise_uuid = ? ORDER BY epoch_utc",
        (user_id, uuid),
    ).fetchall()
    if len(rows) < 2:
        return None
    lats = [r["latitude"] for r in rows]
    lons = [r["longitude"] for r in rows]
    lat_span = (max(lats) - min(lats)) or 1e-6
    lon_span = (max(lons) - min(lons)) or 1e-6
    points = [
        f"{(lon - min(lons)) / lon_span * 100:.1f},"
        f"{60 - (lat - min(lats)) / lat_span * 60:.1f}"
        for lat, lon in zip(lats, lons)
    ]
    return " ".join(points)


# Activity name or category -> (icon, colour, kind label) for the
# Sessions list: the plan's own sessions first, then common activities.
_ACTIVITY_STYLES = (
    (("marche", "walk", "rando", "hik"), ("walk", "aqua")),
    (("course", "run", "footing"), ("footprints", "orange")),
    (("velo", "vélo", "bik", "cycl"), ("activity", "blue")),
    (("nat", "swim"), ("droplet", "blue")),
    (("yoga", "pilates", "mobil"), ("activity", "violet")),
    (("muscu", "strength", "renfo", "weight", "calisth", "circuit"), ("dumbbell", "violet")),
)


def _activity_style(title: Optional[str], label: Optional[str]) -> dict:
    """``{icon, colour}`` for one activity, from its name or category."""
    kind = done_sessions.detected_type(title, label)
    if kind:
        icon_name, colour = SESSION_STYLE.get(kind, ("target", "accent"))
        return {"icon": icon_name, "colour": colour}
    text = f"{title or ''} {label or ''}".lower()
    for words, (icon_name, colour) in _ACTIVITY_STYLES:
        if any(w in text for w in words):
            return {"icon": icon_name, "colour": colour}
    return {"icon": "zap", "colour": "accent"}


def _hr_curve(conn, user_id: int, uuid: str, points: int = 48) -> list:
    """The session's heart rate, averaged down to ``points`` values."""
    bpm = [r[0] for r in conn.execute(
        "SELECT bpm FROM exercise_hr_samples WHERE user_id = ? AND "
        "exercise_uuid = ? ORDER BY epoch_utc", (user_id, uuid))]
    if len(bpm) < 4:
        return []
    size = max(1, len(bpm) // points)
    return [round(sum(bpm[i:i + size]) / len(bpm[i:i + size]))
            for i in range(0, len(bpm), size)]


def _session_weeks(items: list) -> list:
    """The list cut in weeks (Monday first), newest first, with totals."""
    weeks: dict = {}
    for item in items:
        day = dt.date.fromisoformat(item["date"])
        monday = (day - dt.timedelta(days=day.weekday())).isoformat()
        week = weeks.setdefault(monday, {"monday": monday, "sessions": [],
                                         "minutes": 0, "kcal": 0})
        week["sessions"].append(item)
        week["minutes"] += item["duration_min"] or 0
        week["kcal"] += item["kcal"] or 0
    for week in weeks.values():
        monday = dt.date.fromisoformat(week["monday"])
        week["label"] = f"Semaine du {monday.day} {_MONTHS_FR[monday.month - 1]}"
    return list(weeks.values())


_MONTHS_SHORT_FR = ("janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.",
                    "août", "sept.", "oct.", "nov.", "déc.")


def year_heatmap(conn, user_id: int, today: str) -> dict:
    """53 weeks of activity, Monday to Sunday, today in the last column:
    ``weeks`` (7 cells each: date, minutes, sessions, level 0-4, future),
    ``months`` (label per column where a month starts), and the totals:
    active days, the longest and the current run of active days."""
    end = dt.date.fromisoformat(today)
    start = end - dt.timedelta(days=end.weekday() + 52 * 7)
    per_day: dict = {}
    for row in conn.execute(
        "SELECT local_date, start_utc, end_utc FROM exercise_sessions WHERE "
        "user_id = ? AND local_date BETWEEN ? AND ?",
        (user_id, start.isoformat(), today),
    ):
        minutes = (dt.datetime.fromisoformat(row["end_utc"])
                   - dt.datetime.fromisoformat(row["start_utc"])).total_seconds() / 60
        day = per_day.setdefault(row["local_date"], [0.0, 0])
        day[0] += max(0.0, minutes)
        day[1] += 1
    weeks, months, last_month = [], [], None
    for w in range(53):
        monday = start + dt.timedelta(weeks=w)
        cells = []
        for k in range(7):
            day = monday + dt.timedelta(days=k)
            minutes, count = per_day.get(day.isoformat(), (0.0, 0))
            cells.append({
                "date": day.isoformat(), "minutes": round(minutes), "sessions": count,
                "future": day > end,
                "level": (0 if not count else 1 if minutes < 20 else 2 if minutes < 40
                          else 3 if minutes < 70 else 4),
            })
        weeks.append(cells)
        months.append(_MONTHS_SHORT_FR[monday.month - 1] if monday.month != last_month else "")
        last_month = monday.month
    active = sorted(per_day)
    longest = current = run = 0
    previous = None
    for day in active:
        d = dt.date.fromisoformat(day)
        run = run + 1 if previous and (d - previous).days == 1 else 1
        longest = max(longest, run)
        previous = d
    if previous and (end - previous).days <= 1:
        current = run
    return {"weeks": weeks, "months": months, "active_days": len(active),
            "longest": longest, "current": current,
            "minutes": round(sum(v[0] for v in per_day.values()))}


def _session_summary(items: list, today: str) -> dict:
    """The last 30 days in four numbers, and 8 weeks of each as a line."""
    since = (dt.date.fromisoformat(today) - dt.timedelta(days=29)).isoformat()
    recent = [i for i in items if i["date"] >= since]
    hrs = [i["avg_hr"] for i in recent if i["avg_hr"]]
    monday = dt.date.fromisoformat(today) - dt.timedelta(
        days=dt.date.fromisoformat(today).weekday())
    weeks = []
    for k in range(7, -1, -1):
        start = (monday - dt.timedelta(weeks=k)).isoformat()
        end = (monday - dt.timedelta(weeks=k - 1)).isoformat()
        weeks.append([i for i in items if start <= i["date"] < end])
    return {
        "count": len(recent),
        "minutes": sum(i["duration_min"] or 0 for i in recent),
        "kcal": sum(i["kcal"] or 0 for i in recent),
        "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
        "count_weeks": [len(w) for w in weeks],
        "minutes_weeks": [sum(i["duration_min"] or 0 for i in w) for w in weeks],
        "kcal_weeks": [sum(i["kcal"] or 0 for i in w) for w in weeks],
        "hr_weeks": [
            (round(sum(i["avg_hr"] for i in w if i["avg_hr"])
                   / len([i for i in w if i["avg_hr"]]))
             if any(i["avg_hr"] for i in w) else None) for w in weeks],
    }


@app.get("/sessions", response_class=HTMLResponse)
def sessions(request: Request) -> HTMLResponse:
    """Browsable table of recent exercise sessions."""
    conn = get_conn()
    user_id = current_user_id(request)
    max_hr_est = metrics.estimated_max_hr(conn, user_id)
    rows = conn.execute(
        "SELECT * FROM exercise_sessions WHERE user_id = ? ORDER BY "
        "start_utc DESC LIMIT 60", (user_id,),
    ).fetchall()
    hr_by_uuid = {}
    if rows:
        marks = ",".join("?" * len(rows))
        hr_by_uuid = {
            r["exercise_uuid"]: r
            for r in conn.execute(
                f"SELECT exercise_uuid, AVG(bpm) AS avg_hr, "
                f"MAX(bpm) AS max_hr FROM exercise_hr_samples "
                f"WHERE user_id = ? AND exercise_uuid IN ({marks}) "
                f"GROUP BY exercise_uuid",
                (user_id, *[r["uuid"] for r in rows]),
            ).fetchall()
        }
    items = []
    for row in rows:
        start = dt.datetime.fromisoformat(row["start_utc"])
        end = dt.datetime.fromisoformat(row["end_utc"])
        auto_label = EXERCISE_TYPE_LABELS.get(
            row["exercise_type"], "autre"
        ).replace("_", " ")
        hr = hr_by_uuid.get(row["uuid"])
        kcal = conn.execute(
            "SELECT SUM(kcal) AS kcal FROM active_calories WHERE "
            "user_id = ? AND start_utc < ? AND end_utc > ?",
            (user_id, row["end_utc"], row["start_utc"]),
        ).fetchone()["kcal"]
        items.append({
            "uuid": row["uuid"],
            "date": row["local_date"],
            "label": row["label_override"] or auto_label,
            "auto_label": auto_label,
            "is_corrected": bool(row["label_override"]),
            "duration_min": round((end - start).total_seconds() / 60),
            "title": row["title"] or "",
            "notes": row["notes"] or "",
            "rpe": row["rpe"],
            "avg_hr": round(hr["avg_hr"]) if hr else None,
            "max_hr": hr["max_hr"] if hr else None,
            "kcal": round(kcal) if kcal is not None else None,
            "hr_zones": (
                metrics.hr_zone_pct(conn, user_id, row["uuid"], max_hr_est)
                if max_hr_est and hr else []
            ),
            "route_points": _route_svg_points(conn, user_id, row["uuid"]),
            "style": _activity_style(row["title"], row["label_override"] or auto_label),
            "hr_curve": _hr_curve(conn, user_id, row["uuid"]),
            "start_hm": start.astimezone(metrics.local_tz(conn, user_id)).strftime("%H:%M"),
        })

    # Join every GPS-tracked session (all history) back to its own
    # details, so clicking a route on the map can show them -- the
    # common case (already in `items`, the 60 most recent) is free;
    # only a route older than that falls back to a small extra
    # lookup, with no HR/kcal (out of scope for that batch above).
    polylines = metrics.all_route_polylines(conn, user_id)
    items_by_uuid = {item["uuid"]: item for item in items}
    missing_uuids = [uuid for uuid in polylines if uuid not in items_by_uuid]
    extra_meta = {}
    if missing_uuids:
        marks = ",".join("?" * len(missing_uuids))
        extra_meta = {
            r["uuid"]: r
            for r in conn.execute(
                f"SELECT uuid, local_date, start_utc, end_utc, "
                f"exercise_type, label_override FROM exercise_sessions "
                f"WHERE user_id = ? AND uuid IN ({marks})",
                (user_id, *missing_uuids),
            ).fetchall()
        }
    route_features = []
    for uuid, points in polylines.items():
        item = items_by_uuid.get(uuid)
        if item:
            route_features.append({
                "uuid": uuid, "points": points, "date": item["date"],
                "label": item["label"], "duration_min": item["duration_min"],
                "avg_hr": item["avg_hr"], "max_hr": item["max_hr"],
                "kcal": item["kcal"],
            })
            continue
        row = extra_meta.get(uuid)
        if not row:
            continue
        start = dt.datetime.fromisoformat(row["start_utc"])
        end = dt.datetime.fromisoformat(row["end_utc"])
        auto_label = EXERCISE_TYPE_LABELS.get(
            row["exercise_type"], "autre"
        ).replace("_", " ")
        route_features.append({
            "uuid": uuid, "points": points, "date": row["local_date"],
            "label": row["label_override"] or auto_label,
            "duration_min": round((end - start).total_seconds() / 60),
            "avg_hr": None, "max_hr": None, "kcal": None,
        })

    return templates.TemplateResponse(
        request, "sessions.html", {
            "sessions": items, "route_features": route_features,
            "weeks": _session_weeks(items),
            "heatmap": year_heatmap(conn, user_id, today_str(conn, user_id)),
            "day_label": date_label_fr,
            "summary": _session_summary(items, today_str(conn, user_id)),
            "rateable": training.rateable_sessions(
                conn, user_id, today_str(conn, user_id),
            ),
            "done_choices": [
                ("planned", "Ce qui était prévu / l'activité enregistrée"),
                *training.SESSION_LABEL_FR.items(),
                (done_sessions.OTHER, "Une autre activité"),
                (done_sessions.NOTHING, "Rien fait"),
            ],
            "min_declare": (
                dt.date.fromisoformat(today_str(conn, user_id))
                - dt.timedelta(days=done_sessions.DECLARE_DAYS)
            ).isoformat(),
            "error": request.query_params.get("error"),
            "today": today_str(conn, user_id),
            "session_label_fr": training.SESSION_LABEL_FR,
        },
    )


@app.post("/sessions/{uuid}/label")
async def correct_session_label(uuid: str, request: Request):
    """Save a manual correction for Garmin's often-wrong HC category.

    Scoped to ``user_id`` in the WHERE clause -- not just for
    correctness, but so one account can never edit another's session
    by guessing/reusing a uuid seen in their own page source.
    """
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    label = str(form.get("label", "")).strip() or None
    conn.execute(
        "UPDATE exercise_sessions SET label_override = ? WHERE uuid = ? "
        "AND user_id = ?", (label, uuid, user_id),
    )
    conn.commit()
    return RedirectResponse(url="/sessions", status_code=303)


# --- Data (unified explorer) ---

def _sum_by_date(
    conn: sqlite3.Connection, user_id: int, table: str, column: str,
    start: str,
) -> dict[str, float]:
    """``{local_date: SUM(column)}`` for one interval/point table."""
    return {
        r["local_date"]: r["total"]
        for r in conn.execute(
            f"SELECT local_date, SUM({column}) AS total FROM {table} "
            "WHERE user_id = ? AND local_date >= ? GROUP BY local_date",
            (user_id, start),
        )
    }


@app.get("/data/export.json")
def data_export_json(request: Request) -> Response:
    """Everything this account has, as one JSON file (export_data)."""
    import export_data

    conn = get_conn()
    user_id = current_user_id(request)
    name = f"smart-coach-{today_str(conn, user_id)}.json"
    return Response(export_data.as_json(conn, user_id), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "Cache-Control": "no-store"})


@app.get("/data/export.zip")
def data_export_zip(request: Request) -> Response:
    """The same, one CSV per table in a zip, for a spreadsheet."""
    import export_data

    conn = get_conn()
    user_id = current_user_id(request)
    name = f"smart-coach-{today_str(conn, user_id)}.zip"
    return Response(export_data.as_zip(conn, user_id), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "Cache-Control": "no-store"})


@app.get("/data", response_class=HTMLResponse)
def data_page(request: Request) -> HTMLResponse:
    """Every ingested metric, one row per day -- the single place to
    see Garmin + Health Connect data side by side instead of hopping
    between apps.
    """
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    try:
        days = int(request.query_params.get("days", 30))
    except ValueError:
        days = 30
    days = max(7, min(180, days))
    start = (
        dt.date.fromisoformat(date) - dt.timedelta(days=days - 1)
    ).isoformat()

    steps = _sum_by_date(conn, user_id, "steps", "count", start)
    nutrition_kcal = _sum_by_date(conn, user_id, "nutrition", "calories", start)
    protein = _sum_by_date(conn, user_id, "nutrition", "protein_g", start)
    hydration = _sum_by_date(conn, user_id, "hydration", "volume_ml", start)
    active_kcal = _sum_by_date(conn, user_id, "active_calories", "kcal", start)
    total_kcal = _sum_by_date(
        conn, user_id, "total_calories_burned", "kcal", start,
    )
    distance = _sum_by_date(conn, user_id, "distance", "meters", start)
    floors = _sum_by_date(conn, user_id, "floors_climbed", "floors", start)
    avg = lambda table, col: {  # noqa: E731 -- tiny local helper
        r["local_date"]: r["v"]
        for r in conn.execute(
            f"SELECT local_date, AVG({col}) AS v FROM {table} "
            "WHERE user_id = ? AND local_date >= ? GROUP BY local_date",
            (user_id, start),
        )
    }
    rhr = avg("resting_heart_rate", "bpm")
    weight = avg("weight", "kg")
    body_fat = avg("body_fat", "percentage")
    lean = avg("lean_body_mass", "kg")

    # Sleep hours per wake-up local date: one pass over all sessions.
    # ponytail: O(sessions) full scan per page view -- fine for one
    # user's phone data; add a local_date column at ingest if it ever
    # isn't.
    tz = metrics.local_tz(conn, user_id)
    sleep_hours: dict[str, float] = {}
    for row in conn.execute(
        "SELECT start_utc, end_utc FROM sleep_sessions WHERE user_id = ?",
        (user_id,),
    ):
        if row["end_utc"] <= row["start_utc"]:
            continue
        end = dt.datetime.fromisoformat(row["end_utc"])
        day = end.astimezone(tz).date().isoformat()
        if day >= start:
            hours = (
                end - dt.datetime.fromisoformat(row["start_utc"])
            ).total_seconds() / 3600
            sleep_hours[day] = max(sleep_hours.get(day, 0), hours)

    sessions_by_day: dict[str, dict] = {}
    for row in conn.execute(
        "SELECT local_date, start_utc, end_utc FROM exercise_sessions "
        "WHERE user_id = ? AND local_date >= ?", (user_id, start),
    ):
        entry = sessions_by_day.setdefault(
            row["local_date"], {"n": 0, "minutes": 0},
        )
        entry["n"] += 1
        entry["minutes"] += max(0, round((
            dt.datetime.fromisoformat(row["end_utc"])
            - dt.datetime.fromisoformat(row["start_utc"])
        ).total_seconds() / 60))

    rows = []
    current = dt.date.fromisoformat(date)
    for _ in range(days):
        d = current.isoformat()
        sess = sessions_by_day.get(d, {})
        rows.append({
            "date": d,
            "steps": steps.get(d),
            "rhr": round(rhr[d]) if d in rhr else None,
            "sleep_h": round(sleep_hours[d], 1) if d in sleep_hours else None,
            "sessions_n": sess.get("n"),
            "sport_min": sess.get("minutes"),
            "active_kcal": round(active_kcal[d]) if d in active_kcal else None,
            "total_kcal": round(total_kcal[d]) if d in total_kcal else None,
            "kcal_in": round(nutrition_kcal[d]) if d in nutrition_kcal else None,
            "protein_g": round(protein[d]) if d in protein else None,
            "hydration_ml": round(hydration[d]) if d in hydration else None,
            "weight_kg": round(weight[d], 1) if d in weight else None,
            "body_fat_pct": round(body_fat[d], 1) if d in body_fat else None,
            "lean_kg": round(lean[d], 1) if d in lean else None,
            "distance_km": round(distance[d] / 1000, 1) if d in distance else None,
            "floors": round(floors[d]) if d in floors else None,
        })
        current -= dt.timedelta(days=1)

    return templates.TemplateResponse(
        request, "data.html", {"rows": rows, "days": days},
    )


# --- Achievements ---

# Trophies by theme, from their key: the page's filter.
_TROPHY_GROUPS = (
    ("defis", "Défis et niveaux", ("quest_", "player_level")),
    ("regularite", "Régularité", ("streak", "comeback", "deload", "perfect_week",
                                  "no_red", "serial", "tenure", "first_sync", "sessions_")),
    ("seances", "Séances", ("level_", "_master", "training_hours", "calories_burned",
                            "rater", "early_bird", "night_owl", "weekend", "long_session",
                            "epic_session")),
    ("nutrition", "Nutrition", ("protein", "hydration", "nutrition", "photo_meal")),
    ("sommeil", "Sommeil et récup", ("sleep", "hrv", "readiness", "rhr")),
    ("bouger", "Pas et distance", ("steps", "distance", "elevation", "floors", "step_goal")),
    ("corps", "Corps", ("weight_", "body_fat", "lean", "recomp", "weigh_in", "waist")),
    ("sante", "Médicaments", ("meds_",)),
    ("garmin", "Garmin", ("garmin:",)),
)
# A name for the player level, so the number means something.
_RANKS = ((1, "Recrue"), (3, "Régulier"), (6, "Athlète"), (10, "Machine"),
          (15, "Élite"), (20, "Légende"))


def _trophy_page(items: list, today: str) -> dict:
    """Group, near-done and recent trophies, tier counts."""
    for item in items:
        item["group"] = next((key for key, _, words in _TROPHY_GROUPS
                              if any(w in item["key"] for w in words)), "regularite")
        item["new"] = bool(item["unlocked"] and item["unlocked_at"] and (
            dt.date.fromisoformat(today)
            - dt.date.fromisoformat(item["unlocked_at"][:10])).days <= 7)
    # Reached but not unlocked yet: the check runs with the morning.
    for item in items:
        item["reached"] = bool(not item["unlocked"] and item["progress"]
                               and item["progress"]["pct"] >= 100)
    near = sorted((i for i in items if not i["unlocked"] and i["progress"]
                   and 0 < i["progress"]["pct"] < 100),
                  key=lambda i: -i["progress"]["pct"])[:3]
    tiers = {}
    for tier in ("bronze", "silver", "gold", "platinum"):
        mine = [i for i in items if i["tier"] == tier]
        tiers[tier] = {"won": sum(i["unlocked"] for i in mine), "total": len(mine)}
    groups = [(key, label, sum(1 for i in items if i["group"] == key))
              for key, label, _ in _TROPHY_GROUPS]
    return {"near": near, "tiers": tiers,
            "reached": [i for i in items if i.get("reached")],
            "groups": [g for g in groups if g[2]]}


@app.get("/achievements", response_class=HTMLResponse)
def achievements_page(request: Request) -> HTMLResponse:
    """Xbox-style achievement grid: unlocked first, then locked (with
    live progress bars), plus the full XP ledger and opt-in household board.
    """
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    items = achievements.all_achievements_with_status(conn, user_id, date)
    level = achievements.player_level(conn, user_id)
    rank = [name for at, name in _RANKS if level["level"] >= at][-1]
    next_rank = next(((at, name) for at, name in _RANKS if at > level["level"]), None)
    return templates.TemplateResponse(
        request, "achievements.html", {
            "items": items, "score": achievements.score(conn, user_id),
            "player_level": level, "rank": rank, "next_rank": next_rank,
            "quests_done": conn.execute(
                "SELECT COUNT(*) FROM xp_ledger WHERE user_id = ? AND source LIKE "
                "'quest:%' AND source != 'quest:bonus'", (user_id,)).fetchone()[0],
            "quest_triples": conn.execute(
                "SELECT COUNT(*) FROM xp_ledger WHERE user_id = ? AND source = "
                "'quest:bonus'", (user_id,)).fetchone()[0],
            **_trophy_page(items, date),
            "xp_ledger": achievements.xp_ledger_entries(
                conn, user_id, limit=100,
            ),
            "social_board": social.household_board(conn, user_id, date),
            "social_nudges": social.recent_nudges(conn, user_id),
            "social_note": request.query_params.get("note"),
        },
    )


@app.post("/social/opt-in")
async def social_opt_in(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    enabled = str(form.get("enabled") or "") == "1"
    social.set_opt_in(conn, user_id, enabled)
    note = "Défis du foyer activés." if enabled else "Tu as quitté les défis du foyer."
    return RedirectResponse("/achievements?" + urlencode({"note": note}), status_code=303)


@app.post("/social/nudge")
async def social_nudge(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    today = today_str(conn, user_id)
    try:
        to_uid = int(form.get("to_user_id") or 0)
        res = social.send_nudge(
            conn, user_id, to_uid,
            message=str(form.get("message") or ""),
            today=today,
        )
        note = f"Encouragement envoyé à {res['to']}."
    except (ValueError, TypeError) as error:
        note = str(error)
    return RedirectResponse("/achievements?" + urlencode({"note": note}), status_code=303)


@app.get("/achievements/history", response_class=HTMLResponse)
def achievements_history(request: Request) -> HTMLResponse:
    """Every achievement (homegrown + earned Garmin badges) with its
    unlock date, unlocked first -- most recent first -- then locked
    ones, for a chronological read the card grid doesn't give.
    """
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    items = achievements.all_achievements_with_status(conn, user_id, date)
    return templates.TemplateResponse(
        request, "achievements_history.html", {"items": items},
    )


# --- Settings ---

# --- Programme: the person's own changes to their circuits ---

def _circuit_date(date: str, circuit: str) -> str:
    """Today, or tomorrow when today is the other kettlebell circuit."""
    if not circuit or training.kettlebell_circuit(date) == circuit:
        return date
    return (dt.date.fromisoformat(date) + dt.timedelta(days=1)).isoformat()


def _programme_blocks(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    """One block per editable session (each kettlebell circuit apart):
    the library moves at today's level with their in/out state, the
    person's own moves, and the session as it will actually be."""
    date = today_str(conn, user_id)
    used = training.scheduled_types(conn, user_id)
    blocks = []
    equipment = exercise_library.equipment_for(conn, user_id)
    only = equipment.get("kettlebell_circuits")
    for session_type in custom_moves.EDITABLE_TYPES:
        if session_type not in used:
            continue
        circuits = (
            ((only,) if only else ("A", "B"))
            if session_type == "kettlebell" else ("",)
        )
        level = training.get_level(conn, user_id, session_type)
        for circuit in circuits:
            day = _circuit_date(date, circuit)
            base = training.session_values(
                session_type, level, training.session_cap_min(conn, user_id),
                day, {**equipment, **({"kettlebell_circuits": circuit}
                                      if circuit else {})},
            )
            # Each move at its own level, without the avoided ones: what
            # the session will really be (move_memory).
            base = move_memory.apply_offsets(
                conn, user_id, session_type, level, base,
                training.session_cap_min(conn, user_id), day,
                {**equipment, **({"kettlebell_circuits": circuit} if circuit else {})},
                today_too=True)
            base = move_memory.apply_tastes(conn, user_id, base, None, equipment)
            steps = move_memory.offsets(conn, user_id, session_type)
            removed = custom_moves.removed_for(conn, user_id, session_type, circuit)
            fixed = custom_moves.overrides_for(conn, user_id, session_type, circuit)
            swaps = custom_moves.swaps_for(conn, user_id, session_type, circuit)
            planned = {slot: v.get("name")
                       for slot, v in (base.get("variants") or {}).items()}
            for slot, key in swaps.items():
                swapped = exercise_library.variant_by_key(slot, key, equipment)
                if swapped and slot in planned:
                    base = exercise_library.put_move(base, slot, swapped)
            variants = base.get("variants") or {}
            library = [
                {"slot": slot, "name": variants.get(slot, {}).get("name", slot),
                 "cue": variants.get(slot, {}).get("cue", ""),
                 "key": variants.get(slot, {}).get("key"),
                 "swapped": slot in swaps, "planned_name": planned.get(slot),
                 "alts": [{"key": a["key"], "name": a["name"], "rung": a["rung"]}
                          for a in exercise_library.alternatives(slot, equipment)
                          if a["key"] != variants.get(slot, {}).get("key")],
                 "unit": exercise_library.ladder(slot, equipment)["unit"],
                 "amount": (f"2 × {fixed.get(slot, value) // 2} s"
                            if variants.get(slot, {}).get("sides") else
                            f"{fixed.get(slot, value)}{' s' if slot.endswith('_sec') else ''}"),
                 "fixed": slot in fixed, "step": steps.get(slot, 0),
                 "instead_of": variants.get(slot, {}).get("instead_of"),
                 "removed": slot in removed}
                for slot, value in base.items()
                if slot in exercise_library.LADDERS
            ]
            own = [
                {**dict(row), "garmin_label":
                 custom_moves.GARMIN_PICKER.get(row["garmin_key"], ("", None))[0]}
                for row in custom_moves.moves_for(conn, user_id, session_type, circuit)
            ]
            final = training.user_session_values(
                conn, user_id, session_type, level, day,
            )
            blocks.append({
                "type": session_type, "circuit": circuit,
                "label": training.SESSION_LABEL_FR[session_type]
                + (f" - circuit {circuit}" if circuit else ""),
                "level": level, "library": library, "own": own,
                "next_step": training.next_step_fr(conn, user_id, session_type, level, day),
                "fixed_rounds": fixed.get("rounds"),
                "summary": training.format_description_fr(
                    session_type, level, final, "yellow",
                ).split(": ", 1)[1].split(" (statut")[0],
            })
    return blocks


@app.post("/programme/swap")
async def programme_swap(request: Request):
    """Replace a programme move by another of its family, or put it back
    (empty ``variant_key``); the slot keeps its amount."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    session_type = str(form.get("session_type", ""))
    if session_type not in custom_moves.EDITABLE_TYPES:
        return RedirectResponse("/programme", status_code=303)
    ok = custom_moves.set_swap(
        conn, user_id, session_type, str(form.get("circuit", "")),
        str(form.get("slot", "")), str(form.get("variant_key", "")) or None)
    return RedirectResponse(
        "/programme?" + ("saved=1" if ok else urlencode({"error": "Ce mouvement ne peut pas remplacer celui-là."})),
        status_code=303)


@app.get("/programme", response_class=HTMLResponse)
def programme_page(request: Request) -> HTMLResponse:
    """Edit the circuits: own moves in, library moves out."""
    conn = get_conn()
    user_id = current_user_id(request)
    # The week as planned, today marked: the same days the watch and
    # the agenda get (a session moved to tomorrow included).
    today = today_str(conn, user_id)
    monday = dt.date.fromisoformat(today) - dt.timedelta(
        days=dt.date.fromisoformat(today).weekday())
    week = []
    for k in range(7):
        day = (monday + dt.timedelta(days=k)).isoformat()
        template = missed_sessions.day_template(conn, user_id, day)
        kind = template.get("session_type")
        icon_name, colour = SESSION_STYLE.get(kind or "rest", ("target", "accent"))
        week.append({
            "name": _DAYS_FR[k], "num": int(day[8:10]), "today": day == today,
            "label": training.SESSION_LABEL_FR.get(kind, template.get("title") or "Repos")
                     if kind else "Repos",
            "start": template.get("start") if kind else None,
            "minutes": template.get("duration_min") if kind else None,
            "level": training.get_level(conn, user_id, kind) if kind else None,
            "icon": icon_name, "colour": colour, "rest": not kind,
        })
    equipment = exercise_library.equipment_for(conn, user_id, today)
    catalogue = [
        {"key": v["key"], "name": v["name"], "unit": v["unit"],
         "muscles": [muscles.MUSCLES[m] for m, w in sorted(
             (v["muscles"] or {}).items(), key=lambda kv: -kv[1]) if m in muscles.MUSCLES][:3]}
        for v in exercise_library.catalogue(equipment)]
    prs = {r["move_key"]: r for r in workout_logs.personal_records(conn, user_id, limit=50)}
    joints = joint_prehab.today_status(conn, user_id, today)
    day_sigs = coach_brain.get_day_signals(conn, user_id, today)
    desk_h = int(day_sigs.get("desk_hours") or 8)
    return templates.TemplateResponse(
        request, "programme.html", {
            "catalogue": catalogue,
            "week": week, "level_max": training.LEVEL_MAX,
            "blocks": _programme_blocks(conn, user_id),
            "picker": custom_moves.GARMIN_PICKER,
            "avoided_moves": move_memory.avoided(conn, user_id),
            "session_label_fr": training.SESSION_LABEL_FR,
            "error": request.query_params.get("error"),
            "saved": request.query_params.get("saved") is not None,
            "pushed": request.query_params.get("pushed"),
            "max_amount": custom_moves.MAX_AMOUNT,
            "watch_edits": watch_sync.recent_edits(conn, user_id),
            "heavier_bell": training.heavier_bell_hint(conn, user_id),
            "active_injuries": life_modes.active_injuries(conn, user_id, today),
            "active_travel": life_modes.active_travel(conn, user_id, today),
            "travel_periods": life_modes.list_travel(conn, user_id),
            "muscle_choices": sorted(muscles.MUSCLES.items(), key=lambda kv: kv[1]),
            "personal_records": prs,
            "today": today,
            "periodization": longevity.periodization_state(conn, user_id, today),
            "pillars_star": longevity.north_star_pillars(conn, user_id, today),
            "cardio_8020": longevity.polarized_cardio(conn, user_id, today, days=14),
            "joints": joints,
            "prehab": joint_prehab.build_prehab_routine(joints, desk_h),
            "form_cues": joint_prehab.list_form_cues(conn, user_id),
        },
    )


@app.post("/injuries/add")
async def injury_add(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    today = today_str(conn, user_id)
    back = "/settings#planning" if form.get("next") == "settings" else "/programme"
    try:
        days = max(1, min(90, int(form.get("days") or 7)))
        life_modes.add_injury(
            conn, user_id, str(form.get("muscle") or ""), days,
            str(form.get("note") or ""), today=today,
        )
        return RedirectResponse(back + ("&saved=1" if "?" in back else "?saved=1"), status_code=303)
    except (ValueError, TypeError) as error:
        return RedirectResponse("/programme?" + urlencode({"error": str(error)}), status_code=303)


@app.post("/injuries/{injury_id}/delete")
async def injury_delete(injury_id: int, request: Request):
    life_modes.clear_injury(get_conn(), current_user_id(request), injury_id)
    form = await request.form()
    back = "/settings#planning" if form.get("next") == "settings" else "/programme?saved=1"
    return RedirectResponse(back, status_code=303)


@app.post("/travel/add")
async def travel_add(request: Request, background: BackgroundTasks):
    """A holiday (``mode=rest``, no session) or a trip where the sessions
    go on without equipment; the watch, the calendar and today follow."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    try:
        life_modes.add_travel(
            conn, user_id,
            str(form.get("start_date") or today_str(conn, user_id)),
            str(form.get("end_date") or today_str(conn, user_id)),
            str(form.get("label") or "Déplacement"),
            bodyweight_only=("bodyweight_only" in form),
            mute_nudges=("mute_nudges" in form),
            freeze_streak=("freeze_streak" in form),
            rest_only=form.get("mode") == "rest",
        )
        background.add_task(_follow_travel, user_id)
        return RedirectResponse("/programme?" + urlencode({"pushed": _TRAVEL_NOTE}) + "#deplacement",
                                status_code=303)
    except (ValueError, TypeError) as error:
        return RedirectResponse("/programme?" + urlencode({"error": str(error)}), status_code=303)


@app.post("/travel/{period_id}/delete")
def travel_delete(period_id: int, request: Request, background: BackgroundTasks):
    user_id = current_user_id(request)
    life_modes.delete_travel(get_conn(), user_id, period_id)
    background.add_task(_follow_travel, user_id)
    return RedirectResponse("/programme?" + urlencode({"pushed": _TRAVEL_NOTE}) + "#deplacement",
                            status_code=303)


_TRAVEL_NOTE = ("Enregistré. La montre et la séance d'aujourd'hui suivent dans une "
                "minute ou deux.")


def _follow_travel(user_id: int) -> None:
    """After a trip is added or removed, on its own connection: today
    decided again when its session changed, else sent as it now is, then
    the coming days on the watch. Each step fails on its own."""
    import run_coach

    conn = db.connect()
    try:
        user = db.get_user(conn, user_id)
        if user is None:
            return
        try:
            if run_coach.replan_today(conn, dict(user)) is None:
                day_actions.push_today(conn, user_id, user["username"],
                                       today_str(conn, user_id))
        except Exception as error:  # noqa: BLE001
            print(f"travel: today not updated for user {user_id}: {error}")
        if garmin_api.has_tokens(user["username"]):
            try:
                garmin_api.push_programme(
                    conn, user_id, garmin_api.get_client(user["username"]),
                    today_str(conn, user_id))
            except Exception as error:  # noqa: BLE001
                print(f"travel: watch not updated for user {user_id}: {error}")
    finally:
        conn.close()


_PUSH_DONE = ("created", "updated", "removed")


def push_summary(results: dict) -> str:
    """One French line on what the watch push changed."""
    strays = results.get("strays") or []
    cleaned = (f" {len(strays)} ancienne{'s' if len(strays) > 1 else ''} "
               f"version{'s' if len(strays) > 1 else ''} retirée"
               f"{'s' if len(strays) > 1 else ''} du calendrier.") if strays else ""
    changed = sorted(d for d, outcome in results.items()
                     if d != "strays" and outcome in _PUSH_DONE)
    if not changed:
        return "La montre était déjà à jour." + cleaned
    days = ", ".join(f"{d[8:10]}/{d[5:7]}" for d in changed)
    count = len(changed)
    return (f"Montre à jour : {count} séance{'s' if count > 1 else ''} "
            f"envoyée{'s' if count > 1 else ''} ({days}).{cleaned} Synchronise la montre.")


@app.post("/programme/push")
async def programme_push(request: Request):
    """Send the programme as it is now to the watch: today's workout and
    the coming days already planned there (garmin_api.push_programme).
    No new decision, no level change; unchanged days are not re-sent."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    back = "/" if form.get("next") == "home" else "/programme"
    try:
        client = garmin_api.get_client(request.session.get("username", ""))
        results = garmin_api.push_programme(
            conn, user_id, client, today_str(conn, user_id),
        )
    except Exception as error:  # noqa: BLE001 -- shown, never a 500
        return RedirectResponse(
            back + "?" + urlencode({"pushed": f"Envoi impossible : {error}"}),
            status_code=303,
        )
    return RedirectResponse(
        back + "?" + urlencode({"pushed": push_summary(results)}),
        status_code=303,
    )


@app.post("/programme/move")
async def programme_add_move(request: Request):
    """Add one of the person's own moves."""
    conn = get_conn()
    form = await request.form()
    try:
        custom_moves.add_move(
            conn, current_user_id(request), str(form.get("session_type", "")),
            str(form.get("circuit", "")), str(form.get("name", "")),
            str(form.get("cue", "")), str(form.get("unit", "")),
            form.get("amount"), str(form.get("placement", "")),
            str(form.get("garmin_key", "")),
        )
    except ValueError as error:
        return RedirectResponse(
            "/programme?" + urlencode({"error": str(error)}), status_code=303,
        )
    return RedirectResponse("/programme?saved", status_code=303)


@app.post("/programme/move/{move_id}/placement")
async def programme_move_placement(move_id: int, request: Request):
    """An own move into every tour, or once at the end."""
    form = await request.form()
    custom_moves.set_placement(get_conn(), current_user_id(request), move_id,
                               str(form.get("placement", "")))
    return RedirectResponse("/programme?saved", status_code=303)


@app.post("/programme/move/{move_id}/delete")
def programme_delete_move(move_id: int, request: Request):
    """Delete one of the person's own moves (theirs only)."""
    custom_moves.delete_move(get_conn(), current_user_id(request), move_id)
    return RedirectResponse("/programme?saved", status_code=303)


@app.post("/programme/override/clear")
async def programme_clear_override(request: Request):
    """Give a count fixed in Garmin Connect back to the level."""
    form = await request.form()
    custom_moves.clear_override(
        get_conn(), current_user_id(request), str(form.get("session_type", "")),
        str(form.get("circuit", "")), str(form.get("slot", "")),
    )
    return RedirectResponse("/programme?saved", status_code=303)


@app.post("/programme/slot")
async def programme_toggle_slot(request: Request):
    """Take a library move out of a circuit, or put it back."""
    form = await request.form()
    try:
        custom_moves.set_removed(
            get_conn(), current_user_id(request),
            str(form.get("session_type", "")), str(form.get("circuit", "")),
            str(form.get("slot", "")), form.get("removed") == "1",
        )
    except ValueError as error:
        return RedirectResponse(
            "/programme?" + urlencode({"error": str(error)}), status_code=303,
        )
    return RedirectResponse("/programme?saved", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request) -> HTMLResponse:
    """Goal parameters, level overrides, ingestion health check."""
    conn = get_conn()
    user_id = current_user_id(request)
    today = today_str(conn, user_id)
    settings = {
        key: db.get_setting(conn, user_id, key) for key in db.DEFAULT_SETTINGS
    }
    levels = {
        session_type: training.get_level(conn, user_id, session_type)
        for session_type in training.SESSION_LABEL_FR
    }
    admin = db.is_admin(conn, user_id)
    username = request.session.get("username") or ""
    nt_env_url = os.environ.get("NUTRITRACE_URL", "").strip().rstrip("/")
    nt_url = (settings.get("nutritrace_url") or "").strip().rstrip("/")
    nt_effective_url = nutritrace_api.effective_url(conn, user_id)
    nt_secret = (settings.get("nutritrace_webhook_secret") or "").strip()
    nt_token_set = bool((settings.get("nutritrace_api_token") or "").strip())
    nt_api_error = (db.get_setting(
        conn, user_id, nutritrace_api.API_ERROR_SETTING) or "").strip()
    nt_last_wh = (settings.get("nutritrace_last_webhook") or "").strip()
    nt_webhook_public = str(request.url_for("nutritrace_webhook", username=username))
    nt_webhook_docker = (
        f"http://smart_coach-web:8080/api/webhooks/nutritrace/"
        f"{urllib.parse.quote(username)}"
    )
    capture_token = experiments.ensure_capture_token(conn, user_id)
    capture_url = str(request.url_for("quick_capture_webhook", username=username))
    return templates.TemplateResponse(
        request, "settings.html", {
            "settings": settings, "levels": levels,
            "ollama_model": local_coach.MODEL if assistant.enabled() else None,
            "by_method": progress.target_by_method(conn, user_id, today),
            "passkeys": db.passkeys_for_user(conn, user_id),
            "is_admin": admin,
            "pending_users": db.pending_users(conn) if admin else [],
            "schedule": training.schedule_for_user(conn, user_id),
            "weekday_names": ["Lundi", "Mardi", "Mercredi", "Jeudi",
                              "Vendredi", "Samedi", "Dimanche"],
            "session_label_fr": training.SESSION_LABEL_FR,
            "ingest_status": last_ingest_status(conn, user_id),
            "coach_memories": life_modes.active_memories(conn, user_id, today),
            "active_injuries": life_modes.active_injuries(conn, user_id, today),
            "travel_periods": life_modes.list_travel(conn, user_id, limit=5),
            "doctor_checks": doctor.run_all_checks(skip_network=True) if admin else [],
            "nt_url": nt_url,
            "nt_env_url": nt_env_url,
            "nt_effective_url": nt_effective_url,
            "nt_secret": nt_secret,
            "nt_token_set": nt_token_set,
            "nt_api_error": nt_api_error,
            "nt_last_wh": nt_last_wh,
            "nt_configured": nutritrace_api.is_configured(conn, user_id),
            "nt_webhook_public": nt_webhook_public,
            "nt_webhook_docker": nt_webhook_docker,
            "capture_token": capture_token,
            "capture_url": capture_url,
            "periodization_phases": longevity.PHASES,
            "tz_presets": coach_brain.TZ_PRESETS,
            "saved": request.query_params.get("saved") is not None,
            "note": request.query_params.get("note"),
            "username": username,
        },
    )


@app.post("/memory/add")
async def memory_add(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    today = today_str(conn, user_id)
    days_raw = str(form.get("days") or "").strip()
    try:
        days = int(days_raw) if days_raw else None
        life_modes.add_memory(conn, user_id, str(form.get("note") or ""), days=days, today=today)
        note = "Mémoire coach ajoutée."
    except (ValueError, TypeError) as error:
        note = str(error)
    return RedirectResponse("/settings?" + urlencode({"saved": 1, "note": note}), status_code=303)


@app.post("/memory/{memory_id}/delete")
def memory_delete(memory_id: int, request: Request):
    life_modes.delete_memory(get_conn(), current_user_id(request), memory_id)
    return RedirectResponse("/settings?saved=1", status_code=303)


@app.post("/settings")
async def save_settings(request: Request, background: BackgroundTasks):
    """Persist edited settings and level overrides, then redirect back.
    Today's planned session changed after the morning run: the day is
    redone in the background (watch, calendar, message)."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    old_kg = exercise_library.equipment_for(conn, user_id).get("kettlebell_kg")
    old_phase = db.get_setting(conn, user_id, "periodization_phase")
    refused: list[str] = []
    for key in db.DEFAULT_SETTINGS:
        if key in form:
            value, note = settings_check.clean(key, str(form[key]))
            if value is None:
                refused.append(note)
            else:
                db.set_setting(conn, user_id, key, value)
    new_phase = db.get_setting(conn, user_id, "periodization_phase")
    if "periodization_phase" in form and new_phase and new_phase != old_phase and new_phase in longevity.PHASES:
        longevity.set_phase(conn, user_id, new_phase, today_str(conn, user_id))
    # Modules: a box per page, ticked = shown. Only on the form that
    # carries the boxes (others leave the menu as it is).
    if "modules_form" in form:
        db.set_setting(conn, user_id, "hidden_pages", ",".join(
            path for path, _, _ in NAV
            if path not in ALWAYS_SHOWN and f"show:{path}" not in form))
    if form.get("accent") not in (None, *ACCENTS):
        db.set_setting(conn, user_id, "accent", ACCENTS[0])
    if form.get("message_writer") not in (None, *llm.WRITERS):
        db.set_setting(conn, user_id, "message_writer", "auto")
    if form.get("message_style") not in (None, "fiche", "texte"):
        db.set_setting(conn, user_id, "message_style", "texte")
    if form.get("kettlebell_circuits") not in (None, "AB", "A", "B"):
        db.set_setting(conn, user_id, "kettlebell_circuits", "A")
    # Checkbox settings are absent from form data entirely when
    # unchecked -- the generic loop above can only ever turn them on,
    # never off, so they need explicit handling.
    db.set_setting(
        conn, user_id, "track_menstrual_cycle",
        "1" if "track_menstrual_cycle" in form else "0",
    )
    db.set_setting(
        conn, user_id, "desk_job", "1" if "desk_job" in form else "0",
    )
    db.set_setting(
        conn, user_id, "ask_sleep", "1" if "ask_sleep" in form else "0",
    )
    db.set_setting(
        conn, user_id, "social_opt_in",
        "1" if "social_opt_in" in form else "0",
    )
    db.set_setting(
        conn, user_id, "sunday_review_push",
        "1" if "sunday_review_push" in form else "0",
    )
    # Only on the form that has the box (the one with the kettlebell).
    if "kettlebell_kg" in form:
        db.set_setting(conn, user_id, "low_ceiling",
                       "1" if "low_ceiling" in form else "0")
    db.set_setting(
        conn, user_id, "remind_mfp_sync",
        "1" if "remind_mfp_sync" in form else "0",
    )
    if form.get("tdee_method") not in (None, *progress.TDEE_METHODS):
        db.set_setting(conn, user_id, "tdee_method", "montre")
    for session_type in training.SESSION_LABEL_FR:
        field = f"level_{session_type}"
        if field in form and str(form[field]).strip():
            level = settings_check.level(str(form[field]))
            if level is None:
                refused.append(f"Niveau « {form[field]} » refusé (0 à 10), ancien gardé.")
            else:
                training.set_level(conn, user_id, session_type, level)
    schedule_notes: list[str] = []
    if "schedule_0_title" in form:
        # Rebuild the weekly plan from the form; invalid fields keep
        # the user's previous value rather than corrupting the JSON.
        old = training.schedule_for_user(conn, user_id)
        schedule = {}
        by_label = {_plain_label(label): stype for stype, label
                    in training.SESSION_LABEL_FR.items()}
        for weekday in range(7):
            entry = dict(old[weekday])
            stype = str(form.get(f"schedule_{weekday}_type", "")).strip()
            entry["session_type"] = (
                stype if stype in training.SESSION_LABEL_FR else None
            )
            title = str(form.get(f"schedule_{weekday}_title", "")).strip()
            if title:
                entry["title"] = title
            # The type decides the session, the title is only its name --
            # renaming a day to another session's exact name meant that
            # session, so the type follows (a renamed Tuesday kept doing
            # lower body).
            named = by_label.get(_plain_label(title))
            if named and named != entry["session_type"]:
                entry["session_type"] = named
                schedule_notes.append(
                    f"{_DAYS_FR[weekday].capitalize()} : seance mise sur "
                    f"{training.SESSION_LABEL_FR[named]}, d'apres son nom.")
            start = str(form.get(f"schedule_{weekday}_start", "")).strip()
            if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", start):
                entry["start"] = start
            try:
                duration = int(form.get(f"schedule_{weekday}_duration", ""))
            except (TypeError, ValueError):
                duration = 0
            if 0 < duration <= 24 * 60:
                entry["duration_min"] = duration
            schedule[str(weekday)] = entry
        db.set_setting(conn, user_id, "schedule", json.dumps(schedule))
    # A heavier kettlebell: the loaded sessions start again lower, after
    # the level fields above (which hold the old levels) are applied.
    new_kg = exercise_library.equipment_for(conn, user_id).get("kettlebell_kg")
    lowered = training.lower_levels_for_heavier_bell(conn, user_id, old_kg, new_kg)
    notes = refused + schedule_notes
    if lowered:
        notes.append(f"Kettlebell passee a {new_kg:g} kg : niveaux ajustes ("
                     + ", ".join(f"{training.SESSION_LABEL_FR[t].lower()} {a} -> {b}"
                                 for t, (a, b) in lowered.items()) + ").")
    replan = _schedule_replan(conn, user_id, background)
    if replan:
        notes.append(replan)
    if notes:
        return RedirectResponse(
            url="/settings?" + urlencode({"saved": 1, "note": " ".join(notes)}),
            status_code=303,
        )
    return RedirectResponse(url="/settings?saved=1", status_code=303)


@app.post("/api/webhooks/nutritrace/{username}")
async def nutritrace_webhook(username: str, request: Request):
    """Receive signed HMAC-SHA256 webhooks from NutriTrace for ``username``."""
    raw_body = await request.body()
    sig = request.headers.get("x-nutritrace-signature", "")
    header_event = request.headers.get("x-nutritrace-event", "")

    conn = db.connect()
    try:
        user = db.get_user_by_username(conn, username)
        if not user:
            return JSONResponse({"ok": False, "error": "unknown_user"}, status_code=404)
        secret = (db.get_setting(conn, user["id"], "nutritrace_webhook_secret") or "").strip()
        if not nutritrace_api.verify_webhook_signature(raw_body, sig, secret):
            return JSONResponse({"ok": False, "error": "invalid_signature"}, status_code=401)
        try:
            payload = json.loads(raw_body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(payload, dict):
            payload = {}
        event = str(payload.get("event") or header_event or "").strip()
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        uid = user["id"]
    finally:
        conn.close()

    def _run():
        worker_conn = db.connect()
        try:
            return nutritrace_api.handle_webhook(worker_conn, uid, event, data)
        finally:
            worker_conn.close()

    result = await run_in_threadpool(_run)
    return JSONResponse(result)


@app.post("/settings/nutritrace")
async def settings_nutritrace(request: Request):
    """Save NutriTrace connection details or regenerate webhook secret."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    action = str(form.get("action") or "save").strip()

    if action == "generate_secret":
        nutritrace_api.ensure_webhook_secret(conn, user_id, regenerate=True)
        return RedirectResponse(
            "/settings?" + urlencode({
                "saved": 1, "tab": "security",
                "note": "Nouveau secret webhook NutriTrace généré.",
            }) + "#nutritrace",
            status_code=303,
        )

    url_raw = str(form.get("nutritrace_url") or "").strip()
    cleaned_url, err = settings_check.clean("nutritrace_url", url_raw)
    if cleaned_url is None:
        return RedirectResponse(
            "/settings?" + urlencode({
                "saved": 1, "tab": "security",
                "note": err or "URL NutriTrace invalide.",
            }) + "#nutritrace",
            status_code=303,
        )
    db.set_setting(conn, user_id, "nutritrace_url", cleaned_url)

    tok_raw = str(form.get("nutritrace_api_token") or "").strip()
    token_note = ""
    if form.get("clear_token") == "1":
        db.set_setting(conn, user_id, "nutritrace_api_token", "")
        db.set_setting(conn, user_id, nutritrace_api.API_ERROR_SETTING, "")
    elif tok_raw:
        # Checked before it replaces the one kept: a browser filling the
        # field with a saved password used to overwrite a working token
        # without a word, and every sync then failed with 401.
        ok, token_note = await run_in_threadpool(
            nutritrace_api.check_token,
            nutritrace_api.effective_url(conn, user_id), tok_raw)
        if not ok:
            conn.commit()
            return RedirectResponse(
                "/settings?" + urlencode({
                    "saved": 1, "tab": "security",
                    "note": f"Jeton non enregistré. {token_note}",
                }) + "#nutritrace",
                status_code=303,
            )
        db.set_setting(conn, user_id, "nutritrace_api_token", tok_raw)
        db.set_setting(conn, user_id, nutritrace_api.API_ERROR_SETTING, "")

    if not (db.get_setting(conn, user_id, "nutritrace_webhook_secret") or "").strip():
        nutritrace_api.ensure_webhook_secret(conn, user_id)

    conn.commit()
    return RedirectResponse(
        "/settings?" + urlencode({
            "saved": 1, "tab": "security",
            "note": ("Configuration NutriTrace enregistrée. " + token_note).strip(),
        }) + "#nutritrace",
        status_code=303,
    )


@app.post("/settings/nutritrace/sync")
async def settings_nutritrace_sync(request: Request):
    """Test API connection and import the last N days from NutriTrace."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    try:
        days = max(1, min(60, int(form.get("days") or 7)))
    except (TypeError, ValueError):
        days = 7

    def _run():
        worker_conn = db.connect()
        try:
            return nutritrace_api.fetch_and_upsert(worker_conn, user_id, days=days)
        finally:
            worker_conn.close()

    try:
        counts = await run_in_threadpool(_run)
        note = (
            f"Synchro NutriTrace ({days} j) OK : {counts['nutrition']} repas, "
            f"{counts['hydration']} eau, {counts['weight']} pesée(s)."
        )
    except Exception as exc:
        note = f"Échec synchro NutriTrace : {exc}"

    return RedirectResponse(
        "/settings?" + urlencode({
            "saved": 1, "tab": "security", "note": note,
        }) + "#nutritrace",
        status_code=303,
    )


def _plain_label(text: str) -> str:
    """A session name compared without case or accents."""
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFD", text.lower())
                   if unicodedata.category(c) != "Mn").strip()


def _planning_changed(conn: sqlite3.Connection, user_id: int) -> dict | None:
    """Today's planning against this morning's decision, labelled, when
    they differ (Today offers to redo the day)."""
    import run_coach

    change = run_coach.planned_change(conn, user_id)
    if change is None:
        return None
    label = lambda t: training.SESSION_LABEL_FR.get(t, t) if t else "repos"
    return {"was": label(change[0]), "now": label(change[1])}


def _replan_in_background(user_id: int) -> None:
    """``run_coach.replan_today`` on its own connection (a background
    task outlives the request's)."""
    import run_coach

    conn = db.connect()
    try:
        user = db.get_user(conn, user_id)
        if user is not None:
            run_coach.replan_today(conn, dict(user))
    except Exception as error:  # noqa: BLE001 -- logged, the page is done
        print(f"replan for user {user_id} failed: {error}")
    finally:
        conn.close()


def _schedule_replan(
    conn: sqlite3.Connection, user_id: int, background: BackgroundTasks,
) -> str | None:
    """Queue today's replan when the planning for today no longer
    matches this morning's decision; the note to show, or None."""
    import run_coach

    change = run_coach.planned_change(conn, user_id)
    if change is None:
        return None
    background.add_task(_replan_in_background, user_id)
    label = training.SESSION_LABEL_FR.get(change[1], "repos") if change[1] else "pas de seance"
    return (f"Seance du jour mise a jour : {label}. La montre, l'agenda et "
            "le message suivent dans une minute ou deux.")


@app.post("/replan")
def replan(request: Request, background: BackgroundTasks):
    """Today's button when the planning changed after the morning run."""
    conn = get_conn()
    user_id = current_user_id(request)
    note = _schedule_replan(conn, user_id, background)
    return RedirectResponse(
        "/" + ("?" + urlencode({"note": note}) if note else ""), status_code=303)


# --- Private body photos ---------------------------------------------------
# Owner-only everywhere: every route goes through body.* functions that
# filter on the session's user id, so a guessed photo id from another
# account answers 404, admins included. No response is cacheable.
_PRIVATE_HEADERS = {
    "Cache-Control": "no-store, private, max-age=0",
    "Pragma": "no-cache",
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "no-referrer",
}


def _body_redirect(note: str | None = None) -> RedirectResponse:
    url = "/body" if not note else "/body?note=" + urllib.parse.quote(note)
    return RedirectResponse(url, status_code=303, headers=_PRIVATE_HEADERS)


def _analyze_in_thread(user_id: int, photo_id: int) -> str | None:
    """Run one analysis on its own connection; returns an error note.

    The model call takes up to a minute or two, so it runs off the event
    loop, and sqlite connections cannot cross threads.
    """
    conn = db.connect()
    try:
        body.analyze_photo(conn, user_id, photo_id)
        return None
    except Exception as error:
        return f"Analyse impossible : {error}"
    finally:
        conn.close()


# --- Meals: a photo of the plate or the menu -> calories and protein ---

def _meal_in_thread(user_id: int, raw: bytes, kind: str) -> str | None:
    """One meal analysis on its own connection; returns an error note."""
    conn = db.connect()
    try:
        meals.analyze(conn, user_id, raw, kind, today_str(conn, user_id))
        return None
    except body.PhotoError as error:
        return str(error)
    except Exception as error:  # noqa: BLE001 -- shown, never a 500
        return f"Analyse impossible : {error}"
    finally:
        conn.close()


def _meals_redirect(note: str | None = None) -> RedirectResponse:
    return RedirectResponse(
        "/repas" + ("?" + urlencode({"note": note}) if note else ""),
        status_code=303,
    )


# --- Sleep: Smart Coach's own reading of the nights ---

# The timeline runs from 21:00 to 09:00 (720 minutes).
SLEEP_AXIS_START_H = 21


def _axis_min(iso: str) -> int:
    when = dt.datetime.fromisoformat(iso)
    minutes = when.hour * 60 + when.minute - SLEEP_AXIS_START_H * 60
    return max(0, min(720, minutes + (1440 if minutes < 0 else 0)))


@app.get("/sommeil", response_class=HTMLResponse)
def sleep_page(request: Request) -> HTMLResponse:
    """The last two weeks of nights: estimate, awakenings, conclusions."""
    conn = get_conn()
    user_id = current_user_id(request)
    today = today_str(conn, user_id)
    report = sleep_analysis.period(conn, user_id, today)
    for night in report["nights"]:
        night["x0"] = _axis_min(night["start_iso"])
        night["x1"] = _axis_min(night["end_iso"])
        for wake in night["wakes"]:
            wake["x"] = min(720, night["x0"] + wake["offset_min"])
        if night["final_wake"]:
            last = night["wakes"][-1]
            night["final_x"] = last["x"]
        night["day_label"] = date_label_fr(night["date"])
    return templates.TemplateResponse(
        request, "sleep.html", {
            "report": report,
            "axis_start_h": SLEEP_AXIS_START_H,
            "brain": coach_brain.compute(conn, user_id, today),
        },
    )


@app.get("/messages", response_class=HTMLResponse)
def messages_page(request: Request) -> HTMLResponse:
    """Every notification of the last 30 days, newest day first."""
    conn = get_conn()
    user_id = current_user_id(request)
    return templates.TemplateResponse(
        request, "messages.html", {
            "days": sent_log.history(conn, user_id, 30, today_str(conn, user_id)),
            "day_label": date_label_fr,
        },
    )


def _week_intake(conn, user_id: int, date: str) -> dict:
    """``{kcal|protein_g|carbs_g|fat_g: [7 values, oldest first]}``."""
    days = [progress.intake_for_date(
                conn, user_id,
                (dt.date.fromisoformat(date) - dt.timedelta(days=n)).isoformat())
            for n in range(7, 0, -1)]
    return {key: [d.get("calories_kcal" if key == "kcal" else key) for d in days]
            for key in ("kcal", "protein_g", "carbs_g", "fat_g")}


@app.get("/repas", response_class=HTMLResponse)
def meals_page(request: Request) -> HTMLResponse:
    """Photograph a meal or a menu; the latest estimates."""
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    nutritrace_api.sync_today_if_stale(conn, user_id, max_age_sec=30)
    # MyFitnessPal may have sent the meal since: counted once.
    meals.match_logged(conn, user_id, date)
    return templates.TemplateResponse(
        request, "meals.html", {
            "meals": meals.recent(conn, user_id),
            "favorites": meals.list_favorites(conn, user_id),
            "bank_events": progress.week_calorie_bank(conn, user_id, date),
            "week_balance": progress.weekly_nutrition_balance(conn, user_id, date),
            "mfp_text": meals.mfp_text,
            "remaining": progress.remaining_today(conn, user_id, date),
            "mfp_goal": mfp_goals.goal(conn, user_id, date),
            # The 7 days before today, per goal, for the tiles' lines:
            # None on a day with nothing logged.
            "week_intake": _week_intake(conn, user_id, date),
            "fixes": nutrition_fixes.active(conn, user_id),
            "nutritrace_on": nutritrace_api.is_configured(conn, user_id),
            # "Envoyer à NutriTrace" needs the API token (writes).
            "nt_push": nutritrace_api.has_api_access(conn, user_id),
            "nt_said": {k: label for k, _, label in nutritrace_api.PUSH_MACROS},
            "yesterday": (dt.date.fromisoformat(date)
                          - dt.timedelta(days=1)).isoformat(),
            "today": date, "note": request.query_params.get("note"),
            "tdee": tdee_engine.compute_tdee(conn, user_id, date),
            "brain": coach_brain.compute(conn, user_id, date),
        },
    )


@app.post("/repas/nutritrace-sync")
async def repas_nutritrace_sync(request: Request):
    """Quick 2-day catch-up pull from NutriTrace from the Meals page."""
    conn = get_conn()
    user_id = current_user_id(request)

    def _run():
        worker_conn = db.connect()
        try:
            return nutritrace_api.fetch_and_upsert(worker_conn, user_id, days=2)
        finally:
            worker_conn.close()

    try:
        counts = await run_in_threadpool(_run)
        note = (
            f"Synchro NutriTrace OK : {counts['nutrition']} repas, "
            f"{counts['hydration']} eau."
        )
    except Exception as exc:
        note = f"Échec synchro NutriTrace : {exc}"

    return RedirectResponse("/repas?" + urlencode({"note": note}), status_code=303)


@app.post("/repas/correction")
async def meals_correction(request: Request, background: BackgroundTasks):
    """A day's totals typed from MyFitnessPal (nutrition_fixes), or one
    removed. Yesterday corrected after the morning run: the message is
    written again from the right figures and sent again."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    today = today_str(conn, user_id)
    date = str(form.get("date") or "")
    try:
        if dt.date.fromisoformat(date) > dt.date.fromisoformat(today):
            raise ValueError
    except ValueError:
        return _meals_redirect("Date invalide.")
    back = _meals_redirect
    if form.get("next") == "home":
        def back(note=None):
            return RedirectResponse(
                "/?" + urlencode({"note": note or ""}) + "#coach-message",
                status_code=303)
    if form.get("action") == "delete":
        nutrition_fixes.remove(conn, user_id, date)
        return back("Correction retirée.")
    try:
        note = nutrition_fixes.set_fix(
            conn, user_id, date, form.get("calories"), form.get("protein_g"),
            form.get("carbs_g"), form.get("fat_g"))
    except ValueError as error:
        return back(str(error))
    yesterday = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    if date == yesterday and latest_coach_entry(conn, user_id, today):
        background.add_task(_rewrite_morning, user_id, today)
        note += (" Le message du matin est réécrit avec ces chiffres et "
                 "renvoyé sur ton téléphone dans une minute.")
    return back(note)


def _rewrite_morning(user_id: int, date: str) -> None:
    import run_coach

    conn = db.connect()
    try:
        run_coach.rewrite_message(
            conn, user_id, date,
            send_note="Message du matin corrige : tes repas d'hier sont a jour.")
    except Exception as error:  # noqa: BLE001 -- the correction is saved anyway
        print(f"morning rewrite for user {user_id} failed: {error}")
    finally:
        conn.close()


@app.post("/repas/objectif-mfp")
def meals_goal_typed(request: Request):
    """The person typed today's targets into MyFitnessPal's goals."""
    conn = get_conn()
    user_id = current_user_id(request)
    if not mfp_goals.mark_typed(conn, user_id, today_str(conn, user_id)):
        return _meals_redirect("Objectif pas encore calculable.")
    return _meals_redirect("Noté : tu seras prévenu quand il bougera.")


@app.post("/repas/upload")
async def meals_upload(request: Request):
    """Analyse one photo (never stored: only the estimate is kept)."""
    user_id = current_user_id(request)
    form = await request.form()
    upload = form.get("photo")
    if upload is None or not hasattr(upload, "read"):
        return _meals_redirect("Aucune photo reçue.")
    raw = await upload.read(body.MAX_UPLOAD_BYTES + 1)
    note = await run_in_threadpool(
        _meal_in_thread, user_id, raw, str(form.get("kind", "plate")),
    )
    return _meals_redirect(note)


@app.post("/repas/share")
async def meals_share(request: Request):
    """PWA Share Target entrypoint for photos shared from Android gallery/camera."""
    user_id = current_user_id(request)
    form = await request.form()
    upload = form.get("photo")
    if upload is None or not hasattr(upload, "read"):
        return _meals_redirect("Aucune photo partagée.")
    raw = await upload.read(body.MAX_UPLOAD_BYTES + 1)
    note = await run_in_threadpool(_meal_in_thread, user_id, raw, "plate")
    return _meals_redirect(note or "Photo analysée.")


def _meal_text_in_thread(user_id: int, description: str) -> str | None:
    conn = db.connect()
    try:
        meals.analyze_text(conn, user_id, description, today_str(conn, user_id))
        return None
    except ValueError as error:
        return str(error)
    except Exception as error:  # noqa: BLE001
        return f"Estimation impossible : {error}"
    finally:
        conn.close()


@app.post("/repas/text")
async def meals_text(request: Request):
    """Manual quick macro entry OR AI estimation from a plain-text description."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    date = today_str(conn, user_id)
    kcal_raw = str(form.get("kcal") or "").strip()
    if kcal_raw:
        try:
            added = meals.quick_add_manual(
                conn, user_id,
                str(form.get("name") or "Repas rapide"),
                int(float(kcal_raw)),
                int(float(form.get("protein_g") or 0)),
                int(float(form.get("carbs_g") or 0)),
                int(float(form.get("fat_g") or 0)),
                date,
                save_as_favorite=("save_fav" in form),
            )
            return _meals_redirect(f"Ajouté : {added['name']} ({added['kcal']} kcal).")
        except (ValueError, TypeError) as error:
            return _meals_redirect(str(error))
    desc = str(form.get("description") or "").strip()
    note = await run_in_threadpool(_meal_text_in_thread, user_id, desc)
    return _meals_redirect(note or "Repas estimé ci-dessous.")


@app.post("/repas/favorites/add")
async def meals_favorite_add(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    try:
        meals.save_favorite(
            conn, user_id,
            str(form.get("name") or ""),
            int(float(form.get("kcal") or 0)),
            int(float(form.get("protein_g") or 0)),
            int(float(form.get("carbs_g") or 0)),
            int(float(form.get("fat_g") or 0)),
        )
        return _meals_redirect("Favori enregistré.")
    except (ValueError, TypeError) as error:
        return _meals_redirect(str(error))


@app.post("/repas/favorites/{fav_id}/log")
async def meals_favorite_log(fav_id: int, request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    try:
        portion = float(form.get("portion") or 1.0)
    except (TypeError, ValueError):
        portion = 1.0
    res = meals.log_favorite(conn, user_id, fav_id, today_str(conn, user_id), portion=portion)
    if not res:
        return _meals_redirect("Favori introuvable.")
    return _meals_redirect(f"Ajouté : {res['name']} ({res['kcal']} kcal).")


@app.post("/repas/favorites/{fav_id}/delete")
def meals_favorite_delete(fav_id: int, request: Request):
    meals.delete_favorite(get_conn(), current_user_id(request), fav_id)
    return _meals_redirect("Favori supprimé.")


@app.post("/repas/bank/add")
async def meals_bank_add(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    try:
        progress.add_calorie_bank(
            conn, user_id,
            str(form.get("event_date") or today_str(conn, user_id)),
            int(float(form.get("extra_kcal") or 0)),
            str(form.get("label") or ""),
        )
        return _meals_redirect("Lissage hebdomadaire activé.")
    except (ValueError, TypeError) as error:
        return _meals_redirect(str(error))


@app.post("/repas/bank/{bank_id}/delete")
def meals_bank_delete(bank_id: int, request: Request):
    progress.delete_calorie_bank(get_conn(), current_user_id(request), bank_id)
    return _meals_redirect("Lissage retiré.")


_NT_SLOT_SAID = ("petit-déjeuner", "déjeuner", "dîner", "collation")


def _push_meal_in_thread(user_id: int, meal_id: int, portion: float) -> str:
    """Send one estimate to NutriTrace on its own connection; the note shown."""
    conn = db.connect()
    try:
        sent = nutritrace_api.push_estimate(conn, user_id, meal_id, portion)
    except nutritrace_api.PushError as error:
        return str(error)
    except Exception as error:  # noqa: BLE001 -- shown, never a 500
        return f"Envoi à NutriTrace impossible : {error}"
    finally:
        conn.close()
    said = {k: label for k, _, label in nutritrace_api.PUSH_MACROS}
    grams = ", ".join(f"{g:g} g de {said[k]}" for k, g in sent["sent"].items())
    note = f"Envoyé à NutriTrace ({_NT_SLOT_SAID[sent['meal']]}) : {grams}."
    if not sent["synced"]:
        note += " Il arrive dans ta journée à la prochaine synchro."
    return note


@app.post("/repas/{meal_id}/{action}")
async def meals_action(meal_id: int, action: str, request: Request):
    """Add an estimate (with optional portion), take it back out, save favorite, or delete."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    if action == "add":
        try:
            portion = float(form.get("portion") or 1.0)
        except (TypeError, ValueError):
            portion = 1.0
        if not meals.add_to_day(conn, user_id, meal_id, portion=portion):
            return _meals_redirect("Rien à ajouter pour cette estimation.")
        return _meals_redirect("Ajouté à ta journée.")
    if action == "favorite":
        row = conn.execute(
            "SELECT analysis FROM meal_estimates WHERE id = ? AND user_id = ?",
            (meal_id, user_id),
        ).fetchone()
        if row:
            analysis = json.loads(row["analysis"])
            tot = analysis.get("total") or {}
            items = [i.get("name") for i in analysis.get("items") or [] if i.get("name")]
            name = ", ".join(items[:2]) or "Repas favori"
            if tot.get("kcal"):
                meals.save_favorite(
                    conn, user_id, name, tot["kcal"],
                    tot.get("protein_g", 0), tot.get("carbs_g", 0), tot.get("fat_g", 0),
                )
                return _meals_redirect(f"Enregistré dans tes favoris : {name}.")
        return _meals_redirect("Impossible de mettre en favori.")
    if action == "nutritrace":
        try:
            portion = float(form.get("portion") or 1.0)
        except (TypeError, ValueError):
            portion = 1.0
        return _meals_redirect(await run_in_threadpool(
            _push_meal_in_thread, user_id, meal_id, portion))
    if action == "remove":
        sent = conn.execute(
            "SELECT nutritrace_sent FROM meal_estimates WHERE id = ? AND "
            "user_id = ?", (meal_id, user_id)).fetchone()
        if sent and sent["nutritrace_sent"]:
            return _meals_redirect(
                "Ce repas est dans NutriTrace : supprime ses lignes là-bas "
                "(Smart Coach suit NutriTrace).")
        meals.remove_from_day(conn, user_id, meal_id)
        return _meals_redirect("Retiré de ta journée.")
    if action == "delete":
        meals.delete(conn, user_id, meal_id)
    return _meals_redirect()


@app.get("/bilan", response_class=HTMLResponse)
def weekly_review_page(request: Request) -> HTMLResponse:
    """Sunday Review / Bilan hebdomadaire with next-week priority."""
    conn = get_conn()
    user_id = current_user_id(request)
    today = today_str(conn, user_id)
    ref = str(request.query_params.get("date") or "").strip() or today
    try:
        dt.date.fromisoformat(ref)
    except ValueError:
        ref = today
    review = weekly_review.build_review(conn, user_id, ref)
    ref_d = dt.date.fromisoformat(ref)
    prev_date = (ref_d - dt.timedelta(days=7)).isoformat()
    next_cand = (ref_d + dt.timedelta(days=7)).isoformat()
    next_date = next_cand if next_cand <= today else None
    return templates.TemplateResponse(
        request, "weekly_review.html", {
            "review": review,
            "ref_date": ref,
            "prev_date": prev_date,
            "next_date": next_date,
            "day_label": date_label_fr,
        },
    )


@app.get("/rapport-medical", response_class=HTMLResponse)
def medical_report_page(request: Request) -> HTMLResponse:
    """Print-ready 30/90-day clinical summary for physician or physio consultation."""
    conn = get_conn()
    user_id = current_user_id(request)
    today = today_str(conn, user_id)
    days = 90 if request.query_params.get("days") == "90" else 30
    start = (dt.date.fromisoformat(today) - dt.timedelta(days=days - 1)).isoformat()
    dates = [
        (dt.date.fromisoformat(today) - dt.timedelta(days=n)).isoformat()
        for n in range(days - 1, -1, -1)
    ]

    rhr_map = {
        r["local_date"]: float(r["bpm"])
        for r in conn.execute(
            "SELECT local_date, MIN(bpm) AS bpm FROM resting_heart_rate "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? GROUP BY local_date",
            (user_id, start, today),
        ) if r["bpm"] is not None
    }
    hrv_map = {
        r["local_date"]: float(r["last_night_avg"])
        for r in conn.execute(
            "SELECT local_date, last_night_avg FROM garmin_hrv "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND last_night_avg IS NOT NULL",
            (user_id, start, today),
        )
    }
    weight_map = {
        r["local_date"]: round(float(r["kg"]), 1)
        for r in conn.execute(
            "SELECT local_date, AVG(kg) AS kg FROM weight "
            "WHERE user_id = ? AND local_date BETWEEN ? AND ? GROUP BY local_date",
            (user_id, start, today),
        ) if r["kg"] is not None
    }
    sleep_rows = conn.execute(
        "SELECT local_date, sleep_score, start_utc, end_utc FROM sleep_sessions "
        "WHERE user_id = ? AND local_date BETWEEN ? AND ? AND end_utc > start_utc",
        (user_id, start, today),
    ).fetchall()
    sleep_h = [
        (dt.datetime.fromisoformat(r["end_utc"]) - dt.datetime.fromisoformat(r["start_utc"])).total_seconds() / 3600
        for r in sleep_rows
    ]
    sleep_s = [float(r["sleep_score"]) for r in sleep_rows if r["sleep_score"] is not None]

    med_hist = meds.history(conn, user_id, today, days=days)
    active_med_list = {m["id"]: m for m in meds.list_meds(conn, user_id)}
    med_rows = [
        {
            **m,
            "dose": (active_med_list.get(m["med_id"]) or {}).get("dose", ""),
            "pct": round(100 * m["taken"] / m["planned"]) if m["planned"] else None,
        }
        for m in med_hist
    ]

    w_vals = [weight_map[d] for d in sorted(weight_map)]
    rhr_vals = list(rhr_map.values())
    hrv_vals = list(hrv_map.values())

    tag_counts: dict[str, int] = {}
    for _d, tset in life_modes.tags_in_range(conn, user_id, start, today).items():
        for tk in tset:
            tag_counts[tk] = tag_counts.get(tk, 0) + 1
    top_tags = [
        {"label": life_modes.TAG_KEYS.get(k, {}).get("label", k), "count": c}
        for k, c in sorted(tag_counts.items(), key=lambda kv: -kv[1]) if k in life_modes.TAG_KEYS
    ]

    resp = templates.TemplateResponse(
        request, "medical_report.html", {
            "username": request.session.get("username"),
            "today": today,
            "today_label": date_label_fr(today),
            "start": start,
            "days": days,
            "age": db.get_setting(conn, user_id, "age_years"),
            "height_cm": db.get_setting(conn, user_id, "height_cm"),
            "sex": db.get_setting(conn, user_id, "sex"),
            "rhr_avg": round(sum(rhr_vals) / len(rhr_vals), 1) if rhr_vals else None,
            "rhr_min": round(min(rhr_vals)) if rhr_vals else None,
            "rhr_max": round(max(rhr_vals)) if rhr_vals else None,
            "rhr_series": [rhr_map.get(d) for d in dates],
            "hrv_avg": round(sum(hrv_vals) / len(hrv_vals), 1) if hrv_vals else None,
            "hrv_series": [hrv_map.get(d) for d in dates],
            "weight_start": w_vals[0] if w_vals else None,
            "weight_end": w_vals[-1] if w_vals else None,
            "weight_series": [weight_map.get(d) for d in dates],
            "waist_trend": waist.trend(conn, user_id, today),
            "sleep_avg_h": round(sum(sleep_h) / len(sleep_h), 1) if sleep_h else None,
            "sleep_avg_score": round(sum(sleep_s) / len(sleep_s)) if sleep_s else None,
            "med_rows": med_rows,
            "active_injuries": life_modes.active_injuries(conn, user_id, today),
            "top_tags": top_tags,
            "period_stats": metrics.period_stats(conn, user_id, today, days),
            "biomarkers": longevity.list_biomarkers(conn, user_id),
            "latest_bp": longevity.latest_blood_pressure(conn, user_id),
        },
    )
    resp.headers.update(_PRIVATE_HEADERS)
    return resp


@app.get("/body", response_class=HTMLResponse)
def body_page(request: Request) -> HTMLResponse:
    """The private body tab: photos (blurred until tapped) and analyses."""
    conn = get_conn()
    user_id = current_user_id(request)
    photos = body.list_photos(conn, user_id)
    # The latest usable analysis drives the "to develop" map and the
    # concrete moves from the exercise library at today's levels.
    latest = next(
        (p["analysis"] for p in photos
         if p["analysis"] and p["analysis"].get("usable")), None,
    )
    focus = body.focus_muscles(latest)
    levels = {
        st: training.get_level(conn, user_id, st)
        for st in training.SESSION_LABEL_FR
    }
    response = templates.TemplateResponse(
        request, "body.html", {
            "photos": photos,
            "focus_fig": bodymap.focus_figure(
                focus, bodymap.gender_for(db.get_setting(conn, user_id, "sex")),
            ) if focus else {},
            "focus_labels": [muscles.MUSCLES[m] for m in focus],
            "focus_moves": exercise_library.for_muscles(
                focus, levels,
                equipment=exercise_library.equipment_for(conn, user_id),
            ),
            "poses": body.POSES,
            "waist_history": waist.history(conn, user_id, 12),
            "waist_trend": waist.trend(conn, user_id, today_str(conn, user_id)),
            "waist_reading": waist.READING_FR,
            "today": today_str(conn, user_id),
            "note": request.query_params.get("note"),
            "username": request.session.get("username"),
        },
    )
    response.headers.update(_PRIVATE_HEADERS)
    return response


@app.post("/body/waist")
async def body_waist(request: Request):
    """Record a waist measure (cm) for a day, today by default."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    date = str(form.get("date") or today_str(conn, user_id))
    try:
        dt.date.fromisoformat(date)
    except ValueError:
        date = today_str(conn, user_id)
    if str(form.get("delete") or "") == "1":
        waist.delete(conn, user_id, date)
        note = "Mesure supprimée."
    elif waist.record(conn, user_id, date, form.get("cm") or ""):
        note = "Tour de taille enregistré."
    else:
        note = (f"Tour de taille non enregistré : entre {waist.MIN_CM:g} "
                f"et {waist.MAX_CM:g} cm.")
    return RedirectResponse("/body?note=" + urllib.parse.quote(note) + "#taille",
                            status_code=303)


@app.post("/body/upload")
async def body_upload(request: Request):
    """Store a photo (encrypted, metadata stripped), analyse if asked."""
    conn = get_conn()
    user_id = current_user_id(request)
    form = await request.form()
    upload = form.get("photo")
    if "is_me" not in form:
        return _body_redirect(
            "Coche la case confirmant que c'est toi, adulte, sur la photo."
        )
    if upload is None or not hasattr(upload, "read"):
        return _body_redirect("Aucune photo recue.")
    raw = await upload.read(body.MAX_UPLOAD_BYTES + 1)
    try:
        photo_id = body.store_photo(
            conn, user_id, raw, str(form.get("pose", "front")),
            today_str(conn, user_id),
        )
    except body.PhotoError as error:
        return _body_redirect(str(error))
    if "analyze" in form:
        note = await run_in_threadpool(_analyze_in_thread, user_id, photo_id)
        if note:
            return _body_redirect(note)
    return _body_redirect()


@app.get("/body/photo/{photo_id}")
def body_photo(request: Request, photo_id: int) -> Response:
    """The decrypted image, for its owner only, never cached."""
    conn = get_conn()
    try:
        jpeg = body.read_photo(conn, current_user_id(request), photo_id)
    except body.PhotoError:
        jpeg = None
    if jpeg is None:
        return Response(status_code=404, headers=_PRIVATE_HEADERS)
    return Response(
        jpeg, media_type="image/jpeg",
        headers={**_PRIVATE_HEADERS, "X-Content-Type-Options": "nosniff",
                 "Content-Disposition": "inline"},
    )


@app.post("/body/{photo_id}/analyze")
async def body_analyze(request: Request, photo_id: int):
    """(Re)run the analysis of one photo -- the photo is sent to the model."""
    user_id = current_user_id(request)
    note = await run_in_threadpool(_analyze_in_thread, user_id, photo_id)
    return _body_redirect(note)


@app.post("/body/{photo_id}/delete")
def body_delete(request: Request, photo_id: int):
    """Delete one photo: the encrypted file and its row."""
    conn = get_conn()
    body.delete_photo(conn, current_user_id(request), photo_id)
    return _body_redirect("Photo supprimee.")


@app.post("/body/delete-all")
def body_delete_all(request: Request):
    """Delete every photo of the logged-in user."""
    conn = get_conn()
    count = body.delete_all(conn, current_user_id(request))
    return _body_redirect(f"{count} photo(s) supprimee(s).")


# --- Lumen OS Adaptive Engines & Quick Capture APIs ---

def _wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    ctype = request.headers.get("content-type", "")
    return (
        "application/json" in accept
        or ctype.startswith("application/json")
        or request.headers.get("x-requested-with") == "fetch"
    )


async def _read_payload(request: Request) -> dict:
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    try:
        form = await request.form()
        return {k: v for k, v in form.items()}
    except Exception:
        return {}


def _safe_next(raw: object, default_url: str) -> str:
    val = str(raw or "").strip()
    if val.startswith("/") and not val.startswith("//"):
        return val
    return default_url


def _redirect_back(request: Request, payload: dict, default_url: str, note: str | None = None) -> RedirectResponse:
    target = _safe_next(payload.get("next"), default_url)
    if note:
        sep = "&" if "?" in target else "?"
        base, *frag = target.split("#", 1)
        url = f"{base}{sep}{urlencode({'note': note})}"
        if frag:
            url += f"#{frag[0]}"
        return RedirectResponse(url, status_code=303)
    return RedirectResponse(target, status_code=303)


def _as_bool(val: object) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes", "oui", "on")


@app.get("/api/brain/state")
def api_brain_state(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    state = coach_brain.compute(conn, user_id, date)
    return JSONResponse({
        **state,
        "recent_captures": experiments.recent_captures(conn, user_id, limit=8),
    })


@app.post("/api/brain/signals")
async def api_brain_signals(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    fields: dict = {}
    notes: list[str] = []

    if "storm_mode" in payload and str(payload["storm_mode"]).strip().lower() in ("normal", "cognitive", "illness"):
        fields["storm_mode"] = str(payload["storm_mode"]).strip().lower()
        notes.append(f"Bouclier {fields['storm_mode']}")
    elif "illness_mode" in payload:
        ill = _as_bool(payload["illness_mode"])
        fields["storm_mode"] = "illness" if ill else "normal"
        notes.append("Mode maladie activé" if ill else "Mode normal rétabli")

    if "meeting_hours" in payload and str(payload["meeting_hours"]).strip() != "":
        try:
            mh = max(0, min(14, int(float(str(payload["meeting_hours"]).replace(",", ".")))))
            fields["meeting_hours"] = mh
            notes.append(f"Réunions {mh} h")
        except (TypeError, ValueError):
            pass

    if "last_coffee_hhmm" in payload or "last_coffee_time" in payload:
        raw_c = payload.get("last_coffee_hhmm", payload.get("last_coffee_time"))
        hhmm = str(raw_c or "").strip() or None
        fields["last_coffee_hhmm"] = hhmm
        notes.append(f"Dernier café {hhmm or 'effacé'}")

    if "desk_hours" in payload and str(payload["desk_hours"]).strip() != "":
        try:
            dh = max(0, min(16, int(float(str(payload["desk_hours"]).replace(",", ".")))))
            db.set_setting(conn, user_id, "desk_hours_default", str(dh))
            notes.append(f"Bureau {dh} h/j")
        except (TypeError, ValueError):
            pass

    tzp = str(payload.get("tz_preset") or payload.get("tz_shift_preset") or "").strip()
    if tzp and tzp in coach_brain.TZ_PRESETS:
        db.set_setting(conn, user_id, "tz_shift_preset", tzp)
        notes.append(f"Rythme {coach_brain.TZ_PRESETS[tzp]['label']}")

    if "mental_stress" in payload and str(payload["mental_stress"]).strip() != "":
        try:
            lvl = int(float(str(payload["mental_stress"]).replace(",", ".")))
            cur_tags = life_modes.tags_for_date(conn, user_id, date)
            want_stress = lvl >= 6
            if want_stress != ("stress_pro" in cur_tags):
                life_modes.toggle_tag(conn, user_id, date, "stress_pro")
            notes.append(f"Charge mentale {lvl}/10")
        except (TypeError, ValueError):
            pass

    if fields:
        coach_brain.update_day_signals(conn, user_id, date, **fields)
    if notes:
        coach_brain.record_adaptation(conn, user_id, date, "Signaux ajustés", " · ".join(notes))

    brain = coach_brain.compute(conn, user_id, date)
    if _wants_json(request):
        return JSONResponse({"ok": True, "brain": brain})
    return _redirect_back(request, payload, "/trends#storm", ", ".join(notes) or None)


@app.post("/api/brain/approve-sync")
async def api_brain_approve_sync(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    username = request.session.get("username", "")
    date = today_str(conn, user_id)
    conn.close()
    payload = await _read_payload(request)
    sync_key = str(payload.get("sync_key") or "refresh")[:64]

    def _run():
        worker_conn = db.connect()
        try:
            done = coach_brain.approve_sync(
                worker_conn, user_id, date, sync_key, username)
            brain = coach_brain.compute(worker_conn, user_id, date)
            return done, brain
        finally:
            worker_conn.close()

    done, brain = await run_in_threadpool(_run)
    if _wants_json(request):
        return JSONResponse({"ok": True, "brain": brain, "pushed": done["pushed"]})
    return _redirect_back(
        request, payload, "/",
        f"Adaptation appliquée. {done['pushed']}".strip())


@app.post("/api/brain/override")
async def api_brain_override(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    username = request.session.get("username", "")
    date = today_str(conn, user_id)
    conn.close()
    payload = await _read_payload(request)
    undo_kind = str(payload.get("undo_kind") or "manual")[:40]

    def _run():
        worker_conn = db.connect()
        try:
            done = coach_brain.apply_override(
                worker_conn, user_id, date, undo_kind, username)
            brain = coach_brain.compute(worker_conn, user_id, date)
            return done, brain
        finally:
            worker_conn.close()

    done, brain = await run_in_threadpool(_run)
    if _wants_json(request):
        return JSONResponse({"ok": True, "brain": brain, "pushed": done["pushed"]})
    return _redirect_back(
        request, payload, "/",
        f"Adaptation annulée pour aujourd'hui. {done['pushed']}".strip())


@app.post("/api/brain/overrides/clear")
async def api_brain_overrides_clear(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    coach_brain.clear_overrides(conn, user_id, date)
    brain = coach_brain.compute(conn, user_id, date)
    if _wants_json(request):
        return JSONResponse({"ok": True, "brain": brain})
    return _redirect_back(request, payload, "/", "Protections réactivées.")


@app.post("/api/quick-capture")
async def api_quick_capture_session(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    text = str(payload.get("text") or "").strip()
    if not text:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Texte requis."}, status_code=400)
        return _redirect_back(request, payload, "/", "Capture vide.")
    res = experiments.parse_and_apply(conn, user_id, text, date, source="Web")
    brain = coach_brain.compute(conn, user_id, date)
    if _wants_json(request):
        return JSONResponse({"ok": True, "capture": res, "brain": brain})
    return _redirect_back(request, payload, "/", res.get("summary") or "Capture enregistrée.")


@app.post("/api/quick-capture/{username}", name="quick_capture_webhook")
async def quick_capture_webhook(username: str, request: Request):
    conn = get_conn()
    row = conn.execute(
        "SELECT id FROM users WHERE username = ? AND approved = 1",
        (username,),
    ).fetchone()
    if not row:
        return JSONResponse({"error": "unknown user"}, status_code=404)
    user_id = row["id"]

    expected = (db.get_setting(conn, user_id, "quick_capture_token") or "").strip()
    auth_hdr = (request.headers.get("authorization") or "").strip()
    provided = ""
    if auth_hdr.lower().startswith("bearer "):
        provided = auth_hdr[7:].strip()
    else:
        provided = (request.headers.get("x-capture-token") or "").strip()
    if not expected or not provided or not hmac.compare_digest(expected, provided):
        return JSONResponse({"error": "invalid token"}, status_code=401)

    raw_bytes = await request.body()
    text = ""
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            body_obj = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(body_obj, dict):
                text = str(body_obj.get("text") or "").strip()
            elif isinstance(body_obj, str):
                text = body_obj.strip()
        except (UnicodeDecodeError, json.JSONDecodeError):
            text = ""
    else:
        text = raw_bytes.decode("utf-8", errors="ignore").strip()
    if not text:
        return JSONResponse({"error": "empty text"}, status_code=400)

    date = today_str(conn, user_id)
    res = experiments.parse_and_apply(conn, user_id, text, date, source="Shortcut")
    return JSONResponse({"ok": True, **res})


@app.post("/settings/capture-token/regenerate")
def regenerate_capture_token(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    experiments.ensure_capture_token(conn, user_id, regenerate=True)
    return RedirectResponse(
        "/settings?" + urlencode({"note": "Jeton Capture rapide régénéré."}) + "#quick-capture",
        status_code=303,
    )


@app.post("/api/tdee/apply")
async def api_tdee_apply(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    try:
        delta = int(payload.get("delta_kcal") or 0)
    except (TypeError, ValueError):
        delta = 0
    force = _as_bool(payload.get("force"))
    res = tdee_engine.apply_adjustment(conn, user_id, delta, date, force=force)
    if _wants_json(request):
        return JSONResponse({"ok": res.get("applied", False), **res})
    return _redirect_back(request, payload, "/progress", res.get("reason") or "Ajustement TDEE appliqué.")


@app.post("/api/tdee/reset")
async def api_tdee_reset(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    res = tdee_engine.reset_adjustment(conn, user_id, date)
    if _wants_json(request):
        return JSONResponse({"ok": True, **res})
    return _redirect_back(request, payload, "/progress", "Offset TDEE réinitialisé.")


@app.post("/api/longevity/phase")
async def api_longevity_phase(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    phase = str(payload.get("phase") or "").strip().lower()
    try:
        weeks = int(payload.get("weeks") or 12)
    except (TypeError, ValueError):
        weeks = 12
    try:
        state = longevity.set_phase(conn, user_id, phase, date, weeks=weeks)
    except ValueError as error:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return _redirect_back(request, payload, "/programme", str(error))
    if _wants_json(request):
        return JSONResponse({"ok": True, "periodization": state})
    return _redirect_back(request, payload, "/programme", f"Phase activée : {state['label']}.")


@app.post("/api/longevity/biomarkers")
async def api_longevity_add_biomarker(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    marker_key = str(payload.get("marker_key") or "").strip()
    name = str(payload.get("name") or "").strip()
    unit = str(payload.get("unit") or "").strip()
    local_date = str(payload.get("local_date") or date).strip() or date
    note = str(payload.get("note") or "").strip()
    opt_low = payload.get("opt_low")
    opt_high = payload.get("opt_high")
    try:
        val = float(str(payload.get("value") or "").replace(",", "."))
        low_f = float(str(opt_low).replace(",", ".")) if str(opt_low or "").strip() else None
        high_f = float(str(opt_high).replace(",", ".")) if str(opt_high or "").strip() else None
        bid = longevity.add_biomarker(
            conn, user_id, local_date, name, val, unit,
            marker_key=marker_key, opt_low=low_f, opt_high=high_f, note=note,
        )
    except (TypeError, ValueError) as error:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return _redirect_back(request, payload, "/trends#biomarkers", str(error))
    if _wants_json(request):
        return JSONResponse({"ok": True, "id": bid, "biomarkers": longevity.list_biomarkers(conn, user_id)})
    return _redirect_back(request, payload, "/trends#biomarkers", "Biomarqueur enregistré.")


@app.post("/api/longevity/biomarkers/{marker_id}/delete")
async def api_longevity_delete_biomarker(request: Request, marker_id: int):
    conn = get_conn()
    user_id = current_user_id(request)
    payload = await _read_payload(request)
    deleted = longevity.delete_biomarker(conn, user_id, marker_id)
    if _wants_json(request):
        return JSONResponse({"ok": deleted})
    return _redirect_back(request, payload, "/trends#biomarkers")


@app.post("/api/longevity/bp")
async def api_longevity_add_bp(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    local_date = str(payload.get("local_date") or date).strip() or date
    note = str(payload.get("note") or "").strip()
    try:
        sys_v = int(payload.get("systolic") or 0)
        dia_v = int(payload.get("diastolic") or 0)
        pulse_raw = str(payload.get("pulse") or "").strip()
        pulse_v = int(pulse_raw) if pulse_raw else None
        bid = longevity.add_blood_pressure(conn, user_id, local_date, sys_v, dia_v, pulse=pulse_v, note=note)
    except (TypeError, ValueError) as error:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return _redirect_back(request, payload, "/trends#biomarkers", str(error))
    if _wants_json(request):
        return JSONResponse({"ok": True, "id": bid, "latest_bp": longevity.latest_blood_pressure(conn, user_id)})
    return _redirect_back(request, payload, "/trends#biomarkers", "Tension artérielle enregistrée.")


@app.post("/api/joints/set")
async def api_joints_set(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    joint_key = str(payload.get("joint_key") or "").strip()
    note = str(payload.get("note") or "").strip()
    try:
        severity = int(payload.get("severity") if payload.get("severity") is not None else 0)
        status = joint_prehab.set_joint(conn, user_id, date, joint_key, severity, note=note)
    except (TypeError, ValueError) as error:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return _redirect_back(request, payload, "/muscles#joints", str(error))
    desk_h = int(db.get_setting(conn, user_id, "desk_hours_default") or 8)
    prehab = joint_prehab.build_prehab_routine(status, desk_h)
    brain = coach_brain.compute(conn, user_id, date)
    if _wants_json(request):
        return JSONResponse({"ok": True, "status": status, "prehab": prehab, "brain": brain})
    return _redirect_back(request, payload, "/muscles#joints", "État articulaire mis à jour.")


@app.post("/api/joints/form-cue")
async def api_joints_form_cue(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    payload = await _read_payload(request)
    exercise_key = str(payload.get("exercise_key") or "").strip()
    cue = str(payload.get("cue") or "").strip()
    if not exercise_key or not cue:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Exercice et repère requis."}, status_code=400)
        return _redirect_back(request, payload, "/muscles#form-cues", "Exercice et repère requis.")
    joint_prehab.set_form_cue(conn, user_id, exercise_key, cue)
    if _wants_json(request):
        return JSONResponse({"ok": True, "form_cues": joint_prehab.list_form_cues(conn, user_id)})
    return _redirect_back(request, payload, "/muscles#form-cues", "Repère technique enregistré.")


@app.post("/api/experiments/start")
async def api_experiments_start(request: Request):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    protocol_key = str(payload.get("protocol_key") or "").strip()
    title = str(payload.get("title") or "").strip()
    try:
        target_days = int(payload.get("target_days") or 14)
    except (TypeError, ValueError):
        target_days = 14
    if protocol_key and not title:
        preset = next((p for p in experiments.PRESETS if p["key"] == protocol_key), None)
        if preset:
            title = preset["title"]
            target_days = preset.get("target_days", target_days)
    try:
        exp_id = experiments.start_experiment(
            conn, user_id, title, date, protocol_key=protocol_key, target_days=target_days,
        )
    except ValueError as error:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return _redirect_back(request, payload, "/trends#experiments", str(error))
    if _wants_json(request):
        return JSONResponse({"ok": True, "id": exp_id, "experiment": experiments.active_experiment(conn, user_id, date)})
    return _redirect_back(request, payload, "/trends#experiments", "Expérience N=1 démarrée.")


@app.post("/api/experiments/{exp_id}/log")
async def api_experiments_log(request: Request, exp_id: int):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    adhered = _as_bool(payload.get("adhered", "1"))
    note = str(payload.get("note") or "").strip()
    try:
        exp = experiments.log_day(conn, user_id, exp_id, date, adhered=adhered, note=note)
    except ValueError as error:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return _redirect_back(request, payload, "/trends#experiments", str(error))
    if _wants_json(request):
        return JSONResponse({"ok": True, "experiment": exp})
    return _redirect_back(request, payload, "/trends#experiments", "Jour enregistré.")


@app.post("/api/experiments/{exp_id}/graduate")
async def api_experiments_graduate(request: Request, exp_id: int):
    conn = get_conn()
    user_id = current_user_id(request)
    date = today_str(conn, user_id)
    payload = await _read_payload(request)
    try:
        res = experiments.graduate_experiment(conn, user_id, exp_id, date)
    except ValueError as error:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        return _redirect_back(request, payload, "/trends#experiments", str(error))
    if _wants_json(request):
        return JSONResponse({"ok": True, **res, "playbook": experiments.list_playbook(conn, user_id)})
    return _redirect_back(request, payload, "/trends#experiments", "Expérience graduée vers le Playbook.")


@app.post("/api/playbook/{rule_id}/delete")
async def api_playbook_delete(request: Request, rule_id: int):
    conn = get_conn()
    user_id = current_user_id(request)
    payload = await _read_payload(request)
    deleted = experiments.delete_playbook_rule(conn, user_id, rule_id)
    if _wants_json(request):
        return JSONResponse({"ok": deleted})
    return _redirect_back(request, payload, "/trends#experiments")


