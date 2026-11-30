import json, os, threading, time, uuid
from contextlib import asynccontextmanager
from pathlib import Path

import paho.mqtt.client as mqtt
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from paho.mqtt.enums import CallbackAPIVersion
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[2]          # repo root
load_dotenv(ROOT / ".env")

LOG = ROOT / "logs" / "decisions.jsonl"
LOG.parent.mkdir(exist_ok=True)

REPLY_TIMEOUT = 15.0                                # seconds to wait for the patient
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")
LLM_TIMEOUT = 5.0                                   # after this we use the rule fallback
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
PATIENT = {"age": 82, "lives_alone": True, "time_of_day": "afternoon", "falls_last_month": 0}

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
mq = mqtt.Client(CallbackAPIVersion.VERSION2)


def message_for(action, reason, extra, ev_id, dev):
    if action == "ask_patient":
        return f"[PATIENT] Our band noticed a sudden movement. Are you OK? (event {ev_id})"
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
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                              json={"chat_id": TG_CHAT, "text": text}, timeout=5)
            status = "sent" if r.ok else f"failed {r.status_code}"
        except Exception as e:
            status = "failed"
            print("Telegram failed:", type(e).__name__)   # never print the message: it can contain the token
    with lock:
        with open(LOG, "a") as f:
            f.write(json.dumps({"ts": time.time(), "event_id": ev_id, "device": dev,
                                "action": "notification", "channel": "telegram",
                                "status": status, "text": text}) + "\n")


def decide(ev_id, device, action, reason, **extra):
    row = {"ts": time.time(), "event_id": ev_id, "device": device,
           "action": action, "reason": reason, **extra}
    with lock:
        with open(LOG, "a") as f:
            f.write(json.dumps(row) + "\n")
    mq.publish(f"aegisband/{device}/action", json.dumps(row), qos=1)
    threading.Thread(target=notify,
                     args=(ev_id, device, message_for(action, reason, extra, ev_id, device)),
                     daemon=True).start()


def ask_llm(ev):
    if not (GEMINI_KEY and GEMINI_MODEL):
        return None
    event = {k: ev.get(k) for k in ("p_fall", "severity", "peak", "stillness")}
    body = {
        "contents": [{"parts": [{"text": PROMPT.format(
            event=json.dumps(event), patient=json.dumps(PATIENT), actions=TOOLS_TEXT)}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=LLM_TIMEOUT)
        r.raise_for_status()
        out = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
        if out.get("action") in ALLOWED and isinstance(out.get("reason"), str):
            return out
    except Exception as e:
        print("LLM failed, using fallback:", type(e).__name__)
    return None


def triage(ev):
    ev_id, dev = uuid.uuid4().hex[:8], ev["device"]
    ctx = {"p_fall": ev["p_fall"], "severity": ev["severity"],
           "detected_at": ev.get("detected_at"), "chunk_sent_at": ev.get("chunk_sent_at")}

    if ev["severity"] == "high":
        # rules act immediately; never wait for the LLM on a hard fall
        ctx.update(llm_action=None, llm_reason=None, decided_by="rule")
        pending[ev_id] = {"device": dev, "state": "awaiting_approval"}
        decide(ev_id, dev, "alert_nurse", "hard impact then stillness: tell the nurse now", **ctx)
        decide(ev_id, dev, "escalate", "emergency escalation needs human approval",
               status="pending_approval", **ctx)
        return

    llm = ask_llm(ev)
    ctx["llm_action"] = llm["action"] if llm else None
    ctx["llm_reason"] = llm["reason"] if llm else None

    if llm is None:
        action, ctx["decided_by"], why = "ask_patient", "fallback", "medium severity: check in before alerting anyone"
    elif llm["action"] in ("ask_patient", "alert_nurse"):
        action, ctx["decided_by"], why = llm["action"], "llm", llm["reason"]
    else:
        action, ctx["decided_by"], why = "ask_patient", "rule_override", "medium severity: never ignored, check in first"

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
    return {"ok": True, "open": {k: v["state"] for k, v in pending.items()}}