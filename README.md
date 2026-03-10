# Sovereign Stack — Implementation
## Zero-Marginal-Cost Agronomic Intelligence for Smallholder Farmers

---

## What's in This Package

```
sovereign-stack/
├── frontend/
│   └── dashboard.html          ← Interactive web dashboard (open in browser)
│
└── backend/
    ├── module1_hydrological.py ← AWS Lambda: CWSI via Landsat + Open-Meteo
    ├── module2_biotic.py       ← Offline GDD pest engine (Android/Chaquopy ready)
    ├── module3_market.py       ← Agmarknet scraper + spatial arbitrage calculator
    └── requirements.txt        ← Python dependencies
```

---

## Module I — Hydrological Intelligence

**What it does:** Computes the Crop Water Stress Index (CWSI) using:
- Landsat 8/9 thermal Band 10 → canopy temperature (free, USGS public domain)
- Sentinel-2 NDMI → moisture proxy (free, ESA public domain)
- Open-Meteo → air temperature & humidity (free, no API key)

**Deploy as AWS Lambda:**
```bash
# Build Docker image with GDAL (required for rasterio)
docker build -t sovereign-hydro .
aws ecr create-repository --repository-name sovereign-hydro
docker push <account>.dkr.ecr.<region>.amazonaws.com/sovereign-hydro
aws lambda create-function \
  --function-name sovereign-hydro \
  --package-type Image \
  --code ImageUri=<ecr-image-uri> \
  --role arn:aws:iam::<account>:role/lambda-role \
  --timeout 30 --memory-size 512
```

**Test locally:**
```bash
pip install -r requirements.txt
python module1_hydrological.py
```

**API call:**
```bash
curl -X POST https://<api-gw>.execute-api.<region>.amazonaws.com/cwsi \
  -H "Content-Type: application/json" \
  -d '{
    "farm_polygon": [[75.857,22.719],[75.860,22.719],[75.860,22.722],[75.857,22.719]],
    "crop_type": "wheat",
    "date": "2026-03-08"
  }'
```

---

## Module II — Biotic Defense Grid

**What it does:** Predicts pest development windows using Growing Degree Days (GDD)
- Runs entirely offline on device (Chaquopy for Android)
- Uses cached Open-Meteo weather data stored in SQLite
- Supports Pink Bollworm (cotton) and Fall Armyworm (maize)

**Standalone use:**
```python
from module2_biotic import BioticDefenseEngine

engine = BioticDefenseEngine(db_path="pest_data.db")
engine.sync_weather(lat=21.1458, lon=79.0882, days_back=90)

result = engine.get_pest_alerts(
    pest="pink_bollworm",
    biofix_date="2025-12-15",   # date of sowing
    lat=21.1458,
    lon=79.0882,
)
print(result["active_alerts"])
print(result["next_action_window"])
```

**Android/Chaquopy integration:**
```kotlin
// In build.gradle:
// apply plugin: 'com.chaquo.python'
// chaquopy { defaultConfig { pip { install "numpy"; install "requests" } } }

Python.start()
val py = Python.getInstance()
val module = py.getModule("module2_biotic")
val engine = module.callAttr("BioticDefenseEngine", dbPath)
engine.callAttr("sync_weather", lat, lon, 90)
val result = engine.callAttr("get_pest_alerts", "pink_bollworm", biofixDate, lat, lon)
```

---

## Module III — Market Arbitrage Engine

**What it does:** 
1. Scrapes Agmarknet daily price data (handles ASP.NET ViewState)
2. Computes Net Realizable Price (NRP) accounting for transport costs
3. Ranks mandis by profit opportunity
4. Provides seasonality analysis for hold/sell decisions

**Deploy as daily Lambda (EventBridge trigger at 18:00 IST):**
```bash
# Set environment variable
aws lambda update-function-configuration \
  --function-name sovereign-market \
  --environment "Variables={MARKET_DATA_BUCKET=my-market-data-bucket}"

# Create EventBridge rule (daily at 18:00 IST = 12:30 UTC)
aws events put-rule \
  --name sovereign-daily-scrape \
  --schedule-expression "cron(30 12 * * ? *)"
```

**Local test:**
```bash
python module3_market.py --state MH --commodity Maize --days 3 --lat 21.14 --lon 79.09
```

---

## Cost Analysis (10,000 users)

| Resource | Provider | Cost |
|---|---|---|
| Satellite imagery | USGS Landsat + ESA Sentinel | **$0** |
| Weather data | Open-Meteo | **$0** |
| Market data | Agmarknet (public domain) | **$0** |
| Compute (Lambda) | AWS Free Tier (400k GB-sec/mo) | **~$0** |
| Storage (S3) | Market JSON + map tiles | **<$5/month** |
| **Total** | | **<$5/month** |

---

## Data Sources (all free/open)

| Data | Source | License |
|---|---|---|
| Canopy Temperature | USGS Landsat 8/9 Collection 2 | Public Domain |
| Vegetation/Moisture | ESA Sentinel-2 | Free, Copernicus |
| Weather (historical + forecast) | Open-Meteo | Free, non-commercial |
| Market Prices | Agmarknet / data.gov.in | Open Government Data |
| STAC Catalog | AWS Element 84 | Free |

---

## Android App Architecture

```
App (Kotlin/Java)
├── UI Layer (Compose or XML layouts)
├── ViewModel (LiveData / StateFlow)
├── Repository
│   ├── WeatherRepository      → Room SQLite ← Open-Meteo sync
│   ├── PestRepository         → Chaquopy → module2_biotic.py
│   ├── HydroRepository        → Retrofit → Lambda API
│   └── MarketRepository       → S3 JSON download
└── Background Workers (WorkManager)
    ├── WeatherSyncWorker      → runs when online, stores to Room
    ├── MarketSyncWorker       → downloads S3 JSON daily
    └── PestAlertWorker        → runs GDD calc, fires notifications
```

---

## References
- CWSI: Idso et al. (1981), Jackson et al. (1988)
- GDD Pink Bollworm: PMC7801711
- GDD Fall Armyworm: MDPI Insects 13(12):1084
- Open-Meteo: open-meteo.com
- Landsat COGs: USGS + AWS S3 (usgs-landsat)
- Sentinel-2: ESA Copernicus + AWS (sentinel-cogs)
