#!/usr/bin/env bash
# Generates the .json Node-RED files from their .template.json counterparts,
# substituting the real local server host and port from service/.env. The
# generated files (not the templates) are what you import into the Node-RED
# editor - gitignored since they embed a real network address, same
# treatment as the coordinates in service/.env itself.
set -euo pipefail
cd "$(dirname "$0")"

ENV_FILE="service/.env"
if [ ! -f "$ENV_FILE" ]; then
    echo "Missing $ENV_FILE - copy service/.env.example to service/.env and fill in AUTOMATION_SERVER_HOST first." >&2
    exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

if [ -z "${AUTOMATION_SERVER_HOST:-}" ]; then
    echo "AUTOMATION_SERVER_HOST not set in $ENV_FILE." >&2
    exit 1
fi

AUTOMATION_SERVER_PORT="${AUTOMATION_SERVER_PORT:-8790}"

generate() {
    local template="$1"
    local output="$2"
    sed -e "s/__AUTOMATION_SERVER_HOST__/${AUTOMATION_SERVER_HOST}/g" \
        -e "s/__AUTOMATION_SERVER_PORT__/${AUTOMATION_SERVER_PORT}/g" \
        "$template" > "$output"
    echo "Generated $output with host ${AUTOMATION_SERVER_HOST}:${AUTOMATION_SERVER_PORT} - import this file into Node-RED."
}

generate "node_red/predictive_model_relay.template.json" "node_red/predictive_model_relay.json"

# predictive_model_relay.json embeds state_machine_with_overrides.js verbatim
# as a function node's code, via a placeholder rather than a literal copy -
# so editing the .js file and re-running this script is the only way to
# update it, there's no separate copy that can silently drift out of sync.
#
# SOC_ON_DEFAULT/HARD_FLOOR_SOC are additionally rewritten here to the
# current AUTOMATION_SAFE_ZONE_SOC/AUTOMATION_HARD_FLOOR_SOC from
# service/.env, rather than trusting whatever numeric literal happens to be
# hardcoded in the .js file - this is the single place those two values
# come from for a deployed flow, closing the exact gap that let the JS's
# own SOC_ON/hard-floor drift out of sync with the Python model's
# SAFE_ZONE_SOC/HARD_FLOOR_SOC in the past (they used to be independently-
# hardcoded numbers across two files, no shared source). There's no
# separate SOC_OFF_DEFAULT to rewrite - the state machine derives its
# un-overridden "off" point directly from HARD_FLOOR_SOC now, one fewer
# number to keep in sync.
# The .js file's own literals are only what direct-run tests exercise
# (see its CONFIG comment) - never what gets deployed.
python3 - <<'PY'
import json
import os
import re

with open("node_red/state_machine_with_overrides.js") as f:
    state_machine_code = f.read()

soc_on = os.environ.get("AUTOMATION_SAFE_ZONE_SOC", "80")
hard_floor = os.environ.get("AUTOMATION_HARD_FLOOR_SOC", "20")

state_machine_code, n = re.subn(r"(SOC_ON_DEFAULT\s*:\s*)[\d.]+", rf"\g<1>{soc_on}", state_machine_code)
if n != 1:
    raise SystemExit(f"build.sh: expected exactly one SOC_ON_DEFAULT literal, found {n}")
state_machine_code, n = re.subn(r"(HARD_FLOOR_SOC\s*:\s*)[\d.]+", rf"\g<1>{hard_floor}", state_machine_code)
if n != 1:
    raise SystemExit(f"build.sh: expected exactly one HARD_FLOOR_SOC literal, found {n}")

path = "node_red/predictive_model_relay.json"
with open(path) as f:
    nodes = json.load(f)

replaced = False
for node_def in nodes:
    if node_def.get("func") == "__STATE_MACHINE_WITH_OVERRIDES_JS__":
        node_def["func"] = state_machine_code
        replaced = True

if not replaced:
    raise SystemExit("build.sh: no node found with the state machine placeholder - check predictive_model_relay.template.json")

with open(path, "w") as f:
    json.dump(nodes, f, indent=4)
    f.write("\n")

print(f"Embedded state_machine_with_overrides.js into {path} "
      f"(SOC_ON_DEFAULT={soc_on}, HARD_FLOOR_SOC={hard_floor})")
PY
