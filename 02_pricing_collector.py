#!/usr/bin/env python3
"""
02_pricing_collector.py — Fetch Tesla guest-charging pricing for mapped stations
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Reads tesla_stations_mapped_<ts>.parquet produced by 01_prepare_mapping.py,
attempts to fetch pricing from Tesla's guest-charging GraphQL API for each
station, and writes a tidy pricing snapshot.

Handles API failures gracefully: 403 / 429 / 404 → pricing_available = False.

Outputs:
  data/pricing/tesla_pricing_snapshot_<ts>.parquet + .csv

Usage:
  python 02_pricing_collector.py --tesla-stations data/mapping/
  python 02_pricing_collector.py --tesla-stations data/mapping/ --dry-run
  python 02_pricing_collector.py --tesla-stations data/mapping/ --max-stations 10
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from tenacity import (
    retry, stop_after_attempt, wait_exponential,
    retry_if_exception_type, before_sleep_log,
)
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).parent))
from config import (
    TESLA_PRICING_GRAPHQL_URL, TESLA_PRICING_QUERY, TESLA_PRICING_HEADERS,
    RETRY_TOTAL, RETRY_WAIT_MIN_S, RETRY_WAIT_MAX_S, DEFAULT_THROTTLE_S,
    HTTP_TIMEOUT_S, PRICING_DIR, MAPPING_DIR, LOG_DIR,
)
from utils_logging import setup_logger


# ══════════════════════════════════════════════════════════════════
#  CLI
# ══════════════════════════════════════════════════════════════════

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Collect Tesla guest-charging pricing for mapped SC stations",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--tesla-stations", default=str(MAPPING_DIR),
        help="Path to tesla_stations_mapped_*.parquet OR its directory (latest picked)",
    )
    p.add_argument(
        "--throttle-seconds", type=float, default=DEFAULT_THROTTLE_S,
        help="Seconds between API calls (crawl-delay compliance)",
    )
    p.add_argument(
        "--max-stations", type=int, default=None,
        help="Process at most N stations (useful for testing)",
    )
    p.add_argument(
        "--dry-run", action="store_true",
        help="Process only first 3 stations (no output written)",
    )
    p.add_argument(
        "--snapshot-ts", default=None,
        help="Override snapshot timestamp (default: now UTC)",
    )
    p.add_argument(
        "--out-dir", default=str(PRICING_DIR),
        help="Output directory for pricing snapshot files",
    )
    p.add_argument("--debug", action="store_true")
    return p


# ══════════════════════════════════════════════════════════════════
#  LOAD MAPPED STATIONS
# ══════════════════════════════════════════════════════════════════

def _latest_parquet(directory: Path, pattern: str) -> Path:
    """Return the most recently modified file matching pattern in directory."""
    candidates = sorted(directory.glob(pattern), key=lambda p: p.stat().st_mtime)
    if not candidates:
        raise FileNotFoundError(
            f"No files matching '{pattern}' in {directory}. "
            "Run 01_prepare_mapping.py first."
        )
    return candidates[-1]


def load_tesla_stations(path_or_dir: str) -> "pd.DataFrame":
    import pandas as pd
    p = Path(path_or_dir)
    if p.is_dir():
        pq = _latest_parquet(p, "tesla_stations_mapped_*.parquet")
    elif p.suffix == ".parquet":
        pq = p
    else:
        # Might be a CSV
        return pd.read_csv(p)
    return pd.read_parquet(pq)


# ══════════════════════════════════════════════════════════════════
#  PRICING FETCH (with retry)
# ══════════════════════════════════════════════════════════════════

import logging as _log_mod
_retry_log = _log_mod.getLogger("tenacity.retry")


class _RetryableError(Exception):
    """Raised on 429 / 5xx to trigger tenacity retry."""


@retry(
    retry=retry_if_exception_type(_RetryableError),
    stop=stop_after_attempt(RETRY_TOTAL),
    wait=wait_exponential(min=RETRY_WAIT_MIN_S, max=RETRY_WAIT_MAX_S),
    before_sleep=before_sleep_log(_retry_log, _log_mod.WARNING),
    reraise=False,
)
def _graphql_request(
    session: requests.Session,
    site_id: str,
) -> tuple[bool, dict, str | None, int | None]:
    """
    POST GraphQL query.
    Returns: (pricing_available, data_dict, error_reason, http_status)
    """
    payload = {
        "query":     TESLA_PRICING_QUERY,
        "variables": {"siteId": site_id},
    }
    try:
        resp = session.post(
            TESLA_PRICING_GRAPHQL_URL,
            json=payload,
            headers=TESLA_PRICING_HEADERS,
            timeout=HTTP_TIMEOUT_S,
        )
    except requests.exceptions.Timeout:
        return False, {}, "timeout", None
    except requests.exceptions.ConnectionError as e:
        return False, {}, f"connection_error: {e}", None

    status = resp.status_code

    if status in (429, 503, 502):
        raise _RetryableError(f"HTTP {status}")

    if status == 403:
        return False, {}, "blocked_403_akamai", status
    if status == 401:
        return False, {}, "auth_required_401", status
    if status == 404:
        return False, {}, "site_not_found_404", status
    if status >= 400:
        return False, {}, f"http_error_{status}", status

    try:
        data = resp.json()
    except ValueError:
        return False, {}, "invalid_json_response", status

    # GraphQL errors array
    if "errors" in data:
        errs = data["errors"]
        msg  = errs[0].get("message", "graphql_error") if errs else "graphql_error"
        return False, {}, f"graphql_error: {msg}", status

    return True, data, None, status


# ══════════════════════════════════════════════════════════════════
#  PRICING NORMALISER
# ══════════════════════════════════════════════════════════════════

_COMPONENT_MAP = {
    # GraphQL componentType → canonical price_component
    "ENERGY":      "energy",
    "IDLE":        "parking",
    "PARKING":     "parking",
    "CONGESTION":  "congestion",
    "OVERSTAY":    "congestion",
}

_UNIT_MAP = {
    "KWH": "$/kWh",
    "PER_KWH": "$/kWh",
    "MINUTE": "$/min",
    "PER_MINUTE": "$/min",
    "PER_MIN": "$/min",
}


def _cents_to_dollars(val: Any) -> float | None:
    try:
        return round(float(val) / 100.0, 6)
    except (TypeError, ValueError):
        return None


def normalize_pricing(
    raw_data:         dict,
    tesla_site_id:    str | None,
    tesla_station_key: str,
    snapshot_ts:      str,
    source_url:       str,
) -> list[dict]:
    """
    Parse a GraphQL response dict into a list of tidy pricing records.
    One record per price_component per TOU window.
    """
    try:
        site_data = raw_data["data"]["chargingSite"]
    except (KeyError, TypeError):
        return []

    pricing_data  = site_data.get("pricingData") or {}
    currency      = pricing_data.get("currencyCode", "USD")
    rates         = pricing_data.get("rates") or []
    raw_hash_val  = hashlib.md5(json.dumps(raw_data, sort_keys=True).encode()).hexdigest()

    records: list[dict] = []
    for rate in rates:
        comp_raw  = str(rate.get("componentType", "")).upper()
        component = _COMPONENT_MAP.get(comp_raw, comp_raw.lower())
        unit_raw  = str(rate.get("unit", "")).upper()
        uom       = _UNIT_MAP.get(unit_raw, unit_raw or "?")
        base_cost = _cents_to_dollars(rate.get("unitCost"))

        tou_ranges = rate.get("touRanges") or []
        if tou_ranges:
            for tr in tou_ranges:
                cost = _cents_to_dollars(tr.get("unitCost", rate.get("unitCost")))
                records.append({
                    "tesla_site_id":     tesla_site_id,
                    "tesla_station_key": tesla_station_key,
                    "snapshot_ts_utc":   snapshot_ts,
                    "price_component":   component,
                    "uom":               uom,
                    "price":             cost,
                    "tou_start_local":   tr.get("startHour"),
                    "tou_end_local":     tr.get("endHour"),
                    "currency":          currency,
                    "pricing_available": True,
                    "source":            "tesla_guest_graphql",
                    "error_reason":      None,
                    "http_status":       200,
                    "raw_hash":          raw_hash_val,
                })
        else:
            records.append({
                "tesla_site_id":     tesla_site_id,
                "tesla_station_key": tesla_station_key,
                "snapshot_ts_utc":   snapshot_ts,
                "price_component":   component,
                "uom":               uom,
                "price":             base_cost,
                "tou_start_local":   None,
                "tou_end_local":     None,
                "currency":          currency,
                "pricing_available": True,
                "source":            "tesla_guest_graphql",
                "error_reason":      None,
                "http_status":       200,
                "raw_hash":          raw_hash_val,
            })

    return records


def _unavailable_record(
    tesla_site_id:    str | None,
    tesla_station_key: str,
    snapshot_ts:      str,
    error_reason:     str,
    http_status:      int | None,
) -> dict:
    return {
        "tesla_site_id":     tesla_site_id,
        "tesla_station_key": tesla_station_key,
        "snapshot_ts_utc":   snapshot_ts,
        "price_component":   None,
        "uom":               None,
        "price":             None,
        "tou_start_local":   None,
        "tou_end_local":     None,
        "currency":          "USD",
        "pricing_available": False,
        "source":            "tesla_guest_graphql",
        "error_reason":      error_reason,
        "http_status":       http_status,
        "raw_hash":          None,
    }


# ══════════════════════════════════════════════════════════════════
#  COLLECTION LOOP
# ══════════════════════════════════════════════════════════════════

def collect_pricing(
    stations_df: "pd.DataFrame",
    throttle_s:  float,
    snapshot_ts: str,
    log:         "logging.Logger",
    dry_run:     bool = False,
) -> list[dict]:
    """
    Iterate over unique mapped Tesla stations, fetch pricing, return records.
    """
    session = requests.Session()

    all_records: list[dict] = []
    n_success = 0
    n_fail    = 0

    iterator = tqdm(stations_df.iterrows(), total=len(stations_df),
                    desc="Fetching pricing", unit="station")

    for _, row in iterator:
        station_key = str(row["tesla_station_key"])
        site_id_raw = row.get("tesla_site_id")
        site_id     = str(site_id_raw) if site_id_raw and str(site_id_raw) != "nan" else None

        # No ID → cannot call API
        if site_id is None:
            all_records.append(_unavailable_record(
                None, station_key, snapshot_ts,
                "missing_tesla_site_id", None,
            ))
            n_fail += 1
            iterator.set_postfix(ok=n_success, fail=n_fail)
            continue

        # GraphQL request
        try:
            available, data, error_reason, http_status = _graphql_request(
                session, site_id
            )
        except Exception as exc:
            available, data, error_reason, http_status = False, {}, str(exc), None

        if available:
            records = normalize_pricing(data, site_id, station_key, snapshot_ts,
                                        TESLA_PRICING_GRAPHQL_URL)
            if records:
                all_records.extend(records)
                n_success += 1
            else:
                # API responded OK but no pricing data in response
                all_records.append(_unavailable_record(
                    site_id, station_key, snapshot_ts,
                    "no_pricing_data_in_response", http_status,
                ))
                n_fail += 1
        else:
            all_records.append(_unavailable_record(
                site_id, station_key, snapshot_ts,
                error_reason or "unknown_error", http_status,
            ))
            n_fail += 1

        iterator.set_postfix(ok=n_success, fail=n_fail)
        log.debug("Station %s → available=%s error=%s", station_key, available, error_reason)

        if not dry_run:
            time.sleep(throttle_s)

    log.info(
        "Collection done: %d stations → %d with pricing, %d unavailable",
        len(stations_df), n_success, n_fail,
    )
    return all_records


# ══════════════════════════════════════════════════════════════════
#  COVERAGE SUMMARY
# ══════════════════════════════════════════════════════════════════

def log_coverage_summary(
    pricing_df:  "pd.DataFrame",
    stations_df: "pd.DataFrame",
    log:         "logging.Logger",
) -> None:
    import pandas as pd
    total    = stations_df["tesla_station_key"].nunique()
    have_prc = pricing_df[pricing_df["pricing_available"]]["tesla_station_key"].nunique()
    log.info("━" * 55)
    log.info("Total unique stations:   %d", total)
    log.info("With pricing_available:  %d  (%.1f%%)", have_prc, 100 * have_prc / max(total, 1))

    # Top states
    try:
        st_map = (
            stations_df[["tesla_station_key", "tesla_state"]]
            .drop_duplicates("tesla_station_key")
        )
        merged = pricing_df.merge(st_map, on="tesla_station_key", how="left")
        top_states = (
            merged.groupby("tesla_state")
            .agg(
                stations=("tesla_station_key", "nunique"),
                with_pricing=("pricing_available", "sum"),
            )
            .assign(coverage_pct=lambda d: 100 * d["with_pricing"] / d["stations"])
            .sort_values("stations", ascending=False)
            .head(10)
        )
        log.info("\nTop-10 states by station count:")
        log.info(top_states.to_string())
    except Exception:
        pass
    log.info("━" * 55)


# ══════════════════════════════════════════════════════════════════
#  SAVE
# ══════════════════════════════════════════════════════════════════

PRICING_COLUMNS = [
    "tesla_site_id", "tesla_station_key", "snapshot_ts_utc",
    "price_component", "uom", "price",
    "tou_start_local", "tou_end_local",
    "currency", "pricing_available", "source",
    "error_reason", "http_status", "raw_hash",
]


def save_pricing(records: list[dict], out_dir: Path, ts: str) -> Path:
    import pandas as pd
    out_dir.mkdir(parents=True, exist_ok=True)
    df  = pd.DataFrame(records, columns=PRICING_COLUMNS)
    stem = f"tesla_pricing_snapshot_{ts}"
    df.to_parquet(out_dir / f"{stem}.parquet", index=False)
    df.to_csv(out_dir / f"{stem}.csv", index=False, encoding="utf-8-sig")
    return out_dir / f"{stem}.parquet"


# ══════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════

def main() -> None:
    import logging
    import pandas as pd

    args = build_parser().parse_args()
    log  = setup_logger("02_pricing_collector", LOG_DIR,
                        level=logging.DEBUG if args.debug else logging.INFO)
    ts   = args.snapshot_ts or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    # ── Load stations ──────────────────────────────────────────────
    log.info("Loading Tesla stations from: %s", args.tesla_stations)
    stations_df = load_tesla_stations(args.tesla_stations)
    log.info("  Stations loaded: %d", len(stations_df))

    # ── Apply limits ──────────────────────────────────────────────
    n_limit = 3 if args.dry_run else args.max_stations
    if n_limit is not None:
        stations_df = stations_df.head(n_limit).copy()
        log.info("  Limiting to %d stations (dry_run=%s)", len(stations_df), args.dry_run)

    # ── Collect pricing ────────────────────────────────────────────
    records = collect_pricing(
        stations_df,
        throttle_s=args.throttle_seconds,
        snapshot_ts=ts,
        log=log,
        dry_run=args.dry_run,
    )

    if not records:
        log.warning("No pricing records collected.")
        return

    pricing_df = pd.DataFrame(records, columns=PRICING_COLUMNS)

    # ── Coverage summary ───────────────────────────────────────────
    log_coverage_summary(pricing_df, stations_df, log)

    # ── Save ───────────────────────────────────────────────────────
    if args.dry_run:
        log.info("Dry-run: skipping file save.")
        log.info("Sample records:\n%s", pricing_df.head(6).to_string())
    else:
        out_path = save_pricing(records, Path(args.out_dir), ts)
        log.info("Saved → %s", out_path)
        log.info("Next: python 03_merge_for_model.py "
                 "--mapping data/mapping --pricing data/pricing")


if __name__ == "__main__":
    main()
