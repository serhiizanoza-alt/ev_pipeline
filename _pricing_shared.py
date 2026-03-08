"""
_pricing_shared.py — Shared pricing normalisation helpers.

Used by 02b_pricing_playwright.py (browser-based REST collector).

API response schema (confirmed 2026-03):
  GET /api/findus/get-charger-details?locationSlug={locationId}&...
  Response: { data: { data: { effectivePricebooks: [...], ... }, success: true } }

  effectivePricebooks[] fields:
    feeType         — "CHARGING" | "CONGESTION" | "SESSION"
    rateBase        — price in dollars (NOT cents)
    uom             — "kwh" | "min" | "session"
    currencyCode    — "USD" etc.
    vehicleMakeType — "TSLA" (Tesla owner) | "NTSLA" (non-Tesla guest)
    isMemberPricebook — true = member/subscription price
    isTou           — time-of-use flag
    startTime/endTime/days — TOU window ("" = all-day flat)
"""
from __future__ import annotations

import hashlib
import json
from typing import Any


# ══════════════════════════════════════════════════════════════════════════
#  OUTPUT SCHEMA
# ══════════════════════════════════════════════════════════════════════════

PRICING_COLUMNS = [
    "tesla_site_id",        # supercharge.info numeric id
    "tesla_location_id",    # supercharge.info locationId (= API locationSlug)
    "tesla_station_key",    # geo key sc_{lat}_{lng}
    "snapshot_ts_utc",
    "vehicle_type",         # "TSLA" | "NTSLA"
    "is_member_price",      # True = subscription price, False = guest price
    "fee_type",             # "CHARGING" | "CONGESTION" | "SESSION"
    "price_component",      # canonical: "per_kwh" | "per_min" | "per_session"
    "uom",                  # "kwh" | "min" | "session"
    "price",                # USD (already dollars)
    "is_tou",               # True if time-of-use pricing
    "tou_start",            # "HH:MM" or "" for all-day
    "tou_end",              # "HH:MM" or ""
    "tou_days",             # "Mon,Tue,..." or "" for all days
    "currency",
    "pricing_available",
    "source",
    "error_reason",
    "http_status",
    "raw_hash",
]

# ── fee_type → canonical price_component ──────────────────────────────────
_FEE_MAP = {
    "CHARGING":   "per_kwh",
    "CONGESTION": "per_min",
    "PARKING":    "per_min",
    "IDLE":       "per_min",
    "SESSION":    "per_session",
}


# ══════════════════════════════════════════════════════════════════════════
#  REST RESPONSE NORMALISER
# ══════════════════════════════════════════════════════════════════════════

def normalize_pricing_rest(
    raw_data:          dict,
    tesla_site_id:     str | None,
    tesla_location_id: str,
    tesla_station_key: str,
    snapshot_ts:       str,
    source_url:        str,
) -> list[dict]:
    """
    Parse /api/findus/get-charger-details response into tidy pricing records.
    One record per pricebook entry (vehicleMakeType × feeType × TOU window).
    Returns empty list on parse failure.
    """
    try:
        site_data = raw_data["data"]["data"]
    except (KeyError, TypeError):
        return []

    pricebooks = site_data.get("effectivePricebooks") or []
    if not pricebooks:
        return []

    raw_hash_val = hashlib.md5(
        json.dumps(raw_data, sort_keys=True).encode()
    ).hexdigest()

    records: list[dict] = []
    for pb in pricebooks:
        fee_type  = str(pb.get("feeType", "")).upper()
        component = _FEE_MAP.get(fee_type, fee_type.lower() or "unknown")
        uom       = str(pb.get("uom", "")).lower() or "?"
        price     = pb.get("rateBase")
        currency  = pb.get("currencyCode", "USD")
        vtype     = str(pb.get("vehicleMakeType", "")).upper()  # TSLA / NTSLA
        is_member = bool(pb.get("isMemberPricebook", False))
        is_tou    = bool(pb.get("isTou", False))
        start     = pb.get("startTime") or ""
        end       = pb.get("endTime")   or ""
        days      = pb.get("days")      or ""

        # Skip invalid entries
        if price is None:
            continue
        try:
            price = round(float(price), 6)
        except (TypeError, ValueError):
            continue

        records.append({
            "tesla_site_id":     tesla_site_id,
            "tesla_location_id": tesla_location_id,
            "tesla_station_key": tesla_station_key,
            "snapshot_ts_utc":   snapshot_ts,
            "vehicle_type":      vtype,
            "is_member_price":   is_member,
            "fee_type":          fee_type,
            "price_component":   component,
            "uom":               uom,
            "price":             price,
            "is_tou":            is_tou,
            "tou_start":         start,
            "tou_end":           end,
            "tou_days":          days,
            "currency":          currency,
            "pricing_available": True,
            "source":            source_url,
            "error_reason":      None,
            "http_status":       200,
            "raw_hash":          raw_hash_val,
        })

    return records


# ══════════════════════════════════════════════════════════════════════════
#  UNAVAILABLE RECORD
# ══════════════════════════════════════════════════════════════════════════

def _unavailable_record(
    tesla_site_id:     str | None,
    tesla_location_id: str,
    tesla_station_key: str,
    snapshot_ts:       str,
    error_reason:      str,
    http_status:       int | None,
) -> dict:
    return {
        "tesla_site_id":     tesla_site_id,
        "tesla_location_id": tesla_location_id,
        "tesla_station_key": tesla_station_key,
        "snapshot_ts_utc":   snapshot_ts,
        "vehicle_type":      None,
        "is_member_price":   None,
        "fee_type":          None,
        "price_component":   None,
        "uom":               None,
        "price":             None,
        "is_tou":            None,
        "tou_start":         None,
        "tou_end":           None,
        "tou_days":          None,
        "currency":          None,
        "pricing_available": False,
        "source":            "tesla_findus_rest",
        "error_reason":      error_reason,
        "http_status":       http_status,
        "raw_hash":          None,
    }
