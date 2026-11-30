# AegisBand: Edge-AIoT fall detection and triage for elderly care

Solo project for the IoT course (Sejong University). **Status: end of week 2 (Nov 22, 2026).**

A simulated wrist band streams accelerometer data over MQTT. An edge service detects possible falls and rates their severity. A cloud triage agent decides what to do and logs every decision with its reason. Wrist sensors are used instead of cameras because many people do not want a camera in their home for privacy reasons.

The band, the patient's replies and the nurse alerts are simulated (a replayed recording, scripted replies, and log entries).

## Architecture

```
replay.py ──accel──▶ Mosquitto ──accel──▶ edge.py ──event──▶ Mosquitto ──event──▶ cloud.py ──action──▶ Mosquitto
(simulated band)     :1883                :8001               :1883                :8002
```

| Topic | Published by | QoS | Content |
|---|---|---|---|
| `aegisband/<device>/accel` | replay.py | 0 | about 1 s chunk of samples with their original timestamps |
| `aegisband/<device>/event` | edge.py | 1 | fall probability, severity, peak, stillness |
| `aegisband/<device>/action` | cloud.py | 1 | the decision, its reason and its status |

- **Edge** (`app/src/edge.py`): cuts 3 s windows (stride 1 s) by the signal's own timestamps, computes 18 features, scores them with a small neural network (ANN), and raises an event when 2 consecutive windows pass the 0.75 threshold. Severity comes from the impact peak and the stillness afterwards. The edge never reads the fall annotations.
- **Cloud** (`app/src/cloud.py`): medium severity, ask the patient first. A "fine" reply means do nothing; no reply within 15 s or a call for help means alert the nurse. High severity, alert the nurse at once; escalation waits for a human to approve (`POST /approve/<event_id>`). Every decision is a JSON line in `logs/decisions.jsonl`.
- One shared function (`extract_features` in `app/src/features.py`) is used for both training and serving.

## Week 2: what was done

1. **Dataset.** Switched to WEDA-FALL (wrist accelerometer, 50 Hz folder). The professor confirmed it. The earlier dataset did not perform well with an ANN or a 1D-CNN.
2. **Model.** Built 3 s windows with 18 features. A shallow ANN and a 1D-CNN performed the same at a matched false-alarm rate (PR-AUC 0.799 vs 0.808), so the ANN is deployed because it is cheaper on the edge.
3. **Operating point.** Chose threshold 0.75 with 2 consecutive windows from a file-level sweep, and froze the model (`app/model/`).
4. **Data check.** Measured the sample rate of every file and found a recording-rate confound (see Limitations).
5. **Pipeline.** Installed Mosquitto and built the replay script, the edge service and the cloud agent. The live results match the offline results on all three demo clips.
6. **Measurements.** Measured detection delay and processing time (below).

## Results

Split by volunteer. Falls exist only for young volunteers (users 1 to 14); elderly volunteers (21 to 31) contributed daily-activity recordings only.

| Measure | Result |
|---|---|
| Falls caught (file level, threshold 0.75, 2 windows) | 332 of 350 (94.9%) |
| Young daily-activity files that trigger | about 9.7% |
| Elderly daily-activity files that trigger | 40 of 157 (25.5%) |
| Window-level recall, 5-fold by user | 78.1% ± 4.0% |

Young results are out-of-fold. Elderly results use the final model, since those users were not in training.

Elderly false alarms by activity: clapping 18 of 32, hitting a table 13 of 31, opening and closing a door 8 of 29, one other activity 1 of 10, two others 0 of 55. They concentrate in abrupt hand impacts, which look like a fall to a wrist sensor. This explanation is a hypothesis and was not tested. The agent's patient check-in is what absorbs these false alarms.

### Demo clips

| Clip | Expected | Live result |
|---|---|---|
| Fall (user 13, F01) | high severity, alarm at window 3 | peak 57.2, stillness 0.5, nurse alerted, escalation waits for approval |
| Clapping (user 21, D10) | medium severity, alarm at window 9 | ask patient, then do nothing (reply) or alert nurse (15 s timeout) |
| Quiet daily activity (user 21, D01) | no event | no event |

### Latency

- Detection delay (annotated fall start to alert, in signal time): median **2.5 s** (middle half 2.3 to 3.0 s, worst 4.4 s) over 49 caught fall files of users 13 and 14. Add up to about 1 s for the replay's chunking.
- Processing: about 1 ms in the edge and under 2 ms in the cloud.
- These are estimates: the users were in the saved model's training set, the fall start times are manual annotations, and everything ran on one machine.

## Limitations

- Falls are staged by young volunteers; elderly volunteers have daily activities only, so the miss rate for elderly people is unknown.
- **Recording-rate confound.** In the young group, 325 falls were recorded at about 40 Hz and 462 daily activities at about 50 Hz (the only 50 Hz falls, 25 files, are from user 14). The model may partly pick up the recording setup. A check on user 14 gave 64% window recall against 77% for user 13, so it did not collapse, but a small effect cannot be ruled out.
- Elderly daily activities trigger more false alarms (25.5% against about 9.7%).
- The severity rule (peak at least 30, stillness at most 1.5) is a hand-set proxy, not a clinical measure.
- The threshold was chosen on the same sweep it is reported on, and the demo fall clip comes from a user the saved model trained on.

## How to run

Install: `pip install paho-mqtt fastapi uvicorn joblib scikit-learn pandas numpy`. Put the WEDA-FALL 50 Hz folder in `app/data/50Hz/`.

`mosquitto.conf`:
```
listener 1883 127.0.0.1
allow_anonymous true
```

Run each of these in its own terminal (Git Bash, venv active, repo root). Start the broker first:
```bash
"/c/Program Files/mosquitto/mosquitto.exe" -c "D:/Aegis Dum-E/mosquitto.conf" -v
uvicorn --app-dir app/src edge:app --port 8001 --reload
uvicorn --app-dir app/src cloud:app --port 8002 --reload
```

Replay a demo clip, then read the log:
```bash
python app/src/replay.py --file "app/data/50Hz/D10/U21_R01_accel.csv" --speed 20
tail -2 logs/decisions.jsonl
curl -X POST http://127.0.0.1:8002/patient-reply -H "Content-Type: application/json" -d '{"event_id":"<id from the log>","ok":true}'
```

The broker host and port can be changed with `MQTT_HOST` and `MQTT_PORT`. Only one Mosquitto should run on port 1883; disable the Windows Mosquitto service if it is installed.

## Not done yet

- LLM layer in the cloud agent (free-tier Gemini suggests the action, rule-based checks override it, and the current rules are the fallback). The professor will decide on it later.
- Dashboard for the week 7 contract: show the machine's IP address, enter a broker IP, publish to it.
- Scenario tests, results table, report, demo video and slides.