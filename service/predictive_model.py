import os
from datetime import datetime, timedelta

import vrm
import weather

# LiFePO4 16S nominal (16 * 3.2V). Used to convert the BMS's own reported
# /Capacity (Ah, relayed as battery_capacity_ah in telemetry) into Wh.
# Tunable via env for a different battery chemistry - unlike capacity
# itself (see derive_empirical_battery_capacity_wh below), nominal voltage
# is a fixed characteristic of the chemistry/pack configuration, not
# something that needs to be learned from data.
NOMINAL_VOLTAGE_V = float(os.environ.get("AUTOMATION_NOMINAL_VOLTAGE_V", "51.2"))
ROUND_TRIP_EFFICIENCY = 0.95

# Standard Test Condition irradiance (W/m^2), the textbook reference panel
# wattage ratings are defined against. Never tied to the configured panel
# capacity below - those are different units (W/m^2 vs W) that used to be
# accidentally aliased to the same env var. This one is still
# deployment-specific though: real achievable peak irradiance shifts with
# altitude, latitude, and atmosphere, so 1000 is a reasonable default, not a
# universal constant - tunable via AUTOMATION_PV_REFERENCE_W_PER_M2 for a
# different site rather than hardcoded forever.
PV_CLEAR_SKY_REFERENCE_W_PER_M2 = float(os.environ.get("AUTOMATION_PV_REFERENCE_W_PER_M2", "1000"))

# NOCT (Nominal Operating Cell Temperature, deg C) and the temperature
# coefficient (%/deg C above 25 deg C reference) used to derate expected PV
# output - real panels lose efficiency as they heat up, and since high
# irradiance and high panel temperature are correlated, ignoring this means
# systematically overestimating the midday peak specifically. 45 deg C NOCT
# and -0.4%/deg C are standard generic defaults for crystalline silicon,
# not this installation's exact panel specs (Peimar/Trinasolar datasheets
# live outside this repo, in the internal docs workspace, not something
# this public repo depends on) - tunable via env if better numbers surface.
PV_NOCT_C = float(os.environ.get("AUTOMATION_PV_NOCT_C", "45"))
PV_TEMP_COEFFICIENT_PCT_PER_C = float(os.environ.get("AUTOMATION_PV_TEMP_COEFFICIENT_PCT_PER_C", "0.4"))

# Rolling-day lookback window, in days. Matches VRM's own solar/consumption
# forecast calibration window (confirmed: Victron's forecast recalibrates
# over a rolling 28-day window of historical production) rather than the
# 3 days this project used originally - a short window is much more exposed
# to a handful of unusual-weather days skewing every derived estimate here
# (load table, PV capacity, battery capacity).
ROLLING_WINDOW_DAYS = int(os.environ.get("AUTOMATION_ROLLING_WINDOW_DAYS", "28"))

# TODO: widening this from 3 to 28 days means day_data_loop now reads up to
# 29 daily telemetry files every 30 minutes instead of 4. Real captured
# telemetry runs several MB/day, so this is a meaningfully bigger read than
# before. Not addressed now since it hasn't been measured as an actual
# problem on the target hardware yet - if it becomes one, worth caching
# each day's derived peak/hour-bucket/ratio once that day is no longer
# "today" (it can't change once the day is over), rather than re-parsing
# complete past days from scratch every cycle.

# No fallback constant here on purpose: pv_capacity_w only ever gets used in
# the "decision" zone below, which only runs when data_sufficient is True -
# and data_sufficient is only True when an empirical value was actually
# derived (see app.py's day_data_loop). A guessed number would never
# legitimately be needed; if it's missing, that's insufficient data, full
# stop, not something to paper over with a default.

# Default minimum projection horizon when the caller doesn't ask for a
# specific one - not an env var on purpose: how far to project is a
# per-request concern (the UI asking for a wider or narrower graph window,
# possibly reaching into the past for a historical replay), not a
# deployment-wide setting. See decide()'s graph_window_end parameter.
DEFAULT_GRAPH_WINDOW_HOURS = 24

# Tunable via .env. These have sensible defaults so they don't need to be
# required at startup the way AUTOMATION_LAT/LON do.
SAFE_ZONE_SOC = float(os.environ.get("AUTOMATION_SAFE_ZONE_SOC", "80"))

# Informational only here - the enforced floor lives in the reactive state
# machine (CONFIG.HARD_FLOOR_SOC in state_machine_with_overrides.js).
# Sourced from the same AUTOMATION_HARD_FLOOR_SOC env var build.sh injects
# into that file, so the two can no longer silently drift apart the way
# they did before (this used to be a bare hardcoded 20.0 here, independent
# of the JS's own hardcoded default).
HARD_FLOOR_SOC = float(os.environ.get("AUTOMATION_HARD_FLOOR_SOC", "20"))

# There used to be a third, independently-tunable AUTOMATION_BUFFER_SOC
# constant (30) sitting between HARD_FLOOR_SOC and SAFE_ZONE_SOC - removed
# in favor of computing the buffer dynamically, baked into decide() itself,
# rather than as its own flat threshold. A flat "the floor is 20 but we
# start heading to grid at 30" never had a principled reason for exactly
# 10 - it's really standing in for forecast uncertainty (load table
# averages, weather/VRM forecast error), and that uncertainty grows with
# how far out the projection reaches, not a fixed amount regardless of
# whether sunrise is 1 hour or 18 hours away. So the margin above
# HARD_FLOOR_SOC now scales with hours-until-sunrise at this rate (like a
# self-discharge rate, as the closest physical analogy for "a margin that
# grows with elapsed/remaining time" - not modeling literal battery
# self-discharge, which is negligible for LiFePO4 on this timescale),
# capped at MAX_BUFFER_MARGIN_SOC. Default reaches the cap at 10 hours
# until sunrise - a starting guess for "most of a typical night," not
# finally tuned against real outcomes yet.
BUFFER_MARGIN_RATE_PCT_PER_HOUR = float(os.environ.get("AUTOMATION_BUFFER_MARGIN_RATE_PCT_PER_HOUR", "1.0"))

# Hard cap on the margin above, not an env var on purpose - "never more
# than a hard 10%" was an explicit design call, matching the gap the old
# fixed AUTOMATION_BUFFER_SOC (30) - HARD_FLOOR_SOC (20) had, meant to stay
# fixed regardless of how the rate above gets tuned later.
MAX_BUFFER_MARGIN_SOC = 10.0

# Same charge-state set the reactive state machine uses to confirm daylight
# on the panel. Kept here too so this project can derive its own empirical
# sunrise/dusk time from logged charge_state values, independent of the
# reactive state machine's own bookkeeping.
CHARGE_STATE_SUN = [3, 4, 5, 6, 7, 247, 252]

# Minimum pv_power_w / forecasted solar_yield_w for a rising edge to count
# as "next sunrise" - confirmed against real VRM forecast data (2026-07-24)
# that "yield > 0" alone catches first light, not a meaningful recovery
# point: that day's forecast showed 5.16W at the first nonzero hour, then
# 80W, 229W, 400W the following hours - "sunrise" derived from the bare
# >0 crossing landed at first light (dawn twilight), 30-60+ minutes before
# anything resembling real production, both for VRM's forecast-based
# derivation (vrm.derive_next_sunrise) and the empirical historical one
# below (a charge controller can report a "sun" charge_state slightly
# before real current flows too). Since next_sunrise_dt anchors both the
# decision zone's SOC checkpoint and the dynamic buffer margin's
# hours-until-sunrise scaling (see BUFFER_MARGIN_RATE_PCT_PER_HOUR above),
# an artificially-early sunrise shrinks that margin sooner than it should.
# 50W is a starting guess - comfortably above the ~5W first-light noise
# seen in real data, comfortably below a full morning ramp - not finally
# tuned against real outcomes yet.
MEANINGFUL_PV_THRESHOLD_W = float(os.environ.get("AUTOMATION_MEANINGFUL_PV_THRESHOLD_W", "50"))


def find_recent_days_records(storage_module, today_date, days_back=None):
    """
    Rolling-day strategy. Collects today plus each of the last `days_back`
    days (default ROLLING_WINDOW_DAYS, 28 - matches VRM's own calibration
    window) that has a telemetry log, most recent first (today included),
    as (records, date) pairs. If it can't find anything within that window,
    that's the same thing as "no usable data," not a separate staleness
    check to run later - 28 days old is a deliberate tradeoff (matching how
    VRM itself calibrates), not the "never stale" guarantee a 2-3 day
    window gave for free.

    Today's still-accumulating file is a legitimate contributor, not
    excluded: PV capacity and battery capacity are both peak/ratio measures
    that don't need a full day to be valid (a partial day's peak is still a
    real peak), and the load table buckets by hour-of-day, so a partial day
    only ever contributes to hours that have actually happened - there's no
    "incomplete average" to worry about. Callers pool across every day
    returned here for those, rather than trusting a single day, which could
    be a one-off anomaly (overcast, transient shadowing at a particular
    hour, unusual load). Empirical sunrise is different (see
    derive_empirical_sunrise_time_of_day_from_days below): today being first
    in this list only helps once today has actually seen daylight.
    """
    if days_back is None:
        days_back = ROLLING_WINDOW_DAYS
    found = []
    for n in range(0, days_back + 1):
        candidate_date = today_date - timedelta(days=n)
        if storage_module.daily_log_exists("telemetry", candidate_date):
            records = list(storage_module.read_daily_jsonl("telemetry", candidate_date))
            if records:
                found.append((records, candidate_date))
    return found


def is_weekend(date):
    return date.weekday() >= 5  # Saturday=5, Sunday=6


def filter_days_by_weekday_category(days_of_records, target_date):
    """
    Keeps only the days matching target_date's weekday/weekend category -
    used for the load table specifically (see build_load_table_from_records
    below), not PV/battery capacity, since occupancy-driven load genuinely
    differs between weekdays and weekends in a way solar/battery physics
    doesn't. Mixing both categories together would bias the average toward
    whichever happens to dominate the window (typically weekdays, 5 of 7
    days), rather than reflecting what today specifically looks like.

    Falls back to the full unfiltered list if no day in the window matches
    today's category (e.g. early in deployment, or a run so far that
    happens to be all one category) - an empty load table would be worse
    than a category-blind one. This does mean the weekend bucket works with
    roughly 2/7 of the window's days (about 8 of a 28-day window) rather
    than the full 28, a real reduction in sample size - but mixing in
    systematically different weekday data isn't "more data," it's bias, so
    the smaller same-category sample is still the better tradeoff here.
    """
    target_is_weekend = is_weekend(target_date)
    matching = [(records, date) for records, date in days_of_records if is_weekend(date) == target_is_weekend]
    return matching if matching else days_of_records


def derive_empirical_pv_capacity_w(days_of_records):
    """
    Average of each available day's peak observed pv_power_w, over however
    many of the last few days actually have logged data. Learned from real
    panel output rather than a fixed nameplate figure, since real peak yield
    reflects actual siting, shading, and panel condition, and naturally
    adapts if that changes. Returns None if no day in the window logged a
    pv_power_w value at all - no fallback default, callers treat that the
    same as insufficient data overall (see app.py's day_data_loop).
    """
    peaks = []
    for records, _ in days_of_records:
        day_peak = None
        for rec in records:
            pv = rec.get("payload", {}).get("pv_power_w")
            if pv is not None and (day_peak is None or pv > day_peak):
                day_peak = pv
        if day_peak is not None:
            peaks.append(day_peak)
    return sum(peaks) / len(peaks) if peaks else None


def derive_empirical_battery_capacity_wh(days_of_records):
    """
    The BMS's own /Capacity (relayed as battery_capacity_ah) reports
    remaining Ah, not installed/nameplate capacity - confirmed empirically
    (~156Ah observed at ~78% SOC implies a ~200Ah total, matching this
    installation's confirmed 2x100Ah spec), and there's no separate
    "installed capacity" path exposed for this hardware to use instead.
    Total capacity is derived per record instead, as
    battery_capacity_ah / (soc / 100), from every record in the rolling
    window that has both fields, then averaged. The derived total should be
    SOC-invariant if the BMS's own SOC and capacity readings are
    self-consistent, so averaging across many readings taken at different
    SOC levels cancels out reporting noise - this isn't just filling a gap
    the way the rolling window helps PV capacity, it's a real accuracy
    improvement over trusting any single reading. Same rolling window as
    PV capacity and the load table (complete past days only, never today's
    still-accumulating file), for the same reason: a fixed quantity like
    this doesn't need today's partial data anyway.

    Returns None if no record anywhere has both fields. No fallback
    constant here on purpose (same reasoning as PV capacity below): a
    guessed capacity is too installation-specific to hardcode, and it's
    only ever used in the "decision" zone, which only runs once
    data_sufficient is true - if this can't be derived, that's insufficient
    data, full stop. Better to let the reactive machine's own bare-SOC
    thresholds run unopposed (recommend AUTO/no override) than force a
    decision backed by a guess.
    """
    totals_ah = []
    for records, _ in days_of_records:
        for rec in records:
            payload = rec.get("payload", {})
            ah = payload.get("battery_capacity_ah")
            soc = payload.get("soc")
            if ah and soc:
                totals_ah.append(ah / (soc / 100.0))

    if not totals_ah:
        return None
    return (sum(totals_ah) / len(totals_ah)) * NOMINAL_VOLTAGE_V


def build_load_table_from_records(records):
    """
    Average watts per hour-of-day. `records` is expected to be pooled across
    every recent day find_recent_days_records found (not a single day), so
    each hour bucket reflects that hour across up to the last few days
    rather than one day's reading at that hour - a single day's 3pm reading
    could be a one-off (a cloud passing, a space heater left on), while the
    last few days at 3pm converge on the real recurring pattern. Grouping is
    by hour-of-day only (received_at's hour, regardless of date), so records
    from different days naturally fall into the same bucket. Deliberately
    simple (a plain average, not percentiles) per the "simple functions"
    scope this project started with.
    """
    sums = {}
    counts = {}
    for rec in records:
        payload = rec.get("payload", {})
        load_w = payload.get("ac_consumption_l1_w")
        received_at = rec.get("received_at", "")
        if load_w is None or len(received_at) < 13:
            continue
        hour = int(received_at[11:13])
        sums[hour] = sums.get(hour, 0.0) + load_w
        counts[hour] = counts.get(hour, 0) + 1
    return {str(h): sums[h] / counts[h] for h in sums if counts.get(h)}


def build_pv_generation_table_from_records(records):
    """
    Average observed pv_power_w per hour-of-day, same shape and pooling
    approach as build_load_table_from_records above. Used as project_discharge's
    fallback for any hour the real weather forecast doesn't reach (Open-Meteo
    only covers ~48 hours) - a projection reaching further out (e.g. to the
    end of the current month) would otherwise silently assume zero solar
    generation for nearly the whole window, rather than a real, empirically
    grounded average for that hour. Not filtered by weekday/weekend the way
    the load table is: solar generation depends on weather and season, not
    occupancy, so there's no analogous category-mixing bias to guard against
    here - pool across every day found, unfiltered.
    """
    sums = {}
    counts = {}
    for rec in records:
        payload = rec.get("payload", {})
        pv_w = payload.get("pv_power_w")
        received_at = rec.get("received_at", "")
        if pv_w is None or len(received_at) < 13:
            continue
        hour = int(received_at[11:13])
        sums[hour] = sums.get(hour, 0.0) + pv_w
        counts[hour] = counts.get(hour, 0) + 1
    return {str(h): sums[h] / counts[h] for h in sums if counts.get(h)}


# Minimum predicted W for an hour to count toward the bias correction
# below - dividing actual/predicted near zero would blow up into a huge,
# meaningless ratio (a single stray watt of predicted output at dawn/dusk
# shouldn't produce a 50x correction factor).
PV_BIAS_MIN_PREDICTED_W = 20.0

# Hard clamp on the correction ratio itself - confirmed against real data
# (2026-07-24) that this matters in practice, not just in theory: a
# spurious small forecasted radiation value right at midnight (a real
# Open-Meteo quirk, not a bug here) produced a predicted value just above
# PV_BIAS_MIN_PREDICTED_W against a near-zero actual, giving a raw ratio
# of 0.01 for that hour from a single day of history - a noisy artifact,
# not a real correction, and the rolling window starts out with very
# little history to average that kind of noise away. A real site-specific
# correction has no business being outside a few-fold range either way.
PV_BIAS_MIN_RATIO = 0.3
PV_BIAS_MAX_RATIO = 3.0


def build_pv_bias_correction_table(day_forecasts_and_records, pv_capacity_w):
    """
    Per-hour-of-day correction ratio (actual / predicted) for the physical
    weather-forecast PV model (radiation + NOCT derating, see
    project_discharge) - confirmed against real data (2026-07-24) that this
    model has a genuine, systematic asymmetry a single radiation-to-clear-
    sky ratio can't capture: it underestimates the morning ramp and
    overestimates the evening decline (e.g. that day: 3.4W predicted vs
    80.3W actual at hour 12, but 371.4W predicted vs 538.3W actual at hour
    18 - opposite-direction misses at similar-magnitude radiation values).
    This is likely a site-specific effect (panel orientation, shading) the
    physical model has no way to know about, the same reasoning
    build_pv_generation_table_from_records already exists for - except
    this corrects the physical model's own shape instead of replacing it
    outright, so day-to-day weather variation (which the physical model
    does capture, unlike a flat historical average) is preserved.

    day_forecasts_and_records: list of (forecast, records) pairs, one per
    day in the rolling window - forecast is that day's own EARLIEST
    logged forecast-*.jsonl entry (predawn, so it reflects what was
    actually knowable in advance, not contaminated by that day's own
    production), records is that day's telemetry.

    Returns {"0".."23": ratio}, defaulting to 1.0 (no correction) for any
    hour without enough real predicted-vs-actual history yet - same "no
    guessed fallback" reasoning as every other empirical derivation here.
    """
    ratio_sums = {}
    ratio_counts = {}
    for forecast, records in day_forecasts_and_records:
        if not forecast or not pv_capacity_w:
            continue
        actual_sums = {}
        actual_counts = {}
        for rec in records:
            payload = rec.get("payload", {})
            pv_w = payload.get("pv_power_w")
            received_at = rec.get("received_at", "")
            if pv_w is None or len(received_at) < 13:
                continue
            hour = int(received_at[11:13])
            actual_sums[hour] = actual_sums.get(hour, 0.0) + pv_w
            actual_counts[hour] = actual_counts.get(hour, 0) + 1

        for hour in range(24):
            if hour not in actual_counts:
                continue
            actual_avg = actual_sums[hour] / actual_counts[hour]
            radiation = _radiation_for_hour_of_day(forecast, hour)
            temperature = _temperature_for_hour_of_day(forecast, hour)
            if radiation is None:
                continue
            predicted = pv_capacity_w * max(0.0, min(1.0, radiation / PV_CLEAR_SKY_REFERENCE_W_PER_M2))
            if temperature is not None:
                cell_temp = estimate_cell_temperature_c(temperature, radiation)
                predicted *= temperature_derating_factor(cell_temp)
            if predicted < PV_BIAS_MIN_PREDICTED_W:
                continue
            ratio = max(PV_BIAS_MIN_RATIO, min(PV_BIAS_MAX_RATIO, actual_avg / predicted))
            ratio_sums[hour] = ratio_sums.get(hour, 0.0) + ratio
            ratio_counts[hour] = ratio_counts.get(hour, 0) + 1

    return {
        str(h): (ratio_sums[h] / ratio_counts[h] if h in ratio_counts else 1.0)
        for h in range(24)
    }


def _radiation_for_hour_of_day(forecast, hour):
    """Hour-of-day lookup for build_pv_bias_correction_table - not the
    same thing as weather.radiation_at_hour (which matches an exact
    timestamp, not just an hour-of-day): this only needs the hour, matched
    against whatever calendar date that forecast entry itself is for,
    since day_forecasts_and_records already pairs one specific day's own
    forecast against that same day's own records."""
    if not forecast:
        return None
    for entry in forecast:
        time_str = entry.get("time", "")
        if len(time_str) >= 13 and int(time_str[11:13]) == hour:
            return entry.get("shortwave_radiation")
    return None


def _temperature_for_hour_of_day(forecast, hour):
    """Hour-of-day mirror of _radiation_for_hour_of_day above."""
    if not forecast:
        return None
    for entry in forecast:
        time_str = entry.get("time", "")
        if len(time_str) >= 13 and int(time_str[11:13]) == hour:
            return entry.get("temperature_2m")
    return None


def build_reality_series_in_window(records, window_start, window_end, bucket_minutes=10):
    """
    Buckets real telemetry (soc, pv_power_w, ac_consumption_l1_w) into
    bucket_minutes-wide time buckets between window_start and window_end,
    averaging each metric per bucket. This is the "reality" side of the
    dashboard's reality+forecast charts - plain historical fact, not a
    prediction, so unlike every other function in this module there are no
    fallback tiers or learned averages here, just what actually happened.
    Real telemetry arrives every few seconds, far denser than a chart
    needs, hence the bucketing - a 2-hour window at bucket_minutes=10
    yields ~12 points instead of several thousand raw readings.

    window_start/window_end is an arbitrary range, not necessarily ending
    at "now" - the dashboard can ask for a window anchored to a past
    moment (time-travel via the `from` param), in which case this simply
    returns whatever real telemetry exists in that range (which may well
    extend right up to the genuine present if `from` is in the past and
    the window's forward edge hasn't reached true "now" yet) - real data
    naturally wins wherever it exists, the caller fills gaps with forecast.

    Returns a list of {"time": ISO bucket start, "soc": float|None,
    "pv_power_w": float|None, "load_w": float|None,
    "battery_power_w": float|None, "charge_state": int|None,
    "active_input": int|None} sorted oldest first. soc/pv_power_w/load_w/
    battery_power_w are averaged per bucket - a metric is None only if
    every record in the bucket was missing it, averaged independently so
    one missing field doesn't drop the others. charge_state/active_input
    are state codes, not measurements - averaging them would be
    meaningless, so each bucket instead keeps whichever value came from
    the chronologically latest record in it (what the dashboard's
    "Solar/Battery/On Grid" label and charging/discharging indicator are
    derived from).
    """
    buckets = {}
    for rec in records:
        received_at = rec.get("received_at", "")
        if len(received_at) < 16:
            continue
        try:
            dt = datetime.fromisoformat(received_at)
        except ValueError:
            continue
        if dt < window_start or dt > window_end:
            continue
        bucket_start = dt.replace(second=0, microsecond=0)
        bucket_start -= timedelta(minutes=bucket_start.minute % bucket_minutes)

        payload = rec.get("payload", {})
        # Not buckets.setdefault(bucket_start, {...}) - setdefault evaluates
        # its default-value argument on every call, even when the key
        # already exists, so it was needlessly constructing a fresh dict +
        # 4 empty lists for every single record (tens of thousands) instead
        # of only once per actual bucket (a couple hundred at most) - a
        # real, measurable cost on this project's real telemetry volume,
        # not just a style preference.
        entry = buckets.get(bucket_start)
        if entry is None:
            entry = {
                "soc": [], "pv_power_w": [], "load_w": [], "battery_power_w": [],
                "charge_state": None, "active_input": None, "latest_received_at": "",
            }
            buckets[bucket_start] = entry
        if payload.get("soc") is not None:
            entry["soc"].append(payload["soc"])
        if payload.get("pv_power_w") is not None:
            entry["pv_power_w"].append(payload["pv_power_w"])
        if payload.get("ac_consumption_l1_w") is not None:
            entry["load_w"].append(payload["ac_consumption_l1_w"])
        if payload.get("battery_power_w") is not None:
            entry["battery_power_w"].append(payload["battery_power_w"])
        if received_at >= entry["latest_received_at"]:
            entry["latest_received_at"] = received_at
            entry["charge_state"] = payload.get("charge_state")
            entry["active_input"] = payload.get("active_input")

    series = []
    for bucket_start in sorted(buckets.keys()):
        vals = buckets[bucket_start]
        series.append({
            "time": bucket_start.isoformat(),
            "soc": (sum(vals["soc"]) / len(vals["soc"])) if vals["soc"] else None,
            "pv_power_w": (sum(vals["pv_power_w"]) / len(vals["pv_power_w"])) if vals["pv_power_w"] else None,
            "load_w": (sum(vals["load_w"]) / len(vals["load_w"])) if vals["load_w"] else None,
            "battery_power_w": (sum(vals["battery_power_w"]) / len(vals["battery_power_w"])) if vals["battery_power_w"] else None,
            "charge_state": vals["charge_state"],
            "active_input": vals["active_input"],
        })
    return series


def find_closest_prediction(storage_module, target_dt, search_days=2):
    """
    Finds the predictions-*.jsonl entry whose computed_at is closest to
    target_dt, searching target_dt's own UTC calendar day plus up to
    search_days on either side (predictions-*.jsonl is one file per day,
    so a target_dt near a day boundary could have its closest entry on
    the adjacent day's file).

    This is what powers the dashboard's `from` time-travel parameter:
    moving `from` into the past reuses the actual historical prediction
    that was computed at that moment - the same "analytics endpoints
    reuse prediction data, don't re-derive it" principle used everywhere
    else in this project, and the simplest way to honor "as long as we
    have data or a way to predict, we show the data" for a past moment,
    since plan_loop already logs a complete prediction (recommendation,
    zone, reasoning, hourly_projection, thresholds) every ~10 minutes.

    Returns the closest prediction dict, or None if nothing was found
    within search_days of target_dt in either direction.
    """
    target_date = target_dt.date()
    best = None
    best_diff = None
    for delta_days in range(-search_days, search_days + 1):
        day = target_date + timedelta(days=delta_days)
        if not storage_module.daily_log_exists("predictions", day):
            continue
        for entry in storage_module.read_daily_jsonl("predictions", day):
            computed_at = entry.get("computed_at")
            if not computed_at:
                continue
            try:
                dt = datetime.fromisoformat(computed_at)
            except ValueError:
                continue
            diff = abs((dt - target_dt).total_seconds())
            if best_diff is None or diff < best_diff:
                best, best_diff = entry, diff
    return best


def compute_actual_grid_and_saved_kwh(records, start, end):
    """
    Real telemetry -> (grid_kwh, saved_kwh) between start and end. Returns
    raw energy, not a priced dollar figure - Nicaragua's residential tariff
    (see tariff.py) is a progressive, month-cumulative one, so a kWh's real
    price depends on where it lands in the *month's* total, not on this
    window in isolation. Pricing happens one level up
    (app.py's compute_economics), where the month's running cumulative kWh
    is actually known.

    Integrates ac_consumption_l1_w (load) over time using each pair of
    consecutive records as one interval, splitting the energy into "grid"
    (active_input 0 or 1 - same convention state_machine_with_overrides.js
    itself uses) or "saved" (covered by solar/battery instead, avoiding
    that grid draw) depending on active_input at the start of each
    interval.

    This is an approximation, not a metered figure: it only sees the
    inverter's load-side output, not a dedicated grid-import meter, so it
    doesn't separately account for grid power also spent recharging the
    battery while on grid (undercounting true grid draw somewhat) - the
    best estimate available from what this project's telemetry actually
    captures, not a precise utility-grade bill.
    """
    sorted_records = []
    for rec in records:
        received_at = rec.get("received_at", "")
        if len(received_at) < 16:
            continue
        try:
            dt = datetime.fromisoformat(received_at)
        except ValueError:
            continue
        if dt < start or dt > end:
            continue
        sorted_records.append((dt, rec.get("payload", {})))
    sorted_records.sort(key=lambda pair: pair[0])

    grid_wh = 0.0
    saved_wh = 0.0
    for i in range(len(sorted_records) - 1):
        dt, payload = sorted_records[i]
        next_dt, _ = sorted_records[i + 1]
        load_w = payload.get("ac_consumption_l1_w")
        active_input = payload.get("active_input")
        if load_w is None:
            continue
        hours = (next_dt - dt).total_seconds() / 3600.0
        wh = load_w * hours
        if active_input in (0, 1):
            grid_wh += wh
        else:
            saved_wh += wh

    return grid_wh / 1000.0, saved_wh / 1000.0


# A genuine AC outage, not just "the Multi chose to run on the inverter" -
# active_input alone can't tell those apart (it reads "Disconnected" in
# both cases), but the raw AC input voltage/frequency the Multi still
# measures underneath can: real grid power sagging/dying out of acceptable
# range vs. grid being perfectly healthy but simply not selected right now
# by policy. Nominal is 120V/60Hz (see this project's own MultiPlus-II
# 48/3000/35-50 120V) - these thresholds are a generous, not a strict,
# "is this even usable AC" band, tunable via env since what counts as
# "acceptable" is ultimately a judgment call, not a physical constant.
AC_INPUT_UNDERVOLTAGE_V = float(os.environ.get("AUTOMATION_AC_UNDERVOLTAGE_V", "100"))
AC_INPUT_MIN_FREQUENCY_HZ = float(os.environ.get("AUTOMATION_AC_MIN_FREQUENCY_HZ", "55"))
AC_INPUT_MAX_FREQUENCY_HZ = float(os.environ.get("AUTOMATION_AC_MAX_FREQUENCY_HZ", "65"))

# Outages shorter than this are treated as sensor noise (a single bad
# reading between two consecutive telemetry samples), not a real event -
# "even when we switch to inverter only... if it wasn't a sub/second
# event" per this project's own design conversation.
MIN_OUTAGE_DURATION_SECONDS = float(os.environ.get("AUTOMATION_MIN_OUTAGE_DURATION_SECONDS", "1"))


def _detect_outage_events(records, window_start, window_end):
    """
    Shared scan behind compute_outage_stats/compute_outage_events - see
    compute_outage_stats's own docstring for the detection rules (genuine
    AC input outage vs. just "chose not to use the grid", the
    MIN_OUTAGE_DURATION_SECONDS noise filter, how an outage's end is
    defined). Returns raw (start_dt, end_dt) pairs, already duration-
    filtered - compute_outage_stats aggregates these into counts/durations,
    compute_outage_events serializes them individually for the dashboard's
    "View" dialog. One scan either way, so having both callers is free.
    """
    readings = []
    for rec in records:
        received_at = rec.get("received_at", "")
        if len(received_at) < 16:
            continue
        try:
            dt = datetime.fromisoformat(received_at)
        except ValueError:
            continue
        if dt < window_start or dt > window_end:
            continue
        payload = rec.get("payload", {})
        v = payload.get("ac_input_voltage_v")
        f = payload.get("ac_input_frequency_hz")
        if v is None or f is None:
            continue
        is_outage = v < AC_INPUT_UNDERVOLTAGE_V or f < AC_INPUT_MIN_FREQUENCY_HZ or f > AC_INPUT_MAX_FREQUENCY_HZ
        readings.append((dt, is_outage))
    readings.sort(key=lambda r: r[0])

    events = []
    current_start = None
    for dt, is_outage in readings:
        if is_outage:
            if current_start is None:
                current_start = dt
        elif current_start is not None:
            events.append((current_start, dt))
            current_start = None
    if current_start is not None:
        events.append((current_start, readings[-1][0]))

    return [(start, end) for start, end in events if (end - start).total_seconds() >= MIN_OUTAGE_DURATION_SECONDS]


def compute_outage_stats(records, window_start, window_end):
    """
    Real telemetry -> {"count", "max_duration_seconds", "total_duration_seconds",
    "events"} for [window_start, window_end) - genuine AC input outages,
    derived from ac_input_voltage_v / ac_input_frequency_hz (see the
    thresholds above), not from active_input (which can't distinguish
    "grid actually died" from "we chose not to use it").

    Records missing either field (telemetry captured before these two
    sensors were wired, or a genuine gap) are skipped entirely rather than
    guessed at - an outage is only ever inferred from an actual reading,
    never assumed from silence. A run of consecutive skipped/ambiguous
    records in the middle of an otherwise-detected outage doesn't end it;
    it's simply invisible to this pass, same as any other data gap.

    An outage's end is the timestamp of the first *recovered* reading
    after it (not the last bad one) - "how long was it out" is more
    naturally read as "until we saw it come back", the same way a person
    watching a light flicker would describe it. An outage still in
    progress at the last real reading in the window is counted through
    that last reading, not through window_end itself (which may reach
    into a future with no real data yet).

    "events" (start/end/duration_seconds, ISO-formatted) rides along with
    the aggregate counts at zero extra cost - it's the exact same list
    _detect_outage_events already builds internally either way, just also
    returned instead of discarded after aggregating. Lets both the chart's
    outage markers and the Outage Monitor "View" dialog read this one
    already-fetched /history response instead of needing a dedicated
    endpoint (and a second scan) of their own.
    """
    events = _detect_outage_events(records, window_start, window_end)
    durations = [(end - start).total_seconds() for start, end in events]

    return {
        "count": len(durations),
        "max_duration_seconds": max(durations) if durations else 0.0,
        "total_duration_seconds": sum(durations),
        "events": [
            {"start": start.isoformat(), "end": end.isoformat(), "duration_seconds": d}
            for (start, end), d in zip(events, durations)
        ],
    }


# The four links wan-monitor-pipeline reports per mikrotik_wan record - see
# mikrotik/prod/3000_monitoring_pipeline.md.
WAN_LINK_KEYS = ("tigo", "claro", "clarolte", "tigolte")


def _detect_wan_link_outage_events(records, key, window_start, window_end):
    """Same shape as _detect_outage_events, for one WAN link's up/down
    history instead of AC input voltage/frequency.

    "unknown" readings (no data yet, or an ingest gap) are skipped
    entirely rather than treated as either state - same rule
    _detect_outage_events uses for a missing voltage/frequency reading: a
    gap is invisible to this pass, it neither starts nor ends an outage in
    progress. No minimum-duration noise filter here (unlike the AC-outage
    version) - the router only pushes every ~2s to begin with, so there's
    no sub-sample noise to filter out yet; add one later if flapping links
    turn out to need it.
    """
    readings = []
    for rec in records:
        received_at = rec.get("received_at", "")
        if len(received_at) < 16:
            continue
        try:
            dt = datetime.fromisoformat(received_at)
        except ValueError:
            continue
        if dt < window_start or dt > window_end:
            continue
        payload = rec.get("payload", {})
        state = payload.get(key)
        if state not in ("up", "down"):
            continue
        readings.append((dt, state == "down"))
    readings.sort(key=lambda r: r[0])

    events = []
    current_start = None
    for dt, is_down in readings:
        if is_down:
            if current_start is None:
                current_start = dt
        elif current_start is not None:
            events.append((current_start, dt))
            current_start = None
    if current_start is not None:
        events.append((current_start, readings[-1][0]))

    return events


def compute_wan_outage_stats(records, window_start, window_end):
    """Per-WAN-link version of compute_outage_stats: for each of
    WAN_LINK_KEYS, {"count", "max_duration_seconds",
    "total_duration_seconds", "events"} for [window_start, window_end),
    derived from mikrotik_wan-YYYY-MM-DD.jsonl's up/down payload rather
    than AC input telemetry. Data only for now - see
    _detect_wan_link_outage_events for the detection rules.
    """
    result = {}
    for key in WAN_LINK_KEYS:
        events = _detect_wan_link_outage_events(records, key, window_start, window_end)
        durations = [(end - start).total_seconds() for start, end in events]
        result[key] = {
            "count": len(durations),
            "max_duration_seconds": max(durations) if durations else 0.0,
            "total_duration_seconds": sum(durations),
            "events": [
                {"start": start.isoformat(), "end": end.isoformat(), "duration_seconds": d}
                for (start, end), d in zip(events, durations)
            ],
        }
    return result


def compute_forecast_grid_and_saved_kwh(hourly_projection, buffer_soc, start=None, end=None):
    """
    Forecast (decide()'s hourly_projection) -> (grid_kwh, saved_kwh),
    optionally restricted to [start, end) so the same array can be sliced
    for both "today's remaining hours" and "the rest of the month" without
    two separate decide() calls. Raw energy, not priced - see
    compute_actual_grid_and_saved_kwh above for why pricing happens a level
    up instead, against the month's running cumulative total.

    Per-hour rule: projected_soc below buffer_soc counts as "on grid"
    (mirrors the model's own buffer-zone recommendation), everything else
    as covered by solar/battery. This is a simplification - project_discharge
    has no explicit grid-recharge event, so once the projected curve first
    dips below the buffer it stays flagged "on grid" for the rest of the
    window even on hours where the real system would have recharged from
    solar and gone back - a reasonable first-pass estimate, not a precise
    multi-day grid-charging simulation.
    """
    grid_wh = 0.0
    saved_wh = 0.0
    for entry in hourly_projection:
        hour_start = datetime.fromisoformat(entry["hour_start"])
        if start is not None and hour_start < start:
            continue
        if end is not None and hour_start >= end:
            continue
        wh = entry.get("expected_load_w", 0.0) * entry.get("overlap_hours", 0.0)
        if entry.get("projected_soc", 100.0) < buffer_soc:
            grid_wh += wh
        else:
            saved_wh += wh

    return grid_wh / 1000.0, saved_wh / 1000.0


def derive_empirical_sunrise_time_of_day(records):
    """
    Earliest genuine rising edge in a day's records - a charge_state
    transition from NOT confirming sun to confirming sun, with real
    pv_power_w already above MEANINGFUL_PV_THRESHOLD_W at that same record
    - not just the earliest sun-confirming timestamp. Confirmed against
    real telemetry (2026-07-24) that these can differ two separate ways:
      - For a UTC-negative site, UTC midnight falls in the local evening,
        so a charge_state still lingering from that evening's dusk (e.g.
        External Control persisting at low real PV power as light fades)
        shows up as the very first record of the next UTC-dated daily file
        - which would look like an (incorrect) near-midnight "sunrise" if
        this just took the earliest sun-confirming reading, rather than
        requiring an actual transition into it.
      - A charge controller can flip into a "sun" charge_state right at
        first light, while real pv_power_w is still negligible (a handful
        of watts) - technically a transition, but not a meaningful energy-
        recovery point. The pv_power_w check on top of the charge_state
        transition rules this out the same way MEANINGFUL_PV_THRESHOLD_W
        rules it out for VRM's forecast-based derivation (see
        vrm.derive_next_sunrise) - both need a real amount of power, not
        just a state flag or a nonzero reading.

    Returns (hour, minute) of the first real transition, or None if this
    day's records show no such transition (e.g. sun was already up for the
    entire file - the dusk-lingering case above - or it never rose at all,
    fully overcast). Records are sorted by received_at first since
    read_daily_jsonl's caller doesn't guarantee arrival order.
    """
    sorted_records = sorted(
        (rec for rec in records if len(rec.get("received_at", "")) >= 16),
        key=lambda rec: rec["received_at"],
    )
    previous_is_sun = None
    for rec in sorted_records:
        payload = rec.get("payload", {})
        charge_state = payload.get("charge_state")
        pv_power_w = payload.get("pv_power_w")
        is_sun = charge_state in CHARGE_STATE_SUN and pv_power_w is not None and pv_power_w > MEANINGFUL_PV_THRESHOLD_W
        if is_sun and previous_is_sun is not None and not previous_is_sun:
            received_at = rec["received_at"]
            return int(received_at[11:13]), int(received_at[14:16])
        previous_is_sun = is_sun
    return None


def derive_empirical_sunrise_time_of_day_from_days(days_of_records):
    """
    Tries each day in order (today first, most recent past days after),
    returning the first day's empirical sunrise that isn't None. Today
    being first only helps once today has actually shown a sun charge_state
    - early in the morning, before that's happened yet, this falls through
    to the most recent day that does have one, rather than losing a
    perfectly good empirical value just because today happens to be first
    in the list.
    """
    for records, _ in days_of_records:
        result = derive_empirical_sunrise_time_of_day(records)
        if result is not None:
            return result
    return None


def resolve_next_sunrise(now_utc, vrm_sunrise_dt, empirical_time_of_day, fetch_weather_sunrise):
    """
    Three-tier fallback, most-trusted first. fetch_weather_sunrise is a
    zero-arg callable, not a pre-computed value, so it's only ever called
    if neither tier before it resolved - a real VRM forecast or a recent
    empirical reading skips the Open-Meteo network call entirely instead of
    paying for it every cycle regardless of whether it's needed.
      1. vrm_sunrise_dt, from VRM's own Solcast-based forecast for this
         installation (see vrm.derive_next_sunrise) - already a resolved
         absolute timestamp, not a recurring pattern, since it's a genuine
         per-day forecast rather than an inferred historical average.
      2. empirical_time_of_day, from yesterday's (or the day before's) real
         logs. Reflects actual local conditions a formula can't know about.
         Applied to the next occurrence of that time of day.
      3. fetch_weather_sunrise(), Open-Meteo's own forecasted sunrise, called
         only when neither of the above is available.
    No astronomical fallback anymore (sun.py, formerly tier 4, removed) -
    it existed only as a last resort that needed no historical data or
    network, but all three tiers above already need nothing more than what
    VRM/empirical/weather already require to run at all, so it never
    protected against a case the other tiers didn't already cover just as
    well. In the (very unlikely) event all three fail, this returns
    (None, "unavailable") - callers already treat compute_and_store_plan
    failures as a fall-back-to-AUTO condition, so no separate handling is
    needed for that edge case here.
    Returns (sunrise_dt, source) - source is "vrm_forecast", "empirical",
    "weather_api", or "unavailable". Callers use this to decide how much to
    trust the projection, not just for logging.
    """
    if vrm_sunrise_dt is not None:
        return vrm_sunrise_dt, "vrm_forecast"

    if empirical_time_of_day is not None:
        hour, minute = empirical_time_of_day
        candidate = now_utc.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now_utc:
            candidate += timedelta(days=1)
        return candidate, "empirical"

    weather_sunrise = fetch_weather_sunrise()
    if weather_sunrise is not None:
        return weather_sunrise, "weather_api"

    return None, "unavailable"


def resolve_next_sunset(now_utc, vrm_sunset_dt, fetch_weather_sunset):
    """
    Two-tier fallback for the next sunset/dusk - the counterpart to
    resolve_next_sunrise, used for the dashboard's "sunny hours remaining"
    figure (see app.py's build_plan). No empirical tier yet (deferred -
    VRM's forecast plus Open-Meteo's own sunset field already cover this
    reasonably well without needing another historical-data derivation the
    way sunrise eventually got one).
    Returns (sunset_dt, source) - source is "vrm_forecast", "weather_api",
    or "unavailable".
    """
    if vrm_sunset_dt is not None:
        return vrm_sunset_dt, "vrm_forecast"

    weather_sunset = fetch_weather_sunset()
    if weather_sunset is not None:
        return weather_sunset, "weather_api"

    return None, "unavailable"


def estimate_cell_temperature_c(ambient_temp_c, radiation_w_per_m2):
    """
    NOCT model: T_cell = T_ambient + (NOCT - 20) / 800 * irradiance. Standard
    approximation for estimating actual panel temperature from ambient air
    temperature and irradiance, since this project has no direct panel
    temperature sensor.
    """
    return ambient_temp_c + (PV_NOCT_C - 20) / 800.0 * radiation_w_per_m2


def temperature_derating_factor(cell_temp_c):
    """
    Real panels lose efficiency above 25 deg C (the STC reference
    temperature) at PV_TEMP_COEFFICIENT_PCT_PER_C per degree. Returns a
    0.0-1.0 multiplier, 1.0 at or below 25 deg C. Since high irradiance and
    high panel temperature are correlated, skipping this would systematically
    overestimate the midday peak specifically, not just add random noise.
    """
    return max(0.0, 1.0 - (PV_TEMP_COEFFICIENT_PCT_PER_C / 100.0) * max(0.0, cell_temp_c - 25.0))


def project_discharge(load_table, start_dt, end_dt, forecast, pv_capacity_w, pv_generation_table=None,
                       vrm_forecast=None, pv_bias_correction_table=None):
    """
    Projects expected load and expected PV contribution between start_dt and
    end_dt (UTC), hour by hour, using the given hourly load table. Returns
    (net_discharge_wh, hourly) - net_discharge_wh is the aggregate used by
    decide() below (positive means net discharge expected, negative means
    net charging expected), and hourly is the per-hour breakdown that led to
    it, kept around (not just thrown away after summing) so it can be logged
    for later comparison against what actually happened that hour, and
    eventually charted hour by hour rather than just as one final number.

    Both PV and load are resolved through the same three-tier preference
    per hour, most-trusted first:
      1. VRM's own forecast (vrm_forecast, see vrm.py) - this installation's
         own Solcast-sourced, ML-mapped solar yield and consumption
         forecast. Preferred whenever present since it already accounts for
         this specific site's real historical output, not a generic
         approximation.
      2. This project's own learned data - pv_generation_table /
         load_table, the empirical hour-of-day averages derived from real
         telemetry (see build_pv_generation_table_from_records /
         build_load_table_from_records).
      3. (PV only) The Open-Meteo weather forecast, derated for panel
         temperature - a physical approximation, used only once neither of
         the above has anything for that hour. There's no weather-based
         tier for load; consumption isn't weather-driven the way PV is, so
         tier 2 is the last resort for load. This tier is itself further
         corrected by pv_bias_correction_table (see
         build_pv_bias_correction_table) if given - confirmed against real
         data that the physical model alone has a systematic hour-of-day
         asymmetry (underestimates the morning ramp, overestimates the
         evening decline) a single radiation-to-clear-sky ratio can't
         capture, the same reasoning pv_generation_table already exists
         for, just correcting the physical model's shape instead of
         replacing it outright (so day-to-day weather variation, which the
         physical model does capture and a flat historical average
         doesn't, is preserved).
    Each hourly entry records which tier actually won (`pv_source`,
    `load_source`) so a historical prediction stays self-describing even
    after VRM access is added, removed, or fails on a given cycle. It also
    separately records VRM's own raw value (`vrm_pv_w`/`vrm_load_w`) and
    this project's own value with VRM set aside entirely
    (`local_pv_w`/`local_load_w`), regardless of which one actually won
    that hour - so a later pass can join this against the real telemetry
    that hour eventually produced and compare both sources against reality
    and each other, not just see whichever one happened to be used live.

    This chain is also what makes a window longer than any single source's
    real reach (VRM's ~1 week, Open-Meteo's ~48h) still produce real
    numbers instead of silently assuming zero: whichever source actually
    covers a given hour wins it, tier by tier, rather than the whole
    projection depending on one source lasting the entire window.
    """
    total_load_wh = 0.0
    total_pv_wh = 0.0
    hourly = []
    cursor = start_dt.replace(minute=0, second=0, microsecond=0)

    while cursor < end_dt:
        next_hour = cursor + timedelta(hours=1)
        overlap_start = max(cursor, start_dt)
        overlap_end = min(next_hour, end_dt)
        overlap_hours = (overlap_end - overlap_start).total_seconds() / 3600.0
        if overlap_hours > 0:
            # Both load and PV also record their "local" (non-VRM) value
            # even on hours VRM ends up winning, and vice versa - not just
            # whichever tier actually gets used. This is what lets a later
            # pass join predictions-*.jsonl against the real telemetry that
            # hour eventually produced and ask "who was closer", rather
            # than only ever seeing the one number that happened to win.
            vrm_load_w = vrm.consumption_w_at_hour(vrm_forecast, cursor) if vrm_forecast else None
            local_load_w = load_table.get(str(cursor.hour), 0.0)
            if vrm_load_w is not None:
                load_w = vrm_load_w
                load_source = "vrm_forecast"
            else:
                load_w = local_load_w
                load_source = "empirical_hourly_average"
            total_load_wh += load_w * overlap_hours

            vrm_pv_w = vrm.solar_yield_w_at_hour(vrm_forecast, cursor) if vrm_forecast else None
            empirical_pv_w = pv_generation_table.get(str(cursor.hour)) if pv_generation_table else None
            radiation = weather.radiation_at_hour(forecast, cursor)
            ambient_temp = weather.temperature_at_hour(forecast, cursor)
            cell_temp = None
            weather_pv_w = None
            if radiation is not None and pv_capacity_w:
                cloud_factor = max(0.0, min(1.0, radiation / PV_CLEAR_SKY_REFERENCE_W_PER_M2))
                weather_pv_w = pv_capacity_w * cloud_factor
                if ambient_temp is not None:
                    cell_temp = estimate_cell_temperature_c(ambient_temp, radiation)
                    weather_pv_w *= temperature_derating_factor(cell_temp)
                if pv_bias_correction_table:
                    weather_pv_w *= pv_bias_correction_table.get(str(cursor.hour), 1.0)

            # "Local" here means this project's own model, VRM set aside
            # entirely - empirical first, weather-derived approximation
            # only once that's also missing, same tier 2/3 order as the
            # real decision chain below.
            if empirical_pv_w is not None:
                local_pv_w, local_pv_source = empirical_pv_w, "empirical_hourly_average"
            elif weather_pv_w is not None:
                local_pv_w, local_pv_source = weather_pv_w, "weather_forecast"
            else:
                local_pv_w, local_pv_source = None, None

            if vrm_pv_w is not None:
                pv_w, pv_source = vrm_pv_w, "vrm_forecast"
            elif local_pv_w is not None:
                pv_w, pv_source = local_pv_w, local_pv_source
            else:
                pv_w, pv_source = 0.0, None
            total_pv_wh += pv_w * overlap_hours

            hourly.append({
                "hour_start": cursor.isoformat(),
                "overlap_hours": round(overlap_hours, 3),
                "expected_load_w": round(load_w, 1),
                "load_source": load_source,
                "vrm_load_w": round(vrm_load_w, 1) if vrm_load_w is not None else None,
                "local_load_w": round(local_load_w, 1),
                "expected_pv_w": round(pv_w, 1),
                "pv_source": pv_source,
                "vrm_pv_w": round(vrm_pv_w, 1) if vrm_pv_w is not None else None,
                "local_pv_w": round(local_pv_w, 1) if local_pv_w is not None else None,
                "radiation_w_per_m2": radiation,
                "cell_temperature_c": round(cell_temp, 1) if cell_temp is not None else None,
            })

        cursor = next_hour

    return total_load_wh - total_pv_wh, hourly


def find_soc_trough_and_peak(hourly):
    """
    Finds the trough (minimum projected_soc - where net discharge bottoms
    out and solar recovery begins) and, searching forward from there, the
    peak (maximum projected_soc reached before the next overnight decline -
    where charging effectively stops). Used to give decide()'s reasoning a
    real narrative ("solar recovers to X%, charging stops around Y,
    keeping Z% for the night") instead of just comparing one final number
    against the buffer.

    Returns (trough_entry, peak_entry), or (None, None) if hourly is
    empty. peak can end up equal to trough if the window doesn't reach far
    enough to see a real recovery (e.g. a short graph_window_end cutting
    off before solar comes back) - callers should treat that as "no clear
    recovery visible in this window" rather than a meaningful peak.
    """
    if not hourly:
        return None, None
    trough = min(hourly, key=lambda e: e["projected_soc"])
    trough_idx = hourly.index(trough)
    peak = max(hourly[trough_idx:], key=lambda e: e["projected_soc"])
    return trough, peak


def compute_hourly_projection(current_soc, now_utc, next_sunrise_dt, load_table, forecast, pv_capacity_w,
                               battery_capacity_wh, effective_buffer_soc, graph_window_end=None,
                               pv_generation_table=None, vrm_forecast=None, pv_bias_correction_table=None):
    """
    The actual projection + running-SOC-curve walk, factored out of
    decide() so it can be computed unconditionally (whenever the caller
    trusts the data enough to bother, i.e. data_sufficient), not only when
    decide()'s own recommendation happens to need it. A comfortably-
    charged "safe" zone right now doesn't mean nothing is projected to
    happen for the rest of the window - just that today's *recommendation*
    doesn't depend on knowing what it is. decide() itself still calls this
    (see below) so its own decision-zone logic is unchanged; this is what
    lets analytics callers (economics' month-end forecast, the dashboard's
    chart) get a real forecast regardless of the current zone, without
    reimplementing any of this math themselves - see this project's core
    principle that analytics reuses prediction methods, not its own copy.

    Returns (hourly, transition_at, min_soc_before_sunrise,
    min_soc_before_sunrise_at, projected_soc_at_sunrise).
    """
    if graph_window_end is None:
        graph_window_end = now_utc + timedelta(hours=DEFAULT_GRAPH_WINDOW_HOURS)
    window_end = max(next_sunrise_dt, graph_window_end)
    _, hourly = project_discharge(load_table, now_utc, window_end, forecast, pv_capacity_w, pv_generation_table,
                                   vrm_forecast, pv_bias_correction_table)

    running_soc = current_soc
    transition_at = None
    projected_soc_at_sunrise = None
    min_soc_before_sunrise = current_soc
    min_soc_before_sunrise_at = now_utc.isoformat()
    reached_sunrise = False
    for entry in hourly:
        net_wh = (entry["expected_load_w"] - entry["expected_pv_w"]) * entry["overlap_hours"]
        net_wh_after_losses = net_wh / ROUND_TRIP_EFFICIENCY if net_wh > 0 else net_wh
        running_soc -= (net_wh_after_losses / battery_capacity_wh) * 100.0
        entry["projected_soc"] = round(running_soc, 1)
        if transition_at is None and running_soc < effective_buffer_soc:
            transition_at = entry["hour_start"]
        entry_end = datetime.fromisoformat(entry["hour_start"]) + timedelta(hours=1)
        if not reached_sunrise:
            if entry["projected_soc"] < min_soc_before_sunrise:
                min_soc_before_sunrise = entry["projected_soc"]
                min_soc_before_sunrise_at = entry["hour_start"]
            if entry_end >= next_sunrise_dt:
                reached_sunrise = True
        if projected_soc_at_sunrise is None and entry_end >= next_sunrise_dt:
            projected_soc_at_sunrise = entry["projected_soc"]

    if projected_soc_at_sunrise is None:
        projected_soc_at_sunrise = round(running_soc, 1) if hourly else current_soc

    return hourly, transition_at, min_soc_before_sunrise, min_soc_before_sunrise_at, projected_soc_at_sunrise


def decide(current_soc, now_utc, next_sunrise_dt, load_table, forecast, pv_capacity_w, data_sufficient,
           battery_capacity_wh=None, graph_window_end=None, pv_generation_table=None, vrm_forecast=None,
           pv_bias_correction_table=None):
    """
    Returns the predictive model's recommendation as a plain dict. No I/O, no
    side effects, so this is directly unit-testable against fixed inputs.

    `data_sufficient` comes from find_recent_days_records finding something
    within its lookback window. When it's False (first run, or a
    genuine gap in the rolling-day logs), the decision zone stays
    conservative and recommends GRID rather than trusting a projection built
    from an effectively empty load table. The safe and buffer zones'
    *recommendation* never depends on the projection either way - but
    hourly_projection/projected_soc_at_next_sunrise are still populated
    for them whenever data_sufficient (see compute_hourly_projection),
    since analytics callers (economics, the dashboard chart) need a real
    forecast regardless of which zone the current SOC happens to be in
    right now.

    Every return includes buffer_soc/safe_zone_soc explicitly (not just
    interpolated into the reasoning string) so a historical prediction in
    predictions-*.jsonl stays self-describing even after these get retuned
    later - the same reasoning that made log-*.jsonl carry the reactive
    machine's own socOn/socOff on every record, rather than assuming
    whatever's configured today always matches what was in effect then.
    buffer_soc is no longer a fixed constant - see the dynamic margin
    computed just below - so this matters even more than it used to: the
    effective buffer this specific call used is only ever knowable by
    reading it back out of that call's own result.

    Two separate reasoning strings, not one serving both jobs: `reasoning`
    is the technical record (exact percentages, timestamps) meant for
    predictions-*.jsonl and anyone debugging a specific call later.
    `plain_reasoning` is the same underlying fact in plain language for a
    person reading the dashboard - specifically naming the actual tradeoff
    (saving money vs. protecting readiness) rather than a buffer percentage,
    since that tradeoff is the thing a person actually wants to know.

    graph_window_end is a per-call concern, not a deployment setting
    (defaults to now_utc + DEFAULT_GRAPH_WINDOW_HOURS if not given) - a
    future UI/analytics endpoint can request a wider window (up to the end
    of the current month, say) or a narrower one, and since now_utc itself
    is just a parameter here (never read live), the same call already
    supports a window entirely in the past, given reconstructed historical
    load_table/forecast/pv_generation_table/pv_capacity_w for that period.
    pv_generation_table (see build_pv_generation_table_from_records) is the
    empirical fallback project_discharge uses once graph_window_end reaches
    past the real weather forecast's own horizon.

    Deliberately a single lookahead to next_sunrise_dt, not a multi-cycle
    cascade: this single-stage projection, walking hour-by-hour with real
    load/PV data all the way to the actual next sunrise (not stopping at
    any intermediate threshold crossing), already correctly resolves cases
    that look superficially like they'd need a second stage - e.g. a dip
    that only crosses the buffer near sunset still gets the full remaining
    overnight energy need integrated into min_soc_before_sunrise, so it's
    already caught here, at the moment it's first computed, not deferred to
    whenever the crossing would actually happen. A materially longer-
    horizon (multi-day) concern was also considered and set aside: once
    next_sunrise_dt itself rolls forward past a given day, that day's own
    forecast enters this exact same near-term window and gets caught here
    anyway - no separate bookkeeping needed to "graduate" a distant finding
    into an acted-on one.
    """
    # Dynamic buffer margin - see BUFFER_MARGIN_RATE_PCT_PER_HOUR/
    # MAX_BUFFER_MARGIN_SOC above for the reasoning. If next_sunrise_dt is
    # unavailable (all three sunrise tiers failed - see
    # resolve_next_sunrise), that's itself a "know less than usual"
    # situation, so this defaults to the full margin rather than none -
    # coincidentally the same 20+10=30 the old fixed BUFFER_SOC always was.
    if next_sunrise_dt is not None:
        hours_until_sunrise = max(0.0, (next_sunrise_dt - now_utc).total_seconds() / 3600.0)
        buffer_margin_soc = min(MAX_BUFFER_MARGIN_SOC, BUFFER_MARGIN_RATE_PCT_PER_HOUR * hours_until_sunrise)
    else:
        hours_until_sunrise = None
        buffer_margin_soc = MAX_BUFFER_MARGIN_SOC
    effective_buffer_soc = HARD_FLOOR_SOC + buffer_margin_soc

    # Computed unconditionally (data/next_sunrise permitting), regardless
    # of which zone the decision below actually falls into - see
    # compute_hourly_projection's own docstring for why. min_soc_before_sunrise
    # defaults to current_soc (not the buffer) so the decision zone's own
    # ">= effective_buffer_soc" check below still behaves correctly should
    # it ever run without a real projection (next_sunrise_dt unavailable).
    hourly = None
    transition_at = None
    projected_soc = None
    min_soc_before_sunrise = current_soc
    min_soc_before_sunrise_at = now_utc.isoformat()
    if data_sufficient and next_sunrise_dt is not None:
        (hourly, transition_at, min_soc_before_sunrise, min_soc_before_sunrise_at,
         projected_soc) = compute_hourly_projection(
            current_soc, now_utc, next_sunrise_dt, load_table, forecast, pv_capacity_w,
            battery_capacity_wh, effective_buffer_soc, graph_window_end,
            pv_generation_table, vrm_forecast, pv_bias_correction_table,
        )

    if current_soc > SAFE_ZONE_SOC:
        return {
            "zone": "safe",
            "recommendation": "AUTO",
            "projected_soc_at_next_sunrise": projected_soc,
            "hourly_projection": hourly,
            "projected_transition_at": transition_at,
            "data_sufficient": data_sufficient,
            "buffer_soc": round(effective_buffer_soc, 1),
            "buffer_margin_soc": round(buffer_margin_soc, 1),
            "hours_until_sunrise": round(hours_until_sunrise, 2) if hours_until_sunrise is not None else None,
            "safe_zone_soc": SAFE_ZONE_SOC,
            "reasoning": (
                f"SOC {current_soc:.1f}% is above the {SAFE_ZONE_SOC:.0f}% safe "
                f"zone. No projection needed."
            ),
            "plain_reasoning": "Battery is comfortably charged, so we're saving by staying off-grid.",
        }

    if current_soc < effective_buffer_soc:
        return {
            "zone": "buffer",
            "recommendation": "GRID",
            "projected_soc_at_next_sunrise": projected_soc,
            "hourly_projection": hourly,
            "projected_transition_at": transition_at,
            "data_sufficient": data_sufficient,
            "buffer_soc": round(effective_buffer_soc, 1),
            "buffer_margin_soc": round(buffer_margin_soc, 1),
            "hours_until_sunrise": round(hours_until_sunrise, 2) if hours_until_sunrise is not None else None,
            "safe_zone_soc": SAFE_ZONE_SOC,
            "reasoning": (
                f"SOC {current_soc:.1f}% is already below the dynamic buffer "
                f"({effective_buffer_soc:.1f}% = {HARD_FLOOR_SOC:.0f}% floor + "
                f"{buffer_margin_soc:.1f}% margin). Recommend GRID."
            ),
            "plain_reasoning": (
                "Battery charge is already low, so we're prioritizing readiness "
                "for the night ahead by drawing from the grid instead of the battery."
            ),
        }

    if not data_sufficient:
        # hourly/projected_soc/transition_at are guaranteed None here (the
        # guard above never runs compute_hourly_projection when
        # data_sufficient is False), kept as the named variables rather
        # than re-hardcoded None for consistency with the other zones.
        return {
            "zone": "bootstrap",
            "recommendation": "GRID",
            "projected_soc_at_next_sunrise": projected_soc,
            "hourly_projection": hourly,
            "projected_transition_at": transition_at,
            "data_sufficient": False,
            "buffer_soc": round(effective_buffer_soc, 1),
            "buffer_margin_soc": round(buffer_margin_soc, 1),
            "hours_until_sunrise": round(hours_until_sunrise, 2) if hours_until_sunrise is not None else None,
            "safe_zone_soc": SAFE_ZONE_SOC,
            "reasoning": (
                "No usable telemetry from the last few days yet. "
                "Recommending GRID conservatively until at least one full "
                "day of real data exists to project from."
            ),
            "plain_reasoning": (
                "We don't have enough history yet to trust a solar forecast, "
                "so we're prioritizing readiness by staying on the grid for now."
            ),
        }

    # hourly/transition_at/min_soc_before_sunrise/projected_soc were
    # already computed above (unconditionally, before zone branching) -
    # the decision zone is only reached when data_sufficient and
    # next_sunrise_dt were both available, so these are guaranteed real
    # here, not the None/current_soc defaults.

    # The buffer comparison alone ("is the number at sunrise above the
    # buffer") answers *whether* it's safe but not *why* - the actual
    # narrative a person cares about is the shape of the curve: SOC keeps
    # dropping until solar recovery begins (the trough), then climbs until
    # charging tapers off again before the next night (the peak) - that
    # peak is what's actually carried into tonight's discharge. Only used
    # when a genuine recovery is visible in this window (peak strictly
    # above trough) - a short graph_window_end can cut off before solar
    # comes back, in which case there's nothing real to narrate yet.
    trough, peak = find_soc_trough_and_peak(hourly)
    has_recovery_narrative = (
        trough is not None and peak is not None and peak["projected_soc"] > trough["projected_soc"]
    )
    if has_recovery_narrative:
        recovery_clause = (
            f" Solar will sustain load and start charging at "
            f"{trough['projected_soc']:.1f}%, and charging will stop around "
            f"{peak['hour_start']}, keeping {peak['projected_soc']:.1f}% for "
            f"the night."
        )
    else:
        recovery_clause = ""

    # The actual safety criterion is "does the projection ever dip below
    # the buffer before sunrise" (min_soc_before_sunrise), not "is the
    # value at sunrise itself above it" (projected_soc) - see the comment
    # on min_soc_before_sunrise above for why these can genuinely differ.
    # projected_soc (the endpoint) is still reported and still drives the
    # reasoning's headline number, since "what will SOC be by morning" is
    # still the question a person actually asks - min_soc_before_sunrise
    # is what decides whether that question's answer can be trusted as
    # this project's recommendation.
    if min_soc_before_sunrise >= effective_buffer_soc:
        return {
            "zone": "decision",
            "recommendation": "AUTO",
            "projected_soc_at_next_sunrise": projected_soc,
            "hourly_projection": hourly,
            "projected_transition_at": transition_at,
            "data_sufficient": True,
            "buffer_soc": round(effective_buffer_soc, 1),
            "buffer_margin_soc": round(buffer_margin_soc, 1),
            "hours_until_sunrise": round(hours_until_sunrise, 2) if hours_until_sunrise is not None else None,
            "safe_zone_soc": SAFE_ZONE_SOC,
            "reasoning": (
                f"Projected SOC at next sunrise ({next_sunrise_dt.isoformat()}) is "
                f"{projected_soc:.1f}%, above the {effective_buffer_soc:.1f}% "
                f"buffer.{recovery_clause}"
            ),
            "plain_reasoning": (
                "Solar and battery are on track to comfortably last until "
                "sunrise" + (", with a dip along the way that recharges again"
                             if has_recovery_narrative else "") +
                ", so we're saving by staying off-grid."
            ),
        }

    if projected_soc >= effective_buffer_soc:
        # Recovers by sunrise, but dips below the buffer at some point
        # first - real load exceeding real PV output even during daylight
        # hours, not just an overnight gap. Recommending GRID now holds
        # the remaining charge instead of spending it through that dip and
        # trusting a recovery that would otherwise depend on load easing
        # off or the sun climbing higher first - proactive, rather than
        # waiting for the reactive state machine's own hard floor to have
        # to intervene partway through the day instead.
        reasoning = (
            f"Projected SOC recovers to {projected_soc:.1f}% by next sunrise, "
            f"but is expected to dip to {min_soc_before_sunrise:.1f}% around "
            f"{min_soc_before_sunrise_at} first, below the "
            f"{effective_buffer_soc:.1f}% buffer. Recommending GRID now to "
            f"hold that margin rather than risk the dip."
        )
        plain_reasoning = (
            "Battery would dip too low overnight even though it's expected to "
            "recover by morning, so we're prioritizing readiness by drawing "
            "from the grid now instead of risking that dip."
        )
    else:
        reasoning = (
            f"Projected SOC at next sunrise ({next_sunrise_dt.isoformat()}) is "
            f"{projected_soc:.1f}%, below the {effective_buffer_soc:.1f}% "
            f"buffer. Recommending GRID now to preserve margin.{recovery_clause}"
        )
        plain_reasoning = (
            "Solar isn't expected to fully recharge the battery before "
            "tomorrow's sunrise, so we're prioritizing readiness by drawing "
            "from the grid to protect tonight's charge."
        )

    return {
        "zone": "decision",
        "recommendation": "GRID",
        "projected_soc_at_next_sunrise": projected_soc,
        "hourly_projection": hourly,
        "projected_transition_at": transition_at,
        "data_sufficient": True,
        "buffer_soc": round(effective_buffer_soc, 1),
        "buffer_margin_soc": round(buffer_margin_soc, 1),
        "hours_until_sunrise": round(hours_until_sunrise, 2) if hours_until_sunrise is not None else None,
        "safe_zone_soc": SAFE_ZONE_SOC,
        "reasoning": reasoning,
        "plain_reasoning": plain_reasoning,
    }


# TODO: telemetry-*.jsonl, predictions-*.jsonl, and day_data-*.jsonl under
# data/trends/ are kept indefinitely on purpose (the model's real learning
# data, not disposable runtime state, tracked in git). At some point this
# will genuinely be more history than needed. Suggested: review after about
# a month of real running and manually trim anything older than that,
# rather than building automatic retention now for a problem that doesn't
# exist yet.
