"""
AegisBand cloud service (FastAPI)

What this file does, in order:
  1.  Imports
  2.  Settings (.env values, timeouts, switches)
  3.  The agent's tools and prompt
  4.  Demo clips (which recordings the demo can replay)
  5.  SQLite store (events behind the patient and nurse pages)
  6.  MQTT + Telegram notifications + decision logging
  7.  The triage agent (LLM suggests, rules guard, rule fallback)
  8.  Patient replies (buttons) and nurse approval
  9.  Voice check-in (LOCAL speech-to-text, rules first, LLM only if unclear)
  10. Simulated patients and nurses
  11. API endpoints for the pages
  12. Page routes
"""

# ============================================================
# 1. IMPORTS
# ============================================================
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import paho.mqtt.client as mqtt
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from paho.mqtt.enums import CallbackAPIVersion
from pydantic import BaseModel

# ============================================================
# 2. SETTINGS
# ============================================================
ROOT = Path(__file__).resolve().parents[2]  # repo root
load_dotenv(ROOT / ".env")  # reads GEMINI_API_KEY, TELEGRAM_*, etc.

LOG = ROOT / "logs" / "decisions.jsonl"  # the agent's decision log (one JSON per line)
LOG.parent.mkdir(exist_ok=True)

REPLY_TIMEOUT = 30.0  # seconds the patient has to answer before the nurse is alerted
LLM_TIMEOUT = 5.0  # after this many seconds we stop waiting for the LLM and use rules

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")

# Speech-to-text. "whisper" = runs on THIS laptop (faster-whisper, no internet).
# "google" = optional, sends audio to Google (needs internet).
STT_ENGINE = os.getenv("STT_ENGINE", "whisper")
WHISPER_MODEL = os.getenv(
    "WHISPER_MODEL", "tiny.en"
)  # "base.en" = slower, more accurate
LISTEN_SEC = float(os.getenv("LISTEN_SEC", "5"))  # how long the mic records per attempt
SR_RATE = 16000  # sample rate Whisper expects

# If the patient says they need help, ALSO queue an escalation that a nurse must approve.
# This gives one continuous demo story: help -> nurse alerted -> nurse approves.
# Set HELP_NEEDS_APPROVAL=0 in .env to turn it off. A hard fall always does this anyway.
HELP_NEEDS_APPROVAL = os.getenv("HELP_NEEDS_APPROVAL", "1") == "1"

# ============================================================
# 3. THE AGENT'S TOOLS AND PROMPT
# ============================================================
# The only actions the agent is allowed to take, in one place.
ACTIONS = {
    "do_nothing": "Take no action.",
    "ask_patient": "Send the patient a check-in message and wait for a reply.",
    "alert_nurse": "Message the nurse right away with the event details.",
    "escalate": "Request emergency escalation; it only runs after a human approves.",
}
ALLOWED = set(ACTIONS)
TOOLS_TEXT = "\n".join(f"- {k}: {v}" for k, v in ACTIONS.items())

# SIMULATED patient profile given to the LLM as context (not real data)
PATIENT = {
    "age": 82,
    "lives_alone": True,
    "time_of_day": "afternoon",
    "falls_last_month": 0,
}

PROMPT = """You are the triage agent of a fall-detection system for elderly care.
A wrist band raised a possible fall. Choose ONE action from these tools:
{actions}
Guidance: medium severity usually means a false alarm such as clapping or closing a door, so prefer ask_patient.
For a medium event choose alert_nurse only if waiting is risky (lives alone at night, or two or more recent falls).
High severity means a hard impact followed by stillness.
Event: {event}
Patient context (simulated): {patient}
Use only the facts given above. Do not invent details about the patient.
Reply with JSON only: {{"action": "...", "reason": "one short sentence"}}"""

# Shared in-memory state:
#   pending[event_id] = {"device": ..., "state": "awaiting_reply" | "awaiting_approval" | "done", "timer": ...}
pending, lock = {}, threading.Lock()  # lock protects the log file

# ============================================================
# 4. DEMO CLIPS (which recordings the demo can replay)
# ============================================================
DATA = ROOT / "app" / "data" / "50Hz"  # WEDA-FALL recordings, one folder per activity

# Fall types shown in the demo. Folders that do not exist on disk are skipped.
# TEST each one once (see /replay/<key> + /decisions) and remove the ones that never trigger.
FALL_TYPES = ["F01", "F02", "F03", "F04"]

# Human names for the fall types. Fill these in from the dataset README (do not guess).
# Types without a name here are shown as just "Fall F02".
FALL_NAMES = {
    "F01": "forward slip",
}

# Which volunteer's recording to use for each fall type (first one that exists wins).
PREFERRED_USERS = ["U13", "U05", "U09", "U12", "U10"]

# Everyday movements (not falls): they test false alarms and the "do nothing" path.
EVERYDAY_CLIPS = {
    "quiet_u21": ("Walking (user 21)", "D01/U21_R01_accel.csv"),
    "clap_u21": ("Clapping hands (user 21)", "D10/U21_R01_accel.csv"),
    "clap_u25": ("Clapping hands (user 25)", "D10/U25_R01_accel.csv"),
    "d03_u21": ("Stairs up and down (user 21)", "D03/U21_R01_accel.csv"),
    "d04_u21": ("Sit down and stand up (user 21)", "D04/U21_R01_accel.csv"),
}


def _pick_file(folder):
    """Return 'F02/U13_R01_accel.csv'-style path for a fall folder, or None if missing."""
    d = DATA / folder
    if not d.is_dir():
        return None
    for u in PREFERRED_USERS:
        if (d / f"{u}_R01_accel.csv").exists():
            return f"{folder}/{u}_R01_accel.csv"
    files = sorted(d.glob("*_accel.csv"))  # fallback: any recording in that folder
    return f"{folder}/{files[0].name}" if files else None


def _build_clips():
    """key -> (label, relative file path). Falls first, then everyday movements."""
    clips = {}
    for t in FALL_TYPES:
        rel = _pick_file(t)
        if rel:
            name = FALL_NAMES.get(t)
            clips[f"fall_{t.lower()}"] = (
                f"Fall {t}" + (f": {name}" if name else ""),
                rel,
            )
    clips.update(EVERYDAY_CLIPS)
    return clips


CLIPS = _build_clips()

# What is playing right now (set by replay()).
playing = {"key": None, "proc": None}


def _available():
    """Keys of clips whose file really exists on this machine."""
    return [k for k, v in CLIPS.items() if (DATA / v[1]).exists()]


def _is_fall(key):
    """Fall recordings live in folders starting with F, everyday ones with D."""
    return CLIPS[key][1].startswith("F")


def _active():
    """Key of the clip that is still playing, or None."""
    pr = playing["proc"]
    return playing["key"] if pr is not None and pr.poll() is None else None


def _clip_label():
    """Folder code (e.g. 'F01') of the clip that just played, used to label events."""
    k = playing["key"]
    if k and time.time() - playing.get("t0", 0) < 120:
        return CLIPS[k][1].split("/")[0]
    return None


def _clip_patient():
    """Patient id picked for the clip that just played."""
    if playing.get("key") and time.time() - playing.get("t0", 0) < 120:
        return playing.get("patient")
    return None


# ============================================================
# 5. SQLITE STORE (events behind the patient and nurse pages)
# ============================================================
DB = ROOT / "logs" / "aegis.db"


def dbx(sql, args=(), fetch=False):
    """Run one SQL statement. Opens and closes a connection so threads never share one."""
    c = sqlite3.connect(DB, timeout=5)
    try:
        cur = c.execute(sql, args)
        rows = cur.fetchall() if fetch else None
        c.commit()
        return rows
    finally:
        c.close()


dbx("""CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY, patient_id TEXT, ts REAL, severity TEXT,
    clip TEXT, kind TEXT, outcome TEXT, source TEXT)""")


def _db_insert(ev_id, dev, severity, clip):
    """Store a new event. 'kind' comes from the clip: F* = fall, D* = false alarm."""
    try:
        if clip and clip.startswith("F"):
            kind = "serious fall" if severity == "high" else "normal fall"
        elif clip and clip.startswith("D"):
            kind = "false alarm"
        else:
            kind = "unlabeled"
        dbx(
            "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?)",
            (
                ev_id,
                (_clip_patient() or "000"),
                time.time(),
                severity,
                clip,
                kind,
                "detected",
                "live",
            ),
        )
    except Exception as e:
        print("DB insert failed:", type(e).__name__)


def _db_outcome(ev_id, action, status):
    """Update the event's outcome text every time the agent decides something."""
    try:
        if action == "alert_nurse":
            o = "nurse alerted"
        elif action == "escalate" and status == "approved":
            o = "escalation approved"
        elif action == "do_nothing":
            o = "patient OK"
        elif action == "ask_patient":
            o = "waiting for patient"
        else:
            return
        dbx("UPDATE events SET outcome=? WHERE event_id=?", (o, ev_id))
    except Exception as e:
        print("DB update failed:", type(e).__name__)


def _pid_map(ids):
    """event_id -> patient_id for a list of event ids."""
    ids = list(set(ids))
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    return dict(
        dbx(
            f"SELECT event_id, patient_id FROM events WHERE event_id IN ({q})",
            ids,
            fetch=True,
        )
    )


# ============================================================
# 6. MQTT, TELEGRAM NOTIFICATIONS, DECISION LOGGING
# ============================================================
mq = mqtt.Client(CallbackAPIVersion.VERSION2)


def message_for(action, reason, extra, ev_id, dev):
    """The Telegram text for each kind of decision (None = send nothing)."""
    if action == "ask_patient":
        return (
            f"[PATIENT] Our band noticed a sudden movement. Are you OK? (event {ev_id})"
        )
    if action == "alert_nurse":
        return f"[NURSE] Possible fall on {dev} (event {ev_id}). {reason}"
    if action == "escalate" and extra.get("status") == "pending_approval":
        return f"[NURSE] Escalation to emergency services needs human approval (event {ev_id})."
    if action == "escalate" and extra.get("status") == "approved":
        return f"[NURSE] Escalation approved (event {ev_id}). Emergency services would be called (simulated)."
    return None


def notify(ev_id, dev, text):
    """Send the Telegram message (if configured) and log whether it worked."""
    if not text:
        return
    status = "disabled"
    if TG_TOKEN and TG_CHAT:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": text},
                timeout=5,
            )
            status = "sent" if r.ok else f"failed {r.status_code}"
        except Exception as e:
            status = "failed"
            print(
                "Telegram failed:", type(e).__name__
            )  # never print the URL: it contains the token
    with lock:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "ts": time.time(),
                        "event_id": ev_id,
                        "device": dev,
                        "action": "notification",
                        "channel": "telegram",
                        "status": status,
                        "text": text,
                    }
                )
                + "\n"
            )


def decide(ev_id, device, action, reason, **extra):
    """Every decision goes through here: log it, update the DB, publish it, notify."""
    row = {
        "ts": time.time(),
        "event_id": ev_id,
        "device": device,
        "action": action,
        "reason": reason,
        **extra,
    }
    with lock:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    _db_outcome(ev_id, action, extra.get("status"))
    mq.publish(f"aegisband/{device}/action", json.dumps(row), qos=1)
    # Telegram runs in its own thread so a slow network never blocks the agent
    threading.Thread(
        target=notify,
        args=(ev_id, device, message_for(action, reason, extra, ev_id, device)),
        daemon=True,
    ).start()


# ============================================================
# 7. THE TRIAGE AGENT
# ============================================================
def ask_llm(ev):
    """Ask Gemini which action to take for a medium event. None = failed (use rules)."""
    if not (GEMINI_KEY and GEMINI_MODEL):
        return None
    event = {k: ev.get(k) for k in ("p_fall", "severity", "peak", "stillness")}
    body = {
        "contents": [
            {
                "parts": [
                    {
                        "text": PROMPT.format(
                            event=json.dumps(event),
                            patient=json.dumps(PATIENT),
                            actions=TOOLS_TEXT,
                        )
                    }
                ]
            }
        ],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": GEMINI_KEY},
            json=body,
            timeout=LLM_TIMEOUT,
        )
        r.raise_for_status()
        out = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
        if out.get("action") in ALLOWED and isinstance(out.get("reason"), str):
            return out
    except Exception as e:
        print("LLM failed, using fallback:", type(e).__name__)
    return None


def triage(ev):
    """Handle one event from the band: decide what happens next."""
    ev_id, dev = uuid.uuid4().hex[:8], ev["device"]
    ctx = {
        "p_fall": ev["p_fall"],
        "severity": ev["severity"],
        "detected_at": ev.get("detected_at"),
        "chunk_sent_at": ev.get("chunk_sent_at"),
    }

    _db_insert(ev_id, dev, ev["severity"], _clip_label())

    # HIGH severity: rules act at once. The LLM is never waited for on a hard fall.
    if ev["severity"] == "high":
        ctx.update(llm_action=None, llm_reason=None, decided_by="rule")
        pending[ev_id] = {"device": dev, "state": "awaiting_approval"}
        decide(
            ev_id,
            dev,
            "alert_nurse",
            "hard impact then stillness: tell the nurse now",
            **ctx,
        )
        decide(
            ev_id,
            dev,
            "escalate",
            "emergency escalation needs human approval",
            status="pending_approval",
            **ctx,
        )
        return

    # MEDIUM severity: the LLM suggests, the rules guard the answer.
    llm = ask_llm(ev)
    ctx["llm_action"] = llm["action"] if llm else None
    ctx["llm_reason"] = llm["reason"] if llm else None

    if llm is None:  # LLM unavailable or too slow -> safe default
        action, ctx["decided_by"], why = (
            "ask_patient",
            "fallback",
            "medium severity: check in before alerting anyone",
        )
    elif llm["action"] in ("ask_patient", "alert_nurse"):  # allowed LLM answers
        action, ctx["decided_by"], why = llm["action"], "llm", llm["reason"]
    else:  # do_nothing / escalate from the LLM are overridden for medium events
        action, ctx["decided_by"], why = (
            "ask_patient",
            "rule_override",
            "medium severity: never ignored, check in first",
        )

    if action == "alert_nurse":
        pending[ev_id] = {"device": dev, "state": "done"}
        decide(ev_id, dev, "alert_nurse", why, **ctx)
    else:
        # Ask the patient and start the countdown; on_timeout alerts the nurse if no answer.
        t = threading.Timer(REPLY_TIMEOUT, on_timeout, args=(ev_id,))
        pending[ev_id] = {"device": dev, "state": "awaiting_reply", "timer": t}
        decide(ev_id, dev, "ask_patient", why, **ctx)
        t.start()


def on_timeout(ev_id):
    """The patient did not answer in time -> alert the nurse."""
    p = pending.get(ev_id)
    if p and p["state"] == "awaiting_reply":
        p["state"] = "done"
        decide(ev_id, p["device"], "alert_nurse", "no reply from patient in time")


def _queue_approval_after_help(ev_id, p):
    """Patient asked for help: also queue an escalation that needs a nurse's approval."""
    if not HELP_NEEDS_APPROVAL:
        return
    p["state"] = "awaiting_approval"
    decide(
        ev_id,
        p["device"],
        "escalate",
        "patient asked for help: escalation needs human approval",
        status="pending_approval",
    )


# MQTT: the band simulator publishes events; we subscribe and run triage on each.
def on_connect(c, u, flags, rc, props):
    c.subscribe("aegisband/+/event", qos=1)


def on_message(c, u, m):
    # own thread, so a slow LLM call can never block the MQTT loop
    threading.Thread(target=triage, args=(json.loads(m.payload),), daemon=True).start()


# ============================================================
# 9a. VOICE: speech-to-text helpers (declared before the app starts)
# ============================================================
_voice_lock = threading.Lock()  # only one recording at a time
_whisper_lock = threading.Lock()  # so warm-up and a request never load the model twice
_whisper = None

# Words that mean "I need help" or "I'm fine". Rules run first; the LLM is only used if neither matches.
DANGER = (
    "help",
    "hurt",
    "pain",
    "fell",
    "fallen",
    "dizzy",
    "bleed",
    "ambulance",
    "emergency",
    "cannot",
    "can't",
    "cant",
    "not ok",
    "not okay",
    "not fine",
    "not good",
    "not well",
    "not alright",
)
FINE = ("fine", "okay", "ok", "good", "alright", "all right", "no problem", "yes")


def _load_whisper():
    """Load the local Whisper model once (takes a few seconds the first time)."""
    global _whisper
    with _whisper_lock:
        if _whisper is None:
            from faster_whisper import WhisperModel

            t0 = time.time()
            _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
            print(
                f"voice: Whisper '{WHISPER_MODEL}' loaded in {time.time() - t0:.1f}s",
                flush=True,
            )
    return _whisper


def _warm_stt():
    """Load the model and run one tiny transcription so the first real request is fast."""
    if STT_ENGINE != "whisper":
        return
    try:
        import numpy as np

        model = _load_whisper()
        segs, _ = model.transcribe(
            np.zeros(SR_RATE, dtype="float32"), language="en", beam_size=1
        )
        list(segs)  # the generator does the work when consumed
        print("voice: speech-to-text is warm", flush=True)
    except Exception as e:
        print("STT warmup failed:", type(e).__name__, e, flush=True)


def _record(sec=LISTEN_SEC):
    """Record from the SERVER's microphone (this laptop) for a few seconds."""
    import sounddevice as sd

    audio = sd.rec(int(sec * SR_RATE), samplerate=SR_RATE, channels=1, dtype="float32")
    sd.wait()
    return audio[:, 0]


def transcribe(audio):
    """Audio -> text. Silence returns '' so the model cannot invent words."""
    if float(abs(audio).max()) < 0.02:
        return ""
    if STT_ENGINE == "google":  # optional, needs internet
        import speech_recognition as sr

        pcm = (audio * 32767).astype("int16").tobytes()
        try:
            return sr.Recognizer().recognize_google(sr.AudioData(pcm, SR_RATE, 2))
        except sr.UnknownValueError:
            return ""
    model = _load_whisper()
    # beam_size=1 = greedy decoding: faster, plenty accurate for short answers like "I'm fine"
    segs, _ = model.transcribe(audio, language="en", vad_filter=True, beam_size=1)
    return " ".join(s.text for s in segs).strip()


def ask_llm_reply(text):
    """Only for unclear replies ("mmm, maybe"): ask Gemini fine / help / unclear."""
    if not (GEMINI_KEY and GEMINI_MODEL):
        return None
    prompt = (
        'A patient was asked "Are you OK?" after a possible fall. Classify their spoken reply '
        '(speech-to-text, may contain errors). Reply with JSON only: {"verdict": "fine" or "help" or "unclear"}. '
        'Use "fine" only if they clearly say they are okay. Reply: ' + json.dumps(text)
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": GEMINI_KEY},
            json=body,
            timeout=LLM_TIMEOUT,
        )
        r.raise_for_status()
        v = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"]).get(
            "verdict"
        )
        return v if v in ("fine", "help", "unclear") else None
    except Exception as e:
        print("LLM reply check failed:", type(e).__name__)
        return None


def classify_reply(text):
    """Returns (verdict, decided_by). Danger words win, then fine words, then the LLM."""
    t = text.lower().replace("\u2019", "'")
    if any(w in t for w in DANGER):
        return "help", "rule"
    words = set(re.findall(r"[a-z']+", t))
    if any((w in t) if " " in w else (w in words) for w in FINE):
        return "fine", "rule"
    v = ask_llm_reply(text)
    if v in ("fine", "help"):
        return v, "llm"
    return "unclear", "fallback"


# ============================================================
# APP STARTUP
# ============================================================
@asynccontextmanager
async def lifespan(app):
    mq.on_connect, mq.on_message = on_connect, on_message
    mq.connect(os.getenv("MQTT_HOST", "127.0.0.1"), int(os.getenv("MQTT_PORT", "1883")))
    mq.loop_start()
    # Load Whisper in the background NOW, so the first voice reply is not slow
    threading.Thread(target=_warm_stt, daemon=True).start()
    yield
    mq.loop_stop()
    mq.disconnect()


app = FastAPI(lifespan=lifespan)


# ============================================================
# 8. PATIENT REPLIES (buttons) AND NURSE APPROVAL
# ============================================================
class Reply(BaseModel):
    event_id: str
    ok: bool  # True = "I'm okay", False = "I need help"


@app.post("/patient-reply")
def patient_reply(r: Reply):
    """The patient pressed a button on the patient page."""
    p = pending.get(r.event_id)
    if not p or p["state"] != "awaiting_reply":
        raise HTTPException(404, "no open check-in for this event")
    p["timer"].cancel()  # stop the 30 s countdown
    p["state"] = "done"
    if r.ok:
        decide(r.event_id, p["device"], "do_nothing", "patient replied they are fine")
    else:
        decide(r.event_id, p["device"], "alert_nurse", "patient asked for help")
        _queue_approval_after_help(r.event_id, p)
    return {"ok": True}


@app.post("/approve/{event_id}")
def approve(event_id: str):
    """A nurse approves the emergency escalation."""
    p = pending.get(event_id)
    if not p or p["state"] != "awaiting_approval":
        raise HTTPException(404, "nothing awaiting approval")
    p["state"] = "done"
    decide(event_id, p["device"], "escalate", "approved by human", status="approved")
    return {"ok": True}


@app.get("/health")
def health():
    """Open alerts right now: the pages poll this to show live alerts."""
    return {
        "ok": True,
        "open": {k: v["state"] for k, v in pending.items()},
        "patients": _pid_map(list(pending)),
    }


@app.get("/decisions")
def decisions(n: int = 60):
    """Newest-first slice of the decision log, with the patient id added."""
    if not LOG.exists():
        return []
    with lock:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-n:]
    rows = [json.loads(l) for l in reversed(lines)]
    pmap = _pid_map([r["event_id"] for r in rows])
    for r in rows:
        r["patient_id"] = pmap.get(r["event_id"])
    return rows


# ============================================================
# 9b. VOICE: endpoints
# ============================================================
@app.post("/voice/warmup")
def voice_warmup():
    """The patient page calls this on load; loads Whisper if it is not loaded yet."""
    threading.Thread(target=_warm_stt, daemon=True).start()
    return {"ok": True}


@app.post("/voice/listen/{event_id}")
def voice_listen(event_id: str):
    """Record a few seconds from the laptop mic, turn it into text, decide."""
    p = pending.get(event_id)
    if not p or p["state"] != "awaiting_reply":
        raise HTTPException(404, "no open check-in for this event")
    if not _voice_lock.acquire(blocking=False):
        return {"heard": "", "decision": None, "busy": True}  # already listening
    try:
        t0 = time.time()
        print("voice: recording", flush=True)
        audio = _record()
        t1 = time.time()
        text = transcribe(audio)
        print(
            f"voice: heard {text!r} (record {t1 - t0:.1f}s, transcribe {time.time() - t1:.1f}s)",
            flush=True,
        )
    except Exception as e:
        print("STT failed:", type(e).__name__, e, flush=True)
        raise HTTPException(500, "speech recognition failed")
    finally:
        _voice_lock.release()

    # Silence, or the countdown already ended while we were listening:
    # no decision here (the 30 s timeout alerts the nurse by itself).
    if not text or p["state"] != "awaiting_reply":
        return {"heard": text, "decision": None}

    verdict, by = classify_reply(text)
    p["timer"].cancel()
    p["state"] = "done"
    if verdict == "fine":
        decide(
            event_id,
            p["device"],
            "do_nothing",
            f"patient said they are fine: {text}",
            transcript=text,
            decided_by=by,
        )
    else:
        why = (
            "patient asked for help or sounded unwell"
            if verdict == "help"
            else "reply unclear, alerting nurse to be safe"
        )
        decide(
            event_id,
            p["device"],
            "alert_nurse",
            f"{why}: {text}",
            transcript=text,
            decided_by=by,
        )
        if (
            verdict == "help"
        ):  # an unclear reply alerts the nurse but does not queue escalation
            _queue_approval_after_help(event_id, p)
    return {"heard": text, "decision": verdict}


# ============================================================
# 10. SIMULATED PATIENTS (50) AND NURSES (5, each supervises 10)
# ============================================================
N_PATIENTS = 50
FIRST = [
    "Soon-ja",
    "Young-sook",
    "Chul-soo",
    "Myung-ja",
    "Jong-ho",
    "Bok-soon",
    "Kyung-ja",
    "Sung-ho",
    "Ok-sun",
    "Dong-soo",
]
LAST = ["Kim", "Lee", "Park", "Choi", "Jung", "Kang", "Cho", "Yoon", "Jang", "Lim"]
KIND_KEY = {"serious fall": "serious", "normal fall": "normal", "false alarm": "false"}
NURSES = ["Yeji", "Lia", "Ryujin", "Chaeryeong", "Yuna"]


def _nurse_of(pid):
    """Patients 1-10 -> nurse 01, 11-20 -> nurse 02, and so on."""
    return f"{(int(pid) - 1) // 10 + 1:02d}"


def _nurse(nid):
    return {"id": nid, "name": "Nurse " + NURSES[int(nid) - 1]}


def _patient(pid):
    """Same patient id always gives the same fake name/age (seeded random)."""
    rng = random.Random(int(pid))
    return {
        "id": pid,
        "name": f"{rng.choice(LAST)} {rng.choice(FIRST)}",
        "age": rng.randint(70, 92),
        "lives_alone": rng.random() < 0.5,
        "nurse_id": _nurse_of(pid),
        "nurse": _nurse(_nurse_of(pid))["name"],
    }


def _norm_pid(pid):
    """'7' -> '007'; 404 if it is not a patient 1-50."""
    try:
        n = int(pid)
    except ValueError:
        raise HTTPException(404, "unknown patient")
    if not 1 <= n <= N_PATIENTS:
        raise HTTPException(404, "unknown patient")
    return f"{n:03d}"


def _norm_nid(nid):
    """'1' -> '01'; 404 if it is not a nurse 1-5."""
    try:
        n = int(nid)
    except ValueError:
        raise HTTPException(404, "unknown nurse")
    if not 1 <= n <= len(NURSES):
        raise HTTPException(404, "unknown nurse")
    return f"{n:02d}"


def _event_rows(where="", args=(), limit=20):
    """Recent events (newest first) with patient and nurse names added."""
    keys = ("event_id", "patient_id", "ts", "severity", "kind", "outcome", "source")
    rows = dbx(
        "SELECT event_id, patient_id, ts, severity, kind, outcome, source FROM events "
        + where
        + " ORDER BY ts DESC LIMIT ?",
        (*args, limit),
        fetch=True,
    )
    out = []
    for r in rows:
        e = dict(zip(keys, r))
        if not 1 <= int(e["patient_id"]) <= N_PATIENTS:  # skip the "000" placeholder
            continue
        pt = _patient(e["patient_id"])
        e["patient_name"], e["nurse_id"], e["nurse"] = (
            pt["name"],
            pt["nurse_id"],
            pt["nurse"],
        )
        out.append(e)
    return out


# ============================================================
# 11. API ENDPOINTS FOR THE PAGES
# ============================================================
@app.get("/patients")
def patients():
    """All 50 patients with 30-day counts, most serious falls first."""
    since = time.time() - 30 * 86400
    agg = {}
    for pid, kind, n, last in dbx(
        "SELECT patient_id, kind, COUNT(*), MAX(ts) FROM events "
        "WHERE ts>=? GROUP BY patient_id, kind",
        (since,),
        fetch=True,
    ):
        a = agg.setdefault(pid, {"serious": 0, "normal": 0, "false": 0, "last_ts": 0})
        if kind in KIND_KEY:
            a[KIND_KEY[kind]] += n
        a["last_ts"] = max(a["last_ts"], last)
    out = []
    for i in range(1, N_PATIENTS + 1):
        pid = f"{i:03d}"
        out.append(
            {
                **_patient(pid),
                **agg.get(pid, {"serious": 0, "normal": 0, "false": 0, "last_ts": 0}),
            }
        )
    return sorted(out, key=lambda p: (-p["serious"], -p["normal"], p["id"]))


@app.get("/stats/{pid}")
def stats(pid: str):
    """One patient: 7 and 30 day counts and their 15 most recent events."""
    pid = _norm_pid(pid)
    now, wins = time.time(), {}
    for d in (7, 30):
        c = dict(
            dbx(
                "SELECT kind, COUNT(*) FROM events WHERE patient_id=? AND ts>=? GROUP BY kind",
                (pid, now - d * 86400),
                fetch=True,
            )
        )
        wins[str(d)] = {
            "serious_falls": c.get("serious fall", 0),
            "normal_falls": c.get("normal fall", 0),
            "false_alarms": c.get("false alarm", 0),
        }
    rows = dbx(
        "SELECT event_id, ts, severity, kind, outcome, source FROM events "
        "WHERE patient_id=? ORDER BY ts DESC LIMIT 15",
        (pid,),
        fetch=True,
    )
    keys = ("event_id", "ts", "severity", "kind", "outcome", "source")
    return {
        "patient": _patient(pid),
        "windows": wins,
        "recent": [dict(zip(keys, r)) for r in rows],
    }


@app.get("/api/events")
def api_events(live: int = 1, limit: int = 10):
    """Latest events (live=1: only ones produced by real replays, not seeded data)."""
    return _event_rows("WHERE source='live'" if live else "", (), limit)


@app.get("/api/nurses")
def api_nurses():
    """The 5 nurses with 30-day counts across their patients."""
    since, agg = time.time() - 30 * 86400, {}
    for pid, kind, n in dbx(
        "SELECT patient_id, kind, COUNT(*) FROM events WHERE ts>=? GROUP BY patient_id, kind",
        (since,),
        fetch=True,
    ):
        if not 1 <= int(pid) <= N_PATIENTS:
            continue
        a = agg.setdefault(_nurse_of(pid), {"serious": 0, "normal": 0, "false": 0})
        if kind in KIND_KEY:
            a[KIND_KEY[kind]] += n
    return [
        {
            **_nurse(f"{i:02d}"),
            "patients": 10,
            **agg.get(f"{i:02d}", {"serious": 0, "normal": 0, "false": 0}),
        }
        for i in range(1, len(NURSES) + 1)
    ]


@app.get("/api/nurse/{nid}")
def api_nurse(nid: str):
    """One nurse: their patients, open alerts (only for their patients), recent events."""
    nid = _norm_nid(nid)
    mine = [
        f"{i:03d}" for i in range(1, N_PATIENTS + 1) if _nurse_of(f"{i:03d}") == nid
    ]
    q = ",".join("?" * len(mine))
    pmap = _pid_map(list(pending))
    open_items = [
        {
            "event_id": k,
            "patient_id": pmap[k],
            "state": v["state"],
            "patient_name": _patient(pmap[k])["name"],
        }
        for k, v in list(pending.items())
        if pmap.get(k) in mine and v["state"] in ("awaiting_approval", "awaiting_reply")
    ]
    return {
        "nurse": _nurse(nid),
        "patients": [_patient(x) for x in mine],
        "open": open_items,
        "recent": _event_rows(f"WHERE patient_id IN ({q})", tuple(mine), 20),
    }


@app.get("/clips")
def clips():
    """Every available clip and which one is playing right now."""
    act = _active()
    return [
        {
            "key": k,
            "label": CLIPS[k][0],
            "active": k == act,
            "patient": playing.get("patient") if k == act else None,
        }
        for k in _available()
    ]


@app.get("/api/scenarios")
def api_scenarios():
    """The scenarios the demo page shows around the Start button."""
    return [
        {"key": k, "label": CLIPS[k][0], "is_fall": _is_fall(k)} for k in _available()
    ]


@app.post("/replay/{clip}")
def replay(clip: str):
    """Start the band simulator on one clip ('random' picks any available clip)."""
    avail = _available()
    if clip == "random" and avail:
        clip = random.choice(avail)
    if clip not in avail:
        raise HTTPException(400, "unknown clip")
    if _active():
        raise HTTPException(409, "a clip is already playing")
    proc = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "app" / "src" / "replay.py"),
            "--file",
            str(DATA / CLIPS[clip][1]),
        ],
        cwd=ROOT,
    )
    # A random simulated patient is assigned to this replay
    playing.update(
        key=clip,
        proc=proc,
        t0=time.time(),
        patient=f"{random.randint(1, N_PATIENTS):03d}",
    )
    return {"ok": True, "clip": clip}


@app.post("/api/demo")
def api_demo(clip: Optional[str] = None):
    """
    The demo button.
      POST /api/demo              -> picks ANY scenario at random
      POST /api/demo?clip=<key>   -> runs the scenario the user picked manually
    """
    avail = _available()
    if not avail:
        raise HTTPException(400, "no demo clips found")
    if clip is None or clip == "random":
        key = random.choice(avail)
    elif clip in avail:
        key = clip
    else:
        raise HTTPException(400, "unknown scenario")
    r = replay(key)  # raises 409 if a clip is already playing
    return {
        **r,
        "key": key,
        "label": CLIPS[key][0],
        "is_fall": _is_fall(key),
        "patient": _patient(playing["patient"]),
    }


@app.post("/api/contact")
async def contact(request: Request):
    """The /business contact form: appended to a JSON-lines file (no database)."""
    data = await request.json()
    record = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "name": str(data.get("name", ""))[:100],
        "organization": str(data.get("organization", ""))[:100],
        "email": str(data.get("email", ""))[:100],
        "message": str(data.get("message", ""))[:2000],
    }
    with open(ROOT / "logs" / "contact_requests.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"ok": True}


# ============================================================
# 12. PAGE ROUTES (each returns one HTML file from app/)
# ============================================================
def _page(name):
    return FileResponse(ROOT / "app" / name)


@app.get("/")
def page_home():
    return _page("home.html")


@app.get("/demo")
def page_demo():
    return _page("demo.html")


@app.get("/patient")
def page_patients():
    return _page("patients.html")


@app.get("/patient/{pid}")
def page_patient_detail(pid: str):
    return _page("patient.html")


@app.get("/nurse")
def page_nurses():
    return _page("nurses.html")


@app.get("/nurse/{nid}")
def page_nurse_detail(nid: str):
    return _page("nurse.html")


@app.get("/business")
def page_business():
    return _page("business.html")


@app.get("/live")
def page_live():
    return _page("live.html")


@app.get("/profile/{pid}")  # old page, kept in case you still use it
def page_profile(pid: str):
    return _page("profile.html")


@app.get("/style.css")  # old shared files, kept in case old pages still use them
def css():
    return FileResponse(ROOT / "app" / "style.css", media_type="text/css")


@app.get("/app.js")
def js():
    return FileResponse(ROOT / "app" / "app.js", media_type="application/javascript")


# /static/band.png and any other images
app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
