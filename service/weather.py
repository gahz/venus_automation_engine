import requests

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

def fetch_hourly_forecast(lat, lon, hours=48, timeout=15):
    """
    Fetches hourly cloud cover (%), shortwave solar radiation (W/m^2), and
    2m air temperature (deg C) from Open-Meteo. No API key needed. Returns a
    list of {"time": "YYYY-MM-DDTHH:MM", "cloudcover": float,
    "shortwave_radiation": float, "temperature_2m": float} in UTC, or None
    on any failure - callers must treat a missing forecast the same way
    they'd treat a missing config value (fall back gracefully), not as
    fatal. Temperature is fetched alongside radiation so predictive_model.py
    can apply temperature derating (see PV_TEMP_COEFFICIENT_PCT_PER_C
    there), not because temperature is used for anything else here.

    forecast_days=2 (today + tomorrow) is enough to always cover the window
    from now until the next sunrise, which is never more than ~24h away.
    Nothing here is cached to disk, this is called fresh every plan_loop
    cycle (every 10 minutes), and Open-Meteo's underlying model runs are
    themselves updated several times a day, so a live re-fetch each cycle
    already picks up any real change in conditions. There's no separate
    staleness problem to solve for the forecast the way there is for the
    rolling-day telemetry logs.
    """
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "cloudcover,shortwave_radiation,temperature_2m",
        "forecast_days": 2,
        "timezone": "UTC",
    }
    try:
        resp = requests.get(OPEN_METEO_URL, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return None

    hourly = data.get("hourly", {})
    times = hourly.get("time", [])
    cloud = hourly.get("cloudcover", [])
    radiation = hourly.get("shortwave_radiation", [])
    temperature = hourly.get("temperature_2m", [])
    if not times:
        return None

    out = []
    for i, t in enumerate(times[:hours]):
        out.append({
            "time": t,
            "cloudcover": cloud[i] if i < len(cloud) else None,
            "shortwave_radiation": radiation[i] if i < len(radiation) else None,
            "temperature_2m": temperature[i] if i < len(temperature) else None,
        })
    return out


def radiation_at_hour(forecast, dt_utc):
    """Finds the forecast entry matching dt_utc's UTC hour, or None if missing."""
    if not forecast:
        return None
    prefix = dt_utc.strftime("%Y-%m-%dT%H")
    for entry in forecast:
        if entry["time"].startswith(prefix):
            return entry.get("shortwave_radiation")
    return None


def temperature_at_hour(forecast, dt_utc):
    """Finds the forecast entry matching dt_utc's UTC hour, or None if missing."""
    if not forecast:
        return None
    prefix = dt_utc.strftime("%Y-%m-%dT%H")
    for entry in forecast:
        if entry["time"].startswith(prefix):
            return entry.get("temperature_2m")
    return None


def fetch_next_sunrise_utc(lat, lon, timeout=15):
    """
    Open-Meteo's own daily sunrise field. Used as the last tier of the
    sunrise fallback chain in predictive_model.resolve_next_sunrise: prefer
    VRM's own forecast, then an empirically observed value from recent
    logs, fall back to this last. Returns a UTC datetime or None on any
    failure.
    """
    from datetime import datetime, timezone

    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "sunrise",
        "timezone": "UTC",
        "forecast_days": 2,
    }
    try:
        resp = requests.get(OPEN_METEO_URL, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        times = data["daily"]["sunrise"]
        now = datetime.now(timezone.utc)
        for t in times:
            dt = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
            if dt > now:
                return dt
    except Exception:
        return None
    return None


def fetch_next_sunset_utc(lat, lon, timeout=15):
    """
    Open-Meteo's own daily sunset field - the dusk mirror of
    fetch_next_sunrise_utc, used as the fallback tier in
    predictive_model.resolve_next_sunset. Returns a UTC datetime or None
    on any failure.
    """
    from datetime import datetime, timezone

    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "sunset",
        "timezone": "UTC",
        "forecast_days": 2,
    }
    try:
        resp = requests.get(OPEN_METEO_URL, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        times = data["daily"]["sunset"]
        now = datetime.now(timezone.utc)
        for t in times:
            dt = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
            if dt > now:
                return dt
    except Exception:
        return None
    return None
