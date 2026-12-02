# AegisBand: fall-triage agent for a wrist band

A simulated wrist band streams accelerometer data over MQTT. An edge service detects possible falls with a small neural network. A cloud agent decides what to do (ask the patient, alert a nurse, escalate) and every decision is logged. Dangerous actions need human approval.

Course: IoT (Sejong University, Fall 2026). Solo project.

## Architecture

```
replay.py -> Mosquitto :1883 -> edge.py (:8001) -> Mosquitto -> cloud.py (:8002, agent) -> action topic + Telegram
 (band)       aegisband/band01/accel   (detector)   .../event      (triage)                  .../action
```

- **edge.py**: 3 s windows, 18 features, ANN, threshold 0.75, 2 windows in a row, severity from peak impact and stillness.
- **cloud.py**: the triage agent with four tools: `do_nothing`, `ask_patient`, `alert_nurse`, `escalate`.
  - High severity: rules alert the nurse immediately. Escalation waits for human approval (`POST /approve/<event_id>`). The LLM is not called.
  - Medium severity: Gemini suggests `ask_patient` or `alert_nurse`. Rules can override it. If the LLM fails, the rule fallback asks the patient. No patient reply in 15 s means `alert_nurse`.
  - Every decision is one JSON line in `logs/decisions.jsonl` with `reason` and `decided_by` (`llm`, `rule`, `fallback`, `rule_override`).

## Setup (once)

Requires Python 3.11+ and Mosquitto installed. Windows, Git Bash.

```bash
python -m venv .venv && source .venv/Scripts/activate && pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`: set `GEMINI_API_KEY` and `GEMINI_MODEL`. Telegram is optional (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`). Without a Gemini key the agent uses the rule fallback.

Only one Mosquitto broker may run. Disable the Windows Mosquitto service if it is enabled.

## Run

One command starts the broker, the edge detector and the cloud agent, then replays a demo clip:

```bash
bash run_all.sh fall      # or: clap, quiet
```

- Without an argument it only starts the three servers.
- Server logs go to `logs/broker.log`, `logs/edge.log` and `logs/cloud.log`; agent decisions go to `logs/decisions.jsonl`.
- Approve and reply buttons: http://127.0.0.1:8002/docs
- Ctrl+C stops everything.
- Notebooks (optional): `pip install jupyter matplotlib`.

## Demo clips

| Scenario | File | Expected |
|---|---|---|
| Fall (U13, F01) | `app/data/50Hz/F01/U13_R01_accel.csv` | `alert_nurse` + pending `escalate` |
| Clapping, false alarm (U21, D10) | `app/data/50Hz/D10/U21_R01_accel.csv` | `ask_patient`, then reply decides |
| Quiet activity (U21, D01) | `app/data/50Hz/D01/U21_R01_accel.csv` | no event, no action |

Human steps (simulated patient and nurse). Interactive buttons are at http://127.0.0.1:8002/docs:

- Approve an escalation: `POST /approve/{event_id}`
- Patient reply: `POST /patient-reply` with `{"event_id": "...", "ok": true}` (`false` means asking for help)

## Contract

- Broker: any MQTT broker. Set `MQTT_HOST` and `MQTT_PORT` to point at a different one (default 127.0.0.1:1883).
- Topics: `aegisband/band01/accel` (samples in), `aegisband/band01/event` (detections), `aegisband/band01/action` (agent decisions).

## Data and results

Dataset: WEDA-FALL (falls from users 1-14 only, elders 21-31 have daily activities only). Model: ANN on 18 features, frozen. A CNN was tied with it (PR-AUC 0.808 vs 0.799), so the simpler ANN was kept.

- Falls caught (out-of-fold, by file): 332 of 350 (94.9%).
- Window recall, 5-fold by user: 78.1% +/- 4.0%.
- False alarms on daily activities: about 9.7% of young-user files, 25.5% of elder files (40 of 157). Worst: clapping 18/32, hitting a table 13/31, door 8/29.
- Detection delay: median 2.5 s (IQR 2.3-3.0 s, max 4.4 s), plus up to 1 s chunking. Processing about 1 ms.

## Limitations

- Falls are staged, and elders have no fall recordings.
- Recording-rate confound: young-user falls are mostly about 40 Hz, daily activities about 50 Hz.
- Severity thresholds are hand-set, and the alarm threshold was chosen on the same sweep used for evaluation.
- Demo clips come from users the saved model was trained on.
- Patient replies and nurse alerts are simulated by design.

## Future work

Voice check-in with the patient, dashboard with approval buttons, database for the decision log, Docker, an automated scenario script.
