# AegisBand: fall-triage agent for a wrist band

A simulated wrist band streams accelerometer data over MQTT. An edge service detects possible falls with a small neural network. A cloud agent decides what to do (ask the patient, alert a nurse, escalate) and every decision is logged. Dangerous actions need human approval.

Course: IoT (Sejong University, Fall 2026). Solo project (team name Dum-E).

## Quick start (4 commands)

Requires Python 3.11+, Mosquitto, Git Bash on Windows.

```bash
python -m venv .venv && source .venv/Scripts/activate && pip install -r requirements.txt   # 1. install
cp .env.example .env                                                                       # 2. settings (add your Gemini key and model name)
git clone --depth 1 --filter=blob:none --sparse https://github.com/joaojtmarques/WEDA-FALL.git ../WEDA-FALL \
  && git -C ../WEDA-FALL sparse-checkout set dataset/50Hz && mkdir -p app/data && cp -r ../WEDA-FALL/dataset/50Hz app/data/   # 3. data
bash run_all.sh fall                                                                       # 4. run (or: clap, quiet)
```

Then open http://127.0.0.1:8002/. Ctrl+C stops everything.

Notes:

- The dataset is not committed (55 MB). Step 3 downloads only the 50 Hz folder of WEDA-FALL. Expected layout: `app/data/50Hz/F01/U13_R01_accel.csv`.
- Without a Gemini key the agent uses its rule fallback. Telegram is optional.
- Only one Mosquitto broker may run. Disable the Windows Mosquitto service if it is enabled.
- Optional: `python seed_demo_data.py` adds SIMULATED history for the 50 patients (view only).

## Architecture

```
replay.py -> Mosquitto :1883 -> edge.py (:8001) -> Mosquitto -> cloud.py (:8002, agent + pages) -> action topic + Telegram
 (band)       aegisband/band01/accel   (detector)   .../event      (triage)                          .../action
```

- **edge.py** (runs locally): 3 s windows, 18 features, ANN, threshold 0.75, 2 windows in a row, severity from peak impact and stillness.
- **cloud.py**: the triage agent with four tools: `do_nothing`, `ask_patient`, `alert_nurse`, `escalate`.
    - **High severity:** rules alert the nurse at once. Escalation waits for human approval. The LLM is not called.
    - **Medium severity:** Gemini suggests `ask_patient` or `alert_nurse` (5 s timeout). Rules can override it. If the LLM fails, the rule fallback asks the patient. No patient reply within 30 s means `alert_nurse`.
    - If the patient asks for help, the nurse is alerted and an escalation is queued for a nurse to approve (`HELP_NEEDS_APPROVAL=0` turns this off).
    - Every decision is one JSON line in `logs/decisions.jsonl` with `reason` and `decided_by` (`llm`, `rule`, `fallback`, `rule_override`).
- **Voice check-in:** the patient page records the laptop microphone (5 s) and transcribes it locally with faster-whisper (`tiny.en`, no internet). Rules read the words first (help words, then fine words); Gemini is only asked if the reply is unclear. An unclear or empty reply never counts as "fine".
- **Storage:** SQLite (`logs/aegis.db`) holds events for the patient and nurse pages. 50 simulated patients, 5 simulated nurses (10 patients each).

## Pages (served by cloud.py on :8002)

| Page                        | Purpose                                                                                    |
| --------------------------- | ------------------------------------------------------------------------------------------ |
| `/`                         | Home                                                                                       |
| `/demo`                     | Start button picks a random scenario (or tap one) and shows which simulated patient it hit |
| `/patient`, `/patient/<id>` | Patient list; patient page with 7/30 day stats, history, check-in (buttons or voice)       |
| `/nurse`, `/nurse/<id>`     | Nurse list; nurse page with their patients, live alerts and escalation approval            |
| `/business`                 | Product page with a contact form (saved to `logs/contact_requests.jsonl`)                  |
| `/docs`                     | API docs (approve and reply buttons)                                                       |

The pages load Tailwind and Google Fonts from a CDN, so they need an internet connection to look right.

## Demo scenarios

| Scenario                                  | File                                  | Expected                                                            |
| ----------------------------------------- | ------------------------------------- | ------------------------------------------------------------------- |
| Falls F01-F04                             | `app/data/50Hz/F0x/U13_R01_accel.csv` | high or medium event; high gives `alert_nurse` + pending `escalate` |
| Walking (U21, D01)                        | `D01/U21_R01_accel.csv`               | no event, no action                                                 |
| Clapping, false alarm (U21, D10)          | `D10/U21_R01_accel.csv`               | `ask_patient`, then the reply decides                               |
| Stairs (D03), sit down and stand up (D04) | `D03`, `D04` / `U21_R01_accel.csv`    | usually no event; if one fires, `ask_patient`                       |

Human steps (simulated patient and nurse): answer the check-in on the patient page (buttons or microphone), approve an escalation on the nurse page.

Example decision log with three scenarios: `logs/decision_log_demo.jsonl`


1. Fall (F01): `alert_nurse` (rule) -> `escalate` pending -> approved by a human.
2. Clapping (D10): `ask_patient` (LLM) -> patient says "I'm fine" -> `do_nothing`. This is the no-action case.
3. Clapping (D10): `ask_patient` (LLM) -> no reply in 30 s -> `alert_nurse`.

## Contract

- Broker: any MQTT broker. Set `MQTT_HOST` and `MQTT_PORT` to use a different one (default 127.0.0.1:1883).
- Topics: `aegisband/band01/accel` (samples in), `aegisband/band01/event` (detections), `aegisband/band01/action` (agent decisions).

## Settings (`.env`)

| Variable                                 | Meaning                                                                         |
| ---------------------------------------- | ------------------------------------------------------------------------------- |
| `GEMINI_API_KEY`, `GEMINI_MODEL`         | LLM for medium-severity triage and unclear voice replies                        |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | optional phone notifications                                                    |
| `STT_ENGINE`                             | `whisper` (local, default) or `google` (needs internet and `SpeechRecognition`) |
| `WHISPER_MODEL`, `LISTEN_SEC`            | local model size (default `tiny.en`) and recording length (default 5 s)         |
| `HELP_NEEDS_APPROVAL`                    | `1` (default) queues an escalation when the patient asks for help               |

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
- Patients, nurses, patient replies and nurse alerts are simulated by design. This is a course prototype, not a validated medical device.
- The LLM (Gemini) is an external service; the detector, speech-to-text and rule fallback run locally.
- Voice replies are keyword-based: negations such as "I'm not hurt" count as a call for help (safe direction).
- Page styling needs an internet connection (CDN).

## AI use

Code was written with AI assistance (Claude; ChatGPT and Gemini were also used as build tools), as allowed by the course, then reviewed, run and tested by me. Page visuals were first designed with an AI design tool. The report and slides were drafted with AI and edited by me. Gemini runs inside the agent at runtime. Dataset: WEDA-FALL (see its repository for licence and citation).

## Contribution

| Part                                                 | Who                       |
| ---------------------------------------------------- | ------------------------- |
| Everything (data, model, edge, agent, pages, report) | Fairuz (solo, team Dum-E) |

## Future work

Docker, an automated scenario script, a fully local LLM option, evaluation on real elderly fall data.
