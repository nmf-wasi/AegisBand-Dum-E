#!/usr/bin/env bash
# Starts broker, edge and cloud. Optionally replays a demo clip.
# Usage: bash run_all.sh [fall|clap|quiet]
# Windows + Git Bash (works with .venv/Scripts or .venv/bin).
cd "$(dirname "$0")" || exit 1

case "$1" in
  fall)  CLIP="app/data/50Hz/F01/U13_R01_accel.csv" ;;
  clap)  CLIP="app/data/50Hz/D10/U21_R01_accel.csv" ;;
  quiet) CLIP="app/data/50Hz/D01/U21_R01_accel.csv" ;;
  "")    CLIP="" ;;
  *)     echo "unknown clip '$1' (use fall, clap or quiet)"; exit 1 ;;
esac

if [ -n "$CLIP" ] && [ ! -f "$CLIP" ]; then
  echo "Missing $CLIP"
  echo "Download the dataset first (see 'Get the data' in the README)."
  exit 1
fi

if [ -f .venv/Scripts/activate ]; then
  source .venv/Scripts/activate
elif [ -f .venv/bin/activate ]; then
  source .venv/bin/activate
else
  echo "No .venv found. Run the setup commands from the README first."
  exit 1
fi

mkdir -p logs
MOSQ=$(command -v mosquitto || echo "/c/Program Files/mosquitto/mosquitto.exe")

# Only the processes started by THIS script are stopped on exit
# (other uvicorn / mosquitto processes on the PC are left alone).
PIDS=()
cleanup() {
  trap - EXIT INT TERM
  echo "stopping..."
  for p in "${PIDS[@]}"; do
    w=$(cat "/proc/$p/winpid" 2>/dev/null)
    [ -n "$w" ] && taskkill //F //T //PID "$w" >/dev/null 2>&1
    kill "$p" 2>/dev/null
  done
}
trap cleanup EXIT INT TERM

"$MOSQ" -c mosquitto.conf -v > logs/broker.log 2>&1 &
PIDS+=($!)
sleep 2
uvicorn app.src.edge:app --port 8001 > logs/edge.log 2>&1 &
PIDS+=($!)
uvicorn app.src.cloud:app --port 8002 > logs/cloud.log 2>&1 &
PIDS+=($!)
sleep 5

if [ -n "$CLIP" ]; then
  python app/src/replay.py --file "$CLIP"
fi

echo "Running. Open http://127.0.0.1:8002/  (API docs: /docs). Ctrl+C to stop."
wait