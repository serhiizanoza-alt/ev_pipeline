"""
config.py — central configuration for the EV pricing pipeline.

Edit constants here or override via CLI arguments in each script.
"""
from __future__ import annotations

from pathlib import Path

# ══════════════════════════════════════════════════════════════════
#  DIRECTORY LAYOUT  (relative to this file)
# ══════════════════════════════════════════════════════════════════

BASE_DIR    = Path(__file__).parent.resolve()
DATA_DIR    = BASE_DIR / "data"
INPUT_DIR   = DATA_DIR / "input"
MAPPING_DIR = DATA_DIR / "mapping"
PRICING_DIR = DATA_DIR / "pricing"
OUT_DIR     = BASE_DIR / "out"
LOG_DIR     = BASE_DIR / "logs"

for _d in (INPUT_DIR, MAPPING_DIR, PRICING_DIR, OUT_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ══════════════════════════════════════════════════════════════════
#  INPUT DEFAULTS
# ══════════════════════════════════════════════════════════════════

DEFAULT_INPUT_XLSX = Path(
    r"C:\Users\admin\EV_charger\EV_charger_with_TeslaSC_distance.xlsx"
)

# supercharge.info full-dataset cache (produced by Tesla_FC.ipynb or downloaded)
DEFAULT_SC_CACHE = Path(r"C:\Users\admin\superchargers_allSites.json")
SC_DATA_URL      = "https://supercharge.info/service/supercharge/allSites"

# ══════════════════════════════════════════════════════════════════
#  HTTP / RETRY
# ══════════════════════════════════════════════════════════════════

HTTP_TIMEOUT_S     = 30
RETRY_TOTAL        = 3
RETRY_WAIT_MIN_S   = 2.0
RETRY_WAIT_MAX_S   = 30.0
DEFAULT_THROTTLE_S = 2.0   # seconds between pricing API calls

# ══════════════════════════════════════════════════════════════════
#  GEOSPATIAL
# ══════════════════════════════════════════════════════════════════

EARTH_RADIUS_MI          = 3958.7613
DISTANCE_MATCH_TOLERANCE = 0.5    # miles; max |computed − excel| to call it "verified"
SC_KEY_DECIMALS          = 4      # decimal places for geo-based station key
HAVERSINE_CHUNK_SIZE     = 300    # sites per vectorized batch

# ══════════════════════════════════════════════════════════════════
#  TESLA GUEST CHARGING PRICING API
# ══════════════════════════════════════════════════════════════════
#
#  Tesla's pricing API may be behind Akamai on some paths.
#  The script handles 401 / 403 / 404 gracefully:
#    → pricing_available = False, error_reason = "blocked_4xx"
#
#  Known working pattern (2024-2025): POST to GraphQL endpoint
#  with the siteId = supercharge.info numeric id (as string).
#
#  Update TESLA_PRICING_GRAPHQL_URL if Tesla changes their routing.

TESLA_PRICING_GRAPHQL_URL = "https://www.tesla.com/graphql"

# GraphQL query for guest charging pricing data.
# Field names follow Tesla's internal schema; KeyError is handled gracefully.
TESLA_PRICING_QUERY = """
query GetChargingSiteData($siteId: String!) {
  chargingSite(siteId: $siteId) {
    id
    name
    pricingData {
      currencyCode
      userType
      rates {
        componentType
        unitCost
        unit
        touRanges {
          startHour
          endHour
          unitCost
        }
      }
    }
  }
}
"""

TESLA_PRICING_HEADERS = {
    "Content-Type":             "application/json",
    "Accept":                   "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Origin":                   "https://www.tesla.com",
    "Referer":                  "https://www.tesla.com/charging",
    "x-apollo-operation-name":  "GetChargingSiteData",
}

# REST charger-details endpoint (confirmed working via network sniffing, 2026-03).
# Key: use tesla_location_id (supercharge.info locationId field) as locationSlug.
# Prices in the response are already in dollars (not cents).
TESLA_PRICING_REST_URL    = "https://www.tesla.com/api/findus/get-charger-details"
TESLA_PRICING_REST_PARAMS = "programType=supercharger&locale=en-US&isInHkMoTw=false"
