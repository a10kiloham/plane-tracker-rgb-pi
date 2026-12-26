#!/usr/bin/python3
from flask import Flask, Response, render_template, jsonify, send_from_directory, request
import json
import os
import re
import subprocess
import sys
import time as _time

# Ensure the parent directory is on sys.path so `config` and `utilities` resolve
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config as cfg
from utilities.fr24_client import FR24Client

# Singleton FR24Client shared across all web requests (shares cache + rate limiter)
_fr24_client = FR24Client()

# /web is the folder that this file lives in
WEB_DIR = os.path.dirname(__file__)

app = Flask(
    __name__,
    template_folder=os.path.join(WEB_DIR, "templates"),
    static_folder=os.path.join(WEB_DIR, "static")
)

# Writable data directory (same as overhead.py uses)
DATA_DIR = os.environ.get("PLANE_TRACKER_DATA_DIR", "/var/lib/plane-tracker")
CLOSEST_FILE  = os.path.join(DATA_DIR, "close.txt")
FARTHEST_FILE = os.path.join(DATA_DIR, "farthest.txt")
TRACKED_FILE  = os.path.join(DATA_DIR, "tracked_flight.json")
MAPS_DIR      = os.path.join(DATA_DIR, "maps")


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Could not load {path}: {e}")
        return default


def _build_cached_route(sched):
    """Build cached_route dict from AirLabs schedule data.
    Concept from c0wsaysmoo/plane-tracker-rgb-pi."""
    from utilities.overhead import _airport_coords
    origin = sched.get("origin", "")
    dest = sched.get("destination", "")
    o_coords = _airport_coords(origin)
    d_coords = _airport_coords(dest)
    # Compute arrival timestamp from dep + duration if available
    dep_ts = sched.get("dep_time_ts")
    duration = sched.get("duration")
    arr_ts = (dep_ts + duration * 60) if dep_ts and duration else None
    # Try to get airline name from local DB
    airline_name = ""
    try:
        from utilities.overhead import _airline_name_lookup
        airline_icao = sched.get("airline_icao", "")
        if airline_icao:
            airline_name = _airline_name_lookup(airline_icao) or ""
    except (ImportError, Exception):
        pass
    return {
        "origin": origin,
        "destination": dest,
        "origin_lat": o_coords.get("lat"),
        "origin_lon": o_coords.get("lon"),
        "dest_lat": d_coords.get("lat"),
        "dest_lon": d_coords.get("lon"),
        "airline_name": airline_name,
        "aircraft_type": "",
        "time_scheduled_departure": dep_ts,
        "time_scheduled_arrival": arr_ts,
        "cs_airline_iata": sched.get("cs_airline_iata", ""),
        "dep_time": sched.get("dep_time", ""),
        "arr_time": sched.get("arr_time", ""),
    }


def lookup_flight(callsign):
    """
    Try to find a live flight by callsign or flight number.
    Returns a dict with found=True/False and flight info if found.
    """
    callsign = callsign.strip().upper()
    original_callsign = callsign  # preserve for AirLabs (IATA works better)

    # Convert IATA (UA353) to ICAO (UAL353)
    from utilities.overhead import IATA_TO_ICAO
    if len(callsign) >= 3 and callsign[:2] in IATA_TO_ICAO and callsign[2:3].isdigit():
        icao_prefix = IATA_TO_ICAO.get(callsign[:2])
        if icao_prefix:
            callsign = icao_prefix + callsign[2:]

    try:
        api = _fr24_client

        # Server-side callsign filter (searches FR24's full worldwide feed)
        match = api.find_by_callsign(callsign)

        if not match:
            # Not airborne — try AirLabs for scheduled flight (use original IATA format)
            from utilities.airlabs import get_flight_schedule, get_flight_legs
            sched = get_flight_schedule(original_callsign)
            if sched:
                # Try operating carrier callsign from AirLabs
                op_callsign = (sched.get("flight_icao") or "").upper()
                if op_callsign and op_callsign != callsign:
                    match = api.find_by_callsign(op_callsign)

                # Try regional operator callsigns as fallback
                if not match:
                    from utilities.overhead import REGIONAL_OPERATORS
                    icao_prefix = callsign.rstrip("0123456789")
                    flight_num = callsign[len(icao_prefix):]
                    if icao_prefix in REGIONAL_OPERATORS:
                        for alt_prefix in REGIONAL_OPERATORS[icao_prefix]:
                            match = api.find_by_callsign(alt_prefix + flight_num)
                            if match:
                                break

                if match:
                    # Found via operating carrier — fall through to details below
                    pass
                else:
                    # Check for multiple legs (e.g., AA100 does JFK→LHR then LHR→JFK)
                    # Concept from c0wsaysmoo/plane-tracker-rgb-pi.
                    legs = get_flight_legs(original_callsign)
                    if len(legs) > 1:
                        results = []
                        for leg in legs:
                            cr = _build_cached_route(leg)
                            results.append({
                                "callsign": callsign,
                                "origin": leg.get("origin", ""),
                                "destination": leg.get("destination", ""),
                                "dep_time": leg.get("dep_time", ""),
                                "status": leg.get("status", ""),
                                "scheduled_departure": leg.get("dep_time_ts"),
                                "cached_route": cr,
                            })
                        return {
                            "found": True,
                            "multiple": True,
                            "callsign": callsign,
                            "flights": results,
                            "summary": f"{len(results)} legs found for {original_callsign} — select one",
                        }

                    # Single leg — schedule only, may not be trackable
                    trackable = not bool(REGIONAL_OPERATORS.get(
                        callsign.rstrip("0123456789"), []))
                    cr = _build_cached_route(sched)
                    result = {
                        "found": True,
                        "scheduled": True,
                        "trackable": trackable,
                        "callsign": callsign,
                        "number": sched.get("flight_number", callsign),
                        "airline": "",
                        "origin": sched.get("origin", "???"),
                        "destination": sched.get("destination", "???"),
                        "dep_time": sched.get("dep_time", ""),
                        "status": sched.get("status", ""),
                        "scheduled_departure": sched.get("dep_time_ts"),
                        "cached_route": cr,
                        "summary": f"Scheduled: {sched.get('flight_number', callsign)} {sched.get('origin', '?')}→{sched.get('destination', '?')} Dep {sched.get('dep_time', '?')}",
                    }
                    if not trackable:
                        result["warning"] = (
                            "This flight may use a regional operator callsign — "
                            "live tracking will be attempted but may not work"
                        )
                    return result
            if not match:
                return {"found": False}

        # Get full details for airline name and route
        details = api.get_flight_details(match)
        match.set_flight_details(details)

        airline = match.airline_name or ""
        origin = match.origin_airport_iata or "???"
        destination = match.destination_airport_iata or "???"
        number = match.number or callsign

        # Build cached route from live FR24 data
        from utilities.overhead import _airport_coords
        fp = details.get("flight_progress") or {} if details else {}
        time_info = details.get("time") or {} if details else {}
        sched = (time_info.get("scheduled") or {})
        real = (time_info.get("real") or {})
        est = (time_info.get("estimated") or {})
        o_coords = _airport_coords(origin)
        d_coords = _airport_coords(destination)
        cr = {
            "origin": origin, "destination": destination,
            "origin_lat": o_coords.get("lat"), "origin_lon": o_coords.get("lon"),
            "dest_lat": d_coords.get("lat"), "dest_lon": d_coords.get("lon"),
            "airline_name": airline, "aircraft_type": match.aircraft_code or "",
            "time_scheduled_departure": sched.get("departure"),
            "time_scheduled_arrival": sched.get("arrival"),
            "time_real_departure": real.get("departure"),
            "time_estimated_arrival": est.get("arrival"),
            "cs_airline_iata": "",
        }

        return {
            "found": True,
            "callsign": match.callsign,
            "number": number,
            "airline": airline,
            "origin": origin,
            "destination": destination,
            "scheduled_departure": sched.get("departure"),
            "cached_route": cr,
            "summary": f"{airline} {number} {origin}→{destination}",
        }

    except Exception as e:
        print(f"Lookup error: {e}")
        return {"found": False, "error": str(e)}


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(os.path.join(WEB_DIR, "static"), "favicon.ico", mimetype="image/x-icon")


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/closest/json")
def closest_json():
    return jsonify(load_json(CLOSEST_FILE, []))


@app.get("/farthest/json")
def farthest_json():
    return jsonify(load_json(FARTHEST_FILE, []))


@app.get("/closest")
def closest_page():
    return render_template("closest_map.html")


@app.get("/farthest")
def farthest_page():
    return render_template("farthest_map.html")


@app.get("/tracked/json")
def tracked_json():
    return jsonify(load_json(TRACKED_FILE, {"callsign": ""}))


@app.post("/tracked/lookup")
def tracked_lookup():
    """Live lookup — check if a flight is currently findable before saving."""
    data = request.get_json(force=True)
    if not data:
        return jsonify({"found": False, "error": "Invalid request"}), 400
    callsign = data.get("callsign", "").strip().upper()
    if not callsign:
        return jsonify({"found": False, "error": "No callsign provided"})
    result = lookup_flight(callsign)
    return jsonify(result)


@app.post("/tracked/set")
def tracked_set():
    data = request.get_json(force=True)
    if not data:
        return jsonify({"message": "Invalid request"}), 400
    callsign = data.get("callsign", "").strip().upper()[:10]
    cached_route = data.get("cached_route")        # dict from lookup, or None
    sched_dep = data.get("scheduled_departure")     # unix timestamp, or None
    try:
        payload = {"callsign": callsign, "set_ts": int(_time.time()) if callsign else 0}
        if cached_route:
            payload["cached_route"] = cached_route
            # Flight already departed when saved: the overhead poller must
            # skip the departure-window guard, or a wrong-leg schedule with a
            # future departure time would block polling a flight that is in
            # the air right now.
            if cached_route.get("time_real_departure"):
                payload["airborne"] = True
        if sched_dep:
            payload["scheduled_departure"] = sched_dep
        with open(TRACKED_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        try:
            os.chmod(TRACKED_FILE, 0o666)
        except OSError:
            pass
        msg = f"Now tracking {callsign}." if callsign else "Tracking cleared."
        return jsonify({"message": msg})
    except Exception as e:
        return jsonify({"message": f"Error saving: {e}"}), 500


@app.post("/route/search")
def route_search():
    """Search for live flights by origin→destination using gRPC server-side filter."""
    import re
    data = request.get_json(force=True)
    if not data:
        return jsonify({"flights": [], "error": "Invalid request"}), 400
    origin = data.get("origin", "").strip().upper()
    destination = data.get("destination", "").strip().upper()
    if not origin or not destination:
        return jsonify({"flights": [], "error": "Origin and destination required"}), 400
    if not re.match(r'^[A-Z]{3,4}$', origin) or not re.match(r'^[A-Z]{3,4}$', destination):
        return jsonify({"flights": [], "error": "Airport codes must be 3-4 letters"}), 400
    try:
        matches = _fr24_client.find_by_route(origin, destination)
        flights = []
        for m in matches:
            flights.append({
                "callsign": m.callsign,
                "origin": m.origin_airport_iata or origin,
                "destination": m.destination_airport_iata or destination,
                "aircraft": m.aircraft_code or "",
                "altitude": m.altitude,
                "speed": m.ground_speed,
                "latitude": m.latitude,
                "longitude": m.longitude,
            })
        return jsonify({"flights": flights, "count": len(flights)})
    except Exception as e:
        return jsonify({"flights": [], "error": str(e)}), 500


# Location name (reverse geocode via Nominatim).
# Concept from c0wsaysmoo/plane-tracker-rgb-pi.
_location_cache = {}

@app.get("/airport-code")
def airport_code():
    """Return home airport code and reverse-geocoded location name."""
    if _location_cache:
        return jsonify(_location_cache)

    try:
        from config import JOURNEY_CODE_SELECTED, LOCATION_HOME
        code = JOURNEY_CODE_SELECTED or "???"
        lat, lon = LOCATION_HOME[0], LOCATION_HOME[1]
    except Exception:
        return jsonify({"code": "???", "name": ""})

    import requests as http_req
    location_name = ""
    try:
        r = http_req.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": lat, "lon": lon, "format": "json", "zoom": 13},
            headers={"User-Agent": "plane-tracker-rgb-pi/1.0"},
            timeout=5,
        )
        if r.status_code == 200:
            addr = r.json().get("address", {})
            neighbourhood = (
                addr.get("neighbourhood")
                or addr.get("suburb")
                or addr.get("quarter")
                or addr.get("village")
            )
            city = addr.get("city") or addr.get("town") or addr.get("county")
            if neighbourhood and city:
                location_name = f"{neighbourhood}, {city}"
            elif city:
                location_name = city
    except Exception:
        pass

    result = {"code": code, "name": location_name}
    _location_cache.update(result)
    return jsonify(result)


@app.route("/api/airlines", methods=["GET", "POST"])
def api_airlines():
    """Resolve ICAO airline prefixes to names.

    POST JSON: {"codes": ["UAL", "AAL", "DAL"]}
    Returns: {"UAL": "United Airlines", "AAL": "American Airlines", ...}

    GET (no params): the full airlines.json lookup table (used by the
    stats pages, which need arbitrary prefixes).
    """
    if request.method == "GET":
        try:
            with open(os.path.join(BASE_DIR, "airlines.json"), "r", encoding="utf-8") as f:
                return jsonify(json.load(f))
        except Exception:
            return jsonify({})
    try:
        from utilities.airlines import get_airline_name
    except ImportError:
        return jsonify({})
    data = request.get_json(force=True) or {}
    codes = data.get("codes", [])
    result = {}
    for code in codes[:100]:  # cap at 100
        name = get_airline_name(code)
        if name:
            result[code] = name
    return jsonify(result)


@app.route("/api/airport-coords", methods=["GET", "POST"])
def api_airport_coords():
    """Batch-resolve airport codes to coordinates.

    POST JSON: {"codes": ["JFK", "LAX", "CDG"]}
    GET:       /api/airport-coords?codes=JFK,LAX,CDG
    Returns: {"JFK": {"lat": 40.64, "lon": -73.78, "name": ""}, ...}
    """
    try:
        from utilities.airports import get_airport_coords
    except ImportError:
        return jsonify({})
    if request.method == "GET":
        codes = [c.strip() for c in request.args.get("codes", "").split(",")]
    else:
        data = request.get_json(force=True) or {}
        codes = data.get("codes", [])
    result = {}
    for code in codes[:200]:  # cap at 200
        code = (code or "").strip().upper()
        if not code:
            continue
        coords = get_airport_coords(code)
        if coords:
            result[code] = {"lat": coords.get("lat"), "lon": coords.get("lon"),
                            "name": coords.get("name", "")}
    return jsonify(result)


@app.get("/api/aircraft-types")
def api_aircraft_types():
    """Return aircraft type code -> name mapping (from aircraft_types.json)."""
    path = os.path.join(BASE_DIR, "aircraft_types.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Build flat lookup: both primary code and short_codes -> name
        result = {}
        for code, info in data.items():
            name = info.get("name", code)
            result[code] = name
            for sc in info.get("short_codes", []):
                result[sc] = name
        return jsonify(result)
    except Exception:
        return jsonify({})


# Flight counter, stats and blocklist (concept from c0wsaysmoo/plane-tracker-rgb-pi)
from utilities import overhead as _overhead
from utilities.overhead import (
    COUNTER_FILE,
    ROUTE_AUDIT_LOG,
    load_blocklist,
    safe_write_json,
)


@app.get("/counter")
def flight_counter():
    """Return full flight counter log (date-keyed dict)."""
    try:
        with open(COUNTER_FILE, "r", encoding="utf-8") as f:
            log = json.load(f)
        if not isinstance(log, dict):
            return jsonify({})
        return jsonify(log)
    except Exception:
        return jsonify({})


@app.get("/counter/summary")
def flight_counter_summary():
    """Return daily summary stats for graphing."""
    try:
        with open(COUNTER_FILE, "r", encoding="utf-8") as f:
            log = json.load(f)
        if not isinstance(log, dict):
            return jsonify([])
        summary = []
        for day, data in sorted(log.items()):
            by_hour = [0] * 24
            for flight in data.get("flights", []):
                h = int(flight.get("hour") or 0)
                if 0 <= h <= 23:
                    by_hour[h] += 1
            summary.append({
                "date": day,
                "count": data.get("count", 0),
                "by_hour": by_hour,
                "first_seen": data.get("first_seen", ""),
                "last_seen": data.get("last_seen", ""),
            })
        return jsonify(summary)
    except Exception:
        return jsonify([])


@app.get("/stats")
def stats_page():
    return render_template("stats.html")


@app.get("/stats/<date>")
def stats_day_page(date):
    return render_template("stats_day.html")


# Serve map files from the data directory
@app.get("/maps/<path:filename>")
def maps(filename):
    return send_from_directory(MAPS_DIR, filename)


# ---- Config UI ----

@app.get("/config")
def config_page():
    # The read-only config viewer was replaced by the editable /settings page.
    from flask import redirect
    return redirect("/settings", code=302)


@app.get("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    """The /settings page backend.

    GET  → every registered setting with its UI value, environment value and
           which one is in effect (secrets masked).
    POST → {"KEY": "value", ...}: validated and written to settings.json in
           the data dir. An empty string clears the UI value so the
           environment (or default) applies again. Values take effect after
           a service restart (POST /api/restart).
    """
    from utilities import settings_registry as reg

    settings_file = cfg.SETTINGS_FILE
    try:
        with open(settings_file, "r", encoding="utf-8") as f:
            stored = json.load(f)
        if not isinstance(stored, dict):
            stored = {}
    except (FileNotFoundError, ValueError, OSError):
        # ValueError covers JSONDecodeError and UnicodeDecodeError — a corrupt
        # file must not take down the page that can repair it.
        stored = {}

    if request.method == "GET":
        groups = {}
        for spec in reg.SETTINGS:
            key = spec["key"]
            secret = spec["type"] == "secret"
            ui_val = str(stored.get(key, "")).strip()
            env_val = os.environ.get(key, "")
            effective = ui_val or env_val or spec["default"]
            source = "ui" if ui_val else ("env" if env_val else "default")
            item = {
                "key": key,
                "label": spec["label"],
                "type": spec["type"],
                "choices": spec.get("choices"),
                "default": spec["default"],
                "help": spec.get("help", ""),
                "min": spec.get("min"),
                "max": spec.get("max"),
                "source": source,
                "ui_value": reg.mask_secret(ui_val) if secret else ui_val,
                "env_value": reg.mask_secret(env_val) if secret else env_val,
                "effective": reg.mask_secret(effective) if secret else effective,
                "is_secret": secret,
            }
            groups.setdefault(spec["group"], []).append(item)
        return jsonify({
            "groups": [{"name": g, "items": groups.get(g, [])}
                       for g in reg.GROUP_ORDER if g in groups],
            "settings_file": settings_file,
        })

    data = request.get_json(force=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "expected a JSON object"}), 400

    errors, changed = {}, 0
    for key, value in data.items():
        spec = reg.get(key)
        if spec is None:
            errors[key] = "unknown setting"
            continue
        value = str(value)
        if spec["type"] == "secret":
            # Secret inputs render empty ("" = unchanged); clearing to fall
            # back to env is the explicit CLEAR sentinel. A mask character in
            # the value means a partial edit of a displayed mask — refuse it
            # loudly rather than silently storing (or dropping) a broken key.
            if "•" in value:
                errors[key] = "contains masked characters — retype the full value"
                continue
            if value.strip() == "":
                continue  # unchanged
        norm, err = reg.validate(key, value)
        if err:
            errors[key] = err
            continue
        if norm == "":
            if key in stored:
                del stored[key]
                changed += 1
        elif str(stored.get(key, "")) != norm:
            stored[key] = norm
            changed += 1

    if errors:
        return jsonify({"error": "validation failed", "fields": errors}), 400

    if changed:
        os.makedirs(os.path.dirname(settings_file), exist_ok=True)
        tmp = settings_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(stored, f, indent=4, sort_keys=True)
        os.replace(tmp, settings_file)

    return jsonify({"message": f"Saved {changed} change(s)" if changed else "No changes",
                    "changed": changed, "restart_needed": changed > 0})


@app.post("/api/restart")
def api_restart():
    """Restart the tracker service (detached, so this response can complete —
    restarting also restarts this web app)."""
    service = getattr(cfg, "SERVICE_NAME", None) or "plane-tracker"
    if not re.match(r"^[A-Za-z0-9@_.-]+$", service):
        return jsonify({"error": "invalid service name"}), 400
    # Verify the unit actually exists BEFORE claiming success — the restart
    # itself must be detached (it kills this web app), so it can't report back.
    try:
        check = subprocess.run(["systemctl", "cat", service],
                               capture_output=True, text=True, timeout=10)
        if check.returncode != 0:
            return jsonify({"error": f"service '{service}' not found: "
                                     f"{(check.stderr or '').strip() or 'systemctl error'}"}), 400
    except FileNotFoundError:
        return jsonify({"error": "systemctl not available on this host "
                                 "(Docker? restart the container instead)"}), 400
    except Exception as e:
        return jsonify({"error": f"could not verify service: {e}"}), 500
    try:
        subprocess.Popen(
            ["bash", "-c",
             f"sleep 1; systemctl restart {service} "
             f"|| logger -t plane-tracker-web 'settings restart FAILED for {service}'"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as e:
        return jsonify({"error": f"restart failed: {e}"}), 500
    return jsonify({"message": f"Restarting {service} — the display will blank "
                               "for ~10 seconds and this page will reconnect."})


def _mask_secret(val):
    """Mask an API key (same helper the /settings page uses)."""
    from utilities.settings_registry import mask_secret
    return mask_secret(val)


@app.get("/api/config")
def api_config_get():
    """Read-only view of the current (env-var-sourced) config.

    Config in this fork comes exclusively from environment variables
    (/etc/plane-tracker.env or .env) — there is no web config editor.
    Secrets are masked. Also exposes a small nested `config.location`
    block in the shape the stats templates expect.
    """
    import config as cfg

    SECRET_KEYS = {"FR24_API_KEY", "TOMORROW_API_KEY", "AIRLABS_API_KEY"}

    result = {"config_source": "settings.json + environment"}
    for key in [
        "HOME_LAT", "HOME_LON",
        "ZONE_TL_LAT", "ZONE_TL_LON", "ZONE_BR_LAT", "ZONE_BR_LON",
        "JOURNEY_CODE_SELECTED", "TEMPERATURE_LOCATION",
        "DISTANCE_UNITS", "SPEED_UNITS", "TEMPERATURE_UNITS", "CLOCK_FORMAT",
        "BRIGHTNESS", "BRIGHTNESS_NIGHT", "GPIO_SLOWDOWN",
        "NIGHT_BRIGHTNESS", "NIGHT_START", "NIGHT_END", "HAT_PWM_ENABLED",
        "MIN_ALTITUDE", "JOURNEY_BLANK_FILLER", "FORECAST_DAYS",
        "MAX_CLOSEST", "MAX_FARTHEST", "STATS_LOG_DAYS",
        "FR24_API_KEY", "TOMORROW_API_KEY", "AIRLABS_API_KEY",
        "EMAIL", "SERVICE_NAME", "PLANE_TRACKER_DATA_DIR",
    ]:
        val = getattr(cfg, key, None)
        if val is None:
            val = os.environ.get(key, "")
        if key in SECRET_KEYS:
            val = _mask_secret(val)
        result[key] = val

    # Nested block in the shape the stats templates read
    try:
        result["config"] = {
            "location": {
                "distance_units": cfg.DISTANCE_UNITS,
                "location_home": list(cfg.LOCATION_HOME),
                "zone_home": dict(cfg.ZONE_HOME),
            }
        }
    except Exception:
        result["config"] = {}

    # Populate computed zone/location fields if not already set
    for key, fallback in [
        ("HOME_LAT", str(cfg.LOCATION_HOME[0])),
        ("HOME_LON", str(cfg.LOCATION_HOME[1])),
        ("ZONE_TL_LAT", str(cfg.ZONE_HOME["tl_y"])),
        ("ZONE_TL_LON", str(cfg.ZONE_HOME["tl_x"])),
        ("ZONE_BR_LAT", str(cfg.ZONE_HOME["br_y"])),
        ("ZONE_BR_LON", str(cfg.ZONE_HOME["br_x"])),
    ]:
        if not result.get(key):
            result[key] = fallback

    return jsonify(result)


# NOTE: there is deliberately no POST /api/config. Config in this fork is
# sourced exclusively from environment variables (/etc/plane-tracker.env or
# .env) — the web UI only displays it read-only.


@app.get("/api/system")
def api_system():
    """System status: uptime, CPU temp."""
    info = {"uptime": "", "cpu_temp": "", "config_source": "settings.json + environment"}

    # Uptime (Linux)
    try:
        with open("/proc/uptime", "r") as f:
            secs = float(f.read().split()[0])
            days = int(secs // 86400)
            hours = int((secs % 86400) // 3600)
            mins = int((secs % 3600) // 60)
            if days > 0:
                info["uptime"] = f"{days}d {hours}h {mins}m"
            elif hours > 0:
                info["uptime"] = f"{hours}h {mins}m"
            else:
                info["uptime"] = f"{mins}m"
    except Exception:
        info["uptime"] = "N/A"

    # CPU temp (Raspberry Pi)
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            temp_mc = int(f.read().strip())
            info["cpu_temp"] = f"{temp_mc / 1000:.1f}°C"
    except Exception:
        info["cpu_temp"] = "N/A"

    # Load average
    try:
        load1, load5, load15 = os.getloadavg()
        info["load_avg"] = f"{load1:.2f} / {load5:.2f} / {load15:.2f}"
    except Exception:
        info["load_avg"] = "N/A"

    # Service uptime
    try:
        service = getattr(cfg, "SERVICE_NAME", None) or os.environ.get("SERVICE_NAME", "plane-tracker")
        result = subprocess.run(
            ["systemctl", "show", service, "--property=ActiveEnterTimestamp"],
            capture_output=True, text=True, timeout=5
        )
        ts_line = result.stdout.strip()  # ActiveEnterTimestamp=Sat 2026-06-14 00:15:32 EDT
        if "=" in ts_line:
            ts_str = ts_line.split("=", 1)[1].strip()
            if ts_str:
                from datetime import datetime as _dt
                # Parse systemctl timestamp
                start = subprocess.run(
                    ["date", "-d", ts_str, "+%s"],
                    capture_output=True, text=True, timeout=5
                )
                start_epoch = float(start.stdout.strip())
                svc_secs = _time.time() - start_epoch
                days = int(svc_secs // 86400)
                hours = int((svc_secs % 86400) // 3600)
                mins = int((svc_secs % 3600) // 60)
                if days > 0:
                    info["service_uptime"] = f"{days}d {hours}h {mins}m"
                elif hours > 0:
                    info["service_uptime"] = f"{hours}h {mins}m"
                else:
                    info["service_uptime"] = f"{mins}m"
    except Exception:
        info["service_uptime"] = "N/A"

    return jsonify(info)


# (the /api/restart route lives with the /settings API above)


# ---- WiFi Management (concept from c0wsaysmoo/plane-tracker-rgb-pi) ----

@app.get("/api/wifi/status")
def wifi_status():
    """Return current WiFi connection info via nmcli."""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL,SECURITY",
             "device", "wifi", "list"],
            capture_output=True, text=True, timeout=10
        )
        networks = []
        connected_ssid = None
        seen = {}  # ssid -> index in networks list
        for line in result.stdout.strip().splitlines():
            parts = line.split(":")
            if len(parts) < 4:
                continue
            active = parts[0]
            ssid = parts[1]
            signal = parts[2]
            security = ":".join(parts[3:])
            if not ssid:
                continue
            if active == "yes":
                connected_ssid = ssid
            # If already seen, upgrade to active if this BSSID is the connected one
            if ssid in seen:
                if active == "yes":
                    networks[seen[ssid]]["active"] = True
                    networks[seen[ssid]]["signal"] = int(signal) if signal.isdigit() else 0
                continue
            entry = {
                "ssid": ssid,
                "signal": int(signal) if signal.isdigit() else 0,
                "security": security.strip(),
                "active": active == "yes",
            }
            seen[ssid] = len(networks)
            networks.append(entry)
        networks.sort(key=lambda x: x["signal"], reverse=True)

        ip_result = subprocess.run(
            ["nmcli", "-t", "-f", "IP4.ADDRESS", "device", "show", "wlan0"],
            capture_output=True, text=True, timeout=5
        )
        ip_addr = ""
        for line in ip_result.stdout.splitlines():
            if "IP4.ADDRESS" in line:
                ip_addr = line.split(":")[-1].split("/")[0].strip()
                break

        return jsonify({
            "connected_ssid": connected_ssid,
            "ip_address": ip_addr,
            "networks": networks,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/wifi/scan")
def wifi_scan():
    """Trigger a fresh nmcli scan and return updated network list."""
    try:
        subprocess.run(
            ["sudo", "nmcli", "device", "wifi", "rescan"],
            capture_output=True, text=True, timeout=15
        )
        _time.sleep(2)
        result = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL,SECURITY",
             "device", "wifi", "list"],
            capture_output=True, text=True, timeout=10
        )
        networks = []
        seen = {}
        for line in result.stdout.strip().splitlines():
            parts = line.split(":")
            if len(parts) < 4:
                continue
            active = parts[0]
            ssid = parts[1]
            signal = parts[2]
            security = ":".join(parts[3:])
            if not ssid:
                continue
            if ssid in seen:
                if active == "yes":
                    networks[seen[ssid]]["active"] = True
                    networks[seen[ssid]]["signal"] = int(signal) if signal.isdigit() else 0
                continue
            seen[ssid] = len(networks)
            networks.append({
                "ssid": ssid,
                "signal": int(signal) if signal.isdigit() else 0,
                "security": security.strip(),
                "active": active == "yes",
            })
        networks.sort(key=lambda x: x["signal"], reverse=True)
        return jsonify({"networks": networks})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/wifi/connect")
def wifi_connect():
    """Connect to a WiFi network. Body: { ssid, password }"""
    try:
        data = request.get_json(force=True) or {}
        ssid = (data.get("ssid") or "").strip()
        password = (data.get("password") or "").strip()
        if not ssid:
            return jsonify({"success": False, "error": "SSID is required"}), 400
        cmd = ["sudo", "nmcli", "device", "wifi", "connect", ssid]
        if password:
            cmd += ["password", password]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            return jsonify({"success": True, "message": f"Connected to {ssid}"})
        else:
            err = (result.stderr or result.stdout).strip()
            return jsonify({"success": False, "error": err})
    except subprocess.TimeoutExpired:
        # Timeout usually means Pi switched networks — connection dropped, not failed
        return jsonify({
            "success": True,
            "switched": True,
            "message": "Connection in progress — the Pi may have switched networks. "
                       "Reconnect your device and navigate to the Pi's new IP.",
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ---- ISS endpoints (optional — utilities.iss may not exist; degrade to null) ----

@app.get("/api/iss-position")
def iss_position():
    """Current ISS sub-satellite point for the route maps. {lat, lon, alt_km} or null."""
    try:
        from utilities.iss import get_iss_position
        return jsonify(get_iss_position())
    except Exception:
        return jsonify(None)


@app.get("/api/iss-passes")
def iss_passes():
    """Upcoming ISS passes over the home location, for the stats page."""
    try:
        from utilities.iss import get_iss_passes
        return jsonify(get_iss_passes())
    except Exception:
        return jsonify(None)


@app.get("/api/iss-groundtrack")
def iss_groundtrack():
    """ISS ground track for the route maps. {points, current_index} or null."""
    try:
        from utilities.iss import get_iss_groundtrack
        return jsonify(get_iss_groundtrack())
    except Exception:
        return jsonify(None)


# ---- Log viewers (concept from c0wsaysmoo/plane-tracker-rgb-pi) ----

@app.get("/logs-hub")
def logs_hub():
    return render_template("logs_hub.html")


@app.get("/closest/log")
def closest_log_page():
    return render_template("log_viewer.html", title="CLOSEST FLIGHT LOGS",
                           mode="flights", data_url="/closest/json")


@app.get("/farthest/log")
def farthest_log_page():
    return render_template("log_viewer.html", title="FARTHEST FLIGHTS LOGS",
                           mode="flights", data_url="/farthest/json")


@app.get("/counter/log")
def counter_log_page():
    return render_template("log_viewer.html", title="FLIGHT COUNTER LOG",
                           mode="counter", data_url="/counter")


@app.get("/route-audit")
def route_audit_page():
    """Route audit log — every processed flight with its route source.

    Our adaptation of upstream's API call log (this fork logs pipeline
    activity to route_audit.log instead of api_calls.log).
    """
    return render_template("log_viewer.html", title="ROUTE AUDIT LOG",
                           mode="apicalls", data_url="/route-audit/raw")


@app.get("/route-audit/raw")
def route_audit_raw():
    """Tail of route_audit.log as plain text (most recent 2000 lines)."""
    try:
        with open(ROUTE_AUDIT_LOG, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return Response("".join(lines[-2000:]), mimetype="text/plain")
    except OSError:
        return Response("", mimetype="text/plain")


@app.get("/logs")
def logs_page():
    return render_template("logs.html")


@app.get("/api/logs")
def api_logs():
    """Recent journalctl lines for the tracker service (SERVICE_NAME env)."""
    service = getattr(cfg, "SERVICE_NAME", None) or os.environ.get("SERVICE_NAME", "plane-tracker")
    since = request.args.get("since", "")
    n = request.args.get("n", "500")
    if not re.match(r"^\d{1,5}$", n):
        n = "500"
    try:
        cmd = ["journalctl", "-u", f"{service}.service", "--no-pager", "-o", "short-iso"]
        if since:
            cmd += ["--since", since]
        else:
            cmd += ["-n", n]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return jsonify({"lines": result.stdout.splitlines(), "error": None})
    except Exception as e:
        return jsonify({"lines": [], "error": str(e)})


@app.get("/api/service-file")
def api_service_file():
    """Contents of the tracker's systemd service file (for log-config hints)."""
    service = getattr(cfg, "SERVICE_NAME", None) or os.environ.get("SERVICE_NAME", "plane-tracker")
    if not re.match(r"^[A-Za-z0-9@_.-]+$", service):
        return jsonify({"content": None, "path": None,
                        "error": "invalid service name"}), 400
    path = f"/etc/systemd/system/{service}.service"
    try:
        with open(path, "r") as f:
            return jsonify({"content": f.read(), "path": path, "error": None})
    except Exception as e:
        return jsonify({"content": None, "path": path, "error": str(e)})


# ---- Plane blocklist (concept from c0wsaysmoo/plane-tracker-rgb-pi 128d3d3) ----

_BLOCK_TYPES = {"callsigns", "registrations", "airports"}
# Callsigns may end with "*" for prefix matching; registrations may not.
_BLOCK_CALLSIGN_RE = re.compile(r"^[A-Z0-9-]{2,10}\*?$")
_BLOCK_REG_RE = re.compile(r"^[A-Z0-9-]{2,10}$")
# Airport codes: IATA/local (3) or ICAO (4)
_BLOCK_AIRPORT_RE = re.compile(r"^[A-Z0-9]{3,4}$")


def _validate_block_entry(kind, value):
    """Return (normalized_value, error_message_or_None)."""
    value = (value or "").strip().upper()
    if kind not in _BLOCK_TYPES:
        return value, "type must be 'callsigns', 'registrations' or 'airports'"
    if kind == "airports":
        if not _BLOCK_AIRPORT_RE.match(value):
            return value, "3-4 letters/digits (the code shown on the display, e.g. LAX)"
        return value, None
    pattern = _BLOCK_CALLSIGN_RE if kind == "callsigns" else _BLOCK_REG_RE
    if not pattern.match(value):
        return value, ("2-10 letters/digits" +
                       (", optionally ending in * for prefix match" if kind == "callsigns" else ""))
    return value, None


@app.get("/blocklist")
def blocklist_page():
    return render_template("blocklist.html")


@app.get("/blocklist/json")
def blocklist_json():
    return jsonify(load_blocklist())


@app.post("/blocklist/add")
def blocklist_add():
    data = request.get_json(force=True) or {}
    kind = (data.get("type") or "").strip()
    value, err = _validate_block_entry(kind, data.get("value"))
    if err:
        return jsonify({"error": err}), 400
    current = load_blocklist()
    if value in current[kind]:
        return jsonify({"message": f"{value} already blocked", **current})
    current[kind].append(value)
    current[kind].sort()
    safe_write_json(_overhead.BLOCKLIST_FILE, current)
    return jsonify({"message": f"Blocked {value}", **load_blocklist()})


@app.post("/blocklist/remove")
def blocklist_remove():
    data = request.get_json(force=True) or {}
    kind = (data.get("type") or "").strip()
    value = (data.get("value") or "").strip().upper()
    if kind not in _BLOCK_TYPES:
        return jsonify({"error": "type must be 'callsigns' or 'registrations'"}), 400
    current = load_blocklist()
    if value not in current[kind]:
        return jsonify({"error": f"{value} is not in the blocklist"}), 404
    current[kind] = [v for v in current[kind] if v != value]
    safe_write_json(_overhead.BLOCKLIST_FILE, current)
    return jsonify({"message": f"Unblocked {value}", **load_blocklist()})


# ---- Airport corrections & display settings (dashboard) ----

_AIRPORT_CODE_RE = re.compile(r"^[A-Z0-9]{2,4}$")


@app.get("/api/airport-info")
def api_airport_info():
    """Current mapping, colliding candidates, and override status for a code."""
    try:
        from utilities.airports import get_airport_info
    except ImportError:
        return jsonify({"error": "airports module unavailable"}), 500
    code = (request.args.get("code") or "").strip().upper()
    if not _AIRPORT_CODE_RE.match(code):
        return jsonify({"error": "code must be 2-4 letters/digits"}), 400
    return jsonify(get_airport_info(code))


@app.get("/api/airport-overrides")
def api_airport_overrides():
    """All permanent corrections currently in force."""
    try:
        from utilities.airports import load_overrides
    except ImportError:
        return jsonify({})
    return jsonify(load_overrides())


@app.post("/api/airport-override")
def api_airport_override_set():
    """Pin a code to a location permanently (survives database rebuilds).

    JSON: {"code": "QSI", "icao": "KQSI"}        — copy that ICAO entry's location
       or {"code": "QSI", "lat": .., "lon": ..}  — explicit coordinates
    """
    try:
        from utilities import airports as _airports
    except ImportError:
        return jsonify({"error": "airports module unavailable"}), 500
    data = request.get_json(force=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not _AIRPORT_CODE_RE.match(code):
        return jsonify({"error": "code must be 2-4 letters/digits"}), 400

    icao = (data.get("icao") or "").strip().upper()
    lat, lon = data.get("lat"), data.get("lon")
    name = (data.get("name") or "").strip()

    if lat is None or lon is None:
        # Resolve location from the given ICAO ident
        if not icao:
            return jsonify({"error": "provide lat+lon or an icao ident"}), 400
        entry = _airports.get_airport_info(icao).get("entry")
        if not entry:
            return jsonify({"error": f"ICAO {icao} not found in database"}), 404
        lat, lon = entry["lat"], entry["lon"]
        name = name or entry.get("name", "")

    try:
        stored = _airports.set_override(code, lat, lon, icao=icao, name=name)
    except (ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({
        "message": f"{code} pinned to {stored['lat']:.4f}, {stored['lon']:.4f}",
        "entry": stored,
        "overrides": _airports.load_overrides(),
    })


@app.post("/api/airport-override/remove")
def api_airport_override_remove():
    try:
        from utilities import airports as _airports
    except ImportError:
        return jsonify({"error": "airports module unavailable"}), 500
    data = request.get_json(force=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not _airports.remove_override(code):
        return jsonify({"error": f"no override for {code}"}), 404
    return jsonify({"message": f"Override for {code} removed",
                    "overrides": _airports.load_overrides()})


@app.route("/api/display-settings", methods=["GET", "POST"])
def api_display_settings():
    """The dashboard's unknown-route filter checkboxes.

    GET returns current settings; POST accepts any subset of the known keys
    and returns the persisted result.
    """
    if request.method == "GET":
        return jsonify(_overhead.load_display_settings())
    data = request.get_json(force=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    return jsonify(_overhead.save_display_settings(data))


# ---- ATC radio (LiveATC audio auto-tuned to overhead traffic) ----
# Ported from ajplotkin/atc-audio. Reads current_overhead.json (written by
# utilities/overhead.py). Clients pull the LiveATC stream directly — nothing
# is proxied or rebroadcast here; the sole exception is the local-only
# /atc/relay below, which exists for this household's own players.

import threading as _threading


def _atc():
    """Lazily get the ATC audio manager singleton (never fails hard)."""
    from utilities.atc_audio import get_manager
    return get_manager()


@app.get("/atc")
def atc_page():
    return render_template("atc.html")


@app.get("/api/atc/status")
def atc_status():
    try:
        return jsonify(_atc().status())
    except Exception as e:
        return jsonify({"error": str(e), "enabled": False, "mode": "off"}), 200


@app.get("/api/atc/outputs")
def atc_outputs():
    """Unified output discovery: [{id, name, type}]. ?rescan=1 forces a fresh
    mDNS/AirPlay scan."""
    try:
        force = request.args.get("rescan") in ("1", "true", "yes")
        return jsonify({"outputs": _atc().list_outputs(force_rescan=force)})
    except Exception as e:
        return jsonify({"outputs": [
            {"id": "usb", "name": "Pi USB speaker", "type": "usb"},
        ], "error": str(e)})


@app.get("/api/atc/stations")
def atc_stations():
    """Full station list; ?nearby=1 returns distance-ordered airport/feed
    groups (passive — never probes) for building selector UIs."""
    try:
        if request.args.get("nearby") in ("1", "true", "yes"):
            return jsonify({"nearby": _atc().nearby_stations()})
        return jsonify({"stations": _atc().stations()})
    except Exception as e:
        return jsonify({"stations": [], "nearby": [], "error": str(e)})


@app.post("/api/atc/start")
def atc_start():
    try:
        return jsonify(_atc().start())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/atc/stop")
def atc_stop():
    try:
        return jsonify(_atc().stop())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/atc/mode")
def atc_mode():
    data = request.get_json(force=True) or {}
    mode = (data.get("mode") or "").strip().lower()
    try:
        return jsonify(_atc().set_mode(mode))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/atc/station")
def atc_station():
    data = request.get_json(force=True) or {}
    try:
        return jsonify(_atc().set_station(data.get("station", "")))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/atc/volume")
def atc_volume():
    data = request.get_json(force=True) or {}
    try:
        return jsonify(_atc().set_volume(data.get("volume", 70)))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# Cap concurrent relay streams: each holds a Flask worker thread plus an
# ffmpeg fetching LiveATC for its whole life — unbounded clients could
# exhaust the thread pool, and a burst of upstream fetches from one IP is
# exactly the pattern LiveATC's edges ban.
_RELAY_SEMAPHORE = _threading.Semaphore(4)


@app.get("/atc/relay")
def atc_relay():
    """LOCAL-ONLY stream fetch adapter. pyatv (AirPlay) cannot set a
    User-Agent and LiveATC's edges 403 library UAs — so the Pi's own players
    fetch through here, which adds a browser UA. This is NOT a rebroadcast:
    loopback (pyatv/AirPlay) and private-LAN clients (Chromecast pulls the
    relay instead of hitting LiveATC with its own UA from the house IP) are
    allowed; anything global is refused — the relay serves this household's
    own receivers, it is not an internet rebroadcast.
    ?fmt=raw skips the WAV transcode and proxies the source MP3 untouched
    (cast devices decode live MP3 natively; only pyatv needs WAV)."""
    import ipaddress as _ipa
    try:
        _ip = _ipa.ip_address(request.remote_addr)
        _ok = _ip.is_loopback or _ip.is_private
    except ValueError:
        _ok = False
    if not _ok:
        return jsonify({"error": "local clients only"}), 403
    import re as _re
    # fullmatch beats .replace("_","").isalnum(): isalnum() accepts arbitrary
    # Unicode letters/digits, which landed verbatim in an ffmpeg URL. Mounts
    # are plain ASCII [a-z0-9_]; cap length as a backstop.
    code = (request.args.get("code") or "").strip()[:64]
    if not code or not _re.fullmatch(r"[a-z0-9_]+", code, _re.IGNORECASE):
        return jsonify({"error": "bad code"}), 400
    fmt = (request.args.get("fmt") or "").strip()
    ua = ("Mozilla/5.0 (X11; Linux armv7l) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
    import shutil as _sh
    # One semaphore slot per live response, held for its whole life: the
    # generators release it in their finally (Werkzeug close()s the response
    # iterable even on client abort, so the finally always runs).
    if not _RELAY_SEMAPHORE.acquire(timeout=2):
        return jsonify({"error": "relay busy"}), 503
    try:
        # -rw_timeout (µs) on both ffmpeg fetches: a stalled upstream edge
        # otherwise blocks the worker thread + ffmpeg pair forever.
        if fmt == "mp3" and _sh.which("ffmpeg"):
            # Cast path: re-encode the 16 kbps trickle to 128 kbps MP3. Identical
            # audio, 8x the bytes — the Chromecast receiver's startup buffer fills
            # in seconds instead of the better part of a minute.
            proc = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error",
                 "-rw_timeout", "15000000",
                 "-user_agent", ua, "-i", f"https://d.liveatc.net/{code}",
                 "-vn", "-acodec", "libmp3lame", "-b:a", "128k",
                 "-ar", "44100", "-ac", "2",
                 "-map_metadata", "-1", "-bitexact",
                 "-f", "mp3", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

            def gen():
                try:
                    while True:
                        chunk = proc.stdout.read(8192)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    _RELAY_SEMAPHORE.release()
            return Response(gen(), content_type="audio/mpeg")
        if fmt != "raw" and _sh.which("ffmpeg"):
            # Transcode to WAV: pyatv/miniaudio cannot INIT its decoder on a
            # trickling live MP3 (16 kbps = seconds per frame-sniff buffer), but
            # WAV inits from a 44-byte header. Verified: local MP3 file streams
            # fine, live MP3 URL fails init, WAV flows. Loopback-only, so the
            # ~1.4 Mbps PCM never leaves the Pi; CPU cost of decoding 16 kbps
            # mono is negligible.
            # -map_metadata -1 -bitexact is REQUIRED: without it ffmpeg inserts a
            # LIST/INFO chunk between fmt and data; dr_wav skips chunks via
            # seek-from-CURRENT, which pyatv's live source can't do, so the parser
            # degenerates into an endless 4-byte scan of the stream — a healthy
            # AirPlay session playing eternal silence (root-caused 2026-07-02).
            proc = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error",
                 "-rw_timeout", "15000000",
                 "-user_agent", ua, "-i", f"https://d.liveatc.net/{code}",
                 "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2",
                 "-map_metadata", "-1", "-bitexact",
                 "-f", "wav", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

            def gen():
                # On a pipe ffmpeg writes 0xFFFFFFFF for the RIFF and data chunk
                # sizes (can't seek back to patch them). dr_wav then reads to EOF
                # during INIT to learn the frame count — which never comes on a
                # live stream. Rewrite both fields to a real, huge size (2 GB ≈
                # 3.4 h of PCM); the AirPlay reconnect loop covers the rollover.
                import struct as _st
                data_size = 0x7FFF0000
                try:
                    head = proc.stdout.read(44)
                    if not (len(head) == 44 and head[:4] == b"RIFF"
                            and head[36:40] == b"data"):
                        # Not the canonical 44-byte header (LIST chunk snuck
                        # in, or ffmpeg died and the read came back short or
                        # empty). Streaming it UN-patched hands pyatv the
                        # eternal-silence parser bug this rewrite exists to
                        # prevent — abort loudly instead; the client gets a
                        # short body and its reconnect loop retries.
                        print(f"ATC relay: unexpected WAV header from ffmpeg "
                              f"for '{code}' (len={len(head)}) — aborting "
                              f"stream", flush=True)
                        return
                    head = (head[:4] + _st.pack("<I", 36 + data_size)
                            + head[8:40] + _st.pack("<I", data_size))
                    yield head
                    while True:
                        chunk = proc.stdout.read(8192)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    _RELAY_SEMAPHORE.release()
            return Response(gen(), content_type="audio/wav")
        import requests as _rq
        up = _rq.get(f"https://d.liveatc.net/{code}", stream=True, timeout=10,
                     headers={"User-Agent": ua})

        def gen():
            try:
                for chunk in up.iter_content(8192):
                    yield chunk
            finally:
                up.close()
                _RELAY_SEMAPHORE.release()
        return Response(gen(), status=up.status_code,
                        content_type=up.headers.get("Content-Type", "audio/mpeg"))
    except BaseException:
        # Failed before a generator took ownership of the slot (e.g. the
        # upstream GET raised) — release here or the slot leaks.
        _RELAY_SEMAPHORE.release()
        raise


@app.post("/api/atc/airplay/pair")
def atc_airplay_pair():
    """One-time pairing for AirPlay devices that ask for a code:
    {output: id} begins (device shows PIN) -> {pin: "1234"} finishes;
    {cancel: true} aborts."""
    data = request.get_json(force=True) or {}
    try:
        if data.get("cancel"):
            return jsonify(_atc().airplay_pair_cancel())
        if data.get("status"):
            return jsonify(_atc().airplay_pair_status())
        if data.get("pin"):
            return jsonify(_atc().airplay_pair_finish(data["pin"]))
        out = (data.get("output") or "").strip()
        if not out:
            return jsonify({"ok": False, "error": "output required"}), 400
        return jsonify(_atc().airplay_pair_begin(out))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/atc/select-output")
def atc_select_output():
    data = request.get_json(force=True) or {}
    out = (data.get("output") or "").strip()
    if not out:
        return jsonify({"error": "output required"}), 400
    try:
        return jsonify(_atc().select_output(out))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ATC auto-tune background thread — advances the auto-tuner off the LED display
# hot loop. Reads current_overhead.json; spawns/tears down Pi-side audio
# backends (mpv/Chromecast/AirPlay) only when a non-browser output is playing.
_atc_ticker_started = False


def _start_atc_ticker():
    global _atc_ticker_started
    if _atc_ticker_started:
        return
    _atc_ticker_started = True

    def _loop():
        while True:
            try:
                _atc().tick()
            except Exception:
                pass
            _time.sleep(5)

    try:
        t = _threading.Thread(target=_loop, name="atc-ticker", daemon=True)
        t.start()
    except Exception:
        pass


# Start at import time (the Docker image does `from web.app import app`, so
# __main__ never runs there) — but only when the feature is enabled: with
# ATC_ENABLED false the manager is never even instantiated.
try:
    from config import ATC_ENABLED as _ATC_ENABLED
except Exception:
    _ATC_ENABLED = False
if _ATC_ENABLED:
    _start_atc_ticker()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=getattr(cfg, "ATC_RELAY_PORT", 8080), debug=False)
