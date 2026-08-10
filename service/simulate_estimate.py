#!/usr/bin/env python3
"""
Recomputes day_data and a plan from real telemetry, right now, without
waiting for day_data_loop/plan_loop's own cadence (30 min / 10 min) - and
optionally with an SOC override, since decide() only actually projects
anything while SOC is between the dynamic buffer (AUTOMATION_HARD_FLOOR_SOC
+ a margin that scales with hours-until-sunrise, see predictive_model.py)
and AUTOMATION_SAFE_ZONE_SOC. Also prints why data_sufficient is what it is,
rather than just the final answer, since "pv_capacity_w: null" alone
doesn't say whether that's because there's no telemetry yet, no pv_power_w
readings in it, or something else.

Usage (run from service/, with .env sourced same as run.sh does):
    python3 simulate_estimate.py            # uses the real current SOC
    python3 simulate_estimate.py --soc 50   # overrides SOC to see a
                                             # projection even if the real
                                             # SOC is currently outside the
                                             # decision zone
"""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone

import predictive_model
import storage
import vrm
import weather
import constants


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--soc", type=float, default=None, help="Override current SOC (%%). Default: latest real telemetry.")
    args = parser.parse_args()

    today = datetime.now(timezone.utc).date()
    recent_days = predictive_model.find_recent_days_records(storage, today)

    print("=== rolling window ===")
    print(f"  days with telemetry found: {len(recent_days)} (of up to {predictive_model.ROLLING_WINDOW_DAYS + 1} checked, today included)")
    for records, date in recent_days:
        print(f"    {date.isoformat()}: {len(records)} records")

    empirical_pv_capacity_w = predictive_model.derive_empirical_pv_capacity_w(recent_days) if recent_days else None
    empirical_battery_capacity_wh = predictive_model.derive_empirical_battery_capacity_wh(recent_days) if recent_days else None
    data_sufficient = bool(recent_days) and empirical_pv_capacity_w is not None and empirical_battery_capacity_wh is not None

    print()
    print("=== derived values (recomputed fresh, not read from day_data.json) ===")
    print(f"  pv_capacity_w: {empirical_pv_capacity_w}")
    print(f"  battery_capacity_wh: {empirical_battery_capacity_wh}")
    print(f"  data_sufficient: {data_sufficient}")
    if recent_days and empirical_pv_capacity_w is None:
        print("  -> no day in the window has a pv_power_w reading at all (check the telemetry payload actually includes it)")
    if recent_days and empirical_battery_capacity_wh is None:
        print("  -> no record in the window has both battery_capacity_ah and soc together")

    load_table = {}
    empirical_sunrise = None
    if recent_days:
        same_category_days = predictive_model.filter_days_by_weekday_category(recent_days, today)
        load_table_records = [rec for records, _ in same_category_days for rec in records]
        load_table = predictive_model.build_load_table_from_records(load_table_records)
        empirical_sunrise = predictive_model.derive_empirical_sunrise_time_of_day_from_days(recent_days)
        print(f"  load_table hours present: {sorted(load_table.keys(), key=int)}")
        print(f"  load_table category: {'weekend' if predictive_model.is_weekend(today) else 'weekday'} ({len(same_category_days)} matching days)")
        print(f"  empirical_sunrise_time_of_day: {empirical_sunrise}")

    latest = storage.read_json(constants.LATEST_TELEMETRY_FILE)
    latest_payload = latest.get("payload", {}) if latest else {}
    soc = args.soc if args.soc is not None else latest_payload.get("soc")
    if soc is None:
        print("\nNo SOC available (no latest_telemetry.json and no --soc given) - pass --soc to test anyway.")
        return

    lat = float(os.environ["AUTOMATION_LAT"])
    lon = float(os.environ["AUTOMATION_LON"])
    now = datetime.now(timezone.utc)

    vrm_token = os.environ.get("AUTOMATION_VRM_ACCESS_TOKEN")
    vrm_site_id = os.environ.get("AUTOMATION_VRM_SITE_ID")
    use_local_model = os.environ.get("AUTOMATION_USE_LOCAL_MODEL", "false").strip().lower() in ("1", "true", "yes")
    vrm_forecast = None
    if not use_local_model:
        vrm_forecast = vrm.fetch_forecast(vrm_token, vrm_site_id, now, now + timedelta(days=7))
    vrm_sunrise_dt = vrm.derive_next_sunrise(
        vrm_forecast, now, predictive_model.MEANINGFUL_PV_THRESHOLD_W,
    ) if vrm_forecast else None
    print(f"  vrm_forecast_available: {vrm_forecast is not None} (use_local_model={use_local_model})")

    next_sunrise, sunrise_source = predictive_model.resolve_next_sunrise(
        now,
        vrm_sunrise_dt,
        tuple(empirical_sunrise) if empirical_sunrise else None,
        lambda: weather.fetch_next_sunrise_utc(lat, lon),
    )
    forecast = weather.fetch_hourly_forecast(lat, lon)

    plan = predictive_model.decide(
        soc, now, next_sunrise, load_table, forecast,
        empirical_pv_capacity_w, data_sufficient, empirical_battery_capacity_wh,
        vrm_forecast=vrm_forecast,
    )
    plan["soc_at_computation"] = soc
    plan["next_sunrise_utc"] = next_sunrise.isoformat() if next_sunrise else None
    plan["next_sunrise_source"] = sunrise_source
    plan["weather_forecast_available"] = forecast is not None
    plan["vrm_forecast_available"] = vrm_forecast is not None

    print()
    print(f"=== decide(soc={soc}{' [overridden]' if args.soc is not None else ' [real, from latest_telemetry.json]'}) ===")
    print(json.dumps(plan, indent=2, default=str))


if __name__ == "__main__":
    main()
