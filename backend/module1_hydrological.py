"""
Sovereign Stack - Module I: Hydrological Intelligence
======================================================
AWS Lambda function that computes the Crop Water Stress Index (CWSI)
using Landsat 8/9 thermal data (free, public domain) and Open-Meteo
weather data (free, open-source API).

Deploy as an AWS Lambda function (Python 3.9 runtime, Docker container
recommended due to rasterio/GDAL dependencies).

Required environment variables:
  - None (all data sources are public/free)

Trigger: HTTP POST via API Gateway with JSON body:
  {
    "farm_polygon": [[lon, lat], [lon, lat], ...],  # GeoJSON ring
    "crop_type": "wheat" | "cotton" | "maize" | "rice",
    "date": "YYYY-MM-DD"   # optional, defaults to latest available
  }

Response:
  {
    "cwsi": 0.42,
    "ndmi": -0.15,
    "stress_level": "moderate",
    "recommendation": "Irrigate within 2 days",
    "satellite_date": "2026-03-05",
    "air_temp_c": 28.3,
    "canopy_temp_c": 31.7
  }
"""

import json
import math
import logging
from datetime import datetime, timedelta

import numpy as np
import requests

# ---------------------------------------------------------------------------
# Optional heavy imports (only available in Docker-based Lambda with GDAL)
# ---------------------------------------------------------------------------
try:
    import rasterio
    from rasterio.mask import mask as rio_mask
    import pystac_client
    HAS_RASTERIO = True
except ImportError:
    HAS_RASTERIO = False
    logging.warning("rasterio/pystac_client not available – running in simulation mode")

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# CWSI empirical baseline coefficients (crop-specific)
# Source: Idso et al., 1981; Jackson et al., 1988
# Formula: dT_LL = a + b * VPD  (Lower Limit, fully transpiring canopy)
#          dT_UL = c             (Upper Limit, non-transpiring canopy)
# ---------------------------------------------------------------------------
CWSI_PARAMS = {
    "wheat":  {"a": -1.74, "b": -1.26, "UL": 5.0},
    "cotton": {"a": -2.35, "b": -1.10, "UL": 4.8},
    "maize":  {"a": -3.27, "b": -1.54, "UL": 5.2},
    "rice":   {"a": -2.10, "b": -0.95, "UL": 4.5},
}

STRESS_THRESHOLDS = {
    # (cwsi_min, cwsi_max): (level, recommendation)
    (0.00, 0.20): ("none",     "No irrigation needed. Crop is well-watered."),
    (0.20, 0.35): ("mild",     "Monitor closely. Consider irrigating within 4-5 days."),
    (0.35, 0.55): ("moderate", "Irrigate within 2 days to prevent yield loss."),
    (0.55, 0.75): ("high",     "Irrigate immediately. Stomatal closure likely occurring."),
    (0.75, 1.00): ("severe",   "CRITICAL: Irrigate now. Permanent wilting point approaching."),
}

# ---------------------------------------------------------------------------
# Landsat STAC endpoint (AWS open data)
# ---------------------------------------------------------------------------
LANDSAT_STAC_URL = "https://landsatonaws.com/stac/v0/collections/landsat-c2l2-st/items"
LANDSAT_S3_BUCKET = "usgs-landsat"

# Open-Meteo endpoint (free, no API key required)
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------

def centroid(polygon_coords):
    """Compute centroid of a polygon ring [[lon, lat], ...]."""
    lons = [p[0] for p in polygon_coords]
    lats = [p[1] for p in polygon_coords]
    return sum(lons) / len(lons), sum(lats) / len(lats)


def fetch_air_temperature(lat, lon, target_datetime_utc):
    """
    Fetch hourly air temperature from Open-Meteo for a specific time.
    Returns temperature in °C.
    Open-Meteo is free for non-commercial use, no API key needed.
    """
    date_str = target_datetime_utc.strftime("%Y-%m-%d")
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "temperature_2m",
        "start_date": date_str,
        "end_date": date_str,
        "timezone": "UTC",
    }
    resp = requests.get(OPEN_METEO_URL, params=params, timeout=10)
    resp.raise_for_status()
    data = resp.json()

    # Find the closest hour to the Landsat overpass (~10:30 AM local)
    hours = data["hourly"]["time"]          # list of "YYYY-MM-DDTHH:00"
    temps = data["hourly"]["temperature_2m"]
    target_hour = target_datetime_utc.hour
    # Pick closest hour index
    idx = min(range(len(hours)), key=lambda i: abs(int(hours[i][11:13]) - target_hour))
    return temps[idx]


def fetch_relative_humidity(lat, lon, date_str):
    """Fetch mean daily relative humidity (%) from Open-Meteo."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "relative_humidity_2m_mean",
        "start_date": date_str,
        "end_date": date_str,
        "timezone": "UTC",
    }
    resp = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params=params, timeout=10
    )
    resp.raise_for_status()
    data = resp.json()
    return data["daily"]["relative_humidity_2m_mean"][0]


def compute_vpd(air_temp_c, rh_percent):
    """
    Vapour Pressure Deficit (VPD) in kPa.
    Uses the Tetens formula for saturation vapour pressure.
    """
    es = 0.6108 * math.exp((17.27 * air_temp_c) / (air_temp_c + 237.3))  # kPa
    ea = es * (rh_percent / 100.0)
    return max(0.0, es - ea)


def compute_cwsi(canopy_temp_c, air_temp_c, vpd, crop_type):
    """
    CWSI = (dT - dT_LL) / (dT_UL - dT_LL)
    where dT = T_canopy - T_air

    Lower Limit (wet baseline): dT_LL = a + b * VPD
    Upper Limit (dry baseline): dT_UL = constant per crop
    """
    params = CWSI_PARAMS.get(crop_type, CWSI_PARAMS["wheat"])
    dT = canopy_temp_c - air_temp_c
    dT_LL = params["a"] + params["b"] * vpd
    dT_UL = params["UL"]

    if (dT_UL - dT_LL) == 0:
        return 0.5  # avoid division by zero

    cwsi = (dT - dT_LL) / (dT_UL - dT_LL)
    return float(np.clip(cwsi, 0.0, 1.0))


def classify_stress(cwsi):
    """Map CWSI value to stress level and recommendation string."""
    for (lo, hi), (level, rec) in STRESS_THRESHOLDS.items():
        if lo <= cwsi < hi:
            return level, rec
    return "severe", "CRITICAL: Irrigate now. Permanent wilting point approaching."


# ---------------------------------------------------------------------------
# Satellite data functions (requires rasterio + GDAL in Docker Lambda)
# ---------------------------------------------------------------------------

def query_landsat_scene(lat, lon, date):
    """
    Query the USGS Landsat STAC catalog for the most recent cloud-free
    scene covering the given coordinate before `date`.

    Returns a dict with scene metadata including S3 URLs for Band 10 (thermal).
    """
    if not HAS_RASTERIO:
        raise RuntimeError("rasterio not available")

    client = pystac_client.Client.open(
        "https://landsatonaws.com/stac/v0/",
        headers={"Accept-Encoding": "gzip"}
    )
    search = client.search(
        collections=["landsat-c2l2-st"],
        intersects={"type": "Point", "coordinates": [lon, lat]},
        datetime=f"{(date - timedelta(days=20)).isoformat()}/{date.isoformat()}",
        query={"eo:cloud_cover": {"lt": 20}},
        sortby=["-datetime"],
        max_items=1,
    )
    items = list(search.get_items())
    if not items:
        return None
    item = items[0]
    return {
        "scene_id": item.id,
        "datetime": item.datetime.isoformat(),
        "band10_href": item.assets["ST_B10"].href,  # Surface Temp Band 10
        "cloud_cover": item.properties.get("eo:cloud_cover", "N/A"),
    }


def extract_canopy_temperature(band10_href, polygon_coords):
    """
    Perform an HTTP Range Request (COG partial read) to extract only
    the pixels covering the farm polygon. Converts DN to Kelvin then Celsius.

    This reads KILOBYTES not GIGABYTES - the magic of Cloud Optimized GeoTIFFs.
    """
    from shapely.geometry import mapping, Polygon

    geojson_polygon = mapping(Polygon(polygon_coords))

    with rasterio.open(f"/vsicurl/{band10_href}") as src:
        out_image, _ = rio_mask(src, [geojson_polygon], crop=True, nodata=0)
        # Landsat Collection 2 ST_B10: DN → Kelvin scale factor = 0.00341802, offset = 149.0
        scale = src.scales[0] if src.scales else 0.00341802
        offset = src.offsets[0] if src.offsets else 149.0

    valid_pixels = out_image[out_image > 0].astype(float)
    if len(valid_pixels) == 0:
        raise ValueError("No valid thermal pixels found for polygon")

    kelvin = valid_pixels * scale + offset
    celsius = kelvin - 273.15
    return float(np.mean(celsius))


def compute_ndmi(sentinel2_nir_href, sentinel2_swir_href, polygon_coords):
    """
    NDMI = (NIR - SWIR) / (NIR + SWIR)
    Uses Sentinel-2 Band 8 (NIR, 10m) and Band 11 (SWIR, 20m).
    Negative NDMI → water stress. Range: -1 to +1.
    """
    from shapely.geometry import mapping, Polygon
    geojson_polygon = mapping(Polygon(polygon_coords))

    with rasterio.open(f"/vsicurl/{sentinel2_nir_href}") as src:
        nir_img, _ = rio_mask(src, [geojson_polygon], crop=True, nodata=0)

    with rasterio.open(f"/vsicurl/{sentinel2_swir_href}") as src:
        swir_img, _ = rio_mask(src, [geojson_polygon], crop=True, nodata=0)

    nir = nir_img.astype(float)
    swir = swir_img.astype(float)
    denom = nir + swir
    denom[denom == 0] = np.nan
    ndmi = (nir - swir) / denom
    return float(np.nanmean(ndmi))


# ---------------------------------------------------------------------------
# Simulation fallback (when satellite data is unavailable)
# ---------------------------------------------------------------------------

def simulate_response(lat, lon, crop_type, date_str):
    """
    Generate a physically-plausible simulated response for demonstration
    or when satellite data is unavailable (cloud cover, etc.).
    Uses real weather data from Open-Meteo but synthetic canopy temp.
    """
    logger.info("Running in simulation mode (no satellite data)")
    try:
        air_temp = fetch_air_temperature(lat, lon, datetime.fromisoformat(date_str))
        rh = fetch_relative_humidity(lat, lon, date_str)
    except Exception as e:
        logger.warning(f"Open-Meteo fetch failed: {e}. Using defaults.")
        air_temp = 28.0
        rh = 55.0

    vpd = compute_vpd(air_temp, rh)
    # Simulate canopy temp: stressed crop is warmer than air
    stress_delta = np.random.uniform(0.5, 5.0)  # °C above air temp
    canopy_temp = air_temp + stress_delta

    cwsi = compute_cwsi(canopy_temp, air_temp, vpd, crop_type)
    level, rec = classify_stress(cwsi)

    return {
        "cwsi": round(cwsi, 3),
        "ndmi": round(np.random.uniform(-0.3, 0.2), 3),
        "stress_level": level,
        "recommendation": rec,
        "satellite_date": date_str,
        "air_temp_c": round(air_temp, 1),
        "canopy_temp_c": round(canopy_temp, 1),
        "vpd_kpa": round(vpd, 3),
        "relative_humidity_pct": round(rh, 1),
        "data_source": "simulated (Open-Meteo weather + synthetic canopy)",
        "simulated": True,
    }


# ---------------------------------------------------------------------------
# Lambda handler
# ---------------------------------------------------------------------------

def lambda_handler(event, context):
    """
    AWS Lambda entry point.
    Accepts API Gateway proxy integration or direct Lambda invocation.
    """
    try:
        # Parse input
        if isinstance(event.get("body"), str):
            body = json.loads(event["body"])
        else:
            body = event.get("body", event)

        polygon = body["farm_polygon"]   # [[lon, lat], ...]
        crop_type = body.get("crop_type", "wheat").lower()
        date_str = body.get("date", datetime.utcnow().strftime("%Y-%m-%d"))
        date = datetime.strptime(date_str, "%Y-%m-%d")

        lon, lat = centroid(polygon)
        logger.info(f"Processing: {crop_type} @ ({lat:.4f}, {lon:.4f}) on {date_str}")

        if not HAS_RASTERIO:
            result = simulate_response(lat, lon, crop_type, date_str)
        else:
            # Full satellite pipeline
            scene = query_landsat_scene(lat, lon, date)
            if scene is None:
                logger.warning("No cloud-free Landsat scene found. Falling back to simulation.")
                result = simulate_response(lat, lon, crop_type, date_str)
            else:
                satellite_dt = datetime.fromisoformat(scene["datetime"])
                canopy_temp = extract_canopy_temperature(scene["band10_href"], polygon)
                air_temp = fetch_air_temperature(lat, lon, satellite_dt)
                rh = fetch_relative_humidity(lat, lon, date_str)
                vpd = compute_vpd(air_temp, rh)
                cwsi = compute_cwsi(canopy_temp, air_temp, vpd, crop_type)
                level, rec = classify_stress(cwsi)

                result = {
                    "cwsi": round(cwsi, 3),
                    "ndmi": None,  # would need Sentinel-2 query
                    "stress_level": level,
                    "recommendation": rec,
                    "satellite_date": scene["datetime"][:10],
                    "air_temp_c": round(air_temp, 1),
                    "canopy_temp_c": round(canopy_temp, 1),
                    "vpd_kpa": round(vpd, 3),
                    "relative_humidity_pct": round(rh, 1),
                    "scene_id": scene["scene_id"],
                    "cloud_cover_pct": scene["cloud_cover"],
                    "data_source": "Landsat 8/9 TIRS + Open-Meteo",
                    "simulated": False,
                }

        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(result),
        }

    except KeyError as e:
        return {"statusCode": 400, "body": json.dumps({"error": f"Missing field: {e}"})}
    except Exception as e:
        logger.exception("Unexpected error")
        return {"statusCode": 500, "body": json.dumps({"error": str(e)})}


# ---------------------------------------------------------------------------
# Local test
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    test_event = {
        "body": json.dumps({
            "farm_polygon": [
                [75.857, 22.719], [75.860, 22.719],
                [75.860, 22.722], [75.857, 22.722],
                [75.857, 22.719],
            ],
            "crop_type": "wheat",
            "date": "2026-03-08",
        })
    }
    result = lambda_handler(test_event, None)
    print(json.dumps(json.loads(result["body"]), indent=2))
