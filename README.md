# EV Pricing Pipeline

Three-stage pipeline that:
1. Maps your EV sites to the nearest Tesla Supercharger
2. Fetches guest-charging pricing from Tesla's API for those stations
3. Merges everything into financial-model tables

---

## Project Layout

```
ev_pipeline/
├── config.py                   # All constants and paths (edit here)
├── utils_logging.py            # Shared logger factory
├── utils_schema.py             # Fuzzy Excel column inference
│
├── 01_prepare_mapping.py       # Stage 1: map sites → nearest Tesla SC
├── 02_pricing_collector.py     # Stage 2: fetch Tesla guest pricing
├── 03_merge_for_model.py       # Stage 3: merge → financial model tables
│
├── requirements.txt
│
├── data/
│   ├── input/                  # Place your Excel file here (or use CLI)
│   ├── mapping/                # Output of Stage 1
│   └── pricing/                # Output of Stage 2
│
├── out/                        # Output of Stage 3
└── logs/                       # Timestamped log files
```

---

## Setup

```bash
cd ev_pipeline
pip install -r requirements.txt
```

Python 3.10+ required.

---

## Configuration

Edit `config.py` to set your default file paths:

| Constant | Default | Description |
|---|---|---|
| `DEFAULT_INPUT_XLSX` | `EV_charger/EV_charger_with_TeslaSC_distance.xlsx` | Your EV sites Excel file |
| `DEFAULT_SC_CACHE` | `superchargers_allSites.json` | Tesla SC data from supercharge.info |
| `SC_DATA_URL` | `https://supercharge.info/service/supercharge/allSites` | Live SC data endpoint |
| `DEFAULT_THROTTLE_S` | `2.0` | Seconds between pricing API calls |
| `DISTANCE_MATCH_TOLERANCE` | `0.5` | Miles: max delta to call a match "verified" |

---

## Stage 1 — Prepare Mapping

Reads your Excel file and the Tesla Supercharger dataset, then matches each
of your sites to its nearest Tesla SC via the Haversine formula.

```bash
python 01_prepare_mapping.py
```

CLI options:
```
--input      PATH   Excel file with your EV sites
--sc-cache   PATH   superchargers_allSites.json (or directory to auto-find)
--sc-url     URL    Live endpoint if cache is absent
--mapping-dir DIR   Output directory (default: data/mapping/)
--log-dir    DIR    Log directory (default: logs/)
--dry-run           Parse and match without writing files
```

### Excel Schema

The script auto-detects column names via fuzzy matching.  Common variants are
handled automatically (e.g. "Latitude" / "lat" / "y", "zip code" / "Postal Code").

**Required columns** (must be present under any reasonable name):

| Field | Example column names |
|---|---|
| Latitude | `Latitude`, `lat`, `y` |
| Longitude | `Longitude`, `lng`, `lon`, `x` |
| Street / Site name | `Site name (Street)`, `Street`, `Address` |

**Optional but useful:**

| Field | Example column names |
|---|---|
| City | `City`, `Town` |
| State | `State`, `St` |
| Zip code | `zip code`, `Postal Code`, `Postcode` |
| Distance (mi) | `Nearest Tesla Supercharger (mi)`, `Distance` |

### Output Files (data/mapping/)

| File | Description |
|---|---|
| `mapping_<ts>.parquet/.csv` | One row per my-site; Tesla SC columns appended |
| `tesla_stations_mapped_<ts>.parquet/.csv` | Unique Tesla SC stations that appear in mapping |

Key output columns in `mapping_*`:

```
my_site_id, my_name, my_street, my_city, my_state, my_state_full, my_zip,
my_lat, my_lng,
tesla_site_id, tesla_location_id, tesla_station_key,
tesla_name, tesla_street, tesla_city, tesla_state, tesla_zip,
tesla_lat, tesla_lng,
distance_miles, distance_delta_mi,
rank, mapping_method, mapping_confidence,
snapshot_ts_utc
```

`mapping_confidence` scale:
- **1.00** — computed distance matches Excel value within 0.5 mi ("verified")
- **0.90** — no Excel distance for comparison ("computed_only")
- **0.30–0.80** — delta > 0.5 mi, confidence decreases with delta

---

## Stage 2 — Pricing Collector

Fetches Tesla guest-charging pricing via GraphQL for each unique Tesla SC in
the mapping table.

```bash
python 02_pricing_collector.py
```

CLI options:
```
--stations   PATH   mapping/ dir or tesla_stations_mapped_*.parquet
--out-dir    DIR    Output directory (default: data/pricing/)
--log-dir    DIR    Log directory (default: logs/)
--throttle   SECS   Pause between API calls (default: 2.0)
--dry-run           Log what would be fetched, skip HTTP calls
```

### Pricing API Notes

Tesla's pricing endpoint is `https://www.tesla.com/graphql` (GraphQL POST).

- **200 OK** → pricing parsed and stored
- **401 / 403 / 404** → `pricing_available = False`, `error_reason = "blocked_4xx"`.
  Tesla may apply Akamai Bot Manager rules to this endpoint; if you see persistent
  403s, try running from a different IP or network.
- **429 / 5xx** → automatic retry with exponential back-off (up to 3 attempts)

### Output File (data/pricing/)

`pricing_<ts>.parquet/.csv` — long format, one row per price component:

```
tesla_site_id, tesla_station_key, snapshot_ts_utc,
price_component,   # "per_kwh" | "per_min" | "per_session"
uom,               # "kwh" | "min" | "session"
price,             # USD (or local currency)
tou_start_local, tou_end_local,   # hour integers for TOU rates; null for flat
currency,
pricing_available, source, error_reason, http_status, raw_hash
```

---

## Stage 3 — Merge for Model

Joins mapping + pricing into wide financial-model tables.

```bash
python 03_merge_for_model.py
```

CLI options:
```
--mapping   PATH   mapping/ dir or mapping_*.parquet
--pricing   PATH   pricing/ dir or pricing_*.parquet
--out-dir   DIR    Output directory (default: out/)
--log-dir   DIR    Log directory (default: logs/)
--dry-run          Show what would be written without writing files
```

### Output Files (out/)

#### `my_sites_with_nearest_tesla_pricing_<ts>.parquet/.csv`

One row per your EV site.  Includes all mapping columns plus wide-pivoted
pricing:

```
my_site_id … my_lng,                     # your site columns
tesla_site_id … tesla_lng,               # matched Tesla SC identity
distance_miles, mapping_confidence, …,
per_kwh_price, per_kwh_uom,              # $/kWh flat rate
per_min_price, per_min_uom,              # $/min flat rate
per_session_price, per_session_uom,      # $/session flat rate
currency, tou_count,                     # >0 means TOU pricing exists
pricing_available,                       # True / False
snapshot_ts_utc
```

> **TOU rates**: if Tesla uses time-of-use pricing, `tou_count > 0` and the
> `per_kwh_price` column holds the simple/average rate.  Full TOU detail is
> in `data/pricing/pricing_<ts>.parquet`.

#### `tesla_pricing_by_state_<ts>.parquet/.csv`

Aggregated by `my_state`:

```
my_state,
site_count, sites_with_pricing,
per_kwh_price_mean, per_kwh_price_median, per_kwh_price_min,
per_kwh_price_max,  per_kwh_price_count,
per_min_price_mean, … (same pattern)
per_session_price_mean, …
```

#### `tesla_pricing_by_city_<ts>.parquet/.csv`

Same as state table but grouped by `(my_state, my_city)`.

---

## Running the Full Pipeline

```bash
# 1. Map your sites to nearest Tesla SC
python 01_prepare_mapping.py

# 2. Collect pricing for all matched stations
python 02_pricing_collector.py

# 3. Merge into financial model tables
python 03_merge_for_model.py
```

All three scripts auto-discover the latest timestamped files so you can
re-run individual stages without specifying paths.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `FileNotFoundError: No parquet files matching 'mapping_*.parquet'` | Stage 1 not run yet | Run `01_prepare_mapping.py` first |
| `missing_critical: lat/lng` | Excel has no coordinate columns | Add Latitude/Longitude columns to your Excel file |
| All pricing rows have `pricing_available = False` | Tesla API blocked (403) | Try a different network; check `error_reason` column |
| `distance_delta_mi` is large | Your Excel distance was computed differently | Normal; `mapping_confidence` reflects this |
| Parquet write error with mixed types | Old pricing file with schema mismatch | Delete `data/pricing/` and re-run Stage 2 |

---

## Data Sources

- **Your EV sites**: Excel file you provide (`DEFAULT_INPUT_XLSX` in `config.py`)
- **Tesla Supercharger locations**: [supercharge.info](https://supercharge.info) — community-maintained dataset
- **Tesla pricing**: `https://www.tesla.com/graphql` — Tesla's guest-charging GraphQL API (unofficial, may change)
