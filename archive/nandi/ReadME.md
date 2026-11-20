# AegisBand: Edge-AIoT Fall Detection and Triage (Prototype)

IoT course project, Sejong University, Fall 2026. Due Dec 14, 2026.

## Problem card

- **Who is monitored:** a simulated elderly patient. Patient profiles and patient replies are simulated.
- **Sensor:** a wrist-worn accelerometer (acc only for now).
- **What the system detects:** falls, from 20-row windows of motion data (the paper maps 20 rows to about 5 s; sampling rate unverified).
- **What the agent decides:** do nothing, check in with the patient, or escalate. Decisions come from the model output, severity rules (impact strength, stillness), and simulated patient context.
- **Data:** wrist-worn geriatric fall dataset, Nandi et al. (Zenodo 10.5281/zenodo.10013090). 41 volunteers, 16 ADL types, 8 fall types (staged). The paper describes hard and soft falls; whether fall types carry severity labels: verify. Severity in this project comes from my own rules.
- **What this does not claim:** this is a prototype on staged data. It has no clinical validity and must not be used for real patient care.

## Status

Week 1 done: data checks, 20-row windows with 6 simple features, split by volunteer (8 test volunteers), baseline random forest.

Baseline (threshold 0.5, untuned, unseen volunteers): 40 of 64 falls caught; 95 false-alarm windows out of 8,024 normal windows (12 of 128 normal files with at least one).

Next: Week 2, better model, severity rules, agent with 3 test scenarios.

## Setup

(Added in Week 4.)