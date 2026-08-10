#!/usr/bin/env bash
# Stops the screen session startup.sh started. Does not touch data/ at all
# - data/trends/ is durable learning history, and even data/*.json is only
# ever cleared by startup.sh on the way back up, not on the way down.
set -euo pipefail

SCREEN_NAME="automation_engine"

if ! command -v screen >/dev/null 2>&1; then
    echo "screen is not installed." >&2
    exit 1
fi

# screen -list itself exits 1 whenever at least one session exists (its
# own convention, nothing to do with whether the match below succeeds) -
# captured into a variable first, rather than piped directly into grep,
# so `set -o pipefail` above doesn't poison this check with that exit
# code and make it silently report "not running" even when one is.
existing_sessions="$(screen -list 2>&1 || true)"
if ! echo "$existing_sessions" | grep -q "\.${SCREEN_NAME}[[:space:]]"; then
    echo "No screen session named '${SCREEN_NAME}' is running." >&2
    exit 1
fi

PID_FILE="/tmp/automation_engine.pid"

# The real stop signal: kill the actual python3 app.py process directly
# by the PID run.sh recorded for itself right before exec'ing into it.
# `screen -X quit` alone was found NOT to be enough - macOS's `screen`
# wraps detached sessions in a BSD `login` process for pty/session
# accounting, and that `login` process does not forward SIGHUP to the
# child it's waiting on, so quitting the session killed the bookkeeping
# while leaving the service itself running and the port still bound.
if [ -f "$PID_FILE" ]; then
    service_pid="$(cat "$PID_FILE")"
    if kill -0 "$service_pid" 2>/dev/null; then
        kill "$service_pid" 2>/dev/null || true
        for _ in $(seq 1 20); do
            kill -0 "$service_pid" 2>/dev/null || break
            sleep 0.2
        done
        kill -0 "$service_pid" 2>/dev/null && kill -9 "$service_pid" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
fi

# Cleans up the now-empty screen session/pty; harmless if it's already gone.
screen -S "$SCREEN_NAME" -X quit 2>/dev/null || true
echo "Stopped."
