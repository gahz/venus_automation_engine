import os
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import Flask, jsonify, request

import constants
import predictive_model
import storage
import tariff
import vrm
import weather

app = Flask(__name__)

# Location is not committed to source. Set AUTOMATION_LAT/AUTOMATION_LON in
# .env (see .env.example), sourced by run.sh before this starts. No sensible
# default exists for these, so the service refuses to start without them.
_lat_raw = os.environ.get("AUTOMATION_LAT")
_lon_raw = os.environ.get("AUTOMATION_LON")
if _lat_raw is None or _lon_raw is None:
    raise RuntimeError(
        "AUTOMATION_LAT / AUTOMATION_LON not set. Copy .env.example to .env, "
        "fill in real coordinates, and run via run.sh (which sources .env)."
    )
LAT = float(_lat_raw)
LON = float(_lon_raw)

PORT = int(os.environ.get("AUTOMATION_SERVER_PORT", "8790"))

# Display-only - every timestamp in this service's own data is UTC (storage,
# telemetry, predictions, all of it), and that never changes. This is purely
# for the dashboard (static/index.html) to render readable local time
# instead of raw UTC - it's not used anywhere in the decision math, and
# doesn't affect anything else this service computes or writes. -6 for this
# installation's site (no DST at this latitude, so a fixed offset is
# sufficient - not a full timezone-database dependency).
UTC_OFFSET_HOURS = float(os.environ.get("AUTOMATION_UTC_OFFSET_HOURS", "0"))

# How often the dashboard polls /estimate /history /economics client-side.
# Exposed through /estimate's own response (see compute_and_store_plan)
# rather than baked into static/index.html at build time - the dashboard
# has no build step at all (plain HTML/CSS/JS, loaded as-is), and this way
# changing it is just an env var + restart, no rebuild/redeploy of the
# static file required.
DASHBOARD_REFRESH_SECONDS = int(os.environ.get("AUTOMATION_DASHBOARD_REFRESH_SECONDS", "300"))

# VRM's own forecast (Solcast solar yield/irradiance + consumption), see
# vrm.py. Both optional - if either is unset, vrm.fetch_forecast returns
# None and everything falls through to the existing Open-Meteo/empirical
# path unchanged, same as any other missing-config case in this service.
# Get a token at VRM Portal > Preferences > Integrations > Access tokens;
# the site id is the number in the installation's own VRM portal URL.
VRM_ACCESS_TOKEN = os.environ.get("AUTOMATION_VRM_ACCESS_TOKEN")
VRM_SITE_ID = os.environ.get("AUTOMATION_VRM_SITE_ID")

# Manual override, independent of whether VRM credentials are configured -
# set true to skip VRM entirely and use the existing Open-Meteo/empirical
# model as the primary source, e.g. to A/B the two or if VRM's numbers ever
# turn out worse for this site. Missing/invalid credentials already fall
# back automatically on their own; this is for a deliberate, manual choice
# to ignore VRM even when it's reachable.
USE_LOCAL_MODEL = os.environ.get("AUTOMATION_USE_LOCAL_MODEL", "false").strip().lower() in ("1", "true", "yes")

# How far ahead to request VRM's forecast. solar_yield_forecast reportedly
# reaches about a week out (further than Open-Meteo's ~48h) - fetching that
# whole reach every cycle costs nothing extra (one API call either way) and
# means the empirical-sunrise-style rising-edge detection in
# vrm.derive_next_sunrise has enough runway to find tomorrow's sunrise even
# late in the evening.
VRM_FORECAST_HORIZON_DAYS = 7

# How far back /history looks for real telemetry - the "reality" side of
# the dashboard's reality+forecast charts. 2 hours: enough to see a recent
# trend without fetching/rendering a huge amount of raw telemetry.
HISTORY_HOURS_BACK = 3

# Day-data refresh cadence (load table + empirical sunrise, both derived from
# the same rolling-day telemetry log). Default to 30 min, matching the
# reactive state machine's COOLDOWN, since building it is just aggregating
# already-collected telemetry - not expected to be heavy. Move to hourly if
# it proves otherwise once measured.
DAY_DATA_REFRESH_SECONDS = 30 * 60

# Predictive-model refresh cadence: "the plan for the next 10 minutes."
PLAN_REFRESH_SECONDS = 10 * 60

# Used instead of the full PLAN_REFRESH_SECONDS whenever a cycle finds no
# telemetry yet (soc is None) - a real, observed startup gap: startup.sh
# clears LATEST_TELEMETRY_FILE on the way up, and the relay's first real
# POST can take anywhere from seconds to a couple of minutes to arrive.
# Without this, a cycle that ran moments too early would report "unknown"
# for up to the full 10 minutes even though real telemetry showed up
# shortly after.
PLAN_NO_TELEMETRY_RETRY_SECONDS = 30

# In-memory "latest snapshot" cache for the two high-frequency MikroTik
# ingest endpoints - WAN status pushed every ~2s, resource usage every ~5s
# (see mikrotik/prod/3000_monitoring_pipeline.md and 4000_router_snapshots.md).
# Each POST used to read the whole latest_*.json back, patch it, and
# rewrite it via a tempfile+rename, and every dashboard GET re-read that
# same file from disk - real, steady disk I/O for state that only ever
# needs to survive until the next push a few seconds later. Kept in memory
# instead; the durable daily JSONL log (read by max_today etc.) is
# unaffected. Lost on process restart, repopulated by the next router push.
_wan_state_lock = threading.Lock()
_wan_state = {"received_at": None, "payload": None, "history": []}

_resource_state_lock = threading.Lock()
_resource_state = {"received_at": None, "payload": None}


@app.after_request
def _no_cache_api_responses(response):
    """Mark dashboard-polled JSON endpoints as no-cache.

    /estimate, /history, /economics, /latest, /daily_totals, and the
    latest-* MikroTik endpoints feed dashboards that are
    polled/reloaded frequently and expected to always show current
    data - an intermediate cache (or a browser holding onto an old GET
    response) silently serving stale JSON here would be a real,
    confusing bug, not just an inconvenience. The dashboard's own HTML
    already gets the same treatment (see dashboard() below); POST
    endpoints and /health don't need it, so this only touches the read
    endpoints that actually get polled.
    """
    if request.path in (
        "/estimate",
        "/history",
        "/economics",
        "/latest",
        "/daily_totals",
        "/mikrotik_wan/latest",
        "/mikrotik_wan/outages",
        "/mikrotik_resource/latest",
        "/mikrotik_snapshot/latest",
    ):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.route("/")
def dashboard():
    """
    Visualization/Dashboard only - not consumed by Node-RED.

    Read-only status page (static/index.html) - fetches /estimate itself
    client-side and re-polls on AUTOMATION_DASHBOARD_REFRESH_SECONDS'
    cadence (no point polling faster than the data actually
    changes). No auth - insight/reasoning only, no device-write surface,
    same trust level as /estimate itself.

    Flask's default static-file caching would otherwise have browsers
    holding onto a stale copy of this actively-iterated-on page - explicit
    no-cache here means every load actually reflects whatever's on disk,
    not whatever the browser cached from an earlier version.
    """
    response = app.make_response(app.send_static_file("index.html"))
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


# Removed after testing
# @app.route("/dashboard_v2")
# def dashboard_v2():
#     """Plain-HTML, portable dashboard (static/dashboard_v2.html).

#     Uses the same JSON endpoints as the main dashboard but a much simpler
#     layout intended to behave well on tablets, small laptops, and even
#     text-based browsers.
#     """
#     response = app.make_response(app.send_static_file("dashboard_v2.html"))
#     response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
#     return response


@app.route("/energy")
def energy_dashboard():
    """Legacy energy dashboard view (static/energy.html)."""
    response = app.make_response(app.send_static_file("energy.html"))
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.route("/telemetry", methods=["POST"])
def receive_telemetry():
    """
    Node-RED integration - not consumed by the dashboard directly (the
    dashboard reads the telemetry this stores back out via /history).
    The real flow's "Phase 1" reads sensors and posts the raw reading
    here every cycle; this is the only path telemetry gets into the
    system at all.
    """
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    now = datetime.now(timezone.utc)
    record = {"received_at": now.isoformat(), "payload": payload}
    storage.append_daily_jsonl(constants.TELEMETRY_PREFIX, now, record)
    storage.write_json(constants.LATEST_TELEMETRY_FILE, record)
    return jsonify({"status": "ok"})


# Same daily-rotating log-YYYY-MM-DD.jsonl scheme every other trends file
# uses, just written under /tmp instead of data/trends/ - unlike
# telemetry/predictions/decision, nothing in this project ever reads this
# back (confirmed: no daily_log_exists/read_daily_jsonl call anywhere uses
# the "log" prefix), so there's no reason for it to be durable or
# git-tracked. Everything else about it - format, prefix, rotation -
# stays exactly the same as before; only the directory changed.
NODE_RED_LOG_DIR = "/tmp"


@app.route("/log", methods=["POST"])
def receive_log():
    """
    Node-RED integration - not consumed by the dashboard.

    Two unrelated sources share this one endpoint: (1) the state machine
    fork's own output 2 (device command) - bare numeric /Mode value, edge-
    triggered only, also fanned out to the real (currently disabled)
    victron-output-vebus /Mode node - and (2) the "Translate /estimate
    into policyOverride" function's own periodic output, firing on every
    /estimate poll with the full plan. /command (which used to receive
    (1) separately) was removed once /decision made it fully redundant
    (see this project's own README/plan doc) - both of its former sources
    were redirected here instead of being dropped.
    """
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    now = datetime.now(timezone.utc)
    record = {"received_at": now.isoformat(), "payload": payload}
    storage.append_daily_jsonl(constants.LOG_PREFIX, now, record, directory=NODE_RED_LOG_DIR)
    return jsonify({"status": "ok"})


@app.route("/decision", methods=["POST"])
def receive_decision():
    """
    Node-RED integration - not consumed by the dashboard.

    The state machine fork's own output 1 (decision record): edge-
    triggered on the exact same real transition as output 2 (/log, the
    real device node), but carrying the "why" - reason, real thresholds
    in effect, override state - rather than just the bare mode number.
    This is the durable record of an actual transition's own reasoning;
    nothing else in this project fires on every cycle anymore (see this
    project's own README/plan doc for why that was dropped).
    """
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    now = datetime.now(timezone.utc)
    record = {"received_at": now.isoformat(), "payload": payload}
    storage.append_daily_jsonl(constants.DECISION_PREFIX, now, record)
    return jsonify({"status": "ok"})


@app.route("/mikrotik_wan", methods=["GET", "POST"])
def receive_mikrotik_wan():
    """Ingests MikroTik WAN health snapshots.

    Router-side wan-monitor-pipeline sends a compact status for the four
    WANs (tigo/claro/clarolte/tigolte), either as JSON (POST) or as
    query parameters (GET). Each record is:

        {"received_at": <UTC ISO>, "payload": { ...status... }}

    Stored as a daily-rotating mikrotik_wan-YYYY-MM-DD.jsonl plus a
    latest_mikrotik_wan.json snapshot for dashboards.
    """
    now = datetime.now(timezone.utc)
    keys = ("tigo", "claro", "clarolte", "tigolte")
    if request.method == "POST":
        # Prefer JSON if present, but also accept form-encoded bodies
        if request.is_json:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({"error": "expected a JSON object"}), 400
        else:
            payload = {k: request.form.get(k) for k in keys}
    else:
        # GET: accept tigo/claro/clarolte/tigolte as query params
        payload = {k: request.args.get(k) for k in keys}

    normalized = {}
    for key in ("tigo", "claro", "clarolte", "tigolte"):
        raw = None
        if isinstance(payload, dict):
            raw = payload.get(key)
        value = "unknown"
        if raw is not None:
            s = str(raw).strip().lower()
            if s in ("up", "down"):
                value = s
        normalized[key] = value

    # Compact record for durable daily log.
    record = {"received_at": now.isoformat(), "payload": normalized}
    storage.append_daily_jsonl(constants.MIKROTIK_WAN_PREFIX, now, record)

    # Short in-memory history (last 4 snapshots) so /mikrotik_wan/latest can
    # cheaply compute failure levels - see _wan_state comment above.
    with _wan_state_lock:
        history = _wan_state["history"] + [record]
        if len(history) > 4:
            history = history[-4:]
        _wan_state["received_at"] = record["received_at"]
        _wan_state["payload"] = normalized
        _wan_state["history"] = history

    return jsonify({"status": "ok"})


@app.route("/mikrotik_wan/latest", methods=["GET"])
def get_mikrotik_wan_latest():
    """Latest MikroTik WAN status snapshot for dashboards.

    Returns 503 until at least one WAN status record has been ingested.

    Also augments the latest snapshot with a lightweight per-WAN
    ``failure_level`` based on the last few records (0-3 inclusive):

    * 0 - healthy or flapping back to UP
    * 1-3 - increasing confidence the WAN is truly down (more recent
      snapshots in a row reporting ``down``).
    """
    with _wan_state_lock:
        latest = dict(_wan_state)
        history = list(_wan_state["history"])

    if latest.get("payload") in (None, {}):
        return jsonify({"error": "no WAN status yet"}), 503

    keys = ("tigo", "claro", "clarolte", "tigolte")
    failure_level = {}
    for key in keys:
        states = []
        for entry in history[-4:]:
            payload = entry.get("payload") if isinstance(entry, dict) else None
            if not isinstance(payload, dict):
                continue
            raw = payload.get(key)
            if raw is None:
                continue
            states.append(str(raw).strip().lower())

        down_count = sum(1 for s in states if s == "down")
        # Clamp into the 0-3 range regardless of however many samples we
        # actually saw (early boot may have fewer than 4 records yet).
        failure_level[key] = min(max(down_count, 0), 3)

    latest["failure_level"] = failure_level
    return jsonify(latest)


@app.route("/wan_heartbeat", methods=["GET"])
def get_wan_heartbeat():
    """Lightweight WAN "heartbeat" health indicator for the dashboard.

    Reads the last hour of mikrotik_wan-YYYY-MM-DD.jsonl records and
    derives, for each WAN (tigo/claro/clarolte/tigolte), a simple 0-1
    health score:

      health = 1 - (down_samples / total_samples)

    where "down_samples" counts snapshots whose normalized state is
    "down" and "total_samples" counts all snapshots that reported any
    known state for that WAN. Missing data yields ``null``.

    The response also includes a fixed [now-6h, now+6h] window which the
    frontend uses as the visual viewport for the tiny heartbeat lines.
    """
    now = datetime.now(timezone.utc)
    one_hour_ago = now - timedelta(hours=1)

    keys = ("tigo", "claro", "clarolte", "tigolte")
    totals = {k: 0 for k in keys}
    downs = {k: 0 for k in keys}

    for record in storage.read_daily_jsonl(constants.MIKROTIK_WAN_PREFIX, now) or []:
        ts_str = record.get("received_at")
        if not isinstance(ts_str, str):
            continue
        try:
            ts = datetime.fromisoformat(ts_str)
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts < one_hour_ago:
            continue

        payload = record.get("payload") or {}
        if not isinstance(payload, dict):
            continue

        for key in keys:
            raw = payload.get(key)
            if raw is None:
                continue
            state = str(raw).strip().lower()
            if not state:
                continue
            totals[key] += 1
            if state == "down":
                downs[key] += 1

    payload = {}
    for key in keys:
        total = totals[key]
        if total <= 0:
            health = None
        else:
            health = 1.0 - (downs[key] / float(total))
            # Clamp to [0, 1] for any numerical edge case.
            health = max(0.0, min(1.0, health))
        payload[key] = {"health": round(health, 3) if health is not None else None}

    return jsonify(
        {
            "now": now.isoformat(),
            "window": {
                "from": (now - timedelta(hours=6)).isoformat(),
                "to": (now + timedelta(hours=6)).isoformat(),
            },
            "payload": payload,
        }
    )


@app.route("/mikrotik_resource", methods=["GET", "POST"])
def receive_mikrotik_resource():
    """Ingests MikroTik router resource snapshots.

    Router-side router-resource-snapshot sends a compact view of
    /system resource (cpu/memory/disk), either as JSON (POST) or as
    query parameters (GET). Each record is:

        {"received_at": <UTC ISO>, "payload": { ...metrics... }}

    Stored as a daily-rotating mikrotik_resource-YYYY-MM-DD.jsonl plus
    a latest_mikrotik_resource.json snapshot for dashboards.
    """
    now = datetime.now(timezone.utc)
    keys = ("cpu", "free_mem", "total_mem", "free_hdd", "total_hdd")
    if request.method == "POST":
        # Prefer JSON if present, but also accept form-encoded bodies
        if request.is_json:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({"error": "expected a JSON object"}), 400
        else:
            payload = {k: request.form.get(k) for k in keys}
    else:
        # GET: accept cpu/memory/disk metrics as query params
        payload = {k: request.args.get(k) for k in keys}

    record = {"received_at": now.isoformat(), "payload": payload}
    storage.append_daily_jsonl(constants.MIKROTIK_RESOURCE_PREFIX, now, record)
    with _resource_state_lock:
        _resource_state["received_at"] = record["received_at"]
        _resource_state["payload"] = payload
    return jsonify({"status": "ok"})


@app.route("/mikrotik_resource/latest", methods=["GET"])
def get_mikrotik_resource_latest():
    """Latest MikroTik router resource snapshot for dashboards.

    Returns 503 until at least one resource snapshot has been ingested.
    """
    with _resource_state_lock:
        latest = dict(_resource_state)

    if latest.get("payload") in (None, {}):
        return jsonify({"error": "no router resource snapshot yet"}), 503

    payload = dict(latest.get("payload") or {})
    cpu_raw = payload.get("cpu")
    try:
        cpu_pct = float(cpu_raw)
    except (TypeError, ValueError):
        cpu_pct = None

    free_mem = payload.get("free_mem")
    total_mem = payload.get("total_mem")
    mem_pct = None
    try:
        free_mem_f = float(free_mem)
        total_mem_f = float(total_mem)
        if total_mem_f > 0:
            mem_pct = (1.0 - (free_mem_f / total_mem_f)) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        mem_pct = None

    free_hdd = payload.get("free_hdd")
    total_hdd = payload.get("total_hdd")
    hdd_pct = None
    try:
        free_hdd_f = float(free_hdd)
        total_hdd_f = float(total_hdd)
        if total_hdd_f > 0:
            hdd_pct = (1.0 - (free_hdd_f / total_hdd_f)) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        hdd_pct = None

    payload["cpu_pct"] = round(cpu_pct, 1) if cpu_pct is not None else None
    payload["mem_pct"] = round(mem_pct, 1) if mem_pct is not None else None
    payload["hdd_pct"] = round(hdd_pct, 1) if hdd_pct is not None else None
    latest["payload"] = payload
    return jsonify(latest)


@app.route("/mikrotik_resource/max_today", methods=["GET"])
def get_mikrotik_resource_max_today():
    """Max CPU and RAM usage seen so far today from MikroTik resource logs.

    Scans today's mikrotik_resource-YYYY-MM-DD.jsonl file and derives:
      - max_cpu_pct: maximum CPU percentage observed
      - max_mem_pct: maximum used-memory percentage observed
    """
    now = datetime.now(timezone.utc)
    max_cpu = 0.0
    max_mem = 0.0
    any_rows = False

    for record in storage.read_daily_jsonl(constants.MIKROTIK_RESOURCE_PREFIX, now) or []:
        payload = record.get("payload") or {}

        # CPU is already a percent string from RouterOS /system resource.
        cpu_raw = payload.get("cpu")
        try:
            cpu_val = float(cpu_raw)
        except (TypeError, ValueError):
            cpu_val = None
        if cpu_val is not None:
            any_rows = True
            if cpu_val > max_cpu:
                max_cpu = cpu_val

        # Memory: derive used% from free/total.
        free_mem = payload.get("free_mem")
        total_mem = payload.get("total_mem")
        try:
            free_mem_f = float(free_mem)
            total_mem_f = float(total_mem)
            if total_mem_f > 0:
                mem_val = (1.0 - (free_mem_f / total_mem_f)) * 100.0
            else:
                mem_val = None
        except (TypeError, ValueError, ZeroDivisionError):
            mem_val = None
        if mem_val is not None:
            any_rows = True
            if mem_val > max_mem:
                max_mem = mem_val

    if not any_rows:
        return jsonify({"error": "no router resource snapshot yet"}), 503

    return jsonify(
        {
            "date": now.date().isoformat(),
            "payload": {
                "max_cpu_pct": round(max_cpu, 1),
                "max_mem_pct": round(max_mem, 1),
            },
        }
    )


@app.route("/mikrotik_snapshot", methods=["GET", "POST"])
def receive_mikrotik_snapshot():
    """Ingests MikroTik network (traffic) snapshots.

    Router-side router-network-snapshot sends WAN RX/TX byte counters
    for ether1..4, either as JSON (POST) or as query parameters (GET).
    Each record is:

        {"received_at": <UTC ISO>, "payload": { ...metrics... }}

    Stored as a daily-rotating mikrotik_snapshot-YYYY-MM-DD.jsonl plus
    a latest_mikrotik_snapshot.json snapshot for dashboards.
    """
    now = datetime.now(timezone.utc)
    keys = (
        "e1_rx",
        "e1_tx",
        "e2_rx",
        "e2_tx",
        "e3_rx",
        "e3_tx",
        "e4_rx",
        "e4_tx",
    )
    if request.method == "POST":
        # Prefer JSON if present, but also accept form-encoded bodies
        if request.is_json:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({"error": "expected a JSON object"}), 400
        else:
            payload = {k: request.form.get(k) for k in keys}
    else:
        # GET: accept WAN RX/TX byte counters as query params
        payload = {k: request.args.get(k) for k in keys}

    record = {"received_at": now.isoformat(), "payload": payload}
    storage.append_daily_jsonl(constants.MIKROTIK_SNAPSHOT_PREFIX, now, record)
    storage.write_json(constants.LATEST_MIKROTIK_SNAPSHOT_FILE, record)
    return jsonify({"status": "ok"})


@app.route("/mikrotik_snapshot/latest", methods=["GET"])
def get_mikrotik_snapshot_latest():
    """Latest MikroTik network snapshot for dashboards.

    Returns 503 until at least one network snapshot has been ingested.
    """
    latest = storage.read_json(constants.LATEST_MIKROTIK_SNAPSHOT_FILE)
    if latest is None or latest.get("payload") in (None, {}):
        return jsonify({"error": "no network snapshot yet"}), 503
    return jsonify(latest)


@app.route("/mikrotik_balance", methods=["GET"])
def get_mikrotik_balance():
    """Approximate WAN traffic balance over the last 24 hours.

    Uses mikrotik_snapshot-YYYY-MM-DD.jsonl records (router-network-
    snapshot) and a fixed interface mapping to aggregate RX+TX bytes per
    WAN over a rolling 24-hour window ending at ``now``, then expresses
    each WAN's share as a simple percentage of the total across all four:

        tigo_pct, claro_pct, clarolte_pct, tigolte_pct

    This is intentionally approximate - it's meant for the tiny BALANCE
    indicator bars in the WAN MAGI UI, not billing-grade accounting.
    """
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(hours=24)

    # Hard-coded mapping from physical interfaces to logical WANs. Adjust
    # these if your router-network-snapshot wiring changes.
    iface_to_wan = {
        "e1": "tigo",
        "e2": "claro",
        "e3": "tigolte",
        "e4": "clarolte",
    }

    totals = {"tigo": 0.0, "claro": 0.0, "clarolte": 0.0, "tigolte": 0.0}

    # Rolling 24-hour window: at most two daily files (yesterday + today).
    day = window_start.date()
    end_day = now.date()
    while day <= end_day:
        for record in storage.read_daily_jsonl(constants.MIKROTIK_SNAPSHOT_PREFIX, day) or []:
            ts_str = record.get("received_at")
            if not isinstance(ts_str, str):
                continue
            try:
                ts = datetime.fromisoformat(ts_str)
            except ValueError:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts < window_start or ts > now:
                continue

            payload = record.get("payload") or {}
            if not isinstance(payload, dict):
                continue

            # For each ether, sum RX+TX bytes where present.
            for idx in (1, 2, 3, 4):
                wan_key = iface_to_wan.get(f"e{idx}")
                if not wan_key:
                    continue
                rx_raw = payload.get(f"e{idx}_rx")
                tx_raw = payload.get(f"e{idx}_tx")
                try:
                    rx = float(rx_raw) if rx_raw is not None else 0.0
                except (TypeError, ValueError):
                    rx = 0.0
                try:
                    tx = float(tx_raw) if tx_raw is not None else 0.0
                except (TypeError, ValueError):
                    tx = 0.0
                totals[wan_key] += max(rx, 0.0) + max(tx, 0.0)
        day += timedelta(days=1)

    grand_total = sum(totals.values())
    if grand_total <= 0:
        # No usable traffic in this window yet.
        return jsonify({
            "window": {
                "from": window_start.isoformat(),
                "to": now.isoformat(),
            },
            "payload": {k: {"pct": None} for k in totals.keys()},
        })

    payload = {}
    for key, value in totals.items():
        pct = (value / grand_total) * 100.0 if grand_total > 0 else None
        payload[key] = {"pct": round(pct, 1) if pct is not None else None}

    return jsonify(
        {
            "window": {
                "from": window_start.isoformat(),
                "to": now.isoformat(),
            },
            "payload": payload,
        }
    )


@app.route("/mikrotik_wan/outages", methods=["GET"])
def get_mikrotik_wan_outages():
    """Per-WAN-link outage timeseries - data only, no dashboard UI yet.

    Same idea as /history's outage_stats (see compute_outage_stats), just
    derived from mikrotik_wan-YYYY-MM-DD.jsonl's up/down payload per link
    instead of AC input telemetry - see compute_wan_outage_stats.

    Defaults to the last 7 days if `from`/`to` aren't given (WAN link
    outages are expected to be far rarer than battery/grid transitions, so
    a short default window like /history's would usually come back empty).
    """
    now = datetime.now(timezone.utc)
    from_param = request.args.get("from")
    from_dt = _parse_iso_param(from_param) or (now - timedelta(days=7))
    to_dt = _clamp_range_to_max_days(from_dt, _parse_iso_param(request.args.get("to")) or now)

    records = []
    day = from_dt.date()
    end_day = to_dt.date()
    while day <= end_day:
        if storage.daily_log_exists(constants.MIKROTIK_WAN_PREFIX, day):
            records.extend(storage.read_daily_jsonl(constants.MIKROTIK_WAN_PREFIX, day))
        day += timedelta(days=1)

    outages = predictive_model.compute_wan_outage_stats(records, from_dt, to_dt)
    return jsonify({
        "window": {"from": from_dt.isoformat(), "to": to_dt.isoformat()},
        "outages": outages,
    })


def _parse_iso_param(value):
    """Parses an optional ISO-8601 query param, defaulting to UTC if the
    string itself doesn't specify a zone. Returns None for anything
    missing or unparseable, so callers can fall back to their own default
    rather than erroring on a malformed param.

    Normalizes a trailing "Z" to "+00:00" before parsing - Python's
    datetime.fromisoformat() only started accepting a bare "Z" suffix in
    Python 3.11. Every request this project's own dashboard sends uses
    JavaScript's Date.prototype.toISOString(), which always produces a
    "Z"-suffixed string, never "+00:00" - so on any older Python (3.9/3.10,
    common on Debian/Ubuntu), every single filtered /estimate or /history
    request was silently failing to parse here, falling back to "return
    None", and from there straight to the live "now" default with no
    visible error anywhere - this, not a frontend or deployment issue, is
    what actually made the dashboard's date-range filtering look broken.
    """
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# Visualization/Dashboard: not a deployment setting, just a sanity cap on
# how wide a /history or /estimate range request can be - a live
# multi-month project_discharge/reality-series build is real compute
# (potential weather-API calls too) per request, with no cache backing it -
# a cached forecast would just be stale the moment it's written, so there's
# deliberately no cache to fall back on here.
MAX_FILTER_RANGE_DAYS = 62


def _clamp_range_to_max_days(from_dt, to_dt):
    """
    to_dt, truncated down to from_dt + MAX_FILTER_RANGE_DAYS if the
    requested range is wider than that. Silently truncating (rather than
    rejecting the request outright) keeps a too-wide selection usable - it
    shows the first MAX_FILTER_RANGE_DAYS of whatever was asked for
    instead of an error page, which is the right tradeoff here: a chart at
    a many-months resolution would be unreadable anyway (see
    MAX_FILTER_RANGE_DAYS's own comment for why this exists at all).
    Either bound missing passes to_dt through unchanged - nothing to clamp
    against yet.
    """
    if from_dt is None or to_dt is None:
        return to_dt
    max_to = from_dt + timedelta(days=MAX_FILTER_RANGE_DAYS)
    return min(to_dt, max_to)


@app.route("/estimate", methods=["GET"])
def get_estimate():
    """
    Dual-purpose: Node-RED integration (the no-params case below - the
    real flow polls this every cycle and translates the recommendation
    into policyOverride) AND Visualization/Dashboard (the `from`/`to`
    case - the graph's time-travel/forecast requests).

    Read-only. With no query params (Node-RED's own use case), returns
    whatever the background loop last computed - no historical lookup
    needed for the live case.

    `from`/`to` (ISO-8601, optional) are the dashboard graph's time-travel
    parameters: whenever `to` reaches into the future (relative to real,
    actual "now" - regardless of what `from` was), this always recomputes a fresh
    live projection via build_plan(now, graph_window_end=to), the same
    path the no-params/no-from cases already use - never reusing a past
    predictions-*.jsonl snapshot for this, since a historical snapshot (a)
    can be null outright if SOC was in the safe/buffer zone at that past
    moment, and (b) only ever reaches whatever graph_window_end was in
    effect when it was originally computed, never an arbitrary caller-
    requested `to`. `from` itself doesn't change what gets projected (the
    projection always starts from real current conditions) - it only
    matters to the caller for deciding where real telemetry (via
    /history) leaves off and this forecast picks up.

    Only when the *entire* requested window is already in the past (no
    `to`, or a `to` that's also not in the future) does this fall back to
    looking up the actual historical prediction closest to `from` (see
    predictive_model.find_closest_prediction) - still the right answer for
    "what did we actually predict at that exact past moment," a genuinely
    different question from "chart me this range."
    """
    from_param = request.args.get("from")
    to_param = request.args.get("to")
    if not from_param and not to_param:
        plan = storage.read_json(constants.CURRENT_PLAN_FILE)
        if plan is None:
            return jsonify({"error": "no plan computed yet"}), 503
        return jsonify(plan)

    now = datetime.now(timezone.utc)
    from_dt = _parse_iso_param(from_param)
    to_dt = _clamp_range_to_max_days(from_dt, _parse_iso_param(to_param))

    if to_dt is None or to_dt > now:
        effective_to = to_dt or (now + timedelta(hours=predictive_model.DEFAULT_GRAPH_WINDOW_HOURS))
        plan, had_telemetry = build_plan(now, graph_window_end=effective_to)
        if not had_telemetry:
            return jsonify({"error": "no plan computed yet"}), 503
        plan["computed_at"] = now.isoformat()
        plan["utc_offset_hours"] = UTC_OFFSET_HOURS
        plan["dashboard_refresh_seconds"] = DASHBOARD_REFRESH_SECONDS
        plan["requested_from"] = (from_dt or now).isoformat()
        return jsonify(plan)

    from_dt = from_dt or now
    plan = predictive_model.find_closest_prediction(storage, from_dt)
    if plan is None:
        return jsonify({"error": "no prediction found near that time"}), 404

    plan = dict(plan)
    if plan.get("hourly_projection"):
        plan["hourly_projection"] = [
            e for e in plan["hourly_projection"]
            if datetime.fromisoformat(e["hour_start"]) <= to_dt
        ]
    plan["requested_from"] = from_dt.isoformat()
    return jsonify(plan)


def _bucket_minutes_for_span(span_hours):
    """
    Adaptive resolution for build_reality_series_in_window - a fixed
    10-minute bucket is fine for the default ~26h view, but would produce
    thousands of points for a month-wide request (a real risk now that
    /history accepts an arbitrary range up to MAX_FILTER_RANGE_DAYS, not
    just the default window). Tiered rather than a continuous formula -
    good enough for a first pass, not attempting anything fancier.
    """
    if span_hours <= 48:
        return 10
    if span_hours <= 24 * 14:
        return 60
    return 60 * 24


@app.route("/history", methods=["GET"])
def get_history():
    """
    Visualization/Dashboard only - not consumed by Node-RED.

    The "reality" side of the dashboard's reality+forecast charts - real
    telemetry, downsampled for charting (see build_reality_series_in_window).
    With no `from` at all, this is the live default window
    (now - HISTORY_HOURS_BACK, now + DEFAULT_GRAPH_WINDOW_HOURS), matching
    /estimate's own defaults. Once `from` is given explicitly (however the
    dashboard arrived at it - a widened single-date selection or an exact
    caller-chosen range, see static/index.html's effectiveChartRange), the
    window is exactly [from, to] with no further padding - HISTORY_HOURS_BACK
    only fills in the gap for the ambiguous "no date given at all" case, it
    doesn't pad an already-explicit range. Real telemetry naturally covers
    whatever portion of the window it covers (all of it, none of it, or
    anywhere in between), the frontend fills whatever's left with forecast.

    Computed fresh on every request rather than by a background loop: it's
    just filtering and averaging a handful of already-open daily files,
    not a 28-day scan, so there's nothing worth precomputing here.

    Also returns, over this exact same window and reusing the same
    already-read telemetry records (no second endpoint/scan for either):
    - `outage_stats` (see compute_outage_stats) - genuine AC input
      outages (voltage/frequency out of range, not just "chose not to use
      the grid"), including a per-event `events` list (start/end/duration)
      the frontend uses for both the chart's outage markers and the
      Outage Monitor "View" dialog table - a free byproduct of the same
      scan, not a second pass.
    - `actual_totals` - plain real-only bill/savings for this range, no
      forecasting involved at all (unlike /economics' bill_today, which
      blends in a forecast for today's remaining hours).
    """
    now = datetime.now(timezone.utc)
    from_param = request.args.get("from")
    from_dt = _parse_iso_param(from_param) or now
    to_dt = _clamp_range_to_max_days(from_dt, _parse_iso_param(request.args.get("to")) or (
        from_dt + timedelta(hours=predictive_model.DEFAULT_GRAPH_WINDOW_HOURS)
    ))

    # HISTORY_HOURS_BACK only applies to the true live default (no `from`
    # at all) - an explicit `from` (however the dashboard arrived at it,
    # see static/index.html's effectiveChartRange) is shown exactly as
    # given, not padded another HISTORY_HOURS_BACK further back on top of
    # whatever the frontend already decided.
    window_start = from_dt - timedelta(hours=HISTORY_HOURS_BACK) if from_param is None else from_dt
    window_end = to_dt
    bucket_minutes = _bucket_minutes_for_span((window_end - window_start).total_seconds() / 3600.0)

    records = []
    day = window_start.date()
    end_day = window_end.date()
    while day <= end_day:
        if storage.daily_log_exists(constants.TELEMETRY_PREFIX, day):
            records.extend(storage.read_daily_jsonl(constants.TELEMETRY_PREFIX, day))
        day += timedelta(days=1)

    series = predictive_model.build_reality_series_in_window(
        records, window_start, window_end, bucket_minutes=bucket_minutes,
    )
    # Reuses the same already-read `records` - no second file-read pass -
    # and the exact same [window_start, window_end] the reality series
    # itself uses, so outage stats automatically follow whatever date-range
    # rule the caller applied (live default, single-day widening, or an
    # explicit range) without this endpoint needing to know about any of
    # that itself.
    outage_stats = predictive_model.compute_outage_stats(records, window_start, window_end)

    # Plain real-only aggregation for this exact range, deliberately not
    # priced against the calendar month's actual cumulative position the
    # way compute_economics' own bill_today/so_far are - those intentionally
    # price at whatever tier the month had already reached (and bill_today
    # specifically blends in a forecast for today's remaining hours, since
    # day_end is usually still in the future). This is the opposite: a
    # genuinely forecast-free total, treating this window's own real kWh as
    # its own independent bill from tier 1 - "what we can actually prove
    # happened here," not an estimate of anything.
    range_grid_kwh, range_saved_kwh = predictive_model.compute_actual_grid_and_saved_kwh(
        records, window_start, window_end)
    # calculate_bill() always includes the flat monthly service charge
    # (alumbrado/comercializacion, plus their share of regulacion/IVA) -
    # that's correct for a real month, but showing that full flat fee for
    # a 2-hour window would be nonsense ("you owe a whole month's service
    # charge for this afternoon"). Subtracting the 0-kWh baseline cancels
    # the flat components out (or, if this range's own kWh is large enough
    # to cross into a different alumbrado/comercializacion bracket, folds
    # in exactly that bracket's own difference) - what's left is the real
    # incremental cost actually attributable to this range's own grid
    # usage, treating the range as its own independent mini-bill from
    # zero. savings already worked this way (it's a bill-vs-hypothetical
    # difference too), so only the raw "bill" figure needed this fix.
    zero_kwh_baseline = tariff.calculate_bill(0)["total"]
    range_bill = tariff.calculate_bill(range_grid_kwh)["total"] - zero_kwh_baseline
    range_hypothetical_bill = tariff.calculate_bill(range_grid_kwh + range_saved_kwh)["total"] - zero_kwh_baseline

    return jsonify({
        "series": series,
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "outage_stats": outage_stats,
        "actual_totals": {
            "grid_kwh": range_grid_kwh,
            "saved_kwh": range_saved_kwh,
            "bill": range_bill,
            "savings": range_hypothetical_bill - range_bill,
        },
    })


@app.route("/daily_totals", methods=["GET"])
def get_daily_totals():
    """
    Visualization/Dashboard only - the Bill & Savings "View" dialog's
    per-day table, deliberately its own endpoint rather than folded into
    /history's regular payload: unlike outage events (already a free
    byproduct of a scan /history runs anyway - see compute_outage_stats),
    a per-day breakdown means calling compute_actual_grid_and_saved_kwh
    once per calendar day in range instead of once for the whole window,
    real extra cost that would otherwise land on every dashboard poll.
    Keeping it a separate, lazily-fetched call (only hit when that dialog
    is actually opened) means the regular /history refresh cycle never
    pays for it.

    Same window-resolution rule as /history (see its own docstring for the
    HISTORY_HOURS_BACK caveat), so this table's rows sum to exactly the
    same actual_totals figure the aggregate card already shows - just
    split per site-local calendar day (see _local_day_start) instead of
    collapsed into one range.
    """
    now = datetime.now(timezone.utc)
    from_param = request.args.get("from")
    from_dt = _parse_iso_param(from_param) or now
    to_dt = _clamp_range_to_max_days(from_dt, _parse_iso_param(request.args.get("to")) or (
        from_dt + timedelta(hours=predictive_model.DEFAULT_GRAPH_WINDOW_HOURS)
    ))

    window_start = from_dt - timedelta(hours=HISTORY_HOURS_BACK) if from_param is None else from_dt
    window_end = to_dt

    records = []
    day = window_start.date()
    end_day = window_end.date()
    while day <= end_day:
        if storage.daily_log_exists(constants.TELEMETRY_PREFIX, day):
            records.extend(storage.read_daily_jsonl(constants.TELEMETRY_PREFIX, day))
        day += timedelta(days=1)

    zero_kwh_baseline = tariff.calculate_bill(0)["total"]

    days = []
    cursor = _local_day_start(window_start)
    while cursor < window_end:
        next_cursor = cursor + timedelta(days=1)
        clipped_start = max(cursor, window_start)
        clipped_end = min(next_cursor, window_end)
        grid_kwh, saved_kwh = predictive_model.compute_actual_grid_and_saved_kwh(
            records, clipped_start, clipped_end)
        bill = tariff.calculate_bill(grid_kwh)["total"] - zero_kwh_baseline
        hypothetical_bill = tariff.calculate_bill(grid_kwh + saved_kwh)["total"] - zero_kwh_baseline
        days.append({
            "date": cursor.date().isoformat(),
            "grid_kwh": grid_kwh,
            "saved_kwh": saved_kwh,
            "bill": bill,
            "savings": hypothetical_bill - bill,
        })
        cursor = next_cursor

    return jsonify({
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "days": days,
    })


def _local_month_bounds(anchor_utc):
    """
    Given a UTC instant, returns (day_start, day_end, month_start, month_end)
    - all UTC instants, but the calendar boundaries themselves are computed
    in site-local time (UTC_OFFSET_HOURS) so "today" and "this month" mean
    the site's own calendar day/month, not whatever UTC's happens to be.
    day_end/month_end are exclusive (start of the next day/month).
    """
    local = anchor_utc + timedelta(hours=UTC_OFFSET_HOURS)
    day_start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    day_start = day_start_local - timedelta(hours=UTC_OFFSET_HOURS)
    day_end = day_start + timedelta(days=1)

    month_start_local = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_start = month_start_local - timedelta(hours=UTC_OFFSET_HOURS)
    if local.month == 12:
        next_month_local = local.replace(year=local.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        next_month_local = local.replace(month=local.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
    month_end = next_month_local - timedelta(hours=UTC_OFFSET_HOURS)

    return day_start, day_end, month_start, month_end


def _local_day_start(anchor_utc):
    """Just the day_start half of _local_month_bounds, for iterating one
    calendar day at a time (see get_daily_totals) rather than needing the
    month boundaries that call also computes."""
    local = anchor_utc + timedelta(hours=UTC_OFFSET_HOURS)
    day_start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return day_start_local - timedelta(hours=UTC_OFFSET_HOURS)


def compute_economics(anchor, hourly_projection, buffer_soc):
    """
    Bill/savings for three ranges, all anchored to `anchor`: "today", "this
    month so far", and "this month, forecast to month end". Takes an
    already-resolved forecast (hourly_projection reaching from anchor to at
    least month end, plus the buffer_soc it was computed at) rather than
    resolving one itself - the caller gets that differently depending on
    whether `anchor` is live (a fresh build_plan() call) or historical
    (find_closest_prediction), everything else here is identical either way.

    Nicaragua's residential tariff (see tariff.py) is progressive and
    billed monthly - a kWh's real price depends on where it lands in the
    *month's cumulative total*, not on an isolated day or hour in
    isolation. So this doesn't price each range independently; it prices
    four cumulative checkpoints from month_start (day_start, anchor,
    day_end, month_end) via tariff.calculate_bill, then takes differences
    for the ranges that are actually a slice of the month rather than the
    whole thing so far:
      - bill_so_far / savings_so_far: the cumulative bill/savings through
        `anchor` directly - this genuinely is "the whole month so far".
      - bill_today / savings_today: the *marginal* difference between the
        cumulative bill through day_end and through day_start - what
        today's own kWh cost, priced at whatever tier the month had
        already reached before today started, not as if today were its
        own fresh bill.
      - bill_forecast_month / savings_forecast_month: the cumulative bill
        through month_end directly - this is the actual full-month
        prediction already, not a slice.
    "Savings" at any checkpoint is the gap between the hypothetical bill if
    100% of that same cumulative kWh had come from the grid and the real
    bill for the actual grid-drawn portion - not "avoided kWh * some rate",
    since a progressive tariff means the avoided kWh's marginal price
    depends on where in the tier structure it would have landed on top of
    what was actually billed.
    """
    day_start, day_end, month_start, month_end = _local_month_bounds(anchor)

    records = []
    day = month_start.date()
    end_day = min(anchor, day_end).date()
    while day <= end_day:
        if storage.daily_log_exists(constants.TELEMETRY_PREFIX, day):
            records.extend(storage.read_daily_jsonl(constants.TELEMETRY_PREFIX, day))
        day += timedelta(days=1)

    actual_grid_kwh, actual_saved_kwh = predictive_model.compute_actual_grid_and_saved_kwh(
        records, month_start, anchor)

    def cumulative_kwh_at(checkpoint):
        if checkpoint <= anchor:
            return predictive_model.compute_actual_grid_and_saved_kwh(records, month_start, checkpoint)
        forecast_grid_kwh, forecast_saved_kwh = predictive_model.compute_forecast_grid_and_saved_kwh(
            hourly_projection, buffer_soc, start=anchor, end=checkpoint)
        return actual_grid_kwh + forecast_grid_kwh, actual_saved_kwh + forecast_saved_kwh

    def bill_and_savings_at(checkpoint):
        grid_kwh, saved_kwh = cumulative_kwh_at(checkpoint)
        bill = tariff.calculate_bill(grid_kwh)["total"]
        hypothetical_all_grid_bill = tariff.calculate_bill(grid_kwh + saved_kwh)["total"]
        return bill, hypothetical_all_grid_bill - bill

    bill_day_start, savings_day_start = bill_and_savings_at(day_start)
    bill_anchor, savings_anchor = bill_and_savings_at(anchor)
    bill_day_end, savings_day_end = bill_and_savings_at(day_end)
    bill_month_end, savings_month_end = bill_and_savings_at(month_end)

    return {
        "bill_today": bill_day_end - bill_day_start,
        "bill_so_far": bill_anchor,
        "bill_forecast_month": bill_month_end,
        "savings_today": savings_day_end - savings_day_start,
        "savings_so_far": savings_anchor,
        "savings_forecast_month": savings_month_end,
    }


def compute_and_store_economics():
    """
    Live economics snapshot, cached to disk the same way current_plan.json
    already is - real telemetry integration here scans up to a month of
    daily files, plus a live decide() call reaching to month end, both too
    slow to redo on every single dashboard page load. A background loop
    (economics_loop) refreshes this on the same cadence as the rest of
    this service's derived data; /economics only computes on-demand for a
    historical `from`, which can't be precomputed since there's no way to
    know in advance which past moment someone will ask about.

    Skips the write entirely when had_telemetry is False, rather than
    caching a degraded snapshot (hourly=[], so forecast_month collapses to
    exactly equal so_far - a real bug this project already chased down
    once). A real device restart/reconnect gap is normally seconds, not
    long enough to matter, but this specific instant - no telemetry yet -
    is also exactly what a service startup with no latest_telemetry.json
    looks like: whatever snapshot was already on disk from before is
    strictly more useful than overwriting it with a moment's absence of
    data, and the next successful cycle corrects it either way.
    """
    now = datetime.now(timezone.utc)
    _, day_end, _, month_end = _local_month_bounds(now)
    plan, had_telemetry = build_plan(now, graph_window_end=month_end)
    if not had_telemetry:
        return
    hourly = plan.get("hourly_projection") or []
    buffer_soc = plan.get("buffer_soc", 30.0)
    economics = compute_economics(now, hourly, buffer_soc)
    economics["computed_at"] = now.isoformat()
    storage.write_json(constants.CURRENT_ECONOMICS_FILE, economics)


def economics_loop():
    """Sleeps first, not last - see plan_loop's own docstring for why (the
    __main__ priming call already computed one snapshot before this thread
    starts)."""
    while True:
        time.sleep(PLAN_REFRESH_SECONDS)
        try:
            compute_and_store_economics()
        except Exception as exc:
            print(f"[economics_loop] failed: {exc}")


@app.route("/economics", methods=["GET"])
def get_economics():
    """
    Visualization/Dashboard only - not consumed by Node-RED.

    `to` is intentionally not accepted here - "today"/"month so far"/
    "forecast to month end" are self-defining ranges, not an arbitrary
    window. With no `from` (the dashboard's default, live case), this
    serves the cached snapshot compute_and_store_economics maintains -
    fast, no per-request computation. A past `from` can't be cached (no
    way to know in advance which historical moment will be asked about),
    so that case still computes on demand, reusing the actual historical
    prediction from that moment (find_closest_prediction) - same
    limitation as /estimate: a historical prediction's own reach is
    whatever graph_window_end was in effect when it was computed (normally
    24h), so "forecast to month end" for an old `from` typically only
    covers a fraction of the month.
    """
    from_param = request.args.get("from")
    if not from_param:
        cached = storage.read_json(constants.CURRENT_ECONOMICS_FILE)
        if cached is not None:
            return jsonify(cached)

    anchor = _parse_iso_param(from_param) or datetime.now(timezone.utc)
    _, day_end, _, month_end = _local_month_bounds(anchor)

    if not from_param:
        plan, had_telemetry = build_plan(anchor, graph_window_end=month_end)
        hourly = (plan.get("hourly_projection") or []) if had_telemetry else []
        buffer_soc = plan.get("buffer_soc", 30.0)
    else:
        plan = predictive_model.find_closest_prediction(storage, anchor)
        hourly = (plan.get("hourly_projection") or []) if plan else []
        buffer_soc = (plan.get("buffer_soc") if plan else None) or 30.0

    return jsonify(compute_economics(anchor, hourly, buffer_soc))


@app.route("/latest", methods=["GET"])
def get_latest():
    """
    Visualization/Dashboard only - not consumed by Node-RED.

    The cheapest possible read: latest_telemetry.json is already kept
    current by every single /telemetry POST (see receive_telemetry) - this
    just returns it as-is, no daily-file scanning, no bucketing, nothing
    /history-shaped. Meant to be polled far more often than /estimate's
    own cadence, purely for the handful of UI elements (SOC, charge/
    discharge wattage) that actually benefit from feeling live between
    full analytics refreshes - everything else on the dashboard still
    only needs /estimate//history's own slower cadence.
    """
    latest = storage.read_json(constants.LATEST_TELEMETRY_FILE)
    if latest is None or latest.get("payload") in (None, {}):
        return jsonify({"error": "no telemetry yet"}), 503
    return jsonify(latest)


@app.route("/health", methods=["GET"])
def health():
    """Ops/infra only - used by startup.sh's own smoke test and manual
    checks, not by Node-RED or the dashboard."""
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()})


def day_data_loop():
    """
    Rolling-day strategy: rebuilds the load table, empirical sunrise time of
    day, empirical PV capacity, and empirical battery capacity together each
    cycle, storing them as one consistent snapshot so plan_loop never reads
    independently stale pieces.

    PV capacity and battery capacity pool across every day
    find_recent_days_records finds - today included - so each estimate
    reflects several recent days rather than a single day's reading, which
    better catches a real recurring pattern (transient shadowing at a
    particular hour, BMS reporting noise, etc.) instead of one day's noise.
    The load table pools the same way but first filters to only today's
    weekday/weekend category (see filter_days_by_weekday_category), since
    occupancy-driven load, unlike solar/battery physics, genuinely differs
    between the two. Empirical sunrise tries today first, falling back to
    the most recent earlier day that has one (see
    derive_empirical_sunrise_time_of_day_from_days).

    Every cycle's result is both written to the ephemeral DAY_DATA_FILE
    (what plan_loop actually reads) and appended to a daily-rotating
    trends/day_data-*.jsonl - the same "live snapshot + historic trail"
    pattern already used for the weather forecast (see FORECAST_PREFIX
    below). Without this, every past load table / PV capacity / battery
    capacity estimate this project ever computed would just be silently
    overwritten with no way to look back at how they evolved.

    The actual computation lives in compute_and_store_day_data() below,
    called once synchronously before the background threads start (see
    __main__) and then repeatedly here - because DATA_DIR survives a
    service restart on its own (it's a sibling of service/, not nested
    inside it), a stale DAY_DATA_FILE from before the restart would
    otherwise still be sitting on disk, and plan_loop's own first cycle can
    fire before this loop's first iteration finishes recomputing a fresh
    one - a real race confirmed in production (a restart briefly served a
    pre-fix empirical_sunrise_time_of_day value for one plan_loop cycle,
    ~10 minutes, before self-correcting). Computing once up front
    eliminates that window entirely. Sleeps first, not last: the __main__
    priming call already computed one fresh cycle before this thread even
    started, so repeating it immediately here would just be redundant work
    parsing the same telemetry files a second time.
    """
    while True:
        time.sleep(DAY_DATA_REFRESH_SECONDS)
        try:
            compute_and_store_day_data()
        except Exception as exc:
            print(f"[day_data_loop] failed: {exc}")


def compute_and_store_day_data():
    today = datetime.now(timezone.utc).date()
    recent_days = predictive_model.find_recent_days_records(storage, today)
    empirical_pv_capacity_w = predictive_model.derive_empirical_pv_capacity_w(recent_days) if recent_days else None
    empirical_battery_capacity_wh = predictive_model.derive_empirical_battery_capacity_wh(recent_days) if recent_days else None

    # data_sufficient requires an empirical PV capacity AND an
    # empirical battery capacity, not just a recent telemetry day -
    # decide()'s "decision" zone needs a load table, a real
    # pv_capacity_w, and a real battery_capacity_wh to project from.
    # No fallback default for either (see predictive_model.py):
    # missing either is exactly what data_sufficient=False means -
    # better to let the reactive machine's own bare-SOC thresholds
    # run unopposed than force a decision backed by a guessed
    # capacity.
    # Pooled unfiltered (not weekday/weekend-split like the load table -
    # solar generation depends on weather/season, not occupancy), so
    # project_discharge has a real empirical fallback for any hour beyond
    # the weather forecast's own ~48h horizon, instead of silently assuming
    # zero generation for the rest of a longer window (see
    # build_pv_generation_table_from_records).
    pooled_records = [rec for records, _ in recent_days for rec in records] if recent_days else []
    pv_generation_table = predictive_model.build_pv_generation_table_from_records(pooled_records)

    # Pairs each day in the rolling window with that same day's own
    # EARLIEST logged forecast-*.jsonl entry (predawn, so it reflects what
    # was actually knowable in advance - not contaminated by that day's
    # own production) - what build_pv_bias_correction_table needs to learn
    # this site's real hour-of-day correction to the physical weather
    # model (see its own docstring for why: confirmed against real data
    # that the physical model alone has a systematic AM/PM asymmetry).
    day_forecasts_and_records = []
    for records, date in recent_days:
        if storage.daily_log_exists(constants.FORECAST_PREFIX, date):
            day_forecast_entries = list(storage.read_daily_jsonl(constants.FORECAST_PREFIX, date))
            if day_forecast_entries:
                earliest = min(day_forecast_entries, key=lambda e: e.get("received_at", ""))
                day_forecasts_and_records.append((earliest.get("forecast"), records))
    pv_bias_correction_table = predictive_model.build_pv_bias_correction_table(
        day_forecasts_and_records, empirical_pv_capacity_w,
    )

    if not recent_days or empirical_pv_capacity_w is None or empirical_battery_capacity_wh is None:
        day_data = {
            "data_sufficient": False,
            "source_date": None,
            "load_table": {},
            "pv_generation_table": pv_generation_table,
            "pv_bias_correction_table": pv_bias_correction_table,
            "empirical_sunrise_time_of_day": None,
            "pv_capacity_w": None,
            "battery_capacity_wh": empirical_battery_capacity_wh,
        }
    else:
        most_recent_date = recent_days[0][1]
        empirical_sunrise = predictive_model.derive_empirical_sunrise_time_of_day_from_days(recent_days)

        same_category_days = predictive_model.filter_days_by_weekday_category(recent_days, today)
        load_table_records = [rec for records, _ in same_category_days for rec in records]

        day_data = {
            "data_sufficient": True,
            "source_date": most_recent_date.isoformat(),
            "load_table": predictive_model.build_load_table_from_records(load_table_records),
            "load_table_weekday_category": "weekend" if predictive_model.is_weekend(today) else "weekday",
            "load_table_days_used": len(same_category_days),
            "pv_generation_table": pv_generation_table,
            "pv_bias_correction_table": pv_bias_correction_table,
            "empirical_sunrise_time_of_day": list(empirical_sunrise) if empirical_sunrise else None,
            "pv_capacity_w": empirical_pv_capacity_w,
            "battery_capacity_wh": empirical_battery_capacity_wh,
        }

    now = datetime.now(timezone.utc)
    day_data["computed_at"] = now.isoformat()
    storage.write_json(constants.DAY_DATA_FILE, day_data)
    storage.append_daily_jsonl(constants.DAY_DATA_PREFIX, now, day_data)


def plan_loop(initial_sleep_seconds):
    """
    Sleeps first, not last - the __main__ priming call already computed one
    plan before this thread even started, so recomputing immediately again
    here would just be redundant (and confusing: two different plans
    written a second apart on every single startup, exactly the pattern
    day_data_loop was already fixed to avoid - this was the same bug, just
    not yet applied here too).

    initial_sleep_seconds lets the very first real sleep be short
    (PLAN_NO_TELEMETRY_RETRY_SECONDS) if the priming call ran before real
    telemetry existed, or the normal full cadence otherwise - passed in by
    __main__ based on what its own priming call actually found, so this
    loop's first real cycle doesn't have to guess.
    """
    sleep_seconds = initial_sleep_seconds
    while True:
        time.sleep(sleep_seconds)
        sleep_seconds = PLAN_REFRESH_SECONDS
        try:
            had_telemetry = compute_and_store_plan()
            if not had_telemetry:
                sleep_seconds = PLAN_NO_TELEMETRY_RETRY_SECONDS
        except Exception as exc:
            storage.write_json(constants.CURRENT_PLAN_FILE, {
                "recommendation": "AUTO",
                "zone": "error",
                "reasoning": f"Estimation failed ({exc}). Falling back to AUTO.",
                "computed_at": datetime.now(timezone.utc).isoformat(),
            })


def build_plan(now, graph_window_end=None):
    """
    Computes a plan dict for `now`, live - no storage side effects, no
    computed_at/utc_offset_hours added (the caller decides whether/how to
    persist and stamp it). Split out of compute_and_store_plan() so the
    dashboard's `to` parameter can request a live projection wider than
    the default 24h (e.g. "end of month") on demand, via the exact same
    logic plan_loop itself uses, without polluting current_plan.json or
    predictions-*.jsonl with an ad-hoc on-demand request.

    Returns (plan, had_telemetry) - had_telemetry is False only when there's
    no latest_telemetry.json soc to project from yet.
    """
    latest = storage.read_json(constants.LATEST_TELEMETRY_FILE)
    latest_payload = latest.get("payload", {}) if latest else {}
    soc = latest_payload.get("soc")

    day_data = storage.read_json(constants.DAY_DATA_FILE, default={
        "data_sufficient": False, "load_table": {}, "pv_generation_table": {},
        "pv_bias_correction_table": {},
        "empirical_sunrise_time_of_day": None,
        "pv_capacity_w": None, "battery_capacity_wh": None,
    })

    if soc is None:
        plan = {
            "recommendation": "AUTO",
            "zone": "unknown",
            "reasoning": "No telemetry received yet. Falling back to AUTO.",
        }
        return plan, False

    vrm_forecast = None
    if not USE_LOCAL_MODEL:
        vrm_forecast = vrm.fetch_forecast(
            VRM_ACCESS_TOKEN, VRM_SITE_ID, now, now + timedelta(days=VRM_FORECAST_HORIZON_DAYS),
        )
        if vrm_forecast is not None:
            # Logged as-fetched, same reasoning as the Open-Meteo
            # forecast below - lets a future version compare VRM's
            # own forecast against actual telemetry for the same
            # hour, not just trust it blindly forever.
            storage.append_daily_jsonl(constants.VRM_FORECAST_PREFIX, now, {
                "received_at": now.isoformat(),
                "forecast": vrm_forecast,
            })
    vrm_sunrise_dt = vrm.derive_next_sunrise(
        vrm_forecast, now, predictive_model.MEANINGFUL_PV_THRESHOLD_W,
    ) if vrm_forecast else None
    vrm_sunset_dt = vrm.derive_next_sunset(
        vrm_forecast, now, predictive_model.MEANINGFUL_PV_THRESHOLD_W,
    ) if vrm_forecast else None

    empirical = day_data.get("empirical_sunrise_time_of_day")
    next_sunrise, sunrise_source = predictive_model.resolve_next_sunrise(
        now,
        vrm_sunrise_dt,
        tuple(empirical) if empirical else None,
        lambda: weather.fetch_next_sunrise_utc(LAT, LON),
    )
    # "Sunny hours remaining" (dashboard) needs to know when dusk arrives
    # once the sun's already up - "hours to next sunrise" alone becomes
    # uninteresting at that point, since it just jumps forward to
    # tomorrow's (~24h away) the moment today's sunrise has passed.
    next_sunset, sunset_source = predictive_model.resolve_next_sunset(
        now,
        vrm_sunset_dt,
        lambda: weather.fetch_next_sunset_utc(LAT, LON),
    )
    # Still fetched and logged even when VRM is preferred/available -
    # this is what lets a future version build a real empirical
    # radiation-to-production relationship, and compare Open-Meteo's
    # general-purpose radiation field against VRM's own site-calibrated
    # forecast, not just replace one blindly with the other.
    forecast = weather.fetch_hourly_forecast(LAT, LON)
    if forecast is not None:
        storage.append_daily_jsonl(constants.FORECAST_PREFIX, now, {
            "received_at": now.isoformat(),
            "forecast": forecast,
        })
    pv_capacity_w = day_data.get("pv_capacity_w")
    battery_capacity_wh = day_data.get("battery_capacity_wh")
    plan = predictive_model.decide(
        soc, now, next_sunrise, day_data.get("load_table", {}), forecast, pv_capacity_w,
        day_data.get("data_sufficient", False), battery_capacity_wh,
        graph_window_end=graph_window_end,
        pv_generation_table=day_data.get("pv_generation_table", {}),
        vrm_forecast=vrm_forecast,
        pv_bias_correction_table=day_data.get("pv_bias_correction_table", {}),
    )
    plan["soc_at_computation"] = soc
    plan["next_sunrise_utc"] = next_sunrise.isoformat() if next_sunrise else None
    plan["next_sunrise_source"] = sunrise_source
    plan["next_sunset_utc"] = next_sunset.isoformat() if next_sunset else None
    plan["next_sunset_source"] = sunset_source
    plan["hours_until_sunset"] = (
        round((next_sunset - now).total_seconds() / 3600.0, 2) if next_sunset else None
    )
    plan["weather_forecast_available"] = forecast is not None
    plan["vrm_forecast_available"] = vrm_forecast is not None
    plan["pv_capacity_w"] = pv_capacity_w
    plan["battery_capacity_wh"] = battery_capacity_wh
    return plan, True


def compute_and_store_plan():
    """
    Returns True if real telemetry was available to compute a real plan
    from, False if it fell back to the "no telemetry yet" placeholder -
    callers use this to decide how soon to check again (see
    PLAN_NO_TELEMETRY_RETRY_SECONDS).
    """
    now = datetime.now(timezone.utc)
    plan, had_telemetry = build_plan(now)
    plan["computed_at"] = now.isoformat()
    plan["utc_offset_hours"] = UTC_OFFSET_HOURS
    plan["dashboard_refresh_seconds"] = DASHBOARD_REFRESH_SECONDS
    storage.append_daily_jsonl(constants.PREDICTIONS_PREFIX, now, plan)
    storage.write_json(constants.CURRENT_PLAN_FILE, plan)

    return had_telemetry


if __name__ == "__main__":
    # All three ephemeral files get a well-defined value here, synchronously,
    # before either background thread starts and before the Flask server
    # accepts any requests - so /estimate never has to 503 with "no plan
    # computed yet", and stopping and restarting the process is safe any
    # number of times regardless of what did or didn't exist in data/
    # beforehand (whether that's nothing at all, or a stale file left over
    # from a previous run - data/ deliberately survives a service restart
    # on its own, see storage.py).
    if storage.read_json(constants.LATEST_TELEMETRY_FILE) is None:
        storage.write_json(constants.LATEST_TELEMETRY_FILE, {"received_at": None, "payload": {}})

    try:
        compute_and_store_day_data()
    except Exception as exc:
        print(f"[startup day_data] failed: {exc}")

    had_telemetry_at_startup = False
    try:
        had_telemetry_at_startup = compute_and_store_plan()
    except Exception as exc:
        print(f"[startup plan] failed: {exc}")

    initial_plan_sleep = PLAN_REFRESH_SECONDS if had_telemetry_at_startup else PLAN_NO_TELEMETRY_RETRY_SECONDS

    try:
        compute_and_store_economics()
    except Exception as exc:
        print(f"[startup economics] failed: {exc}")

    threading.Thread(target=day_data_loop, daemon=True).start()
    threading.Thread(target=plan_loop, args=(initial_plan_sleep,), daemon=True).start()
    threading.Thread(target=economics_loop, daemon=True).start()
    # threaded=True: Werkzeug's dev server defaults to handling one HTTP
    # request at a time. /history/estimate can take several seconds on a
    # real, multi-megabyte telemetry day (see build_reality_series_in_window),
    # and the dashboard's own refresh() fires 3-6 requests concurrently
    # (live + filtered chart) - without this, they queue up behind each
    # other one at a time instead of actually running in parallel, which is
    # what made the chart look "stuck" after applying a date filter: not a
    # missing/wrong param, but every other in-flight request serializing in
    # front of it on a single-threaded server.
    app.run(host="0.0.0.0", port=PORT, threaded=True)
