from datetime import datetime, timezone

import requests

VRM_API_BASE = "https://vrmapi.victronenergy.com/v2"

# Attribute codes as confirmed against this installation's own real response
# (2026-07-24) - community examples mention a separate raw-irradiance
# attribute (vrm_solar_irradiance_fc), but this account's /stats?type=forecast
# response never includes it regardless of how it's requested (tried with
# and without an explicit attributeCodes param) - only these two ever came
# back with real data, alongside a handful of heat-pump/EV-charger variants
# that are always `false` here (no such devices on this installation).
#   solar_yield_forecast - this installation's own ML-mapped Wh production
#                          forecast (Solcast irradiance + a model trained on
#                          this site's real historical output) - the
#                          preferred PV number below, since it already
#                          captures whatever this site's own panels/
#                          orientation/shading actually do, unlike the
#                          clear-sky-plus-derating approximation the
#                          Open-Meteo fallback path has to compute itself.
#                          There's no separate "cloudy or sunny" signal to
#                          read - this number itself is the answer: low
#                          during a daylight hour means cloudy, high means
#                          sunny, same as reading pv_power_w off real
#                          telemetry.
#   vrm_consumption_fc   - load forecast. Some community reports describe
#                          this as capped at 48h via the API even though the
#                          portal shows a week - not reproduced here: a real
#                          7-day request returned a full week of entries for
#                          both attributes on this account.
ATTR_SOLAR_YIELD = "solar_yield_forecast"
ATTR_CONSUMPTION = "vrm_consumption_fc"


def is_configured(access_token, site_id):
    return bool(access_token and site_id)


def fetch_forecast(access_token, site_id, start_utc, end_utc, timeout=15):
    """
    Fetches VRM's own forecast (Solcast-sourced solar yield, plus
    consumption forecast) for this installation. Returns a list of
    {"time": "YYYY-MM-DDTHH:MM", "solar_yield_w": float|None,
    "consumption_w": float|None} in UTC, sorted by time, or None if not
    configured (missing token/site id) or on any failure - same "missing
    means fall back" contract weather.py already uses for Open-Meteo.

    interval=hours means each bucket is exactly one hour wide, so the
    "yield"/"consumption" values (nominally an energy total over the
    bucket) are numerically equal to an average-W figure for that hour -
    no unit conversion needed as long as this stays hourly. Bucket
    boundaries themselves aren't calendar-hour-aligned (confirmed: they
    land at e.g. :31:55 past the hour, not :00:00) but that's harmless here
    - _at_hour below matches by hour prefix only, and there's exactly one
    bucket per calendar hour either way.

    VRM's own timestamps are Unix milliseconds, not seconds (confirmed
    against this installation's real response - a naive
    datetime.fromtimestamp(ts, ...) on the raw value lands in the year
    58530, not 2026).
    """
    if not is_configured(access_token, site_id):
        return None

    params = {
        "type": "forecast",
        "interval": "hours",
        "start": int(start_utc.timestamp()),
        "end": int(end_utc.timestamp()),
    }
    headers = {"X-Authorization": f"Token {access_token}"}
    try:
        resp = requests.get(
            f"{VRM_API_BASE}/installations/{site_id}/stats",
            params=params, headers=headers, timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return None

    records = data.get("records")
    if not records:
        return None

    by_time = {}

    def _merge(attr_key, out_key):
        for ts_ms, value in records.get(attr_key, []) or []:
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            time_key = dt.strftime("%Y-%m-%dT%H:%M")
            entry = by_time.setdefault(time_key, {
                "time": time_key, "solar_yield_w": None, "consumption_w": None,
            })
            entry[out_key] = value

    _merge(ATTR_SOLAR_YIELD, "solar_yield_w")
    _merge(ATTR_CONSUMPTION, "consumption_w")

    if not by_time:
        return None
    return [by_time[key] for key in sorted(by_time.keys())]


def _at_hour(forecast, dt_utc, field):
    if not forecast:
        return None
    prefix = dt_utc.strftime("%Y-%m-%dT%H")
    for entry in forecast:
        if entry["time"].startswith(prefix):
            return entry.get(field)
    return None


def solar_yield_w_at_hour(forecast, dt_utc):
    return _at_hour(forecast, dt_utc, "solar_yield_w")


def consumption_w_at_hour(forecast, dt_utc):
    return _at_hour(forecast, dt_utc, "consumption_w")


def derive_next_sunrise(forecast, now_utc, min_yield_w=0.0):
    """
    First genuine rising edge (previous forecast hour at/below min_yield_w
    or missing, current hour above it) in VRM's own forecasted solar yield,
    strictly after now_utc. Mirrors the rising-edge requirement in
    predictive_model.derive_empirical_sunrise_time_of_day: if it's currently
    daytime, the very first forecast entries already show nonzero yield,
    and that's not a sunrise, so a genuine transition is required rather
    than trusting the earliest nonzero entry.

    min_yield_w matters in practice, not just in theory: confirmed against
    real forecast data (2026-07-24) that a bare >0 threshold catches first
    light, not a meaningful recovery point - that day's forecast showed
    5.16W at the first nonzero hour, then 80W, 229W, 400W the following
    hours. Callers should pass predictive_model.MEANINGFUL_PV_THRESHOLD_W
    here so this and the empirical tier use the same real-power bar for
    what counts as "sunrise", rather than this one staying at the
    first-photon definition while the empirical one requires real power.

    Unlike the empirical tier (a recurring "same time of day" pattern
    reapplied to today), this returns an absolute datetime directly - VRM's
    forecast is a genuine per-day prediction, not an inferred recurring
    pattern, so there's nothing to reapply.

    Returns a UTC datetime, or None if the forecast doesn't contain a
    rising edge (doesn't reach far enough ahead, or every hour never
    crosses min_yield_w).
    """
    if not forecast:
        return None
    previous_above = None
    for entry in forecast:
        try:
            dt = datetime.strptime(entry["time"], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        except (KeyError, ValueError):
            continue
        yield_w = entry.get("solar_yield_w")
        is_above = yield_w is not None and yield_w > min_yield_w
        if dt > now_utc and is_above and previous_above is False:
            return dt
        previous_above = is_above
    return None


def derive_next_sunset(forecast, now_utc, min_yield_w=0.0):
    """
    First genuine falling edge (previous forecast hour above min_yield_w,
    current hour at/below it) in VRM's own forecasted solar yield, strictly
    after now_utc - the dusk/sunset mirror of derive_next_sunrise above.
    Used for the dashboard's "sunny hours remaining" figure once the sun's
    already up (see resolve_next_sunset in predictive_model.py) - knowing
    only "hours until next sunrise" is uninteresting once that's already
    happened and just jumps forward to tomorrow's.

    Returns a UTC datetime, or None if the forecast doesn't contain a
    falling edge.
    """
    if not forecast:
        return None
    previous_above = None
    for entry in forecast:
        try:
            dt = datetime.strptime(entry["time"], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        except (KeyError, ValueError):
            continue
        yield_w = entry.get("solar_yield_w")
        is_above = yield_w is not None and yield_w > min_yield_w
        if dt > now_utc and not is_above and previous_above is True:
            return dt
        previous_above = is_above
    return None
