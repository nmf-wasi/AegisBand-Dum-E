import os
import argparse, json, time
import numpy as np
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from features import load_signal

ap = argparse.ArgumentParser()
ap.add_argument("--file", required=True)
ap.add_argument("--device", default="band01")
ap.add_argument("--speed", type=float, default=1.0)  # 1 = demo, ~20 = testing
ap.add_argument("--chunk", type=float, default=1.0)  # seconds of signal per message
a = ap.parse_args()

times, sig = load_signal(a.file)
topic = f"aegisband/{a.device}/accel"

c = mqtt.Client(CallbackAPIVersion.VERSION2)
c.connect(os.getenv("MQTT_HOST", "127.0.0.1"), int(os.getenv("MQTT_PORT", "1883")))
c.loop_start()

t0, t_end = times[0], times[-1]
n_chunks = int(np.ceil((t_end - t0) / a.chunk))
start, sent = time.monotonic(), 0

for i in range(n_chunks):
    lo, hi = t0 + i * a.chunk, t0 + (i + 1) * a.chunk
    i0, i1 = np.searchsorted(times, lo), np.searchsorted(times, hi)
    last = i == n_chunks - 1
    if last:
        i1 = len(times)  # include the final sample

    # wait until this chunk would have finished arriving "live"
    due = (min(hi, t_end) - t0) / a.speed
    time.sleep(max(0.0, due - (time.monotonic() - start)))

    if i1 > i0 or last:
        payload = {
            "device": a.device,
            "seq": i,
            "last": last,
            "sent_at": time.time(),
            "t": times[i0:i1].tolist(),
            "x": sig[i0:i1, 0].tolist(),
            "y": sig[i0:i1, 1].tolist(),
            "z": sig[i0:i1, 2].tolist(),
        }
        c.publish(topic, json.dumps(payload), qos=0).wait_for_publish()
        sent += i1 - i0

c.loop_stop()
c.disconnect()
print(f"published {sent} of {len(times)} samples in {n_chunks} chunks")
