import os
import json, threading, time, uuid
from contextlib import asynccontextmanager
from pathlib import Path

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

LOG = Path("logs/decisions.jsonl")
LOG.parent.mkdir(exist_ok=True)
REPLY_TIMEOUT = 15.0  # seconds to wait for the patient
pending, lock = {}, threading.Lock()
mq = mqtt.Client(CallbackAPIVersion.VERSION2)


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
    mq.publish(f"aegisband/{device}/action", json.dumps(row), qos=1)


def triage(ev):
    ev_id, dev = uuid.uuid4().hex[:8], ev["device"]
    ctx = {
        "p_fall": ev["p_fall"],
        "severity": ev["severity"],
        "detected_at": ev["detected_at"],
        "chunk_sent_at": ev["chunk_sent_at"],
    }
    if ev["severity"] == "high":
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
    else:
        t = threading.Timer(REPLY_TIMEOUT, on_timeout, args=(ev_id,))
        pending[ev_id] = {"device": dev, "state": "awaiting_reply", "timer": t}
        decide(
            ev_id,
            dev,
            "ask_patient",
            "medium severity: check in before alerting anyone",
            **ctx,
        )
        t.start()


def on_timeout(ev_id):
    p = pending.get(ev_id)
    if p and p["state"] == "awaiting_reply":
        p["state"] = "done"
        decide(ev_id, p["device"], "alert_nurse", "no reply from patient in time")


def on_connect(c, u, flags, rc, props):
    c.subscribe("aegisband/+/event", qos=1)


def on_message(c, u, m):
    triage(json.loads(m.payload))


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
