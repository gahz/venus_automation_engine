#!/usr/bin/env bash
# Starts the service in a detached `screen` session, first clearing stale
# ephemeral state: data/*.json (latest_telemetry.json, day_data.json,
# current_plan.json) - NOT data/trends/, which is durable learning history
# (telemetry, predictions, forecast, log, command, day_data) and must
# survive restarts, or the rolling-day window would never accumulate
# anything.
#
# This exists because of a real startup race found in production: since
# data/ deliberately survives a service restart on its own,
# plan_loop's first cycle could read a stale pre-restart day_data.json
# before day_data_loop's own first cycle finished recomputing a fresh one
# - app.py now also primes day_data synchronously before plan_loop's thread
# starts, but starting genuinely clean here removes any remaining ambiguity
# about what that very first read will see.
set -euo pipefail
cd "$(dirname "$0")"

SCREEN_NAME="automation_engine"
# Visualization/Dashboard concern, not integration: this is purely for
# observing the service's own bootstrap process (when it's actually live,
# any startup errors) without needing to attach to the detached screen
# session - Node-RED doesn't read this file, nothing else depends on it.
LOG_FILE="/tmp/automation_engine.log"

if ! command -v screen >/dev/null 2>&1; then
    echo "screen is not installed - install it first (e.g. apt install screen)." >&2
    exit 1
fi

# screen -list itself exits 1 whenever at least one session exists (its
# own convention, nothing to do with whether the match below succeeds) -
# captured into a variable first, rather than piped directly into grep,
# so `set -o pipefail` above doesn't poison this check with that exit
# code and make it silently see "not running" even when one is.
existing_sessions="$(screen -list 2>&1 || true)"
if echo "$existing_sessions" | grep -q "\.${SCREEN_NAME}[[:space:]]"; then
    echo "A screen session named '${SCREEN_NAME}' is already running - run shutdown.sh first." >&2
    exit 1
fi

echo "Clearing stale ephemeral state (data/*.json only - data/trends/ is untouched)..."
rm -f ../data/latest_telemetry.json ../data/day_data.json ../data/current_plan.json

echo "Starting in a detached screen session named '${SCREEN_NAME}', logging to ${LOG_FILE}..."
# The explicit `exec` here matters on macOS's stock /bin/bash (3.2),
# which does not tail-call-optimize `bash -c "cmd > file"` into a plain
# exec on its own - without it, this wrapper bash stays alive as an
# extra process between screen and run.sh's own `exec python3 app.py`,
# so `screen -S ... -X quit` (in shutdown.sh) only kills this wrapper
# and orphans the running service instead of actually stopping it.
screen -dmS "$SCREEN_NAME" bash -c "exec ./run.sh > '${LOG_FILE}' 2>&1"

echo "Started. Watch bootstrap/errors with: tail -f ${LOG_FILE}"
echo "Attach to the live session with: screen -r ${SCREEN_NAME}"
echo "Detach again without stopping it: Ctrl-A then D"
echo "Stop with: ./shutdown.sh"
