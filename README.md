# automation_engine

A predictive layer on top of a reactive energy-manager state machine that
decides when a home battery/solar system runs off battery vs. grid, based on
state of charge and daylight. This project adds a second, advisory opinion:
given current SOC, historical load, and a weather forecast, will the battery
still be comfortably charged by the next sunrise? If not, should the system
head back to grid before the reactive threshold would force it to?

The reactive state machine itself also lives here (`node_red/
state_machine_with_overrides.js`, running live inside the same Node-RED tab
this project generates, see "Control flow" below) - this repo is not just an
advisory add-on bolted onto some external, undocumented flow. It's a fork of
the actual production energy manager, not a replacement for it: the
production copy running elsewhere is untouched, and this fork's own device
output reaches a real device node that's deliberately left disabled (see
below).

**Monitoring and Simulation phase.** The predictive model computes a
recommendation and exposes it over HTTP. Neither the predictive model nor
the state machine fork wired up here writes to any device, sets any
override, or changes how the underlying system behaves. The idea is to
watch estimates against real nights first, and only wire in an actual
decision once it's proven trustworthy.

## Architecture

```
  +----------------+                                +------------------------+
  |                |                                |                        |
  |     Cerbo      |                                |    local small server  |
  |   (Node-RED)   |                                |  (this project's Flask |
  |                |                                |   service, port below) |
  +----------------+                                +------------------------+
          |                                                     |
          |  POST /telemetry (own sensor join)                  |
          |  { soc, battery_power_w, battery_capacity_ah,       |
          |    pv_power_w, ac_consumption_l1_w, charge_state,   |
          |    active_input, battery_time_to_go_s }             |
          |----------------------------------------------------->
          |                                                     |
          |  (the same sensor join also feeds the state machine  |
          |  fork's function node, running live - see            |
          |  "Control flow" below. No HTTP involved for that.)   |
          |                                                     |
          |  GET /estimate                                      |
          |  { zone, recommendation,                             |
          |    projected_soc_at_next_sunrise,                    |
          |    reasoning, computed_at, ... }                     |
          <-----------------------------------------------------|
          |                                                     |
          |  GET /health                                         |
          |  { status, time }                                    |
          |----------------------------------------------------->
```

Two independent processes talking over plain HTTP on the local network. The
Cerbo runs the reactive control loop, the small server runs the predictive
model. Neither depends on the other to keep working. If the server is
unreachable, the Cerbo's reactive baseline just runs on its own with no
predictive input, and nothing about that failure mode needs special handling.

Endpoints today:
- `POST /telemetry`: a dedicated set of Victron input nodes in the
  `automation_engine_relay` tab (see `predictive_model_relay.template.json`)
  reads the raw sensors directly and pushes a snapshot whenever any of them
  changes. This feeds the predictive model.
- `POST /decision` / `POST /log`: the state machine fork's own two outputs
  (decision record, device command), logged here the same way the
  production flow logs to venus_logger. See "Control flow" below.
- `GET /estimate`: Cerbo pulls the latest recommendation, every 10 minutes.
  Purely read-only. The response includes its own `computed_at` timestamp so
  the caller can judge staleness itself rather than trusting the endpoint
  blindly.
- `GET /history` / `GET /economics`: Visualization/Dashboard only, not
  consumed by Node-RED - real+forecast chart data and progressive-tariff
  bill/savings figures for `static/index.html`.
- `GET /health`: liveness check only, no payload of substance.

No endpoint here writes to the real Multi yet. The fork's device-command
output does reach a real `victron-output-vebus` /Mode node now, but it's
deliberately left disabled in the flow - `/log` only ever reflects a
simulated outcome (what the state machine decided to send), never a
confirmed real one, until that node is intentionally enabled.

The server's address is set in `service/.env` (`AUTOMATION_SERVER_HOST`, not
committed) rather than hardcoded anywhere. The Node-RED flow that talks to it
is built from a template, see `build.sh` below, so pointing this at a
different host is a config change, not a find-and-replace through JSON.

## Control flow

The same sensor join that feeds `/telemetry` also feeds a second branch: the
actual energy-manager state machine (`state_machine_with_overrides.js`),
running live as a function node in the same generated tab, not just
referenced or assumed to exist somewhere else. It has 2 outputs, both
edge-triggered only - nothing fires on a cycle where nothing changed:

- Output 1 (the decision record: mode, transition, reason, soc, the real
  thresholds in effect, override state) POSTs to `/decision` - the durable
  "why" behind an actual transition.
- Output 2 (the bare numeric device command) fans out to `/log` (what was
  actually sent, same pattern as the production flow's own `remote_logger`)
  and a real `victron-output-vebus` `/Mode` node - present in the flow, but
  deliberately left **disabled**, so the command genuinely fires and gets
  logged without ever reaching the real Multi.

`/log` also receives a second, unrelated signal: the "Translate /estimate
into policyOverride" function's own periodic output, firing on every
`/estimate` poll with the full plan - a pre-existing design choice kept in
place when `/command` (which used to receive it) was retired as redundant
with `/decision`.

`/estimate`'s recommendation is also wired into `global.set("policyOverride",
...)` (see that same "Translate /estimate into policyOverride" function):
`GRID` becomes a time-boxed `override_grid` request, `AUTO` clears any
override. Safe to wire despite the "never sets an override" framing
elsewhere, since the `/Mode` node stays disabled - the override only ever
shapes what gets decided and logged, never an actual `/Mode` write, until
that node is intentionally enabled. This is what makes the whole fork a
genuine shadow simulation: real sensors, the real state machine logic, the
predictive model's real recommendation actually influencing it, with a real
(but harmless, logged-only) simulated outcome to compare against what the
production flow actually did.

## Layout

```
automation_engine/
  build.sh
  node_red/
    predictive_model_relay.template.json  : source template, tracked in git,
                                             with placeholder host/port, see
                                             build.sh. Embeds
                                             state_machine_with_overrides.js
                                             verbatim as a function node's
                                             code (see "Control flow" above),
                                             so the two are always in sync -
                                             editing the .js file and
                                             re-running build.sh regenerates
                                             the flow with the updated code.
    predictive_model_relay.json           : generated by build.sh, gitignored
                                             (embeds a real network address).
                                             This is what you import into the
                                             Node-RED editor.
    state_machine_with_overrides.js       : a fork of the production energy
                                             manager, not a replacement - the
                                             production copy running
                                             elsewhere is untouched. Runs
                                             live here (embedded in the
                                             template above), with its
                                             device-command output reaching
                                             a real victron-output-vebus
                                             node that's deliberately left
                                             disabled.
    test_state_machine_with_overrides.js  : scenarios covering that fork, run with
                                             `node automation_engine/node_red/test_state_machine_with_overrides.js`
  service/
    app.py               : Flask app: / (GET, dashboard), /telemetry (POST),
                            /decision (POST), /log (POST), /estimate (GET),
                            /history (GET), /economics (GET), /health (GET)
    static/index.html    : read-only status dashboard, plain HTML/CSS/JS, no
                            build step, no dependencies. Layout:
                              - battery card: an 8-segment battery gauge
                                (fills from the bottom, drains from the
                                top - like a real battery indicator), SOC,
                                a single Solar/Battery/Grid tag with icon
                                (derived from real charge_state/
                                active_input telemetry - the system's
                                actual physical state, not this project's
                                own recommendation/zone vocabulary; Solar/
                                Battery already imply charging/discharging,
                                so there's no separate indicator for that),
                                then every other detail (hours to next
                                sunrise *or* sunny hours remaining -
                                whichever transition is actually sooner,
                                SOC at sunrise, buffer, safe zone, next
                                sunrise, transition expected, learned PV/
                                battery capacity) as rows using the rest of
                                the card's own space
                              - decision card: the actual command ("Stay
                                off-grid"/"On grid") plus the reasoning text
                              - Savings / Bill rows (today, month so far,
                                forecast to month end - see "Economics")
                              - one combined SOC+solar+load chart (SOC on a
                                right-hand % axis, solar/load sharing a
                                left-hand Watts axis) rather than three
                                separate charts, since the three drive the
                                same decision and affect each other - same
                                idea VRM's own graphs use
                            A From/To time-travel control (plus quick
                            presets - last day/2 days/week, tomorrow/end of
                            week/end of month) lets the whole page look at
                            any window, independently on each end - not an
                            "either past or future" toggle. Real telemetry
                            covers whatever portion of the displayed window
                            it covers (all of it, none of it, or anywhere
                            in between), with the actual historical
                            prediction from that moment (see /estimate's
                            `from`/`to` params) filling in wherever real
                            data doesn't reach, rather than a fixed
                            "before now" cutoff. All timestamps rendered
                            using AUTOMATION_UTC_OFFSET_HOURS (display
                            only - everything stored/computed stays UTC).
                            The current `from`/`to` are reflected in the
                            page's own URL (?from=&to=), so a bookmarked
                            or shared link reopens the same view instead of
                            resetting to live. Polls /estimate /history
                            /economics on AUTOMATION_DASHBOARD_REFRESH_SECONDS'
                            cadence (default 300s/5min) - read from
                            /estimate's own response rather than baked into
                            this file at build time, since the dashboard
                            has no build step at all; a manual refresh
                            button (with a spin indicator shared with the
                            automatic poll) is also available, and both
                            /'s HTML and the three JSON endpoints are
                            served with Cache-Control: no-cache so neither
                            an actively-edited page nor its data ever gets
                            stuck in a stale browser cache. No auth -
                            insight only, no device-write surface, same
                            trust level as /estimate itself.
    predictive_model.py  : the actual decision logic (SOC-zone model, see below)
    constants.py         : shared string literals (log prefixes, state filenames)
    vrm.py               : VRM's own forecast (Solcast solar yield/irradiance
                            + consumption), preferred over the local model
                            below when configured - see "Data and learning"
    weather.py           : Open-Meteo forecast fetch (free, no API key needed)
    storage.py           : plain JSON/JSONL file read/write helpers, no database
    requirements.txt
    run.sh               : creates a venv, installs deps, runs the service
    .env.example         : copy to .env and fill in real coordinates + host
  data/                    : created at runtime, a sibling of service/, not
                            nested inside it. Presents live data directly
                            (latest_telemetry.json, day_data.json,
                            current_plan.json - ephemeral, gitignored,
                            rebuilt fresh from trends/ at any time) plus a
                            trends/ subfolder holding the data actually used
                            to derive them:
    trends/                : daily-rotating data, one file per day per
                            stream: telemetry-YYYY-MM-DD.jsonl and
                            predictions-YYYY-MM-DD.jsonl (the model's actual
                            learning data), day_data-YYYY-MM-DD.jsonl (the
                            historic trail of every load
                            table/PV-capacity/battery-capacity estimate this
                            project ever computed, not just the current
                            one), forecast-YYYY-MM-DD.jsonl (the Open-Meteo
                            weather forecast as fetched at prediction time)
                            and vrm_forecast-YYYY-MM-DD.jsonl (VRM's own
                            forecast, likewise logged as-fetched) - both kept
                            even though VRM is preferred, for comparing the
                            two against each other and against what actually
                            happened (see "Data and learning"), plus
                            log-YYYY-MM-DD.jsonl and command-YYYY-MM-DD.jsonl
                            (the state machine fork's own two outputs, for
                            comparing the simulation against the production
                            flow's real outcome). Tracked in git on purpose,
                            not treated as disposable - "trends" rather than
                            "logs" since this is useful data, not throwaway
                            output. See the TODO in predictive_model.py about
                            periodic manual cleanup.
```

`AUTOMATION_DATA_DIR` and `AUTOMATION_TRENDS_DIR` (see "Configuration")
override these locations if you want them somewhere other than
`automation_engine/data/` and `automation_engine/data/trends/`.

**If upgrading an existing deployment**: this used to be `service/data/` and
`service/trends/`. Move the actual directories (not just pull the updated
code) - `service/data/*` to `data/*` and `service/trends/*` to
`data/trends/*` - or the service starts fresh with no history, silently
losing whatever telemetry/predictions/etc it had already captured.

## The decision model, briefly

Four SOC zones. Only two thresholds are actually configured -
`AUTOMATION_SAFE_ZONE_SOC` (default 80, top) and `AUTOMATION_HARD_FLOOR_SOC`
(default 20, bottom, shared with the reactive state machine's own floor -
see "Configuration"). There's no separate flat "buffer SOC" setting: the
buffer above the hard floor is computed dynamically, scaling with how many
hours remain until next sunrise (see below), rather than a fixed
percentage regardless of how much of the night is left:

| SOC | Behavior |
|---|---|
| above safe-zone threshold (default 80%) | Comfortably safe, no projection needed |
| between the dynamic buffer and safe-zone threshold, sufficient data | Project SOC forward to the next sunrise using historical load and weather, recommend heading to grid only if that projection dips below the buffer |
| between the dynamic buffer and safe-zone threshold, insufficient data | "Bootstrap" zone. No usable telemetry from yesterday or the day before yet, so recommend grid conservatively rather than trust a projection built from an empty load table |
| below the dynamic buffer | Already inside the safety margin, recommend grid |

**The dynamic buffer.** `effective_buffer_soc = AUTOMATION_HARD_FLOOR_SOC +
min(10, AUTOMATION_BUFFER_MARGIN_RATE_PCT_PER_HOUR * hours_until_sunrise)`.
The margin exists because a longer projection has more room to be wrong
(load table averages, weather/VRM forecast error), so it scales with how
much of the night is still ahead rather than sitting at one fixed number
regardless of whether sunrise is in 1 hour or 18 - named after a
self-discharge rate as the closest physical analogy for "a margin that
grows with remaining time," not because this models literal battery
self-discharge (negligible for LiFePO4 on this timescale). Hard-capped at
10 (not an env var - a deliberate fixed ceiling), so the buffer is never
more conservative than `AUTOMATION_HARD_FLOOR_SOC + 10`, coincidentally the
exact number the old fixed `AUTOMATION_BUFFER_SOC` (30) always was. If
next sunrise itself is unresolvable (all three tiers in "Data and
learning" failed), this defaults to the full 10% margin rather than none -
unresolvable sunrise is itself a "know less than usual" situation.
`buffer_soc`/`buffer_margin_soc` are included in every `/estimate`
response and every `predictions-*.jsonl` entry so a historical prediction
stays self-describing even as the rate gets tuned later.

This buffer is a soft, advisory margin this model targets. It's separate
from the actual hard floor the reactive state machine enforces regardless
of anything this service says.

**The AUTO/GRID decision itself checks the whole curve before sunrise,
not just the value at sunrise.** A load that exceeds real PV output even
during daylight hours can dip the projected curve below the buffer
mid-day and then "recover" later (load easing off, or the sun climbing
higher), which the endpoint value alone would miss entirely - it would
see the recovered number and call it safe the whole time, even though the
projection passed through a real danger zone first. That's exactly the
scenario a proactive model exists to catch; without this check, only the
reactive state machine's own hard floor would have caught the dip, no
better than not having a predictive model at all for that case. So the
decision uses `min_soc_before_sunrise` (the worst point reached anywhere
between now and next sunrise), not `projected_soc_at_next_sunrise` (the
endpoint) - if the two differ (dips below buffer, then recovers by
sunrise), the reasoning says so explicitly ("recovers to X%, but is
expected to dip to Y% around {time} first... recommending GRID now to
hold that margin"), which is genuinely a different justification than
"never recovers at all."

The `reasoning` string in the "decision" zone goes beyond just comparing
the projected number at sunrise against the buffer: `find_soc_trough_and_peak`
scans the same `hourly_projection` for the trough (where the discharge
curve bottoms out and solar recovery begins) and, searching forward from
there, the peak (where charging tapers off again before the next
overnight decline) - so the reasoning actually narrates the shape of the
night ("solar will start charging at X%, charging will stop around
{time}, keeping Y% for the night"), not just a single pass/fail number.
Only included when a genuine recovery is visible in the window (peak
strictly above trough) - a short `graph_window_end` can cut off before
solar comes back, in which case there's nothing real to narrate yet.

Similarly, `next_sunset_utc`/`hours_until_sunset` (resolved the same
two-tier way as sunrise - VRM's own forecast via a falling-edge detection,
`vrm.derive_next_sunset`, then Open-Meteo's own sunset field as fallback,
no empirical tier yet) exist because "hours to next sunrise" becomes
uninteresting the moment today's sunrise has already passed - it just
jumps forward to tomorrow's, ~24h away. The dashboard shows whichever of
the two next transitions is actually sooner ("sunny hours remaining" once
the sun's up, "hours to next sunrise" once it's down).

**PV bias correction.** The physical weather-forecast model
(`project_discharge`'s `radiation / PV_CLEAR_SKY_REFERENCE_W_PER_M2 *
pv_capacity_w`, temperature-derated) has a real, systematic hour-of-day
bias confirmed against actual telemetry: it underestimates the morning
ramp and overestimates the evening decline (real example: 3.4W predicted
vs 80.3W actual at hour 12, but 371.4W predicted vs 538.3W actual at hour
18). `build_pv_bias_correction_table` learns a per-hour-of-day correction
ratio (`actual / predicted`) from the same rolling window of days already
used elsewhere, by pairing each day's own *earliest* logged
`forecast-*.jsonl` snapshot (predawn, so it reflects what was actually
knowable in advance, not contaminated by that day's own production) against
that day's real telemetry. `project_discharge` multiplies the physical
model's hourly output by this ratio when a table is available. No fallback
guess - hours without enough real history default to a neutral `1.0`
(no correction), same "don't pretend a guess is data" philosophy as PV/
battery capacity elsewhere in this file. Two safety clamps
(`PV_BIAS_MIN_RATIO`/`PV_BIAS_MAX_RATIO`, 0.3-3.0, not env vars - internal
safety bounds, not tunables) prevent a single noisy day (e.g. a spurious
small nonzero radiation reading at midnight) from producing an outlier
ratio off a near-zero denominator. Backtested against a real day's data
(2026-07-24): the corrected manual model's mean absolute error (76.2W) is
competitive with VRM's own Solcast-based forecast (77.4W) for that day,
both clearly ahead of a pure historical-average fallback (104.7W) - this
model no longer needs to defer to VRM to "know if the peak hour will have
good weather."

**Best time to switch is already answered by the single lookahead above -
no extra stage needed.** A tempting-looking extra step would be projecting
past `next_sunrise_dt` into the *following* day too, to catch a multi-day
bad-weather front before it's technically inside the near-term window. That
turns out to be unnecessary: `min_soc_before_sunrise` already walks
hour-by-hour with real load/PV data all the way to the actual next sunrise,
not stopping at any intermediate threshold crossing - so a dip that only
crosses the buffer near sunset still has the full remaining overnight
energy need integrated into it, and gets caught the moment it's first
computed, not deferred to whenever the crossing would actually happen.
And a genuinely longer-range risk doesn't need separate bookkeeping to
"graduate" into an acted-on one either: once `next_sunrise_dt` itself rolls
forward past a given day, that day's own forecast enters this exact same
near-term window and gets caught here anyway.

**Relay-chatter visibility.** Savings and readiness are two of this
project's three goals; the third is minimizing AC-input switches.
`predictive_model.count_recommendation_changes` counts how many times the
logged recommendation actually changed (not how many estimations ran -
that's just `PLAN_REFRESH_SECONDS`' fixed cadence) within a time window, by
reading back `predictions-*.jsonl` (already logged every cycle, no new
logging needed). `compute_and_store_plan` runs this for a rolling 24h
window every cycle and adds `recommendation_changes_24h`/`estimations_24h`
to the plan dict, shown on the dashboard as "Recommendation changes (24h)"
- this is a count of how often this project's own opinion changed, not a
count of physical relay toggles (the reactive state machine's own 30-minute
`COOLDOWN` is what actually governs whether a given change reaches the
relay).

`service/simulate_weather_severity.py` is a standalone diagnostic (same
"run manually against real data" pattern as `simulate_estimate.py`) for
answering "how bad would it actually have to get, and how often would the
recommendation flip along the way" - it takes the most recent real days'
own actual forecast (not a synthetic worst-case guess) and proportionally
scales the radiation down across a range of severities, running each
through a mode-aware trajectory simulation (once GRID is recommended, the
battery stops discharging to serve load and the independent MPPT charges
it with 100% of available PV instead of just the surplus - the real
consequence of the Multiplus/MPPT hardware separation, not a modeling
shortcut) and reporting final/minimum SOC, GRID hours, and flips per day
for each severity level. Confirmed against this installation's own real
data: the actual recorded weather never once required a switch, and
readiness only engages once conditions are pushed meaningfully worse than
anything actually recorded.

## Economics (bill/savings)

`GET /economics?from=<iso>` (dashboard-only, not consumed by Node-RED)
estimates bill and savings for three ranges, all anchored to `from`
(default live now): today, this calendar month so far, and this month
forecast to month end.

**Priced against the real Nicaragua residential tariff (DISNORTE/DISSUR,
T-70 BT DOMESTICO), not a flat rate.** `service/tariff.py` (reading
`service/tariff_data.json`) is a vendored copy of a progressive/block
tariff calculator this workspace also keeps a JS copy of elsewhere -
energy priced in tiers (each kWh block at its own rate, not the whole
month at one marginal rate), plus alumbrado/comercializacion flat fees per
consumption bracket, regulacion INE, and IVA - verified to the cent
against real reference bills (`tariff_data.json`'s own `reference_bills`).
Vendored rather than imported across a repo boundary at runtime, since
this project is meant to stand alone as its own repo; update both copies
together if the tariff itself changes.

A progressive, monthly-billed tariff means a kWh's real price depends on
where it lands in the *month's cumulative total*, not on an isolated day
or hour - so `compute_economics` (`app.py`) doesn't price each of the
three ranges independently. It prices four cumulative checkpoints from the
start of the calendar month (day start, `from`, day end, month end) via
`tariff.calculate_bill`, then derives the three output ranges from those:
"so far" and "forecast to month end" are two of those checkpoints
directly (the whole month up to that point, genuinely cumulative);
"today" is the *marginal* difference between the day-end and day-start
checkpoints - what today's own kWh cost, priced at whatever tier the month
had already reached before today started, not as if today were billed
fresh on its own. "Savings" at any checkpoint is the gap between the
hypothetical bill if 100% of that same cumulative kWh had come from the
grid and the real bill for the actual grid-drawn portion - not "avoided
kWh times some rate", since the avoided kWh's own marginal price depends
on where in the tier structure it would have landed on top of what was
actually billed.

The live case (no `from`) is served from a cached snapshot
(`compute_and_store_economics`, refreshed by a background loop on
`PLAN_REFRESH_SECONDS`' cadence and primed synchronously at startup, same
pattern as `current_plan.json`) rather than computed per request - the
real-telemetry integration below scans up to a month of daily files, and
the forecast reaches all the way to month end, both too slow to redo on
every dashboard page load. A past `from` can't be precomputed this way
(there's no way to know in advance which historical moment will be asked
about), so that case still computes live, on demand.

Real kWh (today's elapsed hours, month-to-date) comes from integrating
`ac_consumption_l1_w` against `active_input` (0 or 1 means grid-connected,
same convention `state_machine_with_overrides.js` itself uses) via
`predictive_model.compute_actual_grid_and_saved_kwh` - an approximation,
not a metered figure, since it only sees the inverter's load-side output,
not a dedicated grid-import meter, so it doesn't separately account for
grid power also spent recharging the battery while on grid. Forecast kWh
(today's remaining hours, the rest of the month) comes from `decide()`'s
own `hourly_projection` via `compute_forecast_grid_and_saved_kwh`,
flagging each hour "on grid" if its `projected_soc` falls below the
dynamic buffer (mirroring the model's own recommendation rule) - also an
approximation, since `project_discharge` has no explicit grid-recharge
event, so a projection that dips below the buffer once tends to stay
flagged "on grid" for the rest of the window. For a live `from`, the
forecast recomputes fresh reaching all the way to month end (the same
VRM/empirical fallback chain covers that reach); for a past `from`, it
reuses the actual historical prediction from that moment instead, so
"forecast to month end" is limited to whatever reach that prediction
actually had (normally 24h) - a known, accepted gap, not a bug.

## Data and learning

The model rebuilds its inputs from a rolling lookback window over
`data/trends/telemetry-*.jsonl` rather than keeping any running average.
Every 30 minutes it collects every day within the last `AUTOMATION_ROLLING_
WINDOW_DAYS` (default 28) that has a log. If none of them has one, that
counts as insufficient data, and the decision zone above falls back to the
conservative "bootstrap" behavior rather than projecting from nothing. 28
days matches VRM's own confirmed solar/consumption forecast calibration
window - a short window (this used to be 3 days) is much more exposed to a
handful of unusual-weather days skewing every estimate below.

Every cycle's result (not just the current one) is appended to
`data/trends/day_data-*.jsonl`, the same "live snapshot + historic trail"
pattern as the weather forecast below - otherwise every past load table, PV
capacity, and battery capacity estimate this project ever computed would be
silently overwritten with no way to look back at how they evolved.

From whatever days it finds, it derives:

- **An hourly load table**, pooling records together and averaging per
  hour-of-day across all of them, not per day. A single day's reading at a
  given hour could be a one-off (a cloud passing through at that moment, a
  space heater left on), so each hour's estimate is the average of that
  same hour across several days, which converges on the real recurring
  pattern instead of chasing one day's noise, and still catches something
  like a tree's transient shadow that hits the panel at the same hour every
  day. Only pools days matching *today's* weekday/weekend category first
  (see `filter_days_by_weekday_category`) - occupancy-driven load genuinely
  differs between the two, so mixing them would bias the average toward
  whichever category dominates the window (usually weekdays, 5 of 7 days)
  rather than reflecting what today actually looks like. Falls back to the
  full unfiltered window if no day yet matches today's category (e.g. early
  in deployment). This does mean the weekend estimate works with a smaller
  sample (~8 of a 28-day window, vs the full 28) - a deliberate tradeoff,
  since same-category data beats a larger but systematically different
  pool.
- **PV capacity**, the average of each available day's peak observed
  `pv_power_w`. No fallback default: if no day in the window logged a PV
  reading, that counts as insufficient data overall, the same as having no
  telemetry at all. A guessed capacity is never actually needed, since the
  "decision" zone that would use it only runs once data_sufficient is true.
- **Battery capacity**, from the BMS's own `battery_capacity_ah` (relayed
  from the Victron `/Capacity` path, which reports *remaining* Ah, not
  installed/nameplate capacity - confirmed empirically, e.g. ~156Ah observed
  at ~78% SOC implies a ~200Ah total). Total is derived per record as
  `battery_capacity_ah / (soc / 100)`, then averaged across every matching
  record in the window at `AUTOMATION_NOMINAL_VOLTAGE_V`. No fallback
  default either, same reasoning as PV capacity: a guessed capacity is too
  installation-specific to hardcode, and better to let the reactive
  machine's own bare-SOC thresholds run unopposed (recommend AUTO, no
  override) than force a decision backed by a guess.
- **An empirical sunrise time of day**, from the single most recent day
  only (not pooled, since it's one daily event rather than a rate to
  average), the earliest logged `charge_state` that confirms daylight on
  the panel, which reflects real local conditions (horizon, obstructions,
  panel siting) that a formula can't know about.

Sunrise time, expected PV generation, and expected load are all resolved
through the same three-tier fallback, most trusted first:

1. **VRM's own forecast** (`vrm.py`) - Solcast-sourced solar irradiance/yield
   plus a consumption forecast, machine-learning-mapped to this specific
   installation's own historical production. Preferred whenever
   `AUTOMATION_VRM_ACCESS_TOKEN`/`AUTOMATION_VRM_SITE_ID` are set and
   reachable (see "Configuration"). For sunrise specifically, this project
   derives it from a genuine rising edge in VRM's own forecasted solar
   yield (mirroring the empirical rising-edge logic below, just applied
   forward across a forecast instead of backward across history) rather
   than trusting the earliest nonzero forecast hour.
2. **This project's own learned data** - the empirical sunrise/load/PV
   tables derived from real telemetry, described above. Used whenever VRM
   didn't cover a given hour (missing credentials, a failed request, or
   VRM's own forecast not reaching far enough ahead).
3. **Open-Meteo**, used only where neither of the above has anything: its
   own forecasted sunrise, and (for PV only, via a physical approximation
   - see below) its cloud-cover/radiation forecast. There's no
   weather-based tier for load; consumption isn't weather-driven the way
   PV is, so tier 2 is the last resort there.

There used to be a fourth, self-contained astronomical-calculation tier
(`sun.py`, since removed) that needed no historical data or network. It's
gone now: all three tiers above already need nothing more than what
VRM/empirical/Open-Meteo require to run at all, so it never protected
against a case the others didn't already cover just as well.

In practice this means the very first run has nothing to learn from and
behaves conservatively (VRM or Open-Meteo's sunrise, empty load table,
bootstrap zone whenever SOC falls in the decision range). From the second
day onward it has real logged data to project from, and keeps re-deriving
the load table and the sunrise time from the freshest available day rather
than accumulating history indefinitely.

**A note on solar estimation accuracy.** VRM's own solar production forecast
uses Solcast (a purpose-built solar irradiance service) plus machine
learning that maps forecasted irradiance to this specific site's own
historical production - not a fixed formula, and now the preferred source
here too (tier 1 above) once configured. Without it (or for any hour it
doesn't cover), this project falls back to its own two remaining tiers:
its empirical hourly averages, then Open-Meteo (free, no API key) combined
with a physical approximation - expected PV output scales linearly with
forecasted irradiance up to the empirically learned peak capacity, then
gets derated for panel temperature (NOCT model, see
`AUTOMATION_PV_NOCT_C`/`AUTOMATION_PV_TEMP_COEFFICIENT_PCT_PER_C`). That
fallback path is a deliberate, accepted lower-resolution tradeoff for
whenever VRM isn't available - Open-Meteo's general-purpose radiation field
isn't as good as Solcast's solar-specific one, and a fixed
linear-plus-derating model doesn't capture whatever site-specific quirks
(shading, orientation, soiling) VRM's own historical regression does.
`/estimate`'s Open-Meteo forecast and VRM's own forecast are both logged
verbatim alongside every prediction (`data/trends/forecast-*.jsonl` and
`data/trends/vrm_forecast-*.jsonl`) specifically so a future version can
compare all three - VRM's forecast, Open-Meteo's forecast, and actual
`pv_power_w` - against each other, not just trust whichever one currently
wins the tier chain forever.

## Running

```
cd service
cp .env.example .env    # fill in real coordinates, AUTOMATION_SERVER_HOST,
                         # and (optionally) the port + SOC thresholds. Not committed.
./run.sh
cd ..
./build.sh               # generates node_red/predictive_model_relay.json from the template
```

The service runs on `0.0.0.0:<AUTOMATION_SERVER_PORT>` (default `8790`).
Deliberately barebone (plain Flask, a couple of background threads, no
database, no build step of its own) since it targets an older Debian-based
host with modest resources. Import the files `build.sh` generates into the
Node-RED editor. Re-run it any time the server's address or port changes.

## Configuration

Everything private (real coordinates, the local server's address, and the
tunable thresholds) lives in `service/.env`, which is gitignored and never
committed. `service/.env.example` is the tracked template showing the
expected format with placeholder values. Copy it to `.env` and fill in your
own before running anything:

```
AUTOMATION_LAT=0.0
AUTOMATION_LON=0.0
AUTOMATION_SERVER_HOST=192.168.1.100
AUTOMATION_UTC_OFFSET_HOURS=0
AUTOMATION_SERVER_PORT=8790
AUTOMATION_SAFE_ZONE_SOC=80
AUTOMATION_HARD_FLOOR_SOC=20
AUTOMATION_MEANINGFUL_PV_THRESHOLD_W=50
AUTOMATION_DASHBOARD_REFRESH_SECONDS=300
AUTOMATION_VRM_ACCESS_TOKEN=
AUTOMATION_VRM_SITE_ID=
AUTOMATION_USE_LOCAL_MODEL=false
```

`AUTOMATION_LAT`/`AUTOMATION_LON` and `AUTOMATION_SERVER_HOST` are required.
The service refuses to start without them rather than silently running with
a wrong location. The rest are optional and fall back to their own code
defaults if unset (see `predictive_model.py`/`app.py`; `.env.example` shows
the same defaults inline as comments):

- `AUTOMATION_UTC_OFFSET_HOURS`, a fixed hour offset (positive or negative)
  the dashboard uses to render readable local time instead of raw UTC -
  display only, every timestamp this service stores/computes internally
  stays UTC regardless of this setting.
- `AUTOMATION_SERVER_PORT`, `AUTOMATION_SAFE_ZONE_SOC`,
  `AUTOMATION_HARD_FLOOR_SOC` as described in "The decision model, briefly"
  above - `AUTOMATION_SAFE_ZONE_SOC`/`AUTOMATION_HARD_FLOOR_SOC` are also
  injected into the reactive state machine at build time (see `build.sh`).
  `AUTOMATION_BUFFER_MARGIN_RATE_PCT_PER_HOUR` (dynamic buffer margin
  rate) and `AUTOMATION_NOMINAL_VOLTAGE_V`/`AUTOMATION_ROLLING_WINDOW_DAYS`
  (battery voltage / rolling lookback window) work the same way if you
  want to override their own code defaults, just left out of
  `.env.example` since the defaults are rarely worth changing.
- `AUTOMATION_MEANINGFUL_PV_THRESHOLD_W`, the minimum real/forecasted PV
  power for "next sunrise" to count as reached (see "Data and learning") -
  default 50W, comfortably above first-light noise, comfortably below a
  full morning ramp.
- `AUTOMATION_DASHBOARD_REFRESH_SECONDS`, how often the dashboard polls
  itself, default 300 (5 min). Read from /estimate's own response rather
  than baked into `static/index.html` at build time, since the dashboard
  has no build step - changing this is just an env var + service restart.
- `AUTOMATION_VRM_ACCESS_TOKEN` / `AUTOMATION_VRM_SITE_ID`, credentials for
  VRM's own forecast (see "Data and learning"). Create a token at VRM
  Portal > Preferences > Integrations > Access tokens; the site id is the
  number in this installation's own VRM portal URL. Either missing (or any
  request failing) falls back to the local model automatically - no other
  config needed, same as any other optional data source in this project.
- `AUTOMATION_USE_LOCAL_MODEL`, a manual override independent of whether
  the two above are set - `true` skips VRM entirely and always uses the
  local Open-Meteo/empirical model, e.g. to compare the two deliberately or
  if VRM's numbers ever turn out worse for this site. Missing/invalid
  credentials already fall back on their own; this is for choosing to
  ignore VRM even when it's reachable.

There is deliberately no env var for the array's own peak capacity (in W)
or battery capacity (in Wh): both are always learned empirically from
`/telemetry` (see "Data and learning"), never guessed via a config default.

A few more knobs exist with generic-physics defaults that aren't
installation-specific, so they're intentionally left out of `.env.example`
entirely rather than presented as something you should configure - they
still work as env vars if you ever want to override one:
`AUTOMATION_PV_REFERENCE_W_PER_M2` (clear-sky irradiance reference, W/m^2),
`AUTOMATION_PV_NOCT_C` and `AUTOMATION_PV_TEMP_COEFFICIENT_PCT_PER_C` (NOCT
model and temperature coefficient for PV temperature derating). See
`predictive_model.py` for the actual defaults.

`AUTOMATION_DATA_DIR` / `AUTOMATION_TRENDS_DIR` are also optional,
overriding where the ephemeral live files and the daily-rotating data in
"Data and learning" get written, if you want them somewhere other than
`automation_engine/data/` and `automation_engine/data/trends/`.

## Status

Computes and exposes a recommendation via `/estimate`, learns from its own
rolling 28-day telemetry history. Nothing consumes the recommendation to
make a real decision yet.

## License

MIT. See `LICENSE` at the repo root. Per the license terms, the copyright
notice must be kept in any copy or substantial portion of this code. If
this ends up useful to you, a mention or a link back is appreciated.
