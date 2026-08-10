#!/usr/bin/env python3
"""
Stress-tests decide() against a degraded version of the actual real weather
this installation has recorded, rather than a synthetic worst-case guess -
answers "how bad does it actually have to get before readiness needs to
override savings, and how often would the recommendation flip along the
way." Built to settle a concrete question: an earlier synthetic test (near-
zero radiation for several days straight) made GRID look necessary almost
immediately, which didn't match this system's own real, lived experience
of surviving multi-day cloudy stretches on solar/battery alone. Re-running
against a proportionally-scaled-down version of what the weather actually
was here removes that guesswork.

Two things this deliberately gets right that a naive trajectory simulation
would not:
  1. The mode-aware SOC step: once the recommendation is GRID, the battery
     stops discharging to serve load (grid does that) and the SmartSolar
     MPPT keeps charging it with 100% of available PV, independent of the
     Multiplus mode - a real hardware fact, not a modeling shortcut. A
     simulation that keeps draining the battery through a GRID
     recommendation understates how fast it actually recovers.
  2. Recommendation *changes*, not "how many estimations ran" - flips are
     counted only when the answer actually differs from the previous
     estimation, which is the real relay-chatter signal, not plan_loop's
     own fixed polling cadence.

Usage (run from service/, with .env sourced same as run.sh does):
    python3 simulate_weather_severity.py
    python3 simulate_weather_severity.py --days 5 --start-soc 60
    python3 simulate_weather_severity.py --factors 1.0,0.7,0.5,0.3,0.1
"""
import argparse
import copy
from datetime import date, datetime, timedelta, timezone

import predictive_model
import storage
import constants


def build_real_forecast_sequence(days):
    """
    Concatenates each of the given real calendar days' own earliest logged
    forecast (predawn, so it's what was actually knowable in advance, not
    contaminated by that day's own production - same reasoning
    build_pv_bias_correction_table uses), restricted to just that day's own
    hours. This is a genuine multi-day weather sequence built entirely from
    what was actually forecast for each real day, not one forecast
    artificially extended or a synthetic assumption.
    """
    sequence = []
    for d in days:
        if not storage.daily_log_exists(constants.FORECAST_PREFIX, d):
            continue
        entries = list(storage.read_daily_jsonl(constants.FORECAST_PREFIX, d))
        if not entries:
            continue
        earliest = min(entries, key=lambda e: e.get("received_at", ""))
        day_str = d.isoformat()
        sequence.extend(e for e in earliest["forecast"] if e["time"].startswith(day_str))
    return sequence


def scale_radiation(forecast, factor):
    scaled = copy.deepcopy(forecast)
    for entry in scaled:
        if entry.get("shortwave_radiation") is not None:
            entry["shortwave_radiation"] *= factor
    return scaled


def run_mode_aware_trajectory(load_table, pv_capacity_w, battery_capacity_wh, forecast,
                               start, hours, start_soc, sunrise_local_hour_utc, verbose):
    soc = start_soc
    last_reco = None
    flips = 0
    grid_hours = 0
    min_soc_seen = soc
    for i in range(hours):
        now = start + timedelta(hours=i)
        today_sunrise = now.replace(hour=sunrise_local_hour_utc, minute=0, second=0, microsecond=0)
        next_sunrise = today_sunrise if today_sunrise > now else today_sunrise + timedelta(days=1)
        result = predictive_model.decide(
            current_soc=soc, now_utc=now, next_sunrise_dt=next_sunrise,
            load_table=load_table, forecast=forecast, pv_capacity_w=pv_capacity_w,
            data_sufficient=True, battery_capacity_wh=battery_capacity_wh,
            pv_generation_table=None, pv_bias_correction_table=None,
        )
        reco = result["recommendation"]
        if reco != last_reco and last_reco is not None:
            flips += 1
            if verbose:
                print(f"    t+{i:>3}h {now.strftime('%m-%d %H:%M')} soc={soc:6.2f}% -> {reco}")
        if reco == "GRID":
            grid_hours += 1
        last_reco = reco

        entry = result["hourly_projection"][0] if result.get("hourly_projection") else None
        if entry:
            pv_w, load_w = entry["expected_pv_w"], entry["expected_load_w"]
            if reco == "GRID":
                net_wh = -pv_w  # 100% of PV charges the battery; load is on grid, not the battery.
            else:
                net_wh = load_w - pv_w
                if net_wh > 0:
                    net_wh /= predictive_model.ROUND_TRIP_EFFICIENCY
            soc = soc - (net_wh / battery_capacity_wh) * 100.0
        min_soc_seen = min(min_soc_seen, soc)
    return {
        "final_soc": soc, "min_soc_seen": min_soc_seen,
        "flips": flips, "grid_hours": grid_hours, "hours": hours,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=3, help="How many of the most recent real days to use (default 3).")
    parser.add_argument("--start-soc", type=float, default=70.0, help="Starting SOC%% for the sweep (default 70).")
    parser.add_argument("--factors", type=str, default="1.0,0.8,0.6,0.4,0.25,0.15,0.08",
                         help="Comma-separated radiation-scaling factors relative to the real recorded values.")
    parser.add_argument("--sunrise-hour-utc", type=int, default=12,
                         help="Approximate local sunrise hour, expressed in UTC (default 12 = ~6am for a UTC-6 site).")
    parser.add_argument("--quiet", action="store_true", help="Only print the summary table, not each flip.")
    args = parser.parse_args()

    today = datetime.now(timezone.utc).date()
    requested_days = [today - timedelta(days=n) for n in range(args.days, 0, -1)]
    # Only days with an actual forecast log, and in that same order - the
    # simulation clock below is anchored to whichever days this sequence
    # actually covers, not to what was requested, since anchoring to a
    # requested-but-missing day would silently misalign every subsequent
    # hour against the real forecast entries (radiation scaling would then
    # have no effect at all, since nothing would ever match by date+hour).
    days = [d for d in requested_days if storage.daily_log_exists(constants.FORECAST_PREFIX, d)]
    skipped = [d for d in requested_days if d not in days]
    if skipped:
        print(f"Note: no forecast-*.jsonl for {', '.join(d.isoformat() for d in skipped)} - skipped.")
    real_forecast = build_real_forecast_sequence(days)
    if not real_forecast:
        print(f"No forecast-*.jsonl found for any of the last {args.days} day(s) - nothing to run.")
        return

    day_data = list(storage.read_daily_jsonl(constants.DAY_DATA_PREFIX, days[-1]))
    if not day_data:
        print(f"No day_data-*.jsonl found for {days[-1].isoformat()} - can't get a real load table/capacity.")
        return
    latest_day_data = day_data[-1]
    load_table = latest_day_data.get("load_table") or {}
    pv_capacity_w = latest_day_data.get("pv_capacity_w")
    battery_capacity_wh = latest_day_data.get("battery_capacity_wh")
    if not load_table or pv_capacity_w is None or battery_capacity_wh is None:
        print("day_data is missing load_table/pv_capacity_w/battery_capacity_wh - not enough to run.")
        return

    start = datetime.combine(days[0], datetime.min.time(), tzinfo=timezone.utc)
    hours = len(real_forecast)
    factors = [float(f) for f in args.factors.split(",")]

    print(f"Real forecast sequence: {days[0].isoformat()} to {days[-1].isoformat()} "
          f"({hours} hourly entries), pv_capacity_w={pv_capacity_w:.0f}, "
          f"battery_capacity_wh={battery_capacity_wh:.0f}")
    print(f"Starting SOC: {args.start_soc}%\n")

    for factor in factors:
        fc = scale_radiation(real_forecast, factor)
        label = f"{int(factor * 100)}% of real radiation"
        result = run_mode_aware_trajectory(
            load_table, pv_capacity_w, battery_capacity_wh, fc,
            start, hours, args.start_soc, args.sunrise_hour_utc, verbose=not args.quiet,
        )
        flips_per_day = result["flips"] / (result["hours"] / 24.0)
        print(f"  {label}: final_soc={result['final_soc']:6.2f}%  "
              f"min_soc_seen={result['min_soc_seen']:6.2f}%  flips={result['flips']}  "
              f"grid_hours={result['grid_hours']}/{result['hours']}  "
              f"(~{flips_per_day:.2f} flips/day)")


if __name__ == "__main__":
    main()
