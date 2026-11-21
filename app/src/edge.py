import os
import json, time
from contextlib import asynccontextmanager
from pathlib import Path

import joblib, numpy as np
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from fastapi import FastAPI

from app.src.features import extract_features, WINDOW_SEC, STRIDE_SEC

MODEL_DIR = Path(__file__).resolve().parent.parent / "model"
model = joblib.load(MODEL_DIR / "ann_model.pkl")
scaler = joblib.load(MODEL_DIR / "scaler.pkl")
cfg = json.load(open(MODEL_DIR / "config.json"))
THR, K = cfg["thr"], cfg["k"]
assert cfg["window_sec"] == WINDOW_SEC and cfg["stride_sec"] == STRIDE_SEC

# PROVISIONAL severity thresholds (m/s^2): tune after looking at real events
PEAK_HI, STILL_LO = 30.0, 1.5

state = {}  # one entry per device
mq = mqtt.Client(CallbackAPIVersion.VERSION2)


def new_state():
    return {
        "t": np.empty(0),
        "xyz": np.empty((0, 3)),
        "start": None,
        "streak": 0,
        "n_win": 0,
        "probs": [],
    }


def handle(device, msg):
    if msg["seq"] == 0:  # new replay -> fresh state
        state[device] = new_state()
    st = state.setdefault(device, new_state())

    if msg["t"]:
        st["t"] = np.concatenate([st["t"], msg["t"]])
        st["xyz"] = np.vstack(
            [st["xyz"], np.column_stack([msg["x"], msg["y"], msg["z"]])]
        )
    if st["start"] is None and len(st["t"]):
        st["start"] = st["t"][0]

    # same windowing rule as build_dataset, but online
    while st["start"] is not None and st["start"] + WINDOW_SEC <= st["t"][-1]:
        s, e = st["start"], st["start"] + WINDOW_SEC
        i0, i1 = np.searchsorted(st["t"], s), np.searchsorted(st["t"], e)
        if i1 - i0 > 10:
            f = extract_features(st["xyz"][i0:i1], st["t"][i0:i1])
            p = float(model.predict_proba(scaler.transform(f.reshape(1, -1)))[0, 1])
            idx = st["n_win"]
            st["n_win"] += 1
            st["probs"].append(p)

            st["streak"] = st["streak"] + 1 if p >= THR else 0
            if st["streak"] == K:  # fires once per run of hits
                peak, still = float(f[14]), float(f[16])  # |a| peak, last-1s stillness
                event = {
                    "device": device,
                    "window_idx": idx,
                    "p_fall": round(p, 3),
                    "severity": (
                        "high" if (peak >= PEAK_HI and still <= STILL_LO) else "medium"
                    ),
                    "peak": round(peak, 2),
                    "stillness": round(still, 2),
                    "window_start": s,
                    "window_end": e,
                    "detected_at": time.time(),
                    "chunk_sent_at": msg["sent_at"],
                }
                mq.publish(f"aegisband/{device}/event", json.dumps(event), qos=1)
        st["start"] += STRIDE_SEC

    keep = np.searchsorted(st["t"], st["start"]) if st["start"] is not None else 0
    st["t"], st["xyz"] = st["t"][keep:], st["xyz"][keep:]


def on_connect(c, u, flags, rc, props):
    c.subscribe("aegisband/+/accel", qos=0)


def on_message(c, u, m):
    handle(m.topic.split("/")[1], json.loads(m.payload))


@asynccontextmanager
async def lifespan(app):
    mq.on_connect, mq.on_message = on_connect, on_message
    mq.connect(os.getenv("MQTT_HOST", "127.0.0.1"), int(os.getenv("MQTT_PORT", "1883")))
    mq.loop_start()
    yield
    mq.loop_stop()
    mq.disconnect()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
def health():
    return {"ok": True, "devices": list(state), "thr": THR, "k": K}


@app.get("/probs/{device}")
def probs(device: str):
    return {"probs": [round(p, 4) for p in state.get(device, {}).get("probs", [])]}
