/******************************************************************************
 * Energy Manager v1.8 + policyOverride - DRAFT, not deployed
 *
 * Every cycle reads `global.get("policyOverride")`: a single shared slot either a human/MCP
 * write path or this project's own predictive model could eventually
 * populate. Reading it now, with nothing writing to it yet, is a no-op in
 * production terms, as it just always evaluates to default. But the
 * reading/validation/consumption logic is fully live and tested, ready for
 * whichever producer gets wired in first.
 *
 * Power is read but not currently used by any decision or output here -
 * kept as an input in case a future decision/record needs it, not
 * because anything currently consumes it. Load was removed entirely: its
 * only source (the Multi's own /Ac/Out/L1/P) was a redundant duplicate
 * of the system-wide aggregate consumption reading the Python side
 * actually uses, and this file never used it for anything either.
 * INPUTS: SOC, Power, AC Input, Charge State
 * OUTPUTS: decision record, device command - both edge-triggered only (see
 * each output's own comment below). No more per-cycle telemetry output -
 * that was /log's original job, dropped once the decision record and the
 * real device-command wiring made it redundant (see README/plan doc).
 ******************************************************************************/
const CONFIG = {
    TOPIC_SOC          : "Pytes battery - State of charge (%)",
    TOPIC_POWER        : "Pytes battery - Battery power (W)",
    TOPIC_AC_INPUT     : "MultiPlus-II 48/3000/35-50 120V - Active input",
    TOPIC_CHARGE_STATE : "SmartSolar Charger MPPT 150/35 - Charge state",

    // These two are also build.sh injection points: it replaces these
    // literals with AUTOMATION_SAFE_ZONE_SOC / AUTOMATION_HARD_FLOOR_SOC
    // (service/.env) when generating the deployed flow. The 80/20 here are
    // only fallback defaults for running this file directly (tests, or
    // importing the template without rebuilding) - what's actually
    // enforced on a real deployment is whatever value build.sh baked in
    // from the env var at build time, not these literals. Changing the
    // real threshold (e.g. lowering the floor toward 0% if the pack can
    // genuinely take it) is an env var + rebuild, never a code edit.
    // Single top/bottom threshold model: above SOC_ON (== the "safe zone" -
    // no predictive reasoning needed) just run on solar; at or below
    // HARD_FLOOR_SOC insist on grid regardless of anything else. Everything
    // in between is where predictive reasoning (policyOverride) actually
    // has room to act. Neither is overridable at runtime (see SOC_ON/
    // SOC_OFF below) - tuning these is a deploy-time decision now, not a
    // per-cycle policyOverride concern.
    SOC_ON_DEFAULT  : 80,
    HARD_FLOOR_SOC : 20,

    CHARGE_STATE_SUN : [3, 4, 5, 6, 7, 247, 252],

    // Base cooldown - never lowered by anything, only ever raised by
    // policyOverride.override_cooldown_ms. This is the one hard invariant
    // the whole override design exists inside of.
    COOLDOWN : 30 * 60 * 1000,

    MODE_INVERTER_ONLY : 2,
    MODE_ON             : 3
};

/**********************
 * READ INPUTS
 **********************/
const soc          = msg.payload[CONFIG.TOPIC_SOC];
const power         = msg.payload[CONFIG.TOPIC_POWER];
const acInput       = msg.payload[CONFIG.TOPIC_AC_INPUT];
const chargeState   = msg.payload[CONFIG.TOPIC_CHARGE_STATE];

const praiseTheSun = CONFIG.CHARGE_STATE_SUN.includes(chargeState);

if (acInput === undefined) {
    node.warn("No-op: Active input telemetry missing, skipping this cycle");
    node.status({ fill: "grey", shape: "ring", text: "no-op: missing Active input" });
    return null;
}

/**********************
 * READ + VALIDATE policyOverride
 *
 * Every field falls back independently - a malformed or partial override
 * never takes down the whole cycle, it just loses the field that's wrong.
 * Nothing here is a device write - this only computes the *effective*
 * config to evaluate against below.
 **********************/
const rawOverride = global.get("policyOverride") || {};

const disableAutomations = rawOverride.disable_automations === true;

// No soc_on_override/soc_off_override anymore - these thresholds are set
// once at build time from AUTOMATION_SAFE_ZONE_SOC/AUTOMATION_HARD_FLOOR_SOC
// (see CONFIG above) and are never subject to a per-cycle policyOverride.
// Tuning them is an env var + rebuild, not a runtime request - policyOverride
// still governs *when* to transition early (override_grid/override_solar
// below), just not *what SOC* that transition happens at.
const SOC_ON = CONFIG.SOC_ON_DEFAULT;
const SOC_OFF = CONFIG.HARD_FLOOR_SOC;

// override_grid / override_solar per the pitch's naming - at most one wins;
// if somehow both are true, GRID wins (the more conservative direction).
let overrideMode = null;
if (!disableAutomations) {
    if (rawOverride.override_grid === true) overrideMode = "GRID";
    else if (rawOverride.override_solar === true) overrideMode = "SOLAR";
}

const requestedCooldownMs = rawOverride.override_cooldown_ms;
const COOLDOWN = (typeof requestedCooldownMs === "number" && requestedCooldownMs > CONFIG.COOLDOWN)
    ? requestedCooldownMs
    : CONFIG.COOLDOWN; // never lower than the base - a hard rule, not a default

// TOCTOU-safe consumption: an override only counts as "active" if it has an
// id we haven't already consumed, and hasn't passed its own expiry - both
// checked independently of each other.
const overrideId = rawOverride.override_id;
const overrideExpiresAt = rawOverride.override_expires_at;
const lastConsumedOverrideId = context.get("lastConsumedOverrideId");

const overrideNotExpired = !overrideExpiresAt || overrideExpiresAt > new Date().toISOString();
const overrideNotYetConsumed = !overrideId || overrideId !== lastConsumedOverrideId;
const overrideActive = overrideMode !== null && overrideNotExpired && overrideNotYetConsumed;

/**********************
 * RECONCILE WITH REALITY
 **********************/
let mode  = context.get("mode") || "GRID";
let timer = context.get("timer");
const now = Date.now();
let reason = "";
let transition = null;
let resync = null;

const gridActuallyConnected = (acInput === 0 || acInput === 1);
const internalSaysGrid = mode === "GRID";

if (gridActuallyConnected !== internalSaysGrid) {
    const resyncedMode = gridActuallyConnected ? "GRID" : "SOLAR";
    resync = `Resynced: script thought ${mode}, device is actually ${resyncedMode} (Active input = ${acInput})`;
    node.warn(resync);
    mode = resyncedMode;
    timer = null;
}

/**********************
 * GRID STATE
 *
 * Candidate condition is the automatic SOC/daylight check OR an active
 * SOLAR override - both share the exact same timer and COOLDOWN gate below.
 * An override is never a fast path around the timer, it's just a second way
 * to become a candidate on it - cooldown is never bypassed, by anything.
 **********************/
if (mode === "GRID") {
    const autoCandidate = soc > SOC_ON && praiseTheSun;
    const overrideCandidate = overrideActive && overrideMode === "SOLAR";
    if (autoCandidate || overrideCandidate) {
        if (timer == null) timer = now;
        if ((now - timer) >= COOLDOWN) {
            mode = "SOLAR";
            transition = "GRID to SOLAR";
            reason = overrideCandidate && !autoCandidate
                ? "Override requested: SOLAR"
                : "SOC high and daylight sustained";
            timer = null;
            if (overrideCandidate) context.set("lastConsumedOverrideId", overrideId);
        }
    } else {
        timer = null;
    }
} else {
/**********************
 * SOLAR STATE
 **********************/
    const autoCandidate = soc <= SOC_OFF;
    const overrideCandidate = overrideActive && overrideMode === "GRID";
    if (autoCandidate || overrideCandidate) {
        if (timer == null) timer = now;
        if ((now - timer) >= COOLDOWN) {
            mode = "GRID";
            transition = "SOLAR to GRID";
            reason = overrideCandidate && !autoCandidate
                ? "Override requested: GRID"
                : "SOC reached floor";
            timer = null;
            if (overrideCandidate) context.set("lastConsumedOverrideId", overrideId);
        }
    } else {
        timer = null;
    }
}

/**********************
 * SAVE STATE
 **********************/
context.set("mode", mode);
context.set("timer", timer);

/**********************
 * OUTPUT 1: DECISION RECORD (edge-triggered only)
 *
 * The persistent "why" behind an actual transition - fires only on the
 * same edge as output 2 below, never every cycle, carrying everything
 * that actually went into the decision at that exact moment: reason, the
 * real thresholds in effect, and whether an override was involved - so a
 * later read of this record doesn't have to guess or assume today's
 * config always matched what was true when it fired. This is the entire
 * remaining reason to log anything from this function at all; the old
 * per-cycle telemetry object is gone (see the file's own header comment).
 **********************/
const decisionMsg = transition
    ? {
        payload: {
            timestamp : new Date().toISOString(),
            mode,
            transition,
            reason,
            soc,
            socOn : SOC_ON,
            socOff : SOC_OFF,
            overrideActive,
            overrideMode
        },
        requestTimeout: 5000
      }
    : null;

/**********************
 * OUTPUT 2: DEVICE COMMAND (edge-triggered only)
 *
 * Bare numeric payload only - this is reserved for whichever real
 * victron-output-vebus node eventually gets wired here (see this project's
 * own README, "Monitoring and Simulation phase"), which needs exactly this
 * shape for the D-Bus write. Never add fields to this one; use output 1
 * above for anything richer.
 **********************/
const modeMsg = transition
    ? { payload: mode === "SOLAR" ? CONFIG.MODE_INVERTER_ONLY : CONFIG.MODE_ON, requestTimeout: 5000 }
    : null;

/**********************
 * EDITOR STATUS LABEL
 **********************/
const cooldownRemaining = timer == null ? null : Math.max(0, Math.ceil((COOLDOWN - (now - timer)) / 1000));
const dayOrNight = praiseTheSun ? "DAY" : "NIGHT";
const overrideTag = overrideActive ? ` | override:${overrideMode}` : "";
const statusText = resync
    ? `${mode} | ${dayOrNight} | Resynced${overrideTag}`
    : timer == null
        ? `${mode} | ${dayOrNight} | Steady${overrideTag}`
        : `${mode} | ${dayOrNight} | Cooldown: ${cooldownRemaining}s${overrideTag}`;
node.status({
    fill : mode === "SOLAR" ? "yellow" : "green",
    shape : timer == null ? "dot" : "ring",
    text : statusText
});

return [decisionMsg, modeMsg];
