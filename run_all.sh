#!/usr/bin/env bash
# Starts broker, edge and cloud. Optionally replays a demo clip.
# Usage: bash run_all.sh [fall|clap|quiet]
cd "$(dirname "$0")" || exit 1

case "$1" in
  fall)  CLIP="app/data/50Hz/F01/U13_R01_accel.csv" ;;
  clap)  CLIP="app/data/50Hz/D10/U21_R01_accel.csv" ;;
  quiet) CLIP="app/data/50Hz/D01/U21_R01_accel.csv" ;;
  "")    CLIP="" ;;
  *)     echo "unknown clip '$1' (use fall, clap or quiet)"; exit 1 ;;
esac

source .venv/Scripts/activate
mkdir -p logs
MOSQ=$(command -v mosquitto || echo "/c/Program Files/mosquitto/mosquitto.exe")
MOSQ=$(command -v mosquitto || echo "/c/Program Files/mosquitto/mosquitto.exe")

cleanup() { echo "stopping..."; kill $(jobs -p) 2>/dev/null; taskkill //F //IM mosquitto.exe //IM uvicorn.exe >/dev/null 2>&1; }
trap cleanup EXIT INT TERM

"$MOSQ" -c mosquitto.conf -v > logs/broker.log 2>&1 &
sleep 2
uvicorn app.src.edge:app --port 8001 > logs/edge.log 2>&1 &
uvicorn app.src.cloud:app --port 8002 > logs/cloud.log 2>&1 &
sleep 5

if [ -n "$CLIP" ]; then
  python app/src/replay.py --file "$CLIP"
fi

echo "Running. Approve/reply buttons: http://127.0.0.1:8002/docs  (Ctrl+C to stop)"
wait
