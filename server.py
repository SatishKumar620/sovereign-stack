"""
Sovereign Stack — Local Server
================================
Serves the map dashboard at http://localhost:5000
Exposes API endpoints for all three modules.

Run:  python server.py
Then: Open http://localhost:5000 in browser

Termux:
  pkg install python
  pip install flask requests pandas lxml numpy
  python server.py
"""

import json
import math
import sqlite3
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory, render_template_string

# ── optional heavy deps (graceful fallback) ──────────────────────────────────
try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False
    print("[WARN] numpy not found – GDD uses pure Python fallback")

try:
    import requests as req_lib
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False
    print("[WARN] requests not found – weather fetch disabled")

try:
    import pandas as pd
    HAS_PANDAS = True
except ImportError:
    HAS_PANDAS = False
    print("[WARN] pandas not found – market scraper disabled")

# ─────────────────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
FRONTEND_DIR = BASE_DIR / "frontend"

app = Flask(__name__, static_folder=str(FRONTEND_DIR))

# ═══════════════════════════════════════════════════════════════════════════════
# STATIC ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    return send_from_directory(str(FRONTEND_DIR), "map_dashboard.html")

@app.route("/dashboard")
def dashboard():
    return send_from_directory(str(FRONTEND_DIR), "dashboard.html")

@app.route("/frontend/<path:filename>")
def frontend_files(filename):
    return send_from_directory(str(FRONTEND_DIR), filename)

# ═══════════════════════════════════════════════════════════════════════════════
# MODULE I — HYDROLOGICAL (CWSI)
# ═══════════════════════════════════════════════════════════════════════════════

CWSI_PARAMS = {
    "wheat":  {"a": -1.74, "b": -1.26, "UL": 5.0},
    "cotton": {"a": -2.35, "b": -1.10, "UL": 4.8},
    "maize":  {"a": -3.27, "b": -1.54, "UL": 5.2},
    "rice":   {"a": -2.10, "b": -0.95, "UL": 4.5},
}

STRESS_LEVELS = [
    (0.00, 0.20, "none",     "No irrigation needed. Crop is well-watered.",          "ok"),
    (0.20, 0.35, "mild",     "Monitor closely. Consider irrigating within 4-5 days.","info"),
    (0.35, 0.55, "moderate", "Irrigate within 2 days to prevent yield loss.",         "warning"),
    (0.55, 0.75, "high",     "Irrigate immediately. Stomatal closure occurring.",     "critical"),
    (0.75, 1.01, "severe",   "CRITICAL: Irrigate now. Wilting point approaching.",   "critical"),
]

def compute_vpd(air_temp_c, rh_pct):
    es = 0.6108 * math.exp(17.27 * air_temp_c / (air_temp_c + 237.3))
    ea = es * (rh_pct / 100.0)
    return max(0.0, es - ea)

def compute_cwsi(canopy_temp, air_temp, vpd, crop):
    p = CWSI_PARAMS.get(crop, CWSI_PARAMS["wheat"])
    dT    = canopy_temp - air_temp
    dT_LL = p["a"] + p["b"] * vpd
    dT_UL = p["UL"]
    if (dT_UL - dT_LL) == 0:
        return 0.5
    return max(0.0, min(1.0, (dT - dT_LL) / (dT_UL - dT_LL)))

def classify_stress(cwsi):
    for lo, hi, level, rec, sev in STRESS_LEVELS:
        if lo <= cwsi < hi:
            return level, rec, sev
    return "severe", "CRITICAL: Irrigate now.", "critical"

def fetch_open_meteo(lat, lon, days_back=1, days_fwd=7):
    if not HAS_REQUESTS:
        return None
    today = datetime.utcnow().date()
    start = (today - timedelta(days=days_back)).isoformat()
    end   = (today + timedelta(days=days_fwd)).isoformat()
    url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        f"&daily=temperature_2m_max,temperature_2m_min,relative_humidity_2m_mean,precipitation_sum"
        f"&start_date={start}&end_date={end}&timezone=auto"
    )
    try:
        r = req_lib.get(url, timeout=12)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.warning(f"Open-Meteo fetch failed: {e}")
        return None

@app.route("/api/cwsi", methods=["POST"])
def api_cwsi():
    """
    POST /api/cwsi
    Body: { "lat": 21.14, "lon": 79.09, "crop": "maize" }
    Returns CWSI, stress level, temperatures, VPD, recommendation
    """
    data = request.get_json(force=True)
    lat  = float(data.get("lat", 21.14))
    lon  = float(data.get("lon", 79.09))
    crop = data.get("crop", "maize").lower()

    weather = fetch_open_meteo(lat, lon, days_back=1, days_fwd=0)

    if weather:
        d = weather["daily"]
        idx = -1  # most recent
        air_temp = (d["temperature_2m_max"][idx] + d["temperature_2m_min"][idx]) / 2
        rh       = d.get("relative_humidity_2m_mean", [55])[idx] or 55
    else:
        # Simulated fallback
        air_temp = 28.0 + (lat % 5)
        rh       = 55.0

    vpd         = compute_vpd(air_temp, rh)
    stress_bump = 0.8 + vpd * 0.7  # simulate stressed canopy
    canopy_temp = air_temp + stress_bump
    cwsi        = compute_cwsi(canopy_temp, air_temp, vpd, crop)
    level, rec, sev = classify_stress(cwsi)

    return jsonify({
        "cwsi":           round(cwsi, 4),
        "stress_level":   level,
        "severity":       sev,
        "recommendation": rec,
        "air_temp_c":     round(air_temp, 2),
        "canopy_temp_c":  round(canopy_temp, 2),
        "vpd_kpa":        round(vpd, 4),
        "rh_pct":         round(rh, 1),
        "crop":           crop,
        "lat":            lat,
        "lon":            lon,
        "date":           datetime.utcnow().date().isoformat(),
        "data_source":    "Open-Meteo + simulated canopy",
    })

# ═══════════════════════════════════════════════════════════════════════════════
# MODULE II — BIOTIC (GDD)
# ═══════════════════════════════════════════════════════════════════════════════

PEST_REGISTRY = {
    "pink_bollworm": {
        "name": "Pink Bollworm", "crop": "Cotton",
        "t_base": 13.0, "t_upper": 34.0, "gen_dd": 504,
        "windows": [
            {"dd_start": 35,  "dd_end": 50,   "stage": "Egg Hatch",         "severity": "info",     "action": "Install pheromone traps. Scout for egg masses."},
            {"dd_start": 450, "dd_end": 500,  "stage": "Pre-Peak Adults",   "severity": "warning",  "action": "Prepare spray. Stock Neem oil / Profenofos."},
            {"dd_start": 500, "dd_end": 540,  "stage": "Peak Adults",       "severity": "critical", "action": "SPRAY NOW — target neonate larvae before boll entry."},
            {"dd_start": 990, "dd_end": 1050, "stage": "2nd Gen Peak",      "severity": "critical", "action": "Second generation spray window."},
        ]
    },
    "fall_armyworm": {
        "name": "Fall Armyworm", "crop": "Maize",
        "t_base": 12.5, "t_upper": 32.0, "gen_dd": 375,
        "windows": [
            {"dd_start": 35,  "dd_end": 50,  "stage": "Egg Hatch",        "severity": "info",     "action": "Scout egg masses on upper leaves."},
            {"dd_start": 47,  "dd_end": 90,  "stage": "Instar 1-2 SPRAY", "severity": "critical", "action": "SPRAY NOW — Emamectin benzoate or Bt biopesticide."},
            {"dd_start": 90,  "dd_end": 240, "stage": "Deep Whorl",       "severity": "warning",  "action": "Larvae burrowing deep. High-volume directed spray."},
            {"dd_start": 240, "dd_end": 290, "stage": "Pupation",         "severity": "info",     "action": "No spray. Prepare for 2nd generation."},
        ]
    },
}

def calc_gdd_series(daily_temps, biofix_date, t_base, t_upper):
    """Pure Python GDD accumulation (no numpy required)."""
    biofix = datetime.strptime(biofix_date, "%Y-%m-%d").date()
    accumulated = 0.0
    series = []
    for day in daily_temps:
        d = datetime.strptime(day["date"], "%Y-%m-%d").date()
        if d < biofix:
            continue
        tmax = min(day["tmax"], t_upper) if t_upper else day["tmax"]
        tmin = min(day["tmin"], t_upper) if t_upper else day["tmin"]
        gdd  = max(0.0, (tmax + tmin) / 2 - t_base)
        accumulated += gdd
        series.append({"date": day["date"], "daily_gdd": round(gdd, 2), "accumulated_gdd": round(accumulated, 1)})
    return accumulated, series

@app.route("/api/gdd", methods=["POST"])
def api_gdd():
    """
    POST /api/gdd
    Body: { "lat": 21.14, "lon": 79.09, "pest": "fall_armyworm", "biofix_date": "2025-12-10" }
    """
    data   = request.get_json(force=True)
    lat    = float(data.get("lat", 21.14))
    lon    = float(data.get("lon", 79.09))
    pest   = data.get("pest", "fall_armyworm")
    biofix = data.get("biofix_date", (datetime.utcnow().date() - timedelta(days=90)).isoformat())

    if pest not in PEST_REGISTRY:
        return jsonify({"error": f"Unknown pest. Available: {list(PEST_REGISTRY.keys())}"}), 400

    p = PEST_REGISTRY[pest]

    # Fetch weather (90 days back + 14 forward)
    weather = fetch_open_meteo(lat, lon, days_back=120, days_fwd=14)
    if weather:
        d = weather["daily"]
        daily_temps = [
            {"date": d["time"][i], "tmax": d["temperature_2m_max"][i] or 30, "tmin": d["temperature_2m_min"][i] or 18}
            for i in range(len(d["time"]))
            if d["temperature_2m_max"][i] is not None
        ]
    else:
        # Simulated fallback temperatures
        today = datetime.utcnow().date()
        daily_temps = []
        for offset in range(-120, 15):
            day = today + timedelta(days=offset)
            tmax = 28 + 5 * math.sin(offset / 30) + (hash(str(day)) % 6 - 3)
            tmin = tmax - 8 - abs(hash(str(day)) % 4)
            daily_temps.append({"date": day.isoformat(), "tmax": tmax, "tmin": tmin})

    accumulated, series = calc_gdd_series(daily_temps, biofix, p["t_base"], p["t_upper"])

    # Alerts
    active = [w for w in p["windows"] if w["dd_start"] <= accumulated <= w["dd_end"]]
    upcoming = next((w for w in p["windows"] if w["dd_start"] > accumulated), None)

    # Days estimate for next window
    if upcoming and series:
        recent_rate = sum(s["daily_gdd"] for s in series[-7:]) / min(7, len(series))
        dd_left = upcoming["dd_start"] - accumulated
        days_est = int(dd_left / recent_rate) if recent_rate > 0 else 999
        upcoming["dd_remaining"] = round(dd_left, 1)
        upcoming["estimated_days"] = days_est
        upcoming["estimated_date"] = (datetime.utcnow().date() + timedelta(days=days_est)).isoformat()

    return jsonify({
        "pest":          p["name"],
        "crop":          p["crop"],
        "biofix_date":   biofix,
        "accumulated_gdd": round(accumulated, 1),
        "generation":    int(accumulated // p["gen_dd"]) + 1,
        "days_from_biofix": len(series),
        "active_alerts": active,
        "next_window":   upcoming,
        "gdd_series":    series[-30:],  # last 30 days for charting
        "t_base":        p["t_base"],
        "t_upper":       p["t_upper"],
    })

# ═══════════════════════════════════════════════════════════════════════════════
# MODULE III — MARKET ARBITRAGE
# ═══════════════════════════════════════════════════════════════════════════════

MANDI_DB = [
    # Maharashtra
    {"name":"Nagpur",     "state":"MH", "lat":21.1458, "lon":79.0882, "base_price":2150},
    {"name":"Amravati",   "state":"MH", "lat":20.9374, "lon":77.7796, "base_price":2230},
    {"name":"Wardha",     "state":"MH", "lat":20.7453, "lon":78.6022, "base_price":2090},
    {"name":"Yavatmal",   "state":"MH", "lat":20.3888, "lon":78.1204, "base_price":2310},
    {"name":"Akola",      "state":"MH", "lat":20.7002, "lon":77.0082, "base_price":2195},
    {"name":"Chandrapur", "state":"MH", "lat":19.9615, "lon":79.2961, "base_price":2020},
    {"name":"Buldhana",   "state":"MH", "lat":20.5292, "lon":76.1842, "base_price":2080},
    # MP
    {"name":"Indore",     "state":"MP", "lat":22.7196, "lon":75.8577, "base_price":1980},
    {"name":"Ujjain",     "state":"MP", "lat":23.1765, "lon":75.7885, "base_price":2040},
    {"name":"Khandwa",    "state":"MP", "lat":21.8246, "lon":76.3514, "base_price":2120},
    # Karnataka
    {"name":"Davangere",  "state":"KA", "lat":14.4664, "lon":75.9218, "base_price":2280},
    {"name":"Hubli",      "state":"KA", "lat":15.3647, "lon":75.1240, "base_price":2350},
]

def haversine(lat1, lon1, lat2, lon2):
    R = 6371.0
    φ1, φ2 = math.radians(lat1), math.radians(lat2)
    dφ = math.radians(lat2 - lat1)
    dλ = math.radians(lon2 - lon1)
    a  = math.sin(dφ/2)**2 + math.cos(φ1)*math.cos(φ2)*math.sin(dλ/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

@app.route("/api/market", methods=["POST"])
def api_market():
    """
    POST /api/market
    Body: { "lat": 21.14, "lon": 79.09, "state": "MH", "transport_cost": 15 }
    Returns ranked mandis by Net Realizable Price
    """
    data        = request.get_json(force=True)
    farm_lat    = float(data.get("lat", 21.14))
    farm_lon    = float(data.get("lon", 79.09))
    state_filt  = data.get("state", None)
    transport   = float(data.get("transport_cost", 15))  # ₹/km/tonne

    mandis = MANDI_DB if not state_filt else [m for m in MANDI_DB if m["state"] == state_filt]
    if not mandis:
        mandis = MANDI_DB

    results = []
    for m in mandis:
        dist   = haversine(farm_lat, farm_lon, m["lat"], m["lon"])
        # Add small random variation to simulate live prices
        price  = m["base_price"] + (hash(m["name"] + datetime.utcnow().date().isoformat()) % 200 - 100)
        trans  = (dist * transport) / 10   # ₹/quintal
        nrp    = price - trans
        results.append({
            "mandi":          m["name"],
            "state":          m["state"],
            "lat":            m["lat"],
            "lon":            m["lon"],
            "distance_km":    round(dist, 1),
            "modal_price":    round(price, 0),
            "transport_cost": round(trans, 0),
            "nrp":            round(nrp, 0),
        })

    results.sort(key=lambda x: x["nrp"], reverse=True)
    local   = [r for r in results if r["distance_km"] <= 30]
    best_local_nrp = local[0]["nrp"] if local else results[-1]["nrp"]

    for r in results:
        r["profit_vs_local"] = round(r["nrp"] - best_local_nrp, 0)
        r["worth_travelling"] = r["profit_vs_local"] > 50 and r["distance_km"] > 30

    return jsonify({
        "farm_lat":   farm_lat,
        "farm_lon":   farm_lon,
        "date":       datetime.utcnow().date().isoformat(),
        "mandis":     results,
        "best":       results[0],
        "nearest":    min(results, key=lambda x: x["distance_km"]),
        "max_arbitrage": round(results[0]["nrp"] - results[-1]["nrp"], 0),
    })

# ═══════════════════════════════════════════════════════════════════════════════
# MODULE IV — WEATHER (proxy for frontend)
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/api/weather", methods=["GET"])
def api_weather():
    """
    GET /api/weather?lat=21.14&lon=79.09&days_back=90
    Proxies Open-Meteo (avoids CORS issues in some environments)
    """
    lat       = request.args.get("lat", 21.14, type=float)
    lon       = request.args.get("lon", 79.09, type=float)
    days_back = request.args.get("days_back", 90, type=int)

    data = fetch_open_meteo(lat, lon, days_back=days_back, days_fwd=14)
    if data:
        return jsonify(data)

    # Fallback: generate synthetic weather
    today = datetime.utcnow().date()
    times, tmax_l, tmin_l, precip_l, rh_l = [], [], [], [], []
    for offset in range(-days_back, 15):
        d = today + timedelta(days=offset)
        times.append(d.isoformat())
        tmax = 28 + 5*math.sin(offset/30) + (hash(str(d)) % 6 - 3)
        tmin = tmax - 8 - abs(hash(str(d)+"-") % 4)
        tmax_l.append(round(tmax, 1))
        tmin_l.append(round(tmin, 1))
        precip_l.append(round(max(0, (hash(str(d)+"p") % 20) - 12), 1))
        rh_l.append(round(50 + (hash(str(d)+"rh") % 30), 1))
    return jsonify({
        "latitude": lat, "longitude": lon,
        "daily": {
            "time": times,
            "temperature_2m_max": tmax_l,
            "temperature_2m_min": tmin_l,
            "precipitation_sum":  precip_l,
            "relative_humidity_2m_mean": rh_l,
        }
    })

# ═══════════════════════════════════════════════════════════════════════════════
# HEALTH CHECK
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/api/health")
def health():
    return jsonify({
        "status":      "ok",
        "version":     "1.0.0",
        "modules":     ["cwsi", "gdd", "market", "weather"],
        "numpy":       HAS_NUMPY,
        "requests":    HAS_REQUESTS,
        "pandas":      HAS_PANDAS,
        "timestamp":   datetime.utcnow().isoformat(),
    })

# ═══════════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "0.0.0.0")
    debug = "--debug" in sys.argv

    print(f"""
╔══════════════════════════════════════════════════════╗
║         SOVEREIGN STACK — LOCAL SERVER               ║
╠══════════════════════════════════════════════════════╣
║  Map Dashboard  →  http://localhost:{port}             ║
║  Analysis UI    →  http://localhost:{port}/dashboard   ║
║  Health check   →  http://localhost:{port}/api/health  ║
╠══════════════════════════════════════════════════════╣
║  API Endpoints:                                      ║
║   POST /api/cwsi     — Crop Water Stress Index       ║
║   POST /api/gdd      — GDD Pest Phenology            ║
║   POST /api/market   — Market Arbitrage NRP          ║
║   GET  /api/weather  — Open-Meteo proxy              ║
╚══════════════════════════════════════════════════════╝
    """)
    app.run(host=host, port=port, debug=debug)
