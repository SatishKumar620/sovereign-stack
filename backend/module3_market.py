"""
Sovereign Stack - Module III: Market Arbitrage Engine
======================================================
Automated Agmarknet data liberation pipeline + spatial arbitrage calculator.

Components:
  1. AgmarknetScraper  - Headless ASP.NET scraper using requests + pandas
  2. MarketArbitrageEngine - Net Realizable Price calculator with seasonality
  3. Lambda handler for AWS EventBridge-triggered daily runs

Deploy:
  - As AWS Lambda (Python 3.9, triggered by EventBridge at 18:00 IST daily)
  - Output: JSON files to public S3 bucket for mobile app consumption

Architecture:
  - No Selenium/Playwright required (requests-only ASP.NET state handling)
  - pandas.read_html() for robust table parsing
  - S3 as static JSON CDN (zero egress cost for small files)

Local test:
  python module3_market.py --state MH --commodity Maize --days 7
"""

import json
import logging
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, asdict

import requests
import pandas as pd

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

AGMARKNET_BASE = "https://agmarknet.gov.in"
AGMARKNET_REPORT_URL = f"{AGMARKNET_BASE}/PriceAndArrivals/DatewiseCommodityReport.aspx"

# State codes used by Agmarknet (common ones)
STATE_CODES = {
    "Maharashtra": "MH", "Karnataka": "KA", "Madhya Pradesh": "MP",
    "Rajasthan": "RJ", "Punjab": "PB", "Haryana": "HR",
    "Uttar Pradesh": "UP", "Gujarat": "GJ", "Andhra Pradesh": "AP",
    "Telangana": "TS", "Tamil Nadu": "TN", "West Bengal": "WB",
}

# Commodity codes (a subset; full list available from Agmarknet dropdown)
COMMODITY_CODES = {
    "Maize": "23", "Cotton": "57", "Wheat": "1", "Rice": "2",
    "Tomato": "78", "Onion": "25", "Potato": "24", "Soybean": "83",
    "Jowar": "15", "Bajra": "16",
}

# Transport cost estimate (₹ per km per metric tonne)
DEFAULT_TRANSPORT_COST_PER_KM_PER_TONNE = 15.0

# Seasonality: months of typical price peaks per commodity
PRICE_SEASONALITY = {
    "Maize":  {"peak_months": [3, 4, 5], "trough_months": [10, 11, 12]},
    "Wheat":  {"peak_months": [5, 6, 7], "trough_months": [11, 12, 1]},
    "Cotton": {"peak_months": [7, 8, 9], "trough_months": [1, 2, 3]},
    "Onion":  {"peak_months": [5, 6, 7], "trough_months": [11, 12, 1]},
    "Tomato": {"peak_months": [6, 7, 8], "trough_months": [12, 1, 2]},
}


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class MandiPrice:
    state: str
    district: str
    mandi_name: str
    commodity: str
    variety: str
    grade: str
    arrival_tonnes: float
    min_price_per_quintal: float  # ₹/quintal (100 kg)
    max_price_per_quintal: float
    modal_price_per_quintal: float
    date: str

    @property
    def price_per_tonne(self):
        return self.modal_price_per_quintal * 10  # quintal → tonne

    def to_dict(self):
        d = asdict(self)
        d["price_per_tonne"] = self.price_per_tonne
        return d


@dataclass
class ArbitrageOpportunity:
    mandi_name: str
    state: str
    distance_km: float
    modal_price_per_quintal: float
    transport_cost_per_quintal: float
    net_realizable_price: float  # ₹/quintal
    profit_vs_nearest: float     # ₹/quintal vs best nearby mandi
    worth_travelling: bool
    lat: Optional[float] = None
    lon: Optional[float] = None


# ---------------------------------------------------------------------------
# ASP.NET ViewState scraper
# ---------------------------------------------------------------------------

class AgmarknetScraper:
    """
    Scrapes Agmarknet's DatewiseCommodityReport using requests.
    Handles ASP.NET __VIEWSTATE and session cookies automatically.
    """

    def __init__(self, timeout: int = 30):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 11; Pixel 5) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Mobile Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-IN,en;q=0.9",
        })
        self.timeout = timeout
        self._viewstate = None
        self._eventvalidation = None

    def _extract_asp_fields(self, html: str) -> Dict[str, str]:
        """Extract __VIEWSTATE, __EVENTVALIDATION, and other hidden fields."""
        fields = {}
        for field_name in ["__VIEWSTATE", "__EVENTVALIDATION",
                            "__VIEWSTATEGENERATOR", "__SCROLLPOSITIONX",
                            "__SCROLLPOSITIONY"]:
            match = re.search(
                rf'<input[^>]+name="{re.escape(field_name)}"[^>]+value="([^"]*)"',
                html, re.IGNORECASE
            )
            if match:
                fields[field_name] = match.group(1)
        return fields

    def _initial_get(self) -> Dict[str, str]:
        """Perform GET to retrieve session cookies and ViewState."""
        logger.info(f"GET {AGMARKNET_REPORT_URL}")
        resp = self.session.get(AGMARKNET_REPORT_URL, timeout=self.timeout)
        resp.raise_for_status()
        return self._extract_asp_fields(resp.text)

    def fetch_prices(
        self,
        state_code: str,
        commodity_name: str,
        date_str: str,
        retries: int = 3,
    ) -> Optional[pd.DataFrame]:
        """
        Scrape Agmarknet for prices of a commodity in a state on a given date.

        Args:
            state_code: e.g. "MH" for Maharashtra
            commodity_name: e.g. "Maize", "Cotton"
            date_str: "DD-MMM-YYYY" format (e.g. "08-Mar-2026")
            retries: Number of retry attempts on failure

        Returns:
            pandas DataFrame with columns: State, District, Mandi, Commodity,
            Variety, Grade, Arrivals, Min Price, Max Price, Modal Price, Date
        """
        commodity_code = COMMODITY_CODES.get(commodity_name)
        if not commodity_code:
            raise ValueError(f"Unknown commodity: {commodity_name}. "
                             f"Available: {list(COMMODITY_CODES.keys())}")

        for attempt in range(retries):
            try:
                # Step 1: GET to obtain ViewState
                asp_fields = self._initial_get()
                if not asp_fields.get("__VIEWSTATE"):
                    raise ValueError("Failed to extract __VIEWSTATE from Agmarknet")

                # Step 2: POST with form data
                payload = {
                    **asp_fields,
                    "ctl00$cphBody$ddlState": state_code,
                    "ctl00$cphBody$ddlCommodity": commodity_code,
                    "ctl00$cphBody$txtDate": date_str,
                    "ctl00$cphBody$btnSubmit": "Submit",
                    "__EVENTTARGET": "",
                    "__EVENTARGUMENT": "",
                }

                logger.info(f"POST for {commodity_name}/{state_code} on {date_str}")
                resp = self.session.post(
                    AGMARKNET_REPORT_URL, data=payload, timeout=self.timeout
                )
                resp.raise_for_status()

                # Step 3: Parse HTML tables
                try:
                    tables = pd.read_html(resp.text, flavor="lxml")
                except ValueError:
                    logger.warning(f"No tables found in response (attempt {attempt+1})")
                    if attempt < retries - 1:
                        time.sleep(2 ** attempt)
                        continue
                    return None

                # Find the data table (typically the largest one with price columns)
                df = None
                for table in tables:
                    cols = [str(c).lower() for c in table.columns]
                    if any("price" in c or "mandi" in c or "modal" in c for c in cols):
                        df = table
                        break

                if df is None and tables:
                    df = tables[0]  # fallback to first table

                if df is None:
                    return None

                df = self._clean_dataframe(df, commodity_name, date_str)
                logger.info(f"  → {len(df)} records scraped")
                return df

            except requests.RequestException as e:
                logger.warning(f"Request failed (attempt {attempt+1}): {e}")
                if attempt < retries - 1:
                    time.sleep(2 ** attempt)

        logger.error("All retry attempts failed")
        return None

    def _clean_dataframe(self, df: pd.DataFrame,
                         commodity: str, date_str: str) -> pd.DataFrame:
        """Standardize column names and remove garbage rows."""
        # Normalize column names
        col_map = {}
        for col in df.columns:
            cl = str(col).lower()
            if "state" in cl:         col_map[col] = "state"
            elif "district" in cl:    col_map[col] = "district"
            elif "market" in cl or "mandi" in cl: col_map[col] = "mandi"
            elif "commodity" in cl:   col_map[col] = "commodity"
            elif "variety" in cl:     col_map[col] = "variety"
            elif "grade" in cl:       col_map[col] = "grade"
            elif "arrival" in cl:     col_map[col] = "arrivals_tonnes"
            elif "min" in cl:         col_map[col] = "min_price"
            elif "max" in cl:         col_map[col] = "max_price"
            elif "modal" in cl:       col_map[col] = "modal_price"
            elif "date" in cl:        col_map[col] = "date"
        df = df.rename(columns=col_map)

        # Fill defaults
        if "commodity" not in df.columns:
            df["commodity"] = commodity
        if "date" not in df.columns:
            df["date"] = date_str

        # Convert price columns to numeric
        for col in ["min_price", "max_price", "modal_price", "arrivals_tonnes"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        # Remove rows with zero/null modal price or obviously wrong data
        if "modal_price" in df.columns:
            df = df[df["modal_price"] > 0].copy()
            # Remove extreme outliers (>3x median or <0.1x median)
            median = df["modal_price"].median()
            df = df[(df["modal_price"] > 0.1 * median) &
                    (df["modal_price"] < 5.0 * median)]

        return df.dropna(subset=["modal_price"] if "modal_price" in df.columns else [])

    def fetch_date_range(
        self,
        state_code: str,
        commodity_name: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        """Fetch prices for a date range, combining daily results."""
        all_frames = []
        current = datetime.strptime(start_date, "%Y-%m-%d")
        end = datetime.strptime(end_date, "%Y-%m-%d")

        while current <= end:
            date_fmt = current.strftime("%d-%b-%Y")  # Agmarknet format
            df = self.fetch_prices(state_code, commodity_name, date_fmt)
            if df is not None and not df.empty:
                df["_date_raw"] = current.strftime("%Y-%m-%d")
                all_frames.append(df)
            current += timedelta(days=1)
            time.sleep(0.5)  # polite scraping

        return pd.concat(all_frames, ignore_index=True) if all_frames else pd.DataFrame()


# ---------------------------------------------------------------------------
# Spatial arbitrage calculator
# ---------------------------------------------------------------------------

# Approximate GPS coordinates for major Indian mandi centres
MANDI_COORDINATES = {
    # Maharashtra
    "Nagpur": (21.1458, 79.0882), "Pune": (18.5204, 73.8567),
    "Mumbai": (19.0760, 72.8777), "Nashik": (19.9975, 73.7898),
    "Aurangabad": (19.8762, 75.3433), "Amravati": (20.9374, 77.7796),
    "Solapur": (17.6868, 75.9064), "Kolhapur": (16.7050, 74.2433),
    # Karnataka
    "Bangalore": (12.9716, 77.5946), "Hubli": (15.3647, 75.1240),
    "Davangere": (14.4664, 75.9218), "Hassan": (13.0069, 76.1004),
    # Madhya Pradesh
    "Indore": (22.7196, 75.8577), "Bhopal": (23.2599, 77.4126),
    "Ujjain": (23.1765, 75.7885), "Jabalpur": (23.1815, 79.9864),
    # Andhra Pradesh / Telangana
    "Hyderabad": (17.3850, 78.4867), "Guntur": (16.3067, 80.4365),
    "Kurnool": (15.8281, 78.0373), "Warangal": (17.9689, 79.5941),
    # Rajasthan
    "Jaipur": (26.9124, 75.7873), "Jodhpur": (26.2389, 73.0243),
    "Kota": (25.2138, 75.8648), "Bikaner": (28.0229, 73.3119),
    # Punjab / Haryana
    "Ludhiana": (30.9010, 75.8573), "Amritsar": (31.6340, 74.8723),
    "Ambala": (30.3752, 76.7821), "Hisar": (29.1492, 75.7217),
}


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres."""
    R = 6371.0
    φ1, φ2 = math.radians(lat1), math.radians(lat2)
    Δφ = math.radians(lat2 - lat1)
    Δλ = math.radians(lon2 - lon1)
    a = math.sin(Δφ/2)**2 + math.cos(φ1)*math.cos(φ2)*math.sin(Δλ/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))


class MarketArbitrageEngine:
    """
    Calculates Net Realizable Price (NRP) for each mandi and ranks opportunities.
    Runs locally on-device from cached JSON data.
    """

    def __init__(self, transport_cost_per_km_per_tonne: float = DEFAULT_TRANSPORT_COST_PER_KM_PER_TONNE):
        self.transport_cost = transport_cost_per_km_per_tonne

    def calculate_nrp(
        self,
        farmer_lat: float,
        farmer_lon: float,
        market_data: List[Dict],
        commodity: str,
        quantity_tonnes: float = 1.0,
    ) -> List[ArbitrageOpportunity]:
        """
        Compute Net Realizable Price for each mandi.

        NRP = Modal_Price - Transport_Cost_per_quintal
        where Transport_Cost_per_quintal = distance_km * ₹15/km/tonne / 10

        Returns list sorted by NRP descending.
        """
        opportunities = []

        for market in market_data:
            mandi = market.get("mandi", market.get("market", "Unknown"))
            modal = market.get("modal_price", market.get("modal_price_per_quintal", 0))
            if not modal or modal <= 0:
                continue

            # Get coordinates
            mandi_coords = MANDI_COORDINATES.get(mandi)
            if mandi_coords is None:
                # Try district match
                district = market.get("district", "")
                mandi_coords = MANDI_COORDINATES.get(district)

            if mandi_coords is None:
                dist = 50.0  # default estimate if unknown
            else:
                dist = haversine_km(farmer_lat, farmer_lon, *mandi_coords)

            # Transport cost: ₹/km/tonne → ₹/quintal
            transport_per_quintal = (dist * self.transport_cost * quantity_tonnes) / 10.0
            nrp = modal - transport_per_quintal

            opportunities.append(ArbitrageOpportunity(
                mandi_name=mandi,
                state=market.get("state", ""),
                distance_km=round(dist, 1),
                modal_price_per_quintal=round(modal, 2),
                transport_cost_per_quintal=round(transport_per_quintal, 2),
                net_realizable_price=round(nrp, 2),
                profit_vs_nearest=0.0,  # computed below
                worth_travelling=False,  # computed below
                lat=mandi_coords[0] if mandi_coords else None,
                lon=mandi_coords[1] if mandi_coords else None,
            ))

        opportunities.sort(key=lambda x: x.net_realizable_price, reverse=True)

        # Compute profit vs best local mandi (within 30km)
        local = [o for o in opportunities if o.distance_km <= 30]
        best_local_nrp = local[0].net_realizable_price if local else 0

        for opp in opportunities:
            opp.profit_vs_nearest = round(opp.net_realizable_price - best_local_nrp, 2)
            # Worth travelling if profit > ₹50/quintal
            opp.worth_travelling = (opp.profit_vs_nearest > 50 and opp.distance_km > 30)

        return opportunities

    def seasonality_analysis(self, commodity: str, price_history: List[Dict]) -> Dict:
        """
        Analyse price trend against historical seasonal norms.
        Returns: current position (above/below seasonal average) and recommendation.
        """
        if not price_history:
            return {"error": "Insufficient price history"}

        df = pd.DataFrame(price_history)
        if "modal_price" not in df.columns or "date" not in df.columns:
            return {"error": "Missing required columns"}

        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df = df.dropna(subset=["date"])
        df["month"] = df["date"].dt.month
        df["week_of_year"] = df["date"].dt.isocalendar().week

        current_price = df["modal_price"].iloc[-1]
        current_month = df["date"].iloc[-1].month
        current_week = df["date"].iloc[-1].isocalendar()[1]

        # 3-year weekly average (if enough data)
        weekly_avg = df.groupby("week_of_year")["modal_price"].mean()
        try:
            seasonal_avg = float(weekly_avg.loc[current_week])
        except KeyError:
            seasonal_avg = float(df["modal_price"].mean())

        pct_vs_seasonal = ((current_price - seasonal_avg) / seasonal_avg) * 100

        # Seasonality hint from registry
        season_info = PRICE_SEASONALITY.get(commodity, {})
        peak_months = season_info.get("peak_months", [])
        trough_months = season_info.get("trough_months", [])

        if current_month in peak_months:
            season_position = "PEAK - prices typically high this period"
        elif current_month in trough_months:
            season_position = "TROUGH - prices typically low this period"
        else:
            season_position = "MID-SEASON"

        if pct_vs_seasonal > 15:
            hold_sell = "SELL NOW - price is significantly above seasonal average"
        elif pct_vs_seasonal < -15:
            hold_sell = "HOLD if storage available - price below seasonal average"
        else:
            hold_sell = "NEUTRAL - price near seasonal average. Sell based on cash needs."

        # 30-day trend
        last_30 = df.tail(30)["modal_price"]
        trend_pct = ((last_30.iloc[-1] - last_30.iloc[0]) / last_30.iloc[0] * 100
                     if len(last_30) > 1 else 0)

        return {
            "current_price_per_quintal": round(current_price, 2),
            "seasonal_average_per_quintal": round(seasonal_avg, 2),
            "pct_vs_seasonal_average": round(pct_vs_seasonal, 1),
            "season_position": season_position,
            "30_day_trend_pct": round(trend_pct, 1),
            "hold_or_sell_recommendation": hold_sell,
            "data_points_analysed": len(df),
        }


# ---------------------------------------------------------------------------
# AWS Lambda handler (triggered by EventBridge at 18:00 IST daily)
# ---------------------------------------------------------------------------

def upload_to_s3(data: dict, s3_key: str, bucket: str):
    """Upload JSON to S3. Requires boto3 (available in Lambda by default)."""
    try:
        import boto3
        s3 = boto3.client("s3")
        s3.put_object(
            Bucket=bucket,
            Key=s3_key,
            Body=json.dumps(data, ensure_ascii=False),
            ContentType="application/json",
            CacheControl="max-age=3600",
        )
        logger.info(f"Uploaded s3://{bucket}/{s3_key}")
    except Exception as e:
        logger.error(f"S3 upload failed: {e}")


def lambda_handler(event, context):
    """
    EventBridge daily trigger handler.
    Scrapes Agmarknet for configured state/commodity pairs and uploads to S3.
    """
    S3_BUCKET = os.environ.get("MARKET_DATA_BUCKET", "sovereign-stack-market-data")

    # Configuration: which state/commodity pairs to scrape
    SCRAPE_CONFIG = [
        {"state": "MH", "commodity": "Maize"},
        {"state": "MH", "commodity": "Cotton"},
        {"state": "MP", "commodity": "Wheat"},
        {"state": "MP", "commodity": "Soybean"},
        {"state": "KA", "commodity": "Maize"},
        {"state": "AP", "commodity": "Cotton"},
        {"state": "RJ", "commodity": "Wheat"},
    ]

    today = datetime.now()
    date_fmt = today.strftime("%d-%b-%Y")
    date_iso = today.strftime("%Y-%m-%d")

    scraper = AgmarknetScraper()
    results = {"scraped_at": datetime.utcnow().isoformat(), "markets": []}

    for config in SCRAPE_CONFIG:
        state = config["state"]
        commodity = config["commodity"]
        logger.info(f"Scraping {commodity}/{state} for {date_fmt}")

        df = scraper.fetch_prices(state, commodity, date_fmt)
        if df is not None and not df.empty:
            records = df.to_dict(orient="records")
            results["markets"].append({
                "state": state, "commodity": commodity,
                "date": date_iso, "records": records,
                "record_count": len(records),
            })

            # Upload individual file
            s3_key = f"markets/{state.lower()}/{commodity.lower()}/{date_iso}.json"
            upload_to_s3({"state": state, "commodity": commodity,
                          "date": date_iso, "records": records}, s3_key, S3_BUCKET)

    # Upload manifest
    upload_to_s3(results, "markets/latest_manifest.json", S3_BUCKET)

    return {
        "statusCode": 200,
        "body": json.dumps({
            "markets_scraped": len(results["markets"]),
            "total_records": sum(m["record_count"] for m in results["markets"]),
        })
    }


# ---------------------------------------------------------------------------
# CLI test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Agmarknet Market Arbitrage Engine")
    parser.add_argument("--state", default="MH", help="State code (e.g. MH)")
    parser.add_argument("--commodity", default="Maize", help="Commodity name")
    parser.add_argument("--days", type=int, default=3, help="Days back to scrape")
    parser.add_argument("--lat", type=float, default=21.1458, help="Farm latitude")
    parser.add_argument("--lon", type=float, default=79.0882, help="Farm longitude")
    args = parser.parse_args()

    print(f"=== Sovereign Stack - Module III: Market Arbitrage Engine ===")
    print(f"Scraping {args.commodity} prices in {args.state} for last {args.days} days...\n")

    end = datetime.now().date()
    start = end - timedelta(days=args.days)

    scraper = AgmarknetScraper()
    df = scraper.fetch_date_range(
        args.state, args.commodity,
        start.isoformat(), end.isoformat()
    )

    if df.empty:
        print("No data scraped. (Agmarknet may be unreachable or no data for this date range.)")
        print("Generating synthetic demonstration data...")

        # Synthetic demo
        import random
        demo_mandis = ["Nagpur", "Amravati", "Wardha", "Yavatmal", "Akola"]
        demo_records = []
        for m in demo_mandis:
            base = random.uniform(1800, 2500)
            demo_records.append({
                "mandi": m, "state": args.state,
                "commodity": args.commodity,
                "modal_price": round(base, 2),
                "min_price": round(base * 0.92, 2),
                "max_price": round(base * 1.08, 2),
                "arrivals_tonnes": round(random.uniform(50, 500), 1),
                "date": end.isoformat(),
            })

        engine = MarketArbitrageEngine()
        opps = engine.calculate_nrp(args.lat, args.lon, demo_records, args.commodity)

        print(f"\nArbitrage Opportunities (sorted by Net Realizable Price):")
        print(f"{'Mandi':<15} {'Dist(km)':>8} {'Modal ₹/q':>10} {'Transport':>10} {'NRP ₹/q':>10} {'vs.Local':>10}")
        print("-" * 68)
        for o in opps:
            flag = " ✓ WORTH IT" if o.worth_travelling else ""
            print(f"{o.mandi_name:<15} {o.distance_km:>8.0f} {o.modal_price_per_quintal:>10.0f} "
                  f"{o.transport_cost_per_quintal:>10.0f} {o.net_realizable_price:>10.0f} "
                  f"{o.profit_vs_nearest:>+10.0f}{flag}")
    else:
        print(f"Scraped {len(df)} records.")
        if "modal_price" in df.columns:
            print(f"\nPrice summary (₹/quintal):")
            print(df["modal_price"].describe().round(2))
