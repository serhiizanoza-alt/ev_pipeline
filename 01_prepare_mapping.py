#!/usr/bin/env python3
"""
01_prepare_mapping.py — Map "My EV Sites" → nearest Tesla Supercharger
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Reads the Excel file produced by Tesla_FC.ipynb (my sites + distance),
identifies WHICH Tesla SC corresponds to each recorded distance (by
running the same Haversine nearest-neighbour against supercharge.info
data), and writes normalised mapping tables.

Outputs:
  data/mapping/my_to_tesla_mapping_<ts>.parquet + .csv
  data/mapping/tesla_stations_mapped_<ts>.parquet + .csv

Usage:
  python 01_prepare_mapping.py
  python 01_prepare_mapping.py --input-xlsx "C:\\...\\file.xlsx" --top-n 1
  python 01_prepare_mapping.py --max-distance-miles 25 --sc-cache ./superchargers_allSites.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

# ── local modules ────────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parent))
from config import (
    DEFAULT_INPUT_XLSX, DEFAULT_SC_CACHE, SC_DATA_URL,
    EARTH_RADIUS_MI, DISTANCE_MATCH_TOLERANCE, SC_KEY_DECIMALS,
    HAVERSINE_CHUNK_SIZE, HTTP_TIMEOUT_S,
    MAPPING_DIR, LOG_DIR,
)
from utils_logging import setup_logger
from utils_schema import infer_excel_schema, ExcelSchemaMap


# ══════════════════════════════════════════════════════════════════
#  CLI
# ══════════════════════════════════════════════════════════════════

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Map my EV sites to nearest Tesla Supercharger",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--input-xlsx", default=str(DEFAULT_INPUT_XLSX),
        help="Path to Excel file with my sites + distance column",
    )
    p.add_argument(
        "--sheet", default=None,
        help="Sheet name (default: first sheet)",
    )
    p.add_argument(
        "--sc-cache", default=str(DEFAULT_SC_CACHE),
        help="Path to superchargers_allSites.json cache (downloaded if missing)",
    )
    p.add_argument(
        "--top-n", type=int, default=1,
        help="Keep only the N closest Tesla SCs per site (1 = nearest only)",
    )
    p.add_argument(
        "--max-distance-miles", type=float, default=None,
        help="Drop mappings where distance_miles > this threshold",
    )
    p.add_argument(
        "--include-non-open", action="store_true",
        help="Include Tesla SCs with status != OPEN",
    )
    p.add_argument(
        "--out-dir", default=str(MAPPING_DIR),
        help="Directory for output files",
    )
    p.add_argument("--debug", action="store_true")
    return p


# ══════════════════════════════════════════════════════════════════
#  STEP 1 — LOAD EXCEL
# ══════════════════════════════════════════════════════════════════

def load_excel_raw(path: str | Path, sheet_name: str | None) -> pd.DataFrame:
    """Load first (or named) sheet from Excel, return raw DataFrame."""
    xl = pd.ExcelFile(path, engine="openpyxl")
    if sheet_name is None:
        sheet_name = xl.sheet_names[0]
    return xl.parse(sheet_name)


# ══════════════════════════════════════════════════════════════════
#  STEP 2 — LOAD TESLA SUPERCHARGER DATA
# ══════════════════════════════════════════════════════════════════

def _fetch_and_cache_sc(url: str, cache_path: Path) -> None:
    """Download supercharger JSON from supercharge.info and cache it."""
    r = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 (ev-pipeline/1.0)"},
        timeout=HTTP_TIMEOUT_S,
    )
    r.raise_for_status()
    cache_path.write_text(r.text, encoding="utf-8")


def load_supercharger_data(
    cache_path: str | Path,
    url: str = SC_DATA_URL,
    include_non_open: bool = False,
) -> pd.DataFrame:
    """
    Load Tesla Supercharger data from local cache or supercharge.info API.
    Returns DataFrame with columns:
      sc_id, sc_location_id, sc_name, sc_status,
      sc_lat, sc_lng, sc_street, sc_city, sc_state, sc_zip, sc_country
    """
    cache_path = Path(cache_path)
    if not cache_path.exists():
        raise FileNotFoundError(
            f"SC cache not found at {cache_path}. "
            f"Run Tesla_FC.ipynb first, or pass --sc-cache pointing to "
            f"an existing superchargers_allSites.json."
        )

    with cache_path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)

    rows: list[dict[str, Any]] = []
    for s in raw:
        gps  = s.get("gps")  or {}
        addr = s.get("address") or {}
        lat_raw = gps.get("latitude")
        lng_raw = gps.get("longitude")
        if lat_raw is None or lng_raw is None:
            continue
        try:
            lat, lng = float(lat_raw), float(lng_raw)
        except (TypeError, ValueError):
            continue

        status = str(s.get("status", "")).upper()
        if not include_non_open and status != "OPEN":
            continue

        rows.append({
            "sc_id":          s.get("id"),           # numeric Tesla/supercharge.info ID
            "sc_location_id": s.get("locationId", ""),  # Tesla's URL-slug ID
            "sc_name":        s.get("name", ""),
            "sc_status":      status,
            "sc_lat":         lat,
            "sc_lng":         lng,
            "sc_street":      addr.get("street", ""),
            "sc_city":        addr.get("city", ""),
            "sc_state":       addr.get("state", ""),
            "sc_zip":         str(addr.get("zip", "") or ""),
            "sc_country":     str(addr.get("country", "")).strip().upper(),
        })

    df = pd.DataFrame(rows)
    return df.reset_index(drop=True)


# ══════════════════════════════════════════════════════════════════
#  STEP 3 — NORMALISE MY SITES
# ══════════════════════════════════════════════════════════════════

def _safe_float(val: Any) -> float | None:
    try:
        f = float(val)
        return f if np.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _make_site_id(street: str, zip_: str, lat: float | None, lng: float | None) -> str:
    """Stable hash-based site ID from available identifiers."""
    key = "|".join([
        str(street).strip().lower()[:40],
        str(zip_).strip()[:10],
        f"{round(lat, 4)}" if lat is not None else "",
        f"{round(lng, 4)}" if lng is not None else "",
    ])
    return "s_" + hashlib.md5(key.encode()).hexdigest()[:10]


def normalize_sites(df_raw: pd.DataFrame, schema: ExcelSchemaMap) -> pd.DataFrame:
    """
    Extract my-site fields using the inferred schema.
    Returns DataFrame with standard column names.
    """
    rows = []
    for _, row in df_raw.iterrows():
        def g(col: str | None, default: Any = None) -> Any:
            return row[col] if col and col in row.index else default

        street     = str(g(schema.street) or g(schema.site_name) or "").strip()
        city       = str(g(schema.city)       or "").strip()
        state      = str(g(schema.state)      or "").strip()
        state_full = str(g(schema.state_full) or "").strip()
        zip_       = str(g(schema.zip_code)   or "").strip().split(".")[0].zfill(5)
        lat        = _safe_float(g(schema.lat))
        lng        = _safe_float(g(schema.lng))
        dist_excel = _safe_float(g(schema.distance_miles))

        # Explicit id or generate one
        site_id = (
            str(g(schema.site_id)).strip()
            if schema.site_id and g(schema.site_id) not in (None, "", "nan")
            else _make_site_id(street, zip_, lat, lng)
        )

        rows.append({
            "my_site_id":   site_id,
            "my_name":      street,
            "my_street":    street,
            "my_city":      city,
            "my_state":     state,
            "my_state_full": state_full,
            "my_zip":       zip_,
            "my_lat":       lat,
            "my_lng":       lng,
            "distance_excel_mi": dist_excel,  # kept for verification only
        })

    return pd.DataFrame(rows)


# ══════════════════════════════════════════════════════════════════
#  STEP 4 — VECTORISED HAVERSINE NEAREST-NEIGHBOUR
# ══════════════════════════════════════════════════════════════════

def _haversine_nearest(
    site_lat:  np.ndarray,
    site_lng:  np.ndarray,
    sc_lat:    np.ndarray,
    sc_lng:    np.ndarray,
    chunk:     int = HAVERSINE_CHUNK_SIZE,
) -> tuple[np.ndarray, np.ndarray]:
    """
    For each site find the index and distance (miles) of the nearest SC.

    Returns:
        nearest_idx  – (N,) int64, index into sc arrays
        nearest_dist – (N,) float64, distance in miles
    """
    sc_lat_r = np.radians(sc_lat)
    sc_lng_r = np.radians(sc_lng)
    sit_lat_r = np.radians(site_lat)
    sit_lng_r = np.radians(site_lng)

    N = len(site_lat)
    nearest_idx  = np.full(N, -1, dtype=np.int64)
    nearest_dist = np.full(N, np.nan, dtype=np.float64)

    for start in range(0, N, chunk):
        end   = min(start + chunk, N)
        lat1  = sit_lat_r[start:end, None]   # (batch, 1)
        lng1  = sit_lng_r[start:end, None]

        valid = np.isfinite(lat1[:, 0]) & np.isfinite(lng1[:, 0])
        if not valid.any():
            continue

        lat1v = lat1[valid]
        lng1v = lng1[valid]

        dlat = sc_lat_r[None, :] - lat1v        # (n_valid, M)
        dlng = sc_lng_r[None, :] - lng1v

        a = (
            np.sin(dlat / 2) ** 2
            + np.cos(lat1v) * np.cos(sc_lat_r[None, :]) * np.sin(dlng / 2) ** 2
        )
        dist_v = 2 * EARTH_RADIUS_MI * np.arcsin(np.minimum(1.0, np.sqrt(a)))

        best_i = np.argmin(dist_v, axis=1)
        best_d = dist_v[np.arange(len(best_i)), best_i]

        vp = np.where(valid)[0]
        nearest_idx[start + vp]  = best_i
        nearest_dist[start + vp] = best_d

    return nearest_idx, nearest_dist


# ══════════════════════════════════════════════════════════════════
#  STEP 5 — BUILD MAPPING TABLE
# ══════════════════════════════════════════════════════════════════

def _make_station_key(lat: float, lng: float) -> str:
    return f"sc_{round(lat, SC_KEY_DECIMALS):.{SC_KEY_DECIMALS}f}_{round(lng, SC_KEY_DECIMALS):.{SC_KEY_DECIMALS}f}"


def _mapping_confidence(delta_mi: float | None) -> float:
    if delta_mi is None:
        return 0.5     # no Excel distance to compare
    if delta_mi <= 0.1:
        return 1.0
    if delta_mi <= DISTANCE_MATCH_TOLERANCE:
        return 0.9
    if delta_mi <= 1.0:
        return 0.7
    if delta_mi <= 3.0:
        return 0.5
    return 0.3


def build_mapping_table(
    sites_df: pd.DataFrame,
    sc_df:    pd.DataFrame,
    nearest_idx:  np.ndarray,
    nearest_dist: np.ndarray,
    snapshot_ts:  str,
) -> pd.DataFrame:
    """Combine site data + nearest-SC data into the canonical mapping table."""
    rows = []
    for i, site_row in sites_df.iterrows():
        sc_i = nearest_idx[i]
        if sc_i < 0:
            continue  # no valid SC found (missing site coords)

        sc_row     = sc_df.iloc[sc_i]
        comp_dist  = float(nearest_dist[i])
        excel_dist = site_row["distance_excel_mi"]

        delta_mi = (
            abs(comp_dist - excel_dist)
            if excel_dist is not None and np.isfinite(excel_dist)
            else None
        )
        confidence = _mapping_confidence(delta_mi)
        method = (
            "haversine_nearest_verified"
            if delta_mi is not None and delta_mi <= DISTANCE_MATCH_TOLERANCE
            else "haversine_nearest"
        )

        sc_id  = sc_row["sc_id"]
        sc_lat = float(sc_row["sc_lat"])
        sc_lng = float(sc_row["sc_lng"])

        rows.append({
            # ── my site ──────────────────────────────────────
            "my_site_id":       site_row["my_site_id"],
            "my_name":          site_row["my_name"],
            "my_street":        site_row["my_street"],
            "my_city":          site_row["my_city"],
            "my_state":         site_row["my_state"],
            "my_state_full":    site_row["my_state_full"],
            "my_zip":           site_row["my_zip"],
            "my_lat":           site_row["my_lat"],
            "my_lng":           site_row["my_lng"],
            # ── tesla station ────────────────────────────────
            "tesla_site_id":    str(sc_id) if sc_id is not None else None,
            "tesla_location_id": sc_row["sc_location_id"],
            "tesla_station_key": _make_station_key(sc_lat, sc_lng),
            "tesla_name":       sc_row["sc_name"],
            "tesla_street":     sc_row["sc_street"],
            "tesla_city":       sc_row["sc_city"],
            "tesla_state":      sc_row["sc_state"],
            "tesla_zip":        sc_row["sc_zip"],
            "tesla_lat":        sc_lat,
            "tesla_lng":        sc_lng,
            # ── distance ─────────────────────────────────────
            "distance_miles":       comp_dist,          # Haversine computed
            "distance_excel_mi":    excel_dist,         # from original Excel
            "distance_delta_mi":    delta_mi,           # |computed − excel|
            "rank":                 1,                  # always 1 (nearest only)
            # ── metadata ─────────────────────────────────────
            "mapping_method":      method,
            "mapping_confidence":  confidence,
            "snapshot_ts_utc":     snapshot_ts,
        })

    return pd.DataFrame(rows)


# ══════════════════════════════════════════════════════════════════
#  STEP 6 — UNIQUE TESLA STATIONS TABLE
# ══════════════════════════════════════════════════════════════════

def build_tesla_stations_table(mapping_df: pd.DataFrame) -> pd.DataFrame:
    """
    Deduplicate Tesla stations from the mapping table.
    Primary key: tesla_site_id (if present) else tesla_station_key.
    Adds my_site_count column.
    """
    site_counts = (
        mapping_df.groupby("tesla_station_key")["my_site_id"]
        .nunique()
        .rename("my_site_count")
    )

    cols = [
        "tesla_site_id", "tesla_location_id", "tesla_station_key",
        "tesla_name", "tesla_street", "tesla_city", "tesla_state",
        "tesla_zip", "tesla_lat", "tesla_lng",
    ]
    tesla_df = (
        mapping_df[cols]
        .drop_duplicates(subset=["tesla_station_key"])
        .copy()
        .reset_index(drop=True)
    )
    tesla_df = tesla_df.merge(site_counts, on="tesla_station_key", how="left")
    return tesla_df


# ══════════════════════════════════════════════════════════════════
#  SAVE HELPERS
# ══════════════════════════════════════════════════════════════════

def _save(df: pd.DataFrame, stem: str, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    pq  = out_dir / f"{stem}.parquet"
    csv = out_dir / f"{stem}.csv"
    df.to_parquet(pq, index=False)
    df.to_csv(csv, index=False, encoding="utf-8-sig")


# ══════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════

def main() -> None:
    args   = build_parser().parse_args()
    log    = setup_logger("01_prepare_mapping", LOG_DIR,
                          logging_level=10 if args.debug else 20)
    ts     = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir)

    # ── 1. Load Excel ─────────────────────────────────────────────
    log.info("Loading Excel: %s", args.input_xlsx)
    df_raw = load_excel_raw(args.input_xlsx, args.sheet)
    log.info("  Raw shape: %s rows × %s cols", *df_raw.shape)

    schema = infer_excel_schema(df_raw)
    log.info("\n%s", schema)

    missing = schema.missing_critical()
    if missing:
        log.error("Missing critical columns: %s", missing)
        sys.exit(1)

    # ── 2. Normalise my sites ─────────────────────────────────────
    sites_df = normalize_sites(df_raw, schema)
    log.info("My sites: %d rows (after normalise)", len(sites_df))

    # ── 3. Load Tesla SC data ─────────────────────────────────────
    log.info("Loading Tesla SC data from: %s", args.sc_cache)
    sc_df = load_supercharger_data(
        args.sc_cache,
        include_non_open=args.include_non_open,
    )
    log.info("Tesla SCs loaded: %d", len(sc_df))

    # ── 4. Haversine nearest-neighbour ────────────────────────────
    log.info("Running vectorised Haversine nearest-SC lookup …")
    sit_lat = sites_df["my_lat"].astype(float).to_numpy()
    sit_lng = sites_df["my_lng"].astype(float).to_numpy()
    sc_lat  = sc_df["sc_lat"].to_numpy()
    sc_lng  = sc_df["sc_lng"].to_numpy()

    nearest_idx, nearest_dist = _haversine_nearest(sit_lat, sit_lng, sc_lat, sc_lng)
    log.info("  Done. Nearest distances: min=%.2f mi, max=%.2f mi",
             np.nanmin(nearest_dist), np.nanmax(nearest_dist))

    # ── 5. Build mapping table ────────────────────────────────────
    mapping_df = build_mapping_table(sites_df, sc_df, nearest_idx, nearest_dist, ts)

    # Distance delta stats
    deltas = mapping_df["distance_delta_mi"].dropna()
    if len(deltas):
        verified_pct = (deltas <= DISTANCE_MATCH_TOLERANCE).mean() * 100
        log.info(
            "Distance verification vs Excel: "
            "mean_delta=%.3f mi, median=%.3f mi, verified=%.1f%%",
            deltas.mean(), deltas.median(), verified_pct,
        )

    # ── 6. Apply filters ──────────────────────────────────────────
    pre_filter = len(mapping_df)
    if args.max_distance_miles is not None:
        mapping_df = mapping_df[mapping_df["distance_miles"] <= args.max_distance_miles].copy()
        log.info(
            "max_distance_miles filter (≤%.1f mi): %d → %d rows",
            args.max_distance_miles, pre_filter, len(mapping_df),
        )

    # top-n: already nearest-only for now (rank=1), kept for future extension
    if args.top_n != 1:
        log.warning("--top-n > 1 is reserved for future multi-SC support; using 1")

    # ── 7. Build Tesla stations table ─────────────────────────────
    tesla_df = build_tesla_stations_table(mapping_df)

    # ── 8. Drop helper column before saving ──────────────────────
    mapping_out = mapping_df.drop(columns=["distance_excel_mi"], errors="ignore")

    # ── 9. Save ───────────────────────────────────────────────────
    map_stem   = f"my_to_tesla_mapping_{ts}"
    tesla_stem = f"tesla_stations_mapped_{ts}"
    _save(mapping_out, map_stem,   out_dir)
    _save(tesla_df,    tesla_stem, out_dir)

    # ── 10. Summary log ───────────────────────────────────────────
    no_id_pct = mapping_df["tesla_site_id"].isna().mean() * 100
    log.info("━" * 60)
    log.info("My sites:                %d", len(mapping_df))
    log.info("Unique Tesla stations:   %d", len(tesla_df))
    log.info("Missing tesla_site_id:   %.1f%%", no_id_pct)
    log.info("Mapping confidence ≥0.9: %.1f%%",
             (mapping_df["mapping_confidence"] >= 0.9).mean() * 100)
    log.info("Saved → %s/%s.{parquet,csv}", out_dir, map_stem)
    log.info("Saved → %s/%s.{parquet,csv}", out_dir, tesla_stem)
    log.info("━" * 60)
    log.info("Next step: python 02_pricing_collector.py --tesla-stations %s", out_dir)


if __name__ == "__main__":
    import logging as _logging
    # Monkey-patch setup_logger to accept logging_level kwarg
    _orig = setup_logger
    def setup_logger(name, log_dir=LOG_DIR, logging_level=20, **kw):
        return _orig(name, log_dir=log_dir, level=logging_level, **kw)
    main()
