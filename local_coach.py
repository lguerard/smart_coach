#!/usr/bin/env python3
"""The morning message written by the model on the person's own server.

Same Ollama as the chat (``ASSISTANT_OLLAMA_URL``, ``assistant.py``), and
the same rule as every other writer: the code decides, the model words.
Two things are different here, because nothing leaves the house:

* **It may read everything.** On top of the brief it gets the dossier
  (``coach_dossier``), and before writing it can look further by itself
  with the chat's read-only tools, a few calls at most. Medicines are
  left out: the message goes out as a phone notification.
* **Its figures are checked.** A small model makes numbers up. Every
  number of the message has to exist in what it was given; it is asked
  once to correct itself, then the sentences still wrong are cut. A
  message with too little left is not sent: the plain one is.

The context size is the chat's (``assistant.NUM_CTX``): another one would
make a shared Ollama reload its model. So the prompt, the brief, the
dossier and the answer are fitted into it.
"""

import json
import os
import re
import sys
import time
from typing import Callable, Optional

import assistant
import coach_dossier

MODEL = os.environ.get("COACH_OLLAMA_MODEL", "").strip() or assistant.MODEL
RESEARCH_ROUNDS = 3
RESEARCH_CALLS = 5
RESEARCH_SEC = 90
WRITE_SEC = 240
FINDING_CHARS = 1100
# French runs about 3.3 characters a token on these models: counted
# short, the end of the prompt -- the brief -- would silently be lost.
CHARS_PER_TOKEN = 3.2
MIN_WORDS = 60
# Kept free for the message sent back with its wrong figures.
FIX_CHARS = 2000
# Never read for the message, whatever the model asks.
PRIVATE_TOOLS = {"medicaments"}
PRIVATE_TABLES = {"medicaments", "prises_medicaments"}

DOSSIER_FR = (
    "\n- dossier : tout ce que le coach sait de lui, en plus du brief : "
    "ses derniers jours un par un (la nuit citee est celle qui precede le "
    "jour), son poids face a son assiette, ses seances, ce que ses donnees "
    "ont montre, ce que ses retours ont appris, ce que tu lui as deja dit "
    "ces jours-ci, et recherches = ce que tu es alle lire toi-meme. "
    "Sers-t'en pour que le message soit VRAIMENT le sien : choisis UN ou "
    "DEUX faits du dossier, ceux qui l'aident le plus aujourd'hui (une "
    "habitude, un lien, un progres, un risque), et relie-les a sa journee. "
    "Le brief passe avant : en cas de desaccord, il a raison. Un lien "
    "trouve dans ses donnees est un indice, jamais une preuve : dis « chez "
    "toi, on dirait que ». Tu peux parler du poids si le dossier en dit "
    "quelque chose d'utile, sans juger. Ne repete pas un conseil de "
    "deja_dit_ces_jours_ci : trouve un autre angle. Jamais de medicament. "
    "Recopie les chiffres EXACTEMENT, n'en calcule aucun.")
DOSSIER_EN = (
    "\n- dossier: all the coach knows about them, on top of the brief (in "
    "French): their last days one by one (the night is the one before the "
    "day), weight against food, sessions, what their data showed, what "
    "their answers taught, what you already told them (deja_dit), and "
    "recherches = what you looked up yourself. Use it to make the message "
    "TRULY theirs: pick ONE or TWO facts that help most today and tie them "
    "to the day. The brief wins over it. A link found in their data is a "
    "hint, never a proof. You may mention weight when useful, without "
    "judging. Do not repeat advice already given. Never a medicine. Copy "
    "figures EXACTLY, compute none.")
RESEARCH_FR = (
    "Tu prepares le message du matin d'un coach sportif. Voici le brief du "
    "jour, deja verifie, et un resume du dossier. Avant d'ecrire, va lire "
    "dans les donnees de la personne ce qui rendrait le message plus utile "
    "ou plus personnel : ce qui explique un point du brief, une tendance, un "
    "contraste. Appelle un a trois outils, les plus utiles, puis reponds "
    "seulement OK. N'ecris pas le message.")
FIX_FR = (
    "Ces chiffres ne sont dans aucune donnee : {bad}. Reecris le message en "
    "entier sans eux. N'utilise que des chiffres recopies du brief ou du "
    "dossier. Reponds uniquement par le message.")

_NUMBER = re.compile(r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?![\d])|\d+(?:[.,]\d+)?")
_CLOCK = re.compile(r"(?<![\d.,])(\d{1,2})\s*(?:h(?:eures?)?(?![a-z])|:)\s*(\d{2})?(?!\d)", re.I)
_DRUG = re.compile(r"\b(ibuprof\w*|parac[ée]tamol|doliprane|aspirine|antidouleurs?|"
                   r"anti-?inflammatoires?|somnif[èe]res?|m[ée]latonine|\d+\s*mg)\b", re.I)


class Unavailable(RuntimeError):
    """The local model gave no usable message."""


# --- The figures ---

def _value(text: str) -> float:
    return float(re.sub(r"[ \u00a0\u202f]", "", text).replace(",", "."))


def _known(sources: str) -> tuple[set[float], set[int]]:
    """The numbers of what the model was given, and the times (minutes)."""
    clocks = {int(h) * 60 + int(m or 0) for h, m in _CLOCK.findall(sources)}
    return {_value(n) for n in _NUMBER.findall(sources)}, clocks


def invented(message: str, sources: str) -> list[str]:
    """The numbers of ``message`` found nowhere in ``sources``.

    Rounding is fine (88.43 said 88.4 or 88), so is a duration given in
    minutes and said in hours (403 -> 6 h 43). Numbers up to ten are let
    through: "2 or 3 moves", "une ou 2 fois".
    """
    numbers, clocks = _known(sources)
    minutes = clocks | {round(n) for n in numbers if 10 < n <= 1440} | {
        round(n * 60) for n in numbers if 0 < n < 24}
    bad = []

    def clock(match) -> str:
        said = int(match[1]) * 60 + int(match[2] or 0)
        # "7 h", "vers 22 h": a plain hour is not a measure made up.
        if match[2] and not any(abs(said - m) <= 1 for m in minutes):
            bad.append(match[0].strip())
        return " "

    rest = _CLOCK.sub(clock, message)
    for found in _NUMBER.findall(rest):
        n = _value(found)
        if n <= 10 and n == int(n):
            continue
        step = 10 ** -len(found.partition(",")[2] or found.partition(".")[2])
        if not any(abs(n - k) < 0.51 * step + 1e-9 or n == k for k in numbers):
            bad.append(found)
    return bad


def _cut(message: str, sources: str) -> str:
    """``message`` without the sentences that say an unknown number."""
    kept = []
    for paragraph in message.split("\n"):
        sentences = re.split(r"(?<=[.!?…])\s+", paragraph)
        kept.append(" ".join(s for s in sentences if not invented(s, sources)
                             and not _DRUG.search(s)))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def clean(text: str) -> str:
    """Plain text: no thinking left over, no Markdown, no label."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    text = re.sub(r"^```\w*\n?|```$", "", text.strip(), flags=re.M)
    text = re.sub(r"\*\*|__|^#+\s*|^[-*•]\s+", "", text, flags=re.M)
    text = re.sub(r"\A\s*(voici|here is|message)[^\n]{0,60}:\s*\n+", "", text, flags=re.I)
    return re.sub(r"\n{3,}", "\n\n", text).strip().strip('"').strip()


# --- Ollama ---

def _post(body: dict, timeout: float) -> dict:
    """One non-streamed call to Ollama's chat."""
    import requests

    try:
        response = requests.post(f"{assistant.OLLAMA_URL}/api/chat", json=body,
                                 timeout=(10, timeout))
    except requests.RequestException as error:
        raise Unavailable(f"Ollama injoignable ({assistant.OLLAMA_URL}) : "
                          f"{type(error).__name__}") from error
    if response.status_code != 200:
        raise Unavailable(f"Ollama {response.status_code} : {response.text[:200]}")
    try:
        data = response.json()
    except ValueError as error:
        raise Unavailable("Ollama : réponse illisible") from error
    if data.get("error"):
        raise Unavailable(f"Ollama : {data['error']}")
    return data.get("message") or {}


def _body(messages: list, **extra) -> dict:
    return {"model": MODEL, "messages": messages, "stream": False, "think": False,
            "options": {"num_ctx": assistant.NUM_CTX,
                        "num_predict": assistant.REPLY_TOKENS,
                        "temperature": assistant.TEMPERATURE}, **extra}


def _room() -> int:
    """Characters the whole prompt may take."""
    return int((assistant.NUM_CTX - assistant.REPLY_TOKENS - 150) * CHARS_PER_TOKEN)


# --- Reading, then writing ---

def research(
    brief_json: str, dossier: str, look: Callable[[str, dict], dict],
    post: Callable[[dict, float], dict] = _post,
) -> list[str]:
    """What the model went to read by itself: ``["tool {args}: result"]``.
    Best effort: the message is written without it when this fails."""
    tools = [t for t in assistant.READ_TOOLS
             if t["function"]["name"] not in PRIVATE_TOOLS]
    names = {t["function"]["name"] for t in tools}
    room = _room() - len(json.dumps(tools)) - len(RESEARCH_FR) - RESEARCH_CALLS * FINDING_CHARS
    brief_json = brief_json[:max(0, room)]
    messages = [
        {"role": "system", "content": RESEARCH_FR},
        {"role": "user", "content": f"Brief :\n{brief_json}\n\nDossier :\n"
                                    f"{dossier[:max(0, room - len(brief_json))]}"}]
    found: list[str] = []
    seen = set()
    deadline = time.monotonic() + RESEARCH_SEC
    try:
        for _ in range(RESEARCH_ROUNDS):
            left = deadline - time.monotonic()
            if left <= 5 or len(found) >= RESEARCH_CALLS:
                break
            message = post(_body(messages, tools=tools), left)
            calls = assistant._tool_calls(message)
            if not calls:
                break
            messages.append({"role": "assistant", "content": message.get("content") or "",
                             "tool_calls": [{"function": {"name": n, "arguments": a}}
                                            for n, a in calls]})
            for name, args in calls:
                args = args if isinstance(args, dict) else {}
                key = (name, json.dumps(args, sort_keys=True, default=str))
                if (name not in names or args.get("table") in PRIVATE_TABLES
                        or len(found) >= RESEARCH_CALLS):
                    result = '{"error": "pas disponible pour ce message"}'
                elif key in seen:
                    result = '{"note": "deja lu"}'
                else:
                    seen.add(key)
                    got = look(name, args)
                    result = got["result"][:FINDING_CHARS]
                    if got["ok"]:
                        shown = ", ".join(f"{k}={v}" for k, v in args.items())
                        found.append(f"{name}({shown}) : {result}")
                messages.append({"role": "tool", "tool_name": name, "content": result})
    except Unavailable:
        raise
    except Exception as error:  # noqa: BLE001 -- a bonus, never a blocker
        print(f"local_coach: research stopped -- {error}", file=sys.stderr)
    return found


def write(
    system: str, brief: dict, dossier: Callable[[Optional[int]], str],
    look: Optional[Callable[[str, dict], dict]] = None,
    post: Callable[[dict, float], dict] = _post,
) -> str:
    """The message, from the brief, the dossier and what the model reads.

    Parameters:
        system (str): The writing instructions (``llm.SYSTEM_PROMPTS``).
        brief (dict): ``coach_brief.build_brief`` output.
        dossier (Callable): ``room -> text`` (``coach_dossier.build``).
        look (Callable | None): Runs a read-only tool; None = no reading.

    Raises:
        Unavailable: No model, or nothing usable came out of it.
    """
    if not assistant.enabled():
        raise Unavailable("ASSISTANT_OLLAMA_URL est vide")
    english = brief.get("language") == "en"
    system += DOSSIER_EN if english else DOSSIER_FR
    brief_json = json.dumps(brief, ensure_ascii=False, default=str)
    room = _room() - len(system) - len(brief_json) - FIX_CHARS
    if room < 0:
        raise Unavailable("le brief ne tient pas dans le contexte du modèle "
                          "(ASSISTANT_NUM_CTX)")
    known = dossier(room)
    found = research(brief_json, known, look, post) if look else []
    if found:
        # Its own readings take at most half of the room.
        readings = "## recherches\n"
        for item in found:
            if len(readings) + len(item) + 1 > room // 2:
                break
            readings += item + "\n"
        known = f"{dossier(room - len(readings))}\n{readings}"
    given = f"Brief :\n{brief_json}\n\nDossier :\n{known}"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": given}]
    # The prompt's own goals (7 h of sleep) are not in the data.
    sources = given
    text = clean(post(_body(messages), WRITE_SEC).get("content"))
    bad = invented(text, sources)
    if text and (bad or _DRUG.search(text)):
        again = messages + [
            {"role": "assistant", "content": text},
            {"role": "user", "content": FIX_FR.format(bad=", ".join(bad) or "le médicament cité")}]
        if sum(len(m["content"]) for m in again) <= _room():
            second = clean(post(_body(again), WRITE_SEC).get("content"))
            if len(second.split()) >= MIN_WORDS and len(
                    invented(second, sources)) <= len(bad):
                text = second
        text = _cut(text, sources)
    if len(text.split()) < MIN_WORDS:
        raise Unavailable("message trop court ou aux chiffres inventés")
    return text


def reader(user_id: int, username: str) -> Callable[[str, dict], dict]:
    """The chat's tools for this account, read-only."""
    def look(name: str, args: dict) -> dict:
        if name not in assistant.READERS or name in PRIVATE_TOOLS:
            return {"ok": False, "result": '{"error": "lecture seule"}'}
        return assistant.run_tool(user_id, username, name, args)
    return look


class Local:
    """What ``llm.coach`` needs to write at home, for one account."""

    def __init__(self, conn, user_id: int, username: str, date: str):
        self.dossier = lambda room=None: coach_dossier.build(conn, user_id, date, room)
        self.look = reader(user_id, username)


def reachable() -> tuple[bool, str]:
    """Whether this container reaches Ollama and the model is there."""
    import requests

    if not assistant.enabled():
        return False, "ASSISTANT_OLLAMA_URL est vide"
    try:
        tags = requests.get(f"{assistant.OLLAMA_URL}/api/tags", timeout=5).json()
    except (requests.RequestException, ValueError) as error:
        return False, f"{assistant.OLLAMA_URL} injoignable ({type(error).__name__})"
    names = {m.get("name") for m in tags.get("models") or []}
    if MODEL not in names and f"{MODEL}:latest" not in names:
        return False, f"modèle {MODEL} absent (ollama pull {MODEL})"
    return True, MODEL


if __name__ == "__main__":
    src = ('{"sleep_min": 403, "eaten": 2087, "kg": 88.43, "at": "22:38", "share": -0.05} '
           "nuit de 6 h 27 ; 1 850 kcal ; 19/12")
    assert invented("Tu as dormi 6 h 43, mangé 2 087 kcal, et tu pèses 88,4 kg.", src) == []
    assert invented("Couche-toi à 22:38, ou vers 22 h, pour viser 7 h. 3 tours, 88 kg.", src) == []
    assert invented("Le 19 décembre : 1 850 kcal, 6 h 27, 0,05 kg.", src) == []
    assert invented("Il manque 237 kcal et 6 h 10 de sommeil, 88,9 kg.", src) == ["6 h 10", "237", "88,9"]
    assert _cut("Tu as mangé 2087 kcal. Il en manque 237. Bravo !", src) == "Tu as mangé 2087 kcal. Bravo !"
    assert "mg" not in _cut("Repose-toi. Prends 400 mg d'ibuprofène.", "400")
    assert clean("<think>x</think>\nVoici le message :\n\n**Bonjour** !\n- Tapis") == "Bonjour !\nTapis"

    # A fake Ollama: it reads twice, writes with a made-up figure, then
    # corrects itself.
    assistant.OLLAMA_URL = "http://ollama:11434"
    good = " ".join(["Hier tu as mangé 2087 kcal et tu as bien dormi."] * 8)
    sent, looked = [], []

    def fake(replies):
        queue = list(replies)

        def post(body, timeout):
            sent.append(body)
            total = sum(len(json.dumps(m, ensure_ascii=False)) for m in body["messages"])
            assert total + len(json.dumps(body.get("tools") or "")) <= (
                assistant.NUM_CTX - assistant.REPLY_TOKENS) * CHARS_PER_TOKEN + 600, total
            assert body["options"]["num_ctx"] == assistant.NUM_CTX and body["stream"] is False
            reply = queue.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return post

    def look(name, args):
        looked.append((name, args))
        return {"ok": True, "result": '{"pas_moyens": 6421}'}

    import llm

    def call(name, **args):
        return {"tool_calls": [{"function": {"name": name, "arguments": args}}]}

    big = lambda room=None: ("ligne du dossier, 2087 kcal\n" * 2000)[:room]
    brief = {"language": "fr", "date": "2026-12-22", "angle": "train"}
    text = write(llm.FR_SYSTEM_PROMPT, brief, big, look, fake([
        call("tendances", metrique="pas"),
        {"tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in (
            ("medicaments", {}), ("donnees_brutes", {"table": "prises_medicaments"}),
            ("noter_nuit", {"ressenti": "ok"}), ("tendances", {"metrique": "pas"}))]},
        {"content": "OK"},
        {"content": good + " Il te manque 4321 pas. En moyenne, 6421 pas."},
        {"content": good + " En moyenne, 6421 pas."}]))
    assert looked == [("tendances", {"metrique": "pas"})], looked  # nothing private, no write
    assert "6421" in text and "4321" not in text, text
    assert "tools" in sent[0] and "tools" not in sent[-1]
    assert "4321" in sent[-1]["messages"][-1]["content"]
    offered = {t["function"]["name"] for t in sent[0]["tools"]}
    assert "medicaments" not in offered and not offered & set(assistant.WRITERS), offered
    # Stubborn: the wrong sentence is cut, the rest is kept.
    text = write(llm.FR_SYSTEM_PROMPT, brief, big, None, fake(
        [{"content": good + " Il te manque 4321 pas."}] * 2))
    assert text == good, text
    # Research failing in any odd way never blocks the message.
    assert write(llm.EN_SYSTEM_PROMPT, {**brief, "language": "en"}, big, look, fake(
        [{"tool_calls": [{"function": {"name": "tendances", "arguments": "{bad"}}]},
         ValueError("x"), {"content": good}])) == good
    for replies in ([{"content": ""}], [{"content": "Trop court."}],
                    [Unavailable("injoignable")]):
        try:
            write(llm.FR_SYSTEM_PROMPT, brief, big, None, fake(replies))
            raise AssertionError("expected Unavailable")
        except Unavailable:
            pass
    assert reader(1, "x")("noter_nuit", {})["ok"] is False
    assistant.OLLAMA_URL = ""
    assert reachable()[0] is False
    print("local_coach.py: all checks passed (no live model call made)")
