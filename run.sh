#!/bin/bash

# Ensure we are in the script's directory
cd "$(dirname "$0")"

# Load environment variables from .env file in project directory
if [ -f ".env" ]; then
    set -a
    source .env
    set +a
fi

PYTHON="${PYTHON:-python3}"
if [ -x ".venv/bin/python" ]; then
    PYTHON=".venv/bin/python"
fi

echo "[*] Starting KickArr Scheduler..."
"$PYTHON" main.py &
SCHEDULER_PID=$!

echo "[*] Starting KickArr Web Dashboard..."
"$PYTHON" -m app.web &
WEB_PID=$!

echo "[+] KickArr is running."
echo "    - Dashboard: http://localhost:5000"
echo "    - Press Ctrl+C to stop."

# Trap SIGINT (Ctrl+C) and kill both processes
trap "kill $SCHEDULER_PID $WEB_PID; exit" SIGINT SIGTERM

wait