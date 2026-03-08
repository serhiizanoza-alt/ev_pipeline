"""
03_merge_for_model.py — Merge mapping + pricing into financial-model tables.

Inputs
------
  --mapping   directory or .parquet file; default: data/mapping/
              Picks the latest  mapping_<ts>.parquet
  --pricing   directory or .parquet file; default: data/pricing/
              Picks the latest  pricing_<ts>.parquet

Outputs (written to out/)
------
  my_sites_with_nearest_tesla_pricing_<ts>.parquet / .csv
      One row per my-site, wide-pivoted Tesla pricing columns appended.
      Key pricing columns (REST schema):
        ntsla_guest_per_kwh_price   — non-Tesla guest $/kWh
        ntsla_guest_per_min_price   — non-Tesla guest $/min (congestion)
        tsla_member_per_kwh_price   — Tesla member $/kWh
        tsla_member_per_min_price   — Tesla member $/min

  tesla_pricing_by_state_<ts>.parquet / .csv
      Aggregated price stats per state.

  tesla_pricing_by_city_<ts>.parquet / .csv
      Aggregated price stats per city.

Usage
-----
  python 03_merge_for_model.py
  python 03_merge_for_model.py --mapping data/mapping/mapping_20240501.parquet
  python 03_merge_for_model.py --pricing data/pricing/pricing_20240501.parquet
  python 03_merge_for_model.py --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

# ── project imports ────────────────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parent))
import config as cfg
from utils_logging import setup_logger

# ══════════════════════════════════════════════════════════════════════════
#  CONSTANTS
# ══════════════════════════════════════════════════════════════════════════

# Price-component values (from _pricing_shared.py price_component field).
PRICE_COMPONENTS = ["per_kwh", "per_min", "per_session"]

# Vehicle-type + member combos we always ensure columns for in the wide table.
# REST schema: vehicle_type = TSLA | NTSLA, is_member_price = True | False
PRICE_LABELS = ["ntsla_guest", "tsla_member", "tsla_guest", "ntsla_member"]

# Aggregation metrics
AGG_METRICS = ["mean", "median", "min", "max", "count"]

# Columns copied verbatim from mapping into site-level output
SITE_COLS = [
    "my_site_id",
    "my_name",
    "my_street",
    "my_city",
    "my_state",
    "my_state_full",
    "my_zip",
    "my_lat",
    "my_lng",
    "tesla_site_id",
    "tesla_location_id",
    "tesla_station_key",
    "tesla_name",
    "tesla_street",
    "tesla_city",
    "tesla_state",
    "tesla_zip",
    "tesla_lat",
    "tesla_lng",
    "distance_miles",
    "distance_delta_mi",
    "mapping_confidence",
    "mapping_method",
]


# ══════════════════════════════════════════════════════════════════════════
#  FILE RESOLUTION HELPERS
# ══════════════════════════════════════════════════════════════════════════

def _latest_parquet(path: Path, glob_pattern: str) -> Path:
    """Return the most-recently-modified .parquet matching glob_pattern under path."""
    candidates = sorted(path.glob(glob_pattern), key=lambda p: p.stat().st_mtime)
    if not candidates:
        raise FileNotFoundError(
            f"No parquet files matching '{glob_pattern}' found in {path}"
        )
    return candidates[-1]


def resolve_mapping(arg: str | None) -> Path:
    p = Path(arg) if arg else cfg.MAPPING_DIR
    if p.is_dir():
        return _latest_parquet(p, "my_to_tesla_mapping_*.parquet")
    if p.is_file():
        return p
    raise FileNotFoundError(f"Mapping path not found: {p}")


def resolve_pricing(arg: str | None) -> Path:
    p = Path(arg) if arg else cfg.PRICING_DIR
    if p.is_dir():
        return _latest_parquet(p, "pricing_*.parquet")
    if p.is_file():
        return p
    raise FileNotFoundError(f"Pricing path not found: {p}")


# ══════════════════════════════════════════════════════════════════════════
#  LOAD HELPERS
# ══════════════════════════════════════════════════════════════════════════

def load_mapping(path: Path, log) -> pd.DataFrame:
    log.info("Loading mapping from %s", path)
    df = pd.read_parquet(path)
    log.info("  → %d rows, columns: %s", len(df), list(df.columns))
    return df


def load_pricing(path: Path, log) -> pd.DataFrame:
    log.info("Loading pricing from %s", path)
    df = pd.read_parquet(path)
    log.info("  → %d rows, columns: %s", len(df), list(df.columns))
    return df


# ══════════════════════════════════════════════════════════════════════════
#  PIVOT: long pricing → wide per station
# ══════════════════════════════════════════════════════════════════════════

def _pivot_pricing(pricing_df: pd.DataFrame, log) -> pd.DataFrame:
    """
    Pivot long pricing table → one row per tesla_station_key.

    REST schema (02b_pricing_playwright.py) has:
      vehicle_type    — "TSLA" | "NTSLA"
      is_member_price — True (subscription) | False (guest/pay-as-you-go)
      price_component — "per_kwh" | "per_min" | "per_session"
      is_tou          — True if time-of-use pricing

    Wide columns produced (one per label × component):
      ntsla_guest_per_kwh_price   — non-Tesla guest $/kWh  (key competitor metric)
      ntsla_guest_per_min_price   — non-Tesla guest $/min
      tsla_member_per_kwh_price   — Tesla member $/kWh
      tsla_member_per_min_price   — Tesla member $/min
      tsla_guest_per_kwh_price    — Tesla non-member $/kWh  (rare)
      … etc.

    TOU handling: prefer non-TOU row; fall back to mean of TOU rates.
    """

    # ── filter to available pricing ────────────────────────────────────────
    avail = pricing_df[pricing_df["pricing_available"].astype(bool)].copy()
    unavail_keys = set(pricing_df["tesla_station_key"]) - set(avail["tesla_station_key"])

    # TOU mask — use new is_tou column; fall back to old tou_start_local if present
    if "is_tou" in avail.columns:
        tou_mask = avail["is_tou"].fillna(False).astype(bool)
    elif "tou_start_local" in avail.columns:
        tou_mask = avail["tou_start_local"].notna()
    else:
        tou_mask = pd.Series(False, index=avail.index)

    # Build canonical label: "{vehicle_type_lower}_{member|guest}"
    def _label(row) -> str:
        vtype     = row.get("vehicle_type", "")
        is_member = row.get("is_member_price", False)
        v = str(vtype).lower() if vtype else "unknown"
        m = "member" if bool(is_member) else "guest"
        return f"{v}_{m}"

    if "vehicle_type" in avail.columns:
        avail["_label"] = avail.apply(_label, axis=1)
    else:
        # Old schema fallback: single label, no vehicle split
        avail["_label"] = "unknown"

    # For each (station_key, label, price_component), pick best representative row
    rows: list[dict] = []
    group_cols = ["tesla_station_key", "_label", "price_component"]
    for keys, grp in avail.groupby(group_cols, dropna=False):
        skey, label, comp = keys
        grp_tou = tou_mask.reindex(grp.index, fill_value=False)
        simple  = grp[~grp_tou]
        if not simple.empty:
            rep = simple.iloc[0]
        else:
            rep = grp.iloc[0].copy()
            rep["price"] = grp["price"].mean()
        rows.append({
            "tesla_station_key": skey,
            "_col":              f"{label}_{comp}_price",
            "price":             rep["price"],
            "currency":          rep.get("currency"),
            "snapshot_ts_utc":   rep.get("snapshot_ts_utc"),
        })

    # Count TOU entries per station
    tou_counts = (
        avail[tou_mask]
        .groupby("tesla_station_key")
        .size()
        .rename("tou_count")
    )

    if not rows:
        log.warning("No available pricing rows to pivot — output will have NaN price columns")
        wide = pd.DataFrame(columns=["tesla_station_key"])
    else:
        slim = pd.DataFrame(rows)

        # Pivot: one column per (label × component) combination
        price_wide = slim.pivot_table(
            index="tesla_station_key",
            columns="_col",
            values="price",
            aggfunc="first",
        )
        price_wide.columns.name = None
        price_wide = price_wide.reset_index()

        # Currency and snapshot (first per station)
        ccy  = slim.groupby("tesla_station_key")["currency"].first()
        snap = slim.groupby("tesla_station_key")["snapshot_ts_utc"].first()

        wide = price_wide.merge(ccy.reset_index(),  on="tesla_station_key", how="left")
        wide = wide.merge(snap.reset_index(), on="tesla_station_key", how="left")

    # Ensure expected price columns exist (NaN where absent)
    for lbl in PRICE_LABELS:
        for comp in PRICE_COMPONENTS:
            col = f"{lbl}_{comp}_price"
            if col not in wide.columns:
                wide[col] = np.nan

    # Merge TOU count
    wide = wide.merge(tou_counts.reset_index(), on="tesla_station_key", how="left")
    wide["tou_count"] = wide["tou_count"].fillna(0).astype(int)

    # Add pricing_available flag
    wide["pricing_available"] = True

    # ── append unavailable stations ────────────────────────────────────────
    if unavail_keys:
        extra_cols = [c for c in ["error_reason", "http_status"] if c in pricing_df.columns]
        unavail_df = (
            pricing_df[pricing_df["tesla_station_key"].isin(unavail_keys)]
            .drop_duplicates("tesla_station_key")
            [["tesla_station_key", *extra_cols]]
            .copy()
        )
        unavail_df["pricing_available"] = False
        for col in wide.columns:
            if col not in unavail_df.columns:
                unavail_df[col] = np.nan
        wide = pd.concat([wide, unavail_df], ignore_index=True)

    log.info(
        "Pivoted pricing: %d stations with data, %d without",
        int(wide["pricing_available"].sum()),
        int((~wide["pricing_available"]).sum()),
    )
    return wide


# ══════════════════════════════════════════════════════════════════════════
#  MERGE: mapping + wide pricing → site-level table
# ══════════════════════════════════════════════════════════════════════════

def build_site_table(
    mapping_df: pd.DataFrame,
    wide_pricing: pd.DataFrame,
    log,
) -> pd.DataFrame:
    """
    Left-join mapping → wide_pricing on tesla_station_key.
    Keeps ALL my-sites (even those without pricing).
    """
    # Keep only columns that actually exist in mapping
    keep_site = [c for c in SITE_COLS if c in mapping_df.columns]
    sites = mapping_df[keep_site].copy()

    if "tesla_station_key" not in sites.columns:
        log.error("'tesla_station_key' missing from mapping — cannot join")
        return sites

    result = sites.merge(wide_pricing, on="tesla_station_key", how="left")

    # Fill pricing_available = False for sites that didn't match pricing at all
    if "pricing_available" not in result.columns:
        result["pricing_available"] = False
    else:
        result["pricing_available"] = result["pricing_available"].fillna(False)

    log.info(
        "Site table: %d rows | %d with pricing | %d without",
        len(result),
        int(result["pricing_available"].sum()),
        int((~result["pricing_available"]).sum()),
    )
    return result


# ══════════════════════════════════════════════════════════════════════════
#  AGGREGATION TABLES
# ══════════════════════════════════════════════════════════════════════════

def _price_agg(site_df: pd.DataFrame, group_cols: list[str], log) -> pd.DataFrame:
    """
    Aggregate price columns by group_cols.
    Returns a wide DataFrame with columns like:
        per_kwh_price_mean, per_kwh_price_median, per_kwh_price_min,
        per_kwh_price_max, per_kwh_price_count, …
        site_count, sites_with_pricing
    """
    price_cols = [c for c in site_df.columns if c.endswith("_price")]
    if not price_cols:
        log.warning("No price columns found for aggregation")

    # Keep only rows where at least one price exists
    priced = site_df[site_df["pricing_available"].fillna(False)]

    agg_funcs: dict = {}
    for col in price_cols:
        agg_funcs[col] = ["mean", "median", "min", "max", "count"]

    if not agg_funcs:
        agg_df = pd.DataFrame()
    else:
        agg_df = (
            priced.groupby(group_cols, dropna=False)
            .agg(agg_funcs)
            .round(5)
        )
        # Flatten multi-level columns
        agg_df.columns = ["_".join(c) for c in agg_df.columns]
        agg_df = agg_df.reset_index()

    # Site counts (all sites, not just priced)
    counts = (
        site_df.groupby(group_cols, dropna=False)
        .agg(
            site_count=("my_site_id", "count"),
            sites_with_pricing=("pricing_available", "sum"),
        )
        .reset_index()
    )
    counts["sites_with_pricing"] = counts["sites_with_pricing"].fillna(0).astype(int)

    if agg_df.empty:
        return counts

    result = counts.merge(agg_df, on=group_cols, how="left")
    log.info("Agg by %s: %d groups", group_cols, len(result))
    return result


def build_state_table(site_df: pd.DataFrame, log) -> pd.DataFrame:
    group_col = "my_state" if "my_state" in site_df.columns else None
    if group_col is None:
        log.warning("'my_state' not found — state aggregation skipped")
        return pd.DataFrame()
    return _price_agg(site_df, [group_col], log)


def build_city_table(site_df: pd.DataFrame, log) -> pd.DataFrame:
    group_cols = []
    if "my_state" in site_df.columns:
        group_cols.append("my_state")
    if "my_city" in site_df.columns:
        group_cols.append("my_city")
    if not group_cols:
        log.warning("Neither 'my_state' nor 'my_city' found — city aggregation skipped")
        return pd.DataFrame()
    return _price_agg(site_df, group_cols, log)


# ══════════════════════════════════════════════════════════════════════════
#  SAVE HELPERS
# ══════════════════════════════════════════════════════════════════════════

def _save(df: pd.DataFrame, stem: str, out_dir: Path, log, dry_run: bool) -> None:
    if df.empty:
        log.warning("Skipping empty table: %s", stem)
        return
    pq_path  = out_dir / f"{stem}.parquet"
    csv_path = out_dir / f"{stem}.csv"
    if dry_run:
        log.info("[DRY-RUN] Would write %d rows → %s (.parquet + .csv)", len(df), stem)
        return
    df.to_parquet(pq_path, index=False)
    df.to_csv(csv_path, index=False)
    log.info("Saved %d rows → %s (.parquet + .csv)", len(df), stem)


# ══════════════════════════════════════════════════════════════════════════
#  CLI
# ══════════════════════════════════════════════════════════════════════════

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Merge mapping + pricing → financial model tables",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--mapping",
        metavar="PATH",
        default=None,
        help="Mapping directory or .parquet file (default: data/mapping/)",
    )
    p.add_argument(
        "--pricing",
        metavar="PATH",
        default=None,
        help="Pricing directory or .parquet file (default: data/pricing/)",
    )
    p.add_argument(
        "--out-dir",
        metavar="DIR",
        default=str(cfg.OUT_DIR),
        help="Output directory",
    )
    p.add_argument(
        "--log-dir",
        metavar="DIR",
        default=str(cfg.LOG_DIR),
        help="Log directory",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Run without writing any output files",
    )
    return p


# ══════════════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════════════

def main() -> int:
    args = build_parser().parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    log = setup_logger("merge_for_model", log_dir=args.log_dir)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    # ── resolve input files ────────────────────────────────────────────────
    try:
        mapping_path = resolve_mapping(args.mapping)
        pricing_path = resolve_pricing(args.pricing)
    except FileNotFoundError as exc:
        log.error("%s", exc)
        log.error(
            "Run 01_prepare_mapping.py first, then 02_pricing_collector.py."
        )
        return 1

    # ── load ───────────────────────────────────────────────────────────────
    mapping_df = load_mapping(mapping_path, log)
    pricing_df = load_pricing(pricing_path, log)

    if mapping_df.empty:
        log.error("Mapping table is empty — nothing to merge")
        return 1

    # ── pivot pricing to wide ──────────────────────────────────────────────
    if pricing_df.empty:
        log.warning("Pricing table is empty — site table will have no pricing columns")
        wide_pricing = pd.DataFrame(columns=["tesla_station_key", "pricing_available"])
        wide_pricing["pricing_available"] = wide_pricing["pricing_available"].astype(bool)
    else:
        wide_pricing = _pivot_pricing(pricing_df, log)

    # ── build outputs ──────────────────────────────────────────────────────
    site_df   = build_site_table(mapping_df, wide_pricing, log)
    state_df  = build_state_table(site_df, log)
    city_df   = build_city_table(site_df, log)

    # ── save ───────────────────────────────────────────────────────────────
    _save(site_df,  f"my_sites_with_nearest_tesla_pricing_{ts}", out_dir, log, args.dry_run)
    _save(state_df, f"tesla_pricing_by_state_{ts}",              out_dir, log, args.dry_run)
    _save(city_df,  f"tesla_pricing_by_city_{ts}",               out_dir, log, args.dry_run)

    if not args.dry_run:
        log.info("All outputs written to %s", out_dir)
    else:
        log.info("[DRY-RUN] No files written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
