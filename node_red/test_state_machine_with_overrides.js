#!/usr/bin/env node
'use strict';
/******************************************************************************
 * Test harness for the DRAFT state_machine_with_overrides.js - mirrors the
 * approach used by this project's base state machine's own test harness
 * (loads the raw source unchanged, wraps it exactly as Node-RED would,
 * CONFIG extracted from the source rather than duplicated) with one
 * addition: a `global` mock, since this draft reads
 * `global.get("policyOverride")` on top of the base function's msg/context/node.
 *
 * Run: node automation_engine/node_red/test_state_machine_with_overrides.js
 ******************************************************************************/
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SOURCE_PATH = path.join(__dirname, 'state_machine_with_overrides.js');
const source = fs.readFileSync(SOURCE_PATH, 'utf8');

function extractConfig(src) {
    const marker = 'const CONFIG = {';
    const start = src.indexOf(marker);
    if (start === -1) throw new Error('Could not find "const CONFIG = {" in the source.');
    const braceStart = start + marker.length - 1;
    let depth = 0, end = -1;
    for (let i = braceStart; i < src.length; i++) {
        if (src[i] === '{') depth++;
        else if (src[i] === '}') { depth--; if (depth === 0) { end = i; break; } }
    }
    if (end === -1) throw new Error('Could not find matching closing brace for CONFIG.');
    return vm.runInNewContext(`(${src.slice(braceStart, end + 1)})`);
}

const CONFIG = extractConfig(source);
const compiled = new vm.Script(`(function(msg, context, node, global) {\n${source}\n})`);

class FakeClock {
    constructor(startMs) { this.nowMs = startMs; }
    advance(ms) { this.nowMs += ms; }
}
function makeFakeDate(clock) {
    return class FakeDate extends Date {
        constructor(...args) {
            if (args.length === 0) super(clock.nowMs);
            else super(...args);
        }
        static now() { return clock.nowMs; }
    };
}

function buildPayload(tick) {
    const payload = {};
    if (tick.soc !== undefined) payload[CONFIG.TOPIC_SOC] = tick.soc;
    if (tick.power !== undefined) payload[CONFIG.TOPIC_POWER] = tick.power;
    if (tick.acInput !== undefined) payload[CONFIG.TOPIC_AC_INPUT] = tick.acInput;
    if (tick.chargeState !== undefined) payload[CONFIG.TOPIC_CHARGE_STATE] = tick.chargeState;
    return payload;
}

let totalPassed = 0, totalFailed = 0;

function assertTick(scenarioName, index, tick, ret, warnings, contextStore) {
    const exp = tick.expect || {};
    const failures = [];

    if (exp.noOutput === true) {
        if (ret !== null) failures.push(`expected no output (null), got ${JSON.stringify(ret)}`);
    } else if (ret === null) {
        failures.push(`got no output (null) but expected: ${JSON.stringify(exp)}`);
    } else {
        // Output 1 is now the decision record (null except on an actual
        // transition, same edge as output 2) - there's no more per-cycle
        // telemetry output to read `mode` off of, so `mode` is checked
        // directly against the state machine's own persisted context
        // instead, which is set every cycle regardless of whether a
        // transition fired. `transition`/`reason` still only ever have a
        // real value on the tick a transition actually occurs, exactly
        // mirroring decisionMsg's own null-except-on-transition shape.
        const [decisionMsg, modeMsg] = ret;
        if ('mode' in exp && contextStore.mode !== exp.mode) {
            failures.push(`mode: expected ${exp.mode}, got ${contextStore.mode}`);
        }
        if ('transition' in exp) {
            const actual = decisionMsg ? decisionMsg.payload.transition : null;
            if (actual !== exp.transition) {
                failures.push(`transition: expected ${JSON.stringify(exp.transition)}, got ${JSON.stringify(actual)}`);
            }
        }
        if ('reason' in exp) {
            const actual = decisionMsg ? decisionMsg.payload.reason : undefined;
            if (actual !== exp.reason) {
                failures.push(`reason: expected ${JSON.stringify(exp.reason)}, got ${JSON.stringify(actual)}`);
            }
        }
        if ('modeMsgPayload' in exp) {
            const actual = modeMsg ? modeMsg.payload : 'none';
            if (actual !== exp.modeMsgPayload) {
                failures.push(`modeMsg payload: expected ${JSON.stringify(exp.modeMsgPayload)}, got ${JSON.stringify(actual)}`);
            }
        }
        if ('decisionMsg' in exp) {
            if (exp.decisionMsg === null) {
                if (decisionMsg !== null) failures.push(`decisionMsg: expected null (no transition this tick), got ${JSON.stringify(decisionMsg)}`);
            } else {
                if (!decisionMsg) {
                    failures.push(`decisionMsg: expected a payload, got none`);
                } else {
                    for (const [key, val] of Object.entries(exp.decisionMsg)) {
                        if (decisionMsg.payload[key] !== val) {
                            failures.push(`decisionMsg.${key}: expected ${JSON.stringify(val)}, got ${JSON.stringify(decisionMsg.payload[key])}`);
                        }
                    }
                }
            }
        }
    }

    if ('warnContains' in exp) {
        const joined = warnings.join(' | ');
        if (exp.warnContains === null) {
            if (warnings.length > 0) failures.push(`expected no warnings, got: ${joined}`);
        } else if (!joined.includes(exp.warnContains)) {
            failures.push(`expected a warning containing "${exp.warnContains}", got: ${joined || '(none)'}`);
        }
    }

    if (failures.length) {
        console.error(`FAIL [${scenarioName} #${index}]`);
        failures.forEach(f => console.error(`   - ${f}`));
        totalFailed++;
    } else {
        totalPassed++;
        process.stdout.write('.');
    }
}

function makeInstance() {
    const clock = new FakeClock(1_700_000_000_000);
    const sandbox = { Date: makeFakeDate(clock) };
    vm.createContext(sandbox);
    const fn = compiled.runInContext(sandbox);

    const contextStore = {};
    const contextMock = {
        get: (k) => contextStore[k],
        set: (k, v) => { contextStore[k] = v; }
    };
    const globalStore = {};
    const globalMock = {
        get: (k) => globalStore[k],
        set: (k, v) => { globalStore[k] = v; }
    };
    const warnings = [];
    const nodeMock = {
        warn: (m) => warnings.push(String(m)),
        status: () => {}
    };

    return { clock, fn, contextMock, nodeMock, globalMock, globalStore, contextStore, warnings };
}

function runScenario(name, ticks, policyOverride) {
    const { clock, fn, contextMock, nodeMock, globalMock, globalStore, contextStore, warnings } = makeInstance();
    if (policyOverride) globalStore.policyOverride = policyOverride;

    ticks.forEach((tick, index) => {
        if (tick.advanceMs) clock.advance(tick.advanceMs);
        if (tick.setOverride) globalStore.policyOverride = tick.setOverride;
        warnings.length = 0;
        const msg = { payload: buildPayload(tick) };
        const ret = fn(msg, contextMock, nodeMock, globalMock);
        assertTick(name, index, tick, ret, warnings, contextStore);
    });
}

const COOLDOWN = CONFIG.COOLDOWN;
const SUN = 4; // Absorption - any CHARGE_STATE_SUN member works for these scenarios

// --- Regression: no policyOverride set at all - must match production behavior exactly ---
runScenario('no override - GRID stays GRID at SOC_ON (boundary is strictly-greater-than)', [
    { soc: 80, acInput: 0, chargeState: SUN, expect: { mode: 'GRID', transition: null } },
    { advanceMs: COOLDOWN + 1000, soc: 80, acInput: 0, chargeState: SUN, expect: { mode: 'GRID', transition: null } },
]);

runScenario('no override - GRID to SOLAR at SOC_ON+daylight after cooldown', [
    { soc: 96, acInput: 0, chargeState: SUN, expect: { mode: 'GRID', transition: null } },
    { advanceMs: COOLDOWN + 1000, soc: 96, acInput: 0, chargeState: SUN,
        expect: { mode: 'SOLAR', transition: 'GRID to SOLAR', reason: 'SOC high and daylight sustained', modeMsgPayload: 2 } },
]);

// --- Output 3 (decision record): null on any non-transition tick, and
// carries the full "why" (reason + real thresholds in effect) exactly on
// the tick a real transition fires - this is the new persistent capture
// parallel to output 2, see this project's own README for why /log alone
// was never meant to be the durable record of this.
runScenario('decision record is null until a transition fires, then carries reason + thresholds', [
    { soc: 96, acInput: 0, chargeState: SUN, expect: { mode: 'GRID', transition: null, decisionMsg: null } },
    { advanceMs: COOLDOWN + 1000, soc: 96, acInput: 0, chargeState: SUN,
        expect: {
            mode: 'SOLAR', transition: 'GRID to SOLAR', reason: 'SOC high and daylight sustained', modeMsgPayload: 2,
            decisionMsg: {
                mode: 'SOLAR', transition: 'GRID to SOLAR', reason: 'SOC high and daylight sustained',
                soc: 96, socOn: CONFIG.SOC_ON_DEFAULT, socOff: CONFIG.HARD_FLOOR_SOC,
                overrideActive: false, overrideMode: null,
            },
        } },
    // Steady state afterward - no new transition, no new decision record.
    { advanceMs: COOLDOWN + 1000, soc: 96, acInput: 240, chargeState: SUN,
        expect: { mode: 'SOLAR', transition: null, decisionMsg: null } },
]);

// --- Overrides never bypass cooldown, even when active from tick 1 ---
runScenario('override_solar active - still waits full cooldown, does not fire early', [
    { soc: 50, acInput: 0, chargeState: 0,
        setOverride: { override_solar: true, override_id: 'ov-1' },
        expect: { mode: 'GRID', transition: null } },
    { advanceMs: COOLDOWN - 1000, soc: 50, acInput: 0, chargeState: 0,
        expect: { mode: 'GRID', transition: null, warnContains: null } },
    { advanceMs: 2000, soc: 50, acInput: 0, chargeState: 0,
        expect: { mode: 'SOLAR', transition: 'GRID to SOLAR', reason: 'Override requested: SOLAR', modeMsgPayload: 2 } },
]);

// --- TOCTOU: once consumed, the same override id must not fire again ---
// soc=90 throughout keeps the automatic SOLAR-exit condition (soc<=SOC_OFF)
// false, isolating this as an override-only transition, not a coincidence.
runScenario('override_grid consumed once, then ignored on later ticks even if still served', [
    { soc: 90, acInput: 240, chargeState: 0,
        setOverride: { override_grid: true, override_id: 'ov-2' },
        expect: { mode: 'SOLAR', transition: null } }, // resync only, mode flips via resync not override
    { advanceMs: COOLDOWN + 1000, soc: 90, acInput: 240, chargeState: 0,
        expect: { transition: 'SOLAR to GRID', reason: 'Override requested: GRID', modeMsgPayload: 3 } },
    // server keeps serving the SAME override object - must not re-fire since it's already consumed
    { advanceMs: COOLDOWN + 1000, soc: 90, acInput: 0, chargeState: 0,
        expect: { mode: 'GRID', transition: null } },
]);

// --- Expired override never becomes a candidate ---
runScenario('expired override_solar never fires', [
    { soc: 50, acInput: 0, chargeState: 0,
        setOverride: { override_solar: true, override_id: 'ov-3', override_expires_at: '2000-01-01T00:00:00.000Z' },
        expect: { mode: 'GRID', transition: null } },
    { advanceMs: COOLDOWN + 1000, soc: 50, acInput: 0, chargeState: 0,
        expect: { mode: 'GRID', transition: null } },
]);

// --- disable_automations ignores override_grid/override_solar, defaults apply exactly ---
runScenario('disable_automations true - overrides ignored entirely', [
    { soc: 96, acInput: 0, chargeState: SUN,
        setOverride: { disable_automations: true, override_solar: true, override_id: 'ov-4' },
        expect: { mode: 'GRID', transition: null } },
    { advanceMs: COOLDOWN + 1000, soc: 96, acInput: 0, chargeState: SUN,
        expect: { mode: 'SOLAR', transition: 'GRID to SOLAR', reason: 'SOC high and daylight sustained' } },
]);

// --- soc_on_override/soc_off_override no longer exist - SOC_ON/SOC_OFF are
// build-time-injected constants now (see CONFIG.SOC_ON_DEFAULT/
// CONFIG.HARD_FLOOR_SOC), never subject to a per-cycle policyOverride, so
// there's nothing left to test here: any soc_on_override/soc_off_override
// field on an incoming override is simply never read.

// --- override_cooldown_ms can only raise the effective cooldown, never lower it ---
runScenario('override_cooldown_ms lower than base is ignored', [
    { soc: 96, acInput: 0, chargeState: SUN,
        setOverride: { override_cooldown_ms: 1000 }, // far below the 30-min base
        expect: { mode: 'GRID', transition: null } },
    { advanceMs: 5000, soc: 96, acInput: 0, chargeState: SUN,
        expect: { mode: 'GRID', transition: null } }, // must NOT have fired yet - base cooldown still applies
    { advanceMs: COOLDOWN, soc: 96, acInput: 0, chargeState: SUN,
        expect: { transition: 'GRID to SOLAR' } },
]);

runScenario('override_cooldown_ms higher than base is respected', [
    { soc: 96, acInput: 0, chargeState: SUN,
        setOverride: { override_cooldown_ms: COOLDOWN * 2 },
        expect: { mode: 'GRID', transition: null } },
    { advanceMs: COOLDOWN + 1000, soc: 96, acInput: 0, chargeState: SUN,
        expect: { mode: 'GRID', transition: null } }, // base cooldown elapsed, but extended one hasn't
    { advanceMs: COOLDOWN, soc: 96, acInput: 0, chargeState: SUN,
        expect: { transition: 'GRID to SOLAR' } },
]);

console.log(`\n\n${totalPassed} passed, ${totalFailed} failed`);
process.exit(totalFailed > 0 ? 1 : 0);
