"""
Sovereign Stack - Module II: Biotic Defense Grid
=================================================
Offline-first Growing Degree Day (GDD) engine for pest phenology prediction.

This module runs entirely on-device (via Chaquopy on Android, or standalone
on any Python 3.8+ environment). It uses weather data cached from Open-Meteo
and a local SQLite database (managed by Android Room or direct sqlite3).

Supported pests (India 2026 context):
  - Pink Bollworm (Pectinophora gossypiella) in Cotton
  - Fall Armyworm (Spodoptera frugiperda) in Maize

Usage (standalone):
    engine = BioticDefenseEngine(db_path="pest_data.db")
    engine.sync_weather(lat=22.72, lon=75.86, days_back=90)
    alerts = engine.get_pest_alerts(
        pest="pink_bollworm",
        biofix_date="2026-01-15",
        lat=22.72,
        lon=75.86,
    )
    for alert in alerts:
        print(alert)

Android/Chaquopy integration:
    # In your Kotlin Activity:
    # Python.start()
    # val py = Python.getInstance()
    # val module = py.getModule("module2_biotic")
    # val engine = module.callAttr("BioticDefenseEngine", db_path)
    # val result = engine.callAttr("get_pest_alerts", pest, biofix, lat, lon)
"""

import json
import sqlite3
import logging
from datetime import datetime, timedelta, date as DateType
from dataclasses import dataclass, asdict
from typing import List, Optional, Dict, Tuple

import numpy as np
import requests

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Pest parameter registry
# ---------------------------------------------------------------------------

PEST_REGISTRY = {
    "pink_bollworm": {
        "name": "Pink Bollworm",
        "scientific": "Pectinophora gossypiella",
        "crop": "Cotton",
        "t_base": 13.0,        # °C lower developmental threshold
        "t_upper": 34.0,       # °C upper threshold (horizontal cutoff)
        "generation_dd": 504,  # Degree Days per generation
        "action_windows": [
            {"dd_start": 35,  "dd_end": 50,  "stage": "Egg Hatch",
             "action": "Install pheromone traps. Scout for egg masses.",
             "severity": "info"},
            {"dd_start": 450, "dd_end": 500, "stage": "Pre-Peak Adults",
             "action": "Prepare spray equipment. Stock Neem oil or Profenofos.",
             "severity": "warning"},
            {"dd_start": 500, "dd_end": 540, "stage": "Peak Adult Activity",
             "action": "SPRAY NOW with recommended insecticide targeting neonate larvae.",
             "severity": "critical"},
            {"dd_start": 990, "dd_end": 1050, "stage": "2nd Gen Peak",
             "action": "Second generation spray window. Repeat treatment.",
             "severity": "critical"},
        ],
        "biofix_description": "Date of first sowing OR first pheromone trap catch (moths/trap/week > 5)",
    },
    "fall_armyworm": {
        "name": "Fall Armyworm",
        "scientific": "Spodoptera frugiperda",
        "crop": "Maize",
        "t_base": 12.5,    # °C (averaged across egg and larval thresholds, ICAR)
        "t_upper": 32.0,   # °C
        "generation_dd": 375,
        "action_windows": [
            {"dd_start": 35,  "dd_end": 50,  "stage": "Egg Hatch",
             "action": "Scout for egg masses on upper leaves. Apply sand-lime mixture in whorl.",
             "severity": "info"},
            {"dd_start": 47,  "dd_end": 90,  "stage": "Instar 1-2 (Scraping Stage)",
             "action": "OPTIMAL SPRAY WINDOW. Apply biopesticides (Bt, NPV) or Emamectin benzoate.",
             "severity": "critical"},
            {"dd_start": 90,  "dd_end": 240, "stage": "Instar 3-6 (Deep Whorl)",
             "action": "Larvae burrowing deep. Chemical control less effective. Use high-volume sprayer.",
             "severity": "warning"},
            {"dd_start": 240, "dd_end": 290, "stage": "Pupation",
             "action": "No spray needed. Natural control active. Prepare for next generation.",
             "severity": "info"},
            {"dd_start": 370, "dd_end": 410, "stage": "2nd Gen Adults",
             "action": "Reset Biofix. Second generation begins. Scout for fresh egg masses.",
             "severity": "warning"},
        ],
        "biofix_description": "Date of seedling emergence (V1 stage, first true leaf visible)",
    },
}

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_HISTORICAL_URL = "https://archive-api.open-meteo.com/v1/archive"


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class DailyWeather:
    date: str          # YYYY-MM-DD
    t_max: float       # °C
    t_min: float       # °C
    t_mean: float      # °C (computed)

    @classmethod
    def from_dict(cls, d):
        t_mean = (d["t_max"] + d["t_min"]) / 2.0
        return cls(date=d["date"], t_max=d["t_max"], t_min=d["t_min"], t_mean=t_mean)


@dataclass
class PestAlert:
    date: str
    accumulated_gdd: float
    stage: str
    action: str
    severity: str       # "info" | "warning" | "critical"
    pest_name: str
    days_from_biofix: int


# ---------------------------------------------------------------------------
# GDD calculation engine
# ---------------------------------------------------------------------------

def calculate_daily_gdd(t_max: float, t_min: float,
                         t_base: float, t_upper: Optional[float] = None) -> float:
    """
    Averaging method GDD with optional horizontal upper cutoff.

    GDD = max(0, mean_temp - t_base)
    where mean_temp = (min(t_max, t_upper) + t_min) / 2
    """
    if t_upper is not None:
        t_max = min(t_max, t_upper)
        t_min = min(t_min, t_upper)
    mean_temp = (t_max + t_min) / 2.0
    return max(0.0, mean_temp - t_base)


def calculate_accumulated_gdd(
    daily_weather: List[DailyWeather],
    t_base: float,
    t_upper: Optional[float] = None,
) -> List[Tuple[str, float, float]]:
    """
    Returns list of (date, daily_gdd, accumulated_gdd) tuples.
    Vectorised with numpy for performance on-device.
    """
    t_maxes = np.array([w.t_max for w in daily_weather])
    t_mins = np.array([w.t_min for w in daily_weather])

    if t_upper is not None:
        t_maxes = np.minimum(t_maxes, t_upper)
        t_mins = np.minimum(t_mins, t_upper)

    daily_gdds = np.maximum(0.0, (t_maxes + t_mins) / 2.0 - t_base)
    accumulated = np.cumsum(daily_gdds)

    return [
        (w.date, float(daily_gdds[i]), float(accumulated[i]))
        for i, w in enumerate(daily_weather)
    ]


def find_active_windows(
    accumulated_gdd: float,
    action_windows: List[Dict],
    pest_name: str,
    current_date: str,
    days_from_biofix: int,
) -> List[PestAlert]:
    """Return all action windows currently active at the given GDD accumulation."""
    alerts = []
    for window in action_windows:
        if window["dd_start"] <= accumulated_gdd <= window["dd_end"]:
            alerts.append(PestAlert(
                date=current_date,
                accumulated_gdd=round(accumulated_gdd, 1),
                stage=window["stage"],
                action=window["action"],
                severity=window["severity"],
                pest_name=pest_name,
                days_from_biofix=days_from_biofix,
            ))
    return alerts


# ---------------------------------------------------------------------------
# Weather sync
# ---------------------------------------------------------------------------

def fetch_weather_from_api(lat: float, lon: float,
                            start_date: str, end_date: str) -> List[DailyWeather]:
    """
    Fetch daily max/min temperature from Open-Meteo.
    Uses historical archive endpoint for past dates, forecast for future.
    Free, no API key required.
    """
    today = datetime.utcnow().date().isoformat()
    use_archive = start_date < today

    url = OPEN_METEO_HISTORICAL_URL if use_archive else OPEN_METEO_URL
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "temperature_2m_max,temperature_2m_min",
        "start_date": start_date,
        "end_date": end_date,
        "timezone": "auto",
    }

    resp = requests.get(url, params=params, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    daily = data["daily"]
    records = []
    for i, date_str in enumerate(daily["time"]):
        t_max = daily["temperature_2m_max"][i]
        t_min = daily["temperature_2m_min"][i]
        if t_max is None or t_min is None:
            continue
        records.append(DailyWeather(
            date=date_str, t_max=t_max, t_min=t_min,
            t_mean=(t_max + t_min) / 2.0,
        ))
    return records


# ---------------------------------------------------------------------------
# Database layer (SQLite, works with Android Room or standalone)
# ---------------------------------------------------------------------------

DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_weather (
    date TEXT PRIMARY KEY,
    lat REAL,
    lon REAL,
    t_max REAL,
    t_min REAL,
    t_mean REAL,
    source TEXT DEFAULT 'open-meteo'
);

CREATE TABLE IF NOT EXISTS pest_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pest_key TEXT NOT NULL,
    biofix_date TEXT NOT NULL,
    lat REAL,
    lon REAL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS gdd_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES pest_sessions(id),
    date TEXT NOT NULL,
    daily_gdd REAL,
    accumulated_gdd REAL
);
"""


class WeatherDatabase:
    def __init__(self, db_path: str = ":memory:"):
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.executescript(DB_SCHEMA)
        self.conn.commit()

    def upsert_weather(self, records: List[DailyWeather], lat: float, lon: float):
        rows = [(r.date, lat, lon, r.t_max, r.t_min, r.t_mean) for r in records]
        self.conn.executemany(
            "INSERT OR REPLACE INTO daily_weather(date,lat,lon,t_max,t_min,t_mean) "
            "VALUES (?,?,?,?,?,?)", rows
        )
        self.conn.commit()

    def get_weather(self, start_date: str, end_date: str) -> List[DailyWeather]:
        cur = self.conn.execute(
            "SELECT date, t_max, t_min FROM daily_weather "
            "WHERE date >= ? AND date <= ? ORDER BY date",
            (start_date, end_date)
        )
        return [
            DailyWeather(date=row[0], t_max=row[1], t_min=row[2],
                         t_mean=(row[1]+row[2])/2)
            for row in cur.fetchall()
        ]

    def has_weather(self, start_date: str, end_date: str) -> bool:
        cur = self.conn.execute(
            "SELECT COUNT(*) FROM daily_weather WHERE date >= ? AND date <= ?",
            (start_date, end_date)
        )
        return cur.fetchone()[0] > 0

    def close(self):
        self.conn.close()


# ---------------------------------------------------------------------------
# Main engine (callable from Chaquopy / Android)
# ---------------------------------------------------------------------------

class BioticDefenseEngine:
    """
    Main pest forecasting engine.
    Thread-safe for use within Chaquopy on Android.
    """

    def __init__(self, db_path: str = ":memory:"):
        self.db = WeatherDatabase(db_path)
        logger.info(f"BioticDefenseEngine initialized with db: {db_path}")

    def sync_weather(self, lat: float, lon: float, days_back: int = 90,
                     days_forward: int = 14) -> int:
        """
        Download and cache weather data. Call when online.
        Returns number of records synced.
        """
        start = (datetime.utcnow().date() - timedelta(days=days_back)).isoformat()
        end = (datetime.utcnow().date() + timedelta(days=days_forward)).isoformat()

        # Historical data
        today = datetime.utcnow().date().isoformat()
        records = []
        try:
            hist = fetch_weather_from_api(lat, lon, start, today)
            records.extend(hist)
        except Exception as e:
            logger.warning(f"Historical weather fetch failed: {e}")

        # Forecast data
        try:
            fcast = fetch_weather_from_api(lat, lon, today, end)
            records.extend(fcast)
        except Exception as e:
            logger.warning(f"Forecast weather fetch failed: {e}")

        self.db.upsert_weather(records, lat, lon)
        logger.info(f"Synced {len(records)} weather records")
        return len(records)

    def get_pest_alerts(
        self,
        pest: str,
        biofix_date: str,
        lat: float,
        lon: float,
        as_of_date: Optional[str] = None,
    ) -> Dict:
        """
        Compute GDD accumulation from biofix_date to today and return alerts.

        Returns a dict suitable for JSON serialization (Chaquopy-safe).
        """
        if pest not in PEST_REGISTRY:
            raise ValueError(f"Unknown pest '{pest}'. Available: {list(PEST_REGISTRY.keys())}")

        params = PEST_REGISTRY[pest]
        today = as_of_date or datetime.utcnow().date().isoformat()

        # Fetch weather from DB
        weather = self.db.get_weather(biofix_date, today)
        if not weather:
            # Try to fetch on the fly (if online)
            logger.info("No cached weather found. Attempting live fetch.")
            try:
                weather = fetch_weather_from_api(lat, lon, biofix_date, today)
                self.db.upsert_weather(weather, lat, lon)
            except Exception as e:
                logger.error(f"Weather fetch failed: {e}")
                return {"error": f"No weather data available: {e}", "alerts": []}

        # Calculate GDD series
        gdd_series = calculate_accumulated_gdd(
            weather, t_base=params["t_base"], t_upper=params["t_upper"]
        )

        # Current state
        if not gdd_series:
            return {"accumulated_gdd": 0, "alerts": [], "forecast": []}

        last_date, last_daily_gdd, current_gdd = gdd_series[-1]

        # Find active alerts
        alerts = find_active_windows(
            accumulated_gdd=current_gdd,
            action_windows=params["action_windows"],
            pest_name=params["name"],
            current_date=today,
            days_from_biofix=len(gdd_series),
        )

        # Next action preview
        next_window = None
        for w in params["action_windows"]:
            if w["dd_start"] > current_gdd:
                dd_remaining = w["dd_start"] - current_gdd
                # Estimate days using recent GDD rate
                recent_rate = (
                    np.mean([g[1] for g in gdd_series[-7:]])
                    if len(gdd_series) >= 7 else last_daily_gdd
                )
                days_est = int(dd_remaining / recent_rate) if recent_rate > 0 else 999
                next_window = {
                    "stage": w["stage"],
                    "dd_until": round(dd_remaining, 1),
                    "estimated_days": days_est,
                    "estimated_date": (
                        datetime.strptime(today, "%Y-%m-%d") + timedelta(days=days_est)
                    ).strftime("%Y-%m-%d"),
                    "action": w["action"],
                    "severity": w["severity"],
                }
                break

        return {
            "pest": params["name"],
            "scientific": params["scientific"],
            "crop": params["crop"],
            "biofix_date": biofix_date,
            "as_of_date": today,
            "days_from_biofix": len(gdd_series),
            "accumulated_gdd": round(current_gdd, 1),
            "t_base": params["t_base"],
            "t_upper": params["t_upper"],
            "generation_dd": params["generation_dd"],
            "generation_number": int(current_gdd // params["generation_dd"]) + 1,
            "active_alerts": [asdict(a) for a in alerts],
            "next_action_window": next_window,
            "gdd_series": [
                {"date": s[0], "daily_gdd": round(s[1], 2), "accumulated_gdd": round(s[2], 1)}
                for s in gdd_series
            ],
        }

    def get_all_alerts(self, biofix_dates: Dict[str, str],
                       lat: float, lon: float) -> List[Dict]:
        """Run alerts for multiple pest/biofix pairs simultaneously."""
        results = []
        for pest, biofix in biofix_dates.items():
            try:
                result = self.get_pest_alerts(pest, biofix, lat, lon)
                results.append(result)
            except Exception as e:
                logger.error(f"Error for pest {pest}: {e}")
        return results

    def get_available_pests(self) -> List[Dict]:
        """Return pest registry metadata (for UI population)."""
        return [
            {
                "key": k,
                "name": v["name"],
                "scientific": v["scientific"],
                "crop": v["crop"],
                "biofix_description": v["biofix_description"],
            }
            for k, v in PEST_REGISTRY.items()
        ]

    def close(self):
        self.db.close()


# ---------------------------------------------------------------------------
# CLI / test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    print("=== Sovereign Stack - Module II: Biotic Defense Grid ===\n")

    engine = BioticDefenseEngine(db_path=":memory:")

    lat, lon = 21.1458, 79.0882  # Nagpur (cotton belt, Maharashtra)

    print("Syncing weather data from Open-Meteo...")
    count = engine.sync_weather(lat=lat, lon=lon, days_back=120, days_forward=14)
    print(f"  Synced {count} daily records.\n")

    # Pink Bollworm scenario (cotton sown ~90 days ago)
    biofix_pbw = (datetime.utcnow().date() - timedelta(days=90)).isoformat()
    print(f"--- Pink Bollworm (Biofix: {biofix_pbw}) ---")
    result = engine.get_pest_alerts("pink_bollworm", biofix_pbw, lat, lon)
    print(f"  Accumulated GDD : {result['accumulated_gdd']} °D")
    print(f"  Generation      : {result['generation_number']}")
    if result["active_alerts"]:
        for alert in result["active_alerts"]:
            print(f"  ⚠ [{alert['severity'].upper()}] {alert['stage']}: {alert['action']}")
    else:
        print("  No active alerts at this time.")
    if result["next_action_window"]:
        nxt = result["next_action_window"]
        print(f"  Next: {nxt['stage']} in ~{nxt['estimated_days']} days "
              f"({nxt['estimated_date']}) — {nxt['dd_until']} °D away")

    print()

    # Fall Armyworm scenario (maize emerged ~45 days ago)
    biofix_faw = (datetime.utcnow().date() - timedelta(days=45)).isoformat()
    print(f"--- Fall Armyworm (Biofix: {biofix_faw}) ---")
    result2 = engine.get_pest_alerts("fall_armyworm", biofix_faw, lat, lon)
    print(f"  Accumulated GDD : {result2['accumulated_gdd']} °D")
    if result2["active_alerts"]:
        for alert in result2["active_alerts"]:
            print(f"  ⚠ [{alert['severity'].upper()}] {alert['stage']}: {alert['action']}")
    else:
        print("  No active alerts.")

    engine.close()
    print("\nDone.")
