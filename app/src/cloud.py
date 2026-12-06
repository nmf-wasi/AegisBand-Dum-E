import json, os, threading, time, uuid
from contextlib import asynccontextmanager
from pathlib import Path

import paho.mqtt.client as mqtt
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from paho.mqtt.enums import CallbackAPIVersion
from pydantic import BaseModel
import json, time
from fastapi import Request

ROOT = Path(__file__).resolve().parents[2]  # repo root
load_dotenv(ROOT / ".env")

LOG = ROOT / "logs" / "decisions.jsonl"
LOG.parent.mkdir(exist_ok=True)

REPLY_TIMEOUT = 30.0  # seconds to wait for the patient
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")
LLM_TIMEOUT = 5.0  # after this we use the rule fallback
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")

# The agent's tools: what it is allowed to do, in one place
ACTIONS = {
    "do_nothing": "Take no action.",
    "ask_patient": "Send the patient a check-in message and wait for a reply.",
    "alert_nurse": "Message the nurse right away with the event details.",
    "escalate": "Request emergency escalation; it only runs after a human approves.",
}
ALLOWED = set(ACTIONS)
TOOLS_TEXT = "\n".join(f"- {k}: {v}" for k, v in ACTIONS.items())

# SIMULATED patient profile (not real data)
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

pending, lock = {}, threading.Lock()

# ---- SQLite store for the patient profile (decisions.jsonl stays the agent's log) ----
import sqlite3

DB = ROOT / "logs" / "aegis.db"
DEVICE_PATIENT = {"band01": "101"}


def dbx(sql, args=(), fetch=False):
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


mq = mqtt.Client(CallbackAPIVersion.VERSION2)


def message_for(action, reason, extra, ev_id, dev):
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
            )  # never print the message: it can contain the token
    with lock:
        with open(LOG, "a") as f:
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
    row = {
        "ts": time.time(),
        "event_id": ev_id,
        "device": device,
        "action": action,
        "reason": reason,
        **extra,
    }
    with lock:
        with open(LOG, "a") as f:
            f.write(json.dumps(row) + "\n")
    _db_outcome(ev_id, action, extra.get("status"))
    mq.publish(f"aegisband/{device}/action", json.dumps(row), qos=1)
    threading.Thread(
        target=notify,
        args=(ev_id, device, message_for(action, reason, extra, ev_id, device)),
        daemon=True,
    ).start()


def ask_llm(ev):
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
    ev_id, dev = uuid.uuid4().hex[:8], ev["device"]
    ctx = {
        "p_fall": ev["p_fall"],
        "severity": ev["severity"],
        "detected_at": ev.get("detected_at"),
        "chunk_sent_at": ev.get("chunk_sent_at"),
    }

    _db_insert(ev_id, dev, ev["severity"], _clip_label())

    if ev["severity"] == "high":
        # rules act immediately; never wait for the LLM on a hard fall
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

    llm = ask_llm(ev)
    ctx["llm_action"] = llm["action"] if llm else None
    ctx["llm_reason"] = llm["reason"] if llm else None

    if llm is None:
        action, ctx["decided_by"], why = (
            "ask_patient",
            "fallback",
            "medium severity: check in before alerting anyone",
        )
    elif llm["action"] in ("ask_patient", "alert_nurse"):
        action, ctx["decided_by"], why = llm["action"], "llm", llm["reason"]
    else:
        action, ctx["decided_by"], why = (
            "ask_patient",
            "rule_override",
            "medium severity: never ignored, check in first",
        )

    if action == "alert_nurse":
        pending[ev_id] = {"device": dev, "state": "done"}
        decide(ev_id, dev, "alert_nurse", why, **ctx)
    else:
        t = threading.Timer(REPLY_TIMEOUT, on_timeout, args=(ev_id,))
        pending[ev_id] = {"device": dev, "state": "awaiting_reply", "timer": t}
        decide(ev_id, dev, "ask_patient", why, **ctx)
        t.start()


def on_timeout(ev_id):
    p = pending.get(ev_id)
    if p and p["state"] == "awaiting_reply":
        p["state"] = "done"
        decide(ev_id, p["device"], "alert_nurse", "no reply from patient in time")


def on_connect(c, u, flags, rc, props):
    c.subscribe("aegisband/+/event", qos=1)


def on_message(c, u, m):
    # own thread, so a slow LLM call can never block the MQTT loop
    threading.Thread(target=triage, args=(json.loads(m.payload),), daemon=True).start()


@asynccontextmanager
async def lifespan(app):
    mq.on_connect, mq.on_message = on_connect, on_message
    mq.connect(os.getenv("MQTT_HOST", "127.0.0.1"), int(os.getenv("MQTT_PORT", "1883")))
    mq.loop_start()
    yield
    mq.loop_stop()
    mq.disconnect()


app = FastAPI(lifespan=lifespan)


class Reply(BaseModel):
    event_id: str
    ok: bool


@app.post("/patient-reply")
def patient_reply(r: Reply):
    p = pending.get(r.event_id)
    if not p or p["state"] != "awaiting_reply":
        raise HTTPException(404, "no open check-in for this event")
    p["timer"].cancel()
    p["state"] = "done"
    if r.ok:
        decide(r.event_id, p["device"], "do_nothing", "patient replied they are fine")
    else:
        decide(r.event_id, p["device"], "alert_nurse", "patient asked for help")
    return {"ok": True}


@app.post("/approve/{event_id}")
def approve(event_id: str):
    p = pending.get(event_id)
    if not p or p["state"] != "awaiting_approval":
        raise HTTPException(404, "nothing awaiting approval")
    p["state"] = "done"
    decide(event_id, p["device"], "escalate", "approved by human", status="approved")
    return {"ok": True}


@app.get("/health")
def health():
    return {
        "ok": True,
        "open": {k: v["state"] for k, v in pending.items()},
        "patients": _pid_map(list(pending)),
    }


# ---- dashboard (views of the log + demo controls) ----
import random, subprocess, sys
from fastapi.responses import FileResponse

DATA = ROOT / "app" / "data" / "50Hz"
CLIPS = {
    "fall_u13": ("Fall: forward slip (user 13)", "F01/U13_R01_accel.csv"),
    "fall_u05": ("Fall: forward slip (user 5)", "F01/U05_R01_accel.csv"),
    "fall_u09": ("Fall: forward slip (user 9)", "F01/U09_R01_accel.csv"),
    "quiet_u21": ("Walking (user 21)", "D01/U21_R01_accel.csv"),
    "clap_u21": ("Clapping hands (user 21)", "D10/U21_R01_accel.csv"),
    "clap_u25": ("Clapping hands (user 25)", "D10/U25_R01_accel.csv"),
    "d03_u21": ("Stairs up and down (user 21)", "D03/U21_R01_accel.csv"),
    "d04_u21": ("Sit down and stand up (user 21)", "D04/U21_R01_accel.csv"),
}
playing = {"key": None, "proc": None}


def _available():
    return [k for k, v in CLIPS.items() if (DATA / v[1]).exists()]


def _active():
    pr = playing["proc"]
    return playing["key"] if pr is not None and pr.poll() is None else None


def _page(name):
    return FileResponse(ROOT / "app" / name)


@app.get("/")
def page_control():
    return _page("home.html")


@app.get("/patient")
def page_patient():
    return _page("patients.html")


@app.get("/nurse")
def page_nurse():
    return _page("nurses.html")


@app.get("/clips")
def clips():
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


@app.get("/decisions")
def decisions(n: int = 60):
    if not LOG.exists():
        return []
    with lock:
        lines = LOG.read_text().splitlines()[-n:]
    rows = [json.loads(l) for l in reversed(lines)]
    pmap = _pid_map([r["event_id"] for r in rows])
    for r in rows:
        r["patient_id"] = pmap.get(r["event_id"])
    return rows


@app.post("/replay/{clip}")
def replay(clip: str):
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
    playing.update(
        key=clip, proc=proc, t0=time.time(), patient=f"{random.randint(1, 50):03d}"
    )
    return {"ok": True, "clip": clip}


# ---- voice check-in: local speech-to-text, then rules, then LLM only if unclear ----
import re

STT_ENGINE = os.getenv("STT_ENGINE", "whisper")  # "whisper" (local) or "google"
LISTEN_SEC, SR_RATE = 5, 16000
_voice_lock = threading.Lock()
_whisper = None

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


def _record(sec=LISTEN_SEC):
    import sounddevice as sd

    audio = sd.rec(int(sec * SR_RATE), samplerate=SR_RATE, channels=1, dtype="float32")
    sd.wait()
    return audio[:, 0]


def transcribe(audio):
    global _whisper
    if float(abs(audio).max()) < 0.02:  # silence: do not let the model invent words
        return ""
    if STT_ENGINE == "google":
        import speech_recognition as sr

        pcm = (audio * 32767).astype("int16").tobytes()
        try:
            return sr.Recognizer().recognize_google(sr.AudioData(pcm, SR_RATE, 2))
        except sr.UnknownValueError:
            return ""
    if _whisper is None:
        from faster_whisper import WhisperModel

        _whisper = WhisperModel("tiny.en", device="cpu", compute_type="int8")
    segs, _ = _whisper.transcribe(audio, language="en", vad_filter=True)
    return " ".join(s.text for s in segs).strip()


def ask_llm_reply(text):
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


@app.post("/voice/warmup")
def voice_warmup():
    def load():
        try:
            import numpy as np

            transcribe(np.zeros(SR_RATE, dtype="float32") + 0.1)  # loads the model once
        except Exception as e:
            print("STT warmup failed:", type(e).__name__)

    threading.Thread(target=load, daemon=True).start()
    return {"ok": True}


@app.post("/voice/listen/{event_id}")
def voice_listen(event_id: str):
    p = pending.get(event_id)
    if not p or p["state"] != "awaiting_reply":
        raise HTTPException(404, "no open check-in for this event")
    if not _voice_lock.acquire(blocking=False):
        return {"heard": "", "decision": None, "busy": True}
    try:
        print("voice: recording", flush=True)
        audio = _record()
        print("voice: transcribing", flush=True)
        text = transcribe(audio)
        print("voice: heard", repr(text), flush=True)
    except Exception as e:
        print("STT failed:", type(e).__name__, e, flush=True)
        raise HTTPException(500, "speech recognition failed")
    finally:
        _voice_lock.release()
    if not text or p["state"] != "awaiting_reply":
        return {
            "heard": text,
            "decision": None,
        }  # silence: the 15 s timeout alerts the nurse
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
    return {"heard": text, "decision": verdict}


# ---- patients (50 simulated), ward overview, profiles ----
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


def _patient(pid):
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
    try:
        n = int(pid)
    except ValueError:
        raise HTTPException(404, "unknown patient")
    if not 1 <= n <= N_PATIENTS:
        raise HTTPException(404, "unknown patient")
    return f"{n:03d}"


def _clip_label():
    k = playing["key"]
    if k and time.time() - playing.get("t0", 0) < 120:
        return CLIPS[k][1].split("/")[0]
    return None


def _clip_patient():
    if playing.get("key") and time.time() - playing.get("t0", 0) < 120:
        return playing.get("patient")
    return None


def _pid_map(ids):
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


@app.get("/patients")
def patients():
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


@app.get("/profile/{pid}")
def page_profile(pid: str):
    return _page("profile.html")


# ---- nurses (5, each supervises 10 patients) and the demo button ----
NURSES = ["Yeji", "Lia", "Ryujin", "Chaeryeong", "Yuna"]


def _nurse_of(pid):
    return f"{(int(pid) - 1) // 10 + 1:02d}"


def _nurse(nid):
    return {"id": nid, "name": "Nurse " + NURSES[int(nid) - 1]}


def _norm_nid(nid):
    try:
        n = int(nid)
    except ValueError:
        raise HTTPException(404, "unknown nurse")
    if not 1 <= n <= len(NURSES):
        raise HTTPException(404, "unknown nurse")
    return f"{n:02d}"


def _event_rows(where="", args=(), limit=20):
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
        if not 1 <= int(e["patient_id"]) <= N_PATIENTS:
            continue
        pt = _patient(e["patient_id"])
        e["patient_name"], e["nurse_id"], e["nurse"] = (
            pt["name"],
            pt["nurse_id"],
            pt["nurse"],
        )
        out.append(e)
    return out


@app.get("/api/events")
def api_events(live: int = 1, limit: int = 10):
    return _event_rows("WHERE source='live'" if live else "", (), limit)


@app.get("/api/nurses")
def api_nurses():
    since, agg = time.time() - 30 * 86400, {}
    for pid, kind, n in dbx(
        "SELECT patient_id, kind, COUNT(*) FROM events WHERE ts>=? "
        "GROUP BY patient_id, kind",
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


@app.post("/api/demo")
def api_demo():
    avail = _available()
    falls = [k for k in avail if CLIPS[k][1].startswith("F")]
    false = [k for k in avail if CLIPS[k][1].startswith("D10")]
    pool = random.choices([falls, false], weights=[65, 35])[0] or falls or false
    if not pool:
        raise HTTPException(400, "no demo clips found")
    r = replay(random.choice(pool))
    return {**r, "patient": _patient(playing["patient"])}


# ---- pages for the new layout ----
@app.get("/demo")
def page_demo():
    return _page("demo.html")


@app.get("/patient/{pid}")
def page_patient_detail(pid: str):
    return _page("patient.html")


@app.get("/nurse/{nid}")
def page_nurse_detail(nid: str):
    return _page("nurse.html")


@app.get("/style.css")
def css():
    return FileResponse(ROOT / "app" / "style.css", media_type="text/css")


@app.get("/app.js")
def js():
    return FileResponse(ROOT / "app" / "app.js", media_type="application/javascript")


@app.post("/api/contact")
async def contact(request: Request):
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


from fastapi.staticfiles import StaticFiles


@app.get("/business")
def page_business():
    return _page("business.html")


app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")


@app.get("/live")
def page_live():
    return _page("live.html")
