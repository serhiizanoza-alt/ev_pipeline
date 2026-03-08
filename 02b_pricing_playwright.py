#!/usr/bin/env python3
"""
02b_pricing_playwright.py — Fetch Tesla guest-charging pricing via real Chrome.

Endpoint (confirmed 2026-03):
  GET https://www.tesla.com/api/findus/get-charger-details
      ?locationSlug={tesla_location_id}&programType=supercharger&locale=en-US&isInHkMoTw=false

Key: uses  tesla_location_id  (supercharge.info locationId field), NOT tesla_site_id.
Prices in response are already in USD (not cents).

Strategy (bypasses Akamai Bot Manager):
  1. Launch real Chrome without automation flags (--remote-debugging-port only).
  2. User opens tesla.com/findus manually → Akamai session established.
  3. Playwright connects via CDP to the running Chrome.
  4. fetch() calls are made INSIDE the browser JS context — inherit live session.

Output:
  data/pricing/pricing_<ts>.parquet + .csv
  (compatible with 03_merge_for_model.py)

Usage:
  python 02b_pricing_playwright.py                  # full run, all 652 stations
  python 02b_pricing_playwright.py --max-stations 10 # test run
  python 02b_pricing_playwright.py --skip-launch     # if Chrome already running on port 9222
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).parent))
import config as cfg
from utils_logging import setup_logger
from _pricing_shared import (
    normalize_pricing_rest, _unavailable_record, PRICING_COLUMNS,
)


# ══════════════════════════════════════════════════════════════════════════
#  CONSTANTS
# ══════════════════════════════════════════════════════════════════════════

REST_URL      = cfg.TESLA_PRICING_REST_URL
REST_PARAMS   = cfg.TESLA_PRICING_REST_PARAMS
WARM_UP_URL   = ("https://www.tesla.com/findus?bounds=28.97186302818663%2C"
                 "-80.1404545%2C28.15894709653346%2C-82.2498295"
                 "&search=Alafaya%2C%20FL")

_CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Users\admin\AppData\Local\Google\Chrome\Application\chrome.exe",
]

# JS GET fetch executed inside browser context
_JS_GET = """
async (url) => {
    let resp;
    try {
        resp = await fetch(url, {
            method: "GET",
            credentials: "include",
            headers: { "Accept": "application/json, text/plain, */*" }
        });
    } catch (err) {
        return { status: 0, body: "", error: String(err) };
    }
    const body = await resp.text();
    return { status: resp.status, body: body, error: null };
}
"""


# ══════════════════════════════════════════════════════════════════════════
#  FILE RESOLUTION
# ══════════════════════════════════════════════════════════════════════════

# My-site columns to attach to pricing rows (enables direct zip-based lookup)
_MY_SITE_COLS = ["tesla_station_key", "my_site_id", "my_zip", "my_city", "my_state"]


def _latest_parquet(directory: Path, pattern: str) -> Path:
    candidates = sorted(directory.glob(pattern), key=lambda p: p.stat().st_mtime)
    if not candidates:
        raise FileNotFoundError(
            f"No files matching '{pattern}' in {directory}. "
            "Run 01_prepare_mapping.py first."
        )
    return candidates[-1]


def resolve_my_mapping() -> pd.DataFrame | None:
    """Load my_to_tesla_mapping to get my-site columns for zip enrichment."""
    try:
        pq = _latest_parquet(cfg.MAPPING_DIR, "my_to_tesla_mapping_*.parquet")
        df = pd.read_parquet(pq)
        keep = [c for c in _MY_SITE_COLS if c in df.columns]
        if "tesla_station_key" not in keep:
            return None
        return df[keep].drop_duplicates()
    except (FileNotFoundError, Exception):
        return None


def resolve_stations(arg: str | None) -> pd.DataFrame:
    p = Path(arg) if arg else cfg.MAPPING_DIR
    if p.is_dir():
        pq = _latest_parquet(p, "tesla_stations_mapped_*.parquet")
    elif p.suffix == ".parquet":
        pq = p
    else:
        return pd.read_csv(p)
    return pd.read_parquet(pq)


# ══════════════════════════════════════════════════════════════════════════
#  CHROME LAUNCHER
# ══════════════════════════════════════════════════════════════════════════

def _find_chrome() -> str:
    for path in _CHROME_PATHS:
        if Path(path).exists():
            return path
    raise FileNotFoundError(
        "Chrome not found. Install Google Chrome or pass --chrome-exe."
    )


def launch_chrome(port: int, chrome_exe: str | None) -> subprocess.Popen:
    """Start Chrome with remote debugging but NO automation flags."""
    exe         = chrome_exe or _find_chrome()
    profile_dir = Path(cfg.BASE_DIR) / ".chrome_debug_profile"
    profile_dir.mkdir(exist_ok=True)
    cmd = [exe,
           f"--remote-debugging-port={port}",
           f"--user-data-dir={profile_dir}",
           "--no-first-run",
           "--no-default-browser-check",
           WARM_UP_URL]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ══════════════════════════════════════════════════════════════════════════
#  SINGLE-STATION REST FETCH (inside browser JS context)
# ══════════════════════════════════════════════════════════════════════════

def _fetch_station(
    page, location_id: str, log
) -> tuple[bool, dict, str | None, int | None]:
    """
    Call GET /api/findus/get-charger-details?locationSlug={location_id}
    inside the browser context.
    Returns (available, data, error_reason, http_status).
    """
    url = f"{REST_URL}?locationSlug={location_id}&{REST_PARAMS}"
    try:
        result = page.evaluate(_JS_GET, url)
    except Exception as exc:
        log.debug("evaluate error for locationSlug=%s: %s", location_id, exc)
        return False, {}, f"evaluate_error: {exc}", None

    status = result.get("status", 0)
    err    = result.get("error")
    body   = result.get("body", "")

    if err:
        return False, {}, f"js_error: {err}", status
    if status == 403:
        return False, {}, "blocked_403_akamai", status
    if status == 404:
        return False, {}, "station_not_found_404", status
    if status >= 400:
        return False, {}, f"http_error_{status}", status
    if status == 0:
        return False, {}, "network_error", status

    try:
        data = json.loads(body)
    except ValueError:
        return False, {}, "invalid_json", status

    if not (data.get("data") or {}).get("success"):
        return False, {}, "success_false", status

    return True, data, None, status


# ══════════════════════════════════════════════════════════════════════════
#  COLLECTION LOOP
# ══════════════════════════════════════════════════════════════════════════

def collect_pricing(
    stations_df:  pd.DataFrame,
    page,
    throttle_s:   float,
    snapshot_ts:  str,
    log,
    max_stations: int | None = None,
) -> list[dict]:

    if max_stations:
        stations_df = stations_df.head(max_stations).copy()

    all_records: list[dict] = []
    n_ok = n_fail = 0

    bar = tqdm(stations_df.iterrows(), total=len(stations_df),
               desc="Pricing via browser", unit="station")

    for _, row in bar:
        station_key = str(row["tesla_station_key"])
        site_id     = str(row["tesla_site_id"])   if pd.notna(row.get("tesla_site_id"))     else None
        loc_id_raw  = row.get("tesla_location_id")
        loc_id      = str(loc_id_raw) if pd.notna(loc_id_raw) and str(loc_id_raw) != "nan" else None

        if loc_id is None:
            all_records.append(_unavailable_record(
                site_id, "", station_key, snapshot_ts,
                "missing_tesla_location_id", None,
            ))
            n_fail += 1
            bar.set_postfix(ok=n_ok, fail=n_fail)
            continue

        available, data, error_reason, http_status = _fetch_station(page, loc_id, log)

        if available:
            records = normalize_pricing_rest(
                data, site_id, loc_id, station_key,
                snapshot_ts, REST_URL,
            )
            if records:
                all_records.extend(records)
                n_ok += 1
            else:
                all_records.append(_unavailable_record(
                    site_id, loc_id, station_key, snapshot_ts,
                    "no_pricebooks_in_response", http_status,
                ))
                n_fail += 1
        else:
            all_records.append(_unavailable_record(
                site_id, loc_id, station_key, snapshot_ts,
                error_reason or "unknown", http_status,
            ))
            n_fail += 1

        bar.set_postfix(ok=n_ok, fail=n_fail)
        log.debug("locationSlug=%s → available=%s err=%s", loc_id, available, error_reason)
        time.sleep(throttle_s)

    log.info(
        "Collection done: %d stations → %d OK, %d failed",
        len(stations_df), n_ok, n_fail,
    )
    return all_records


# ══════════════════════════════════════════════════════════════════════════
#  SAVE
# ══════════════════════════════════════════════════════════════════════════

def save_pricing(
    records: list[dict],
    out_dir: Path,
    ts: str,
    log,
    my_mapping: pd.DataFrame | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(records, columns=PRICING_COLUMNS)

    # ── Enrich with my-site columns ────────────────────────────────────────
    # Join on tesla_station_key to add my_site_id, my_zip, my_city, my_state.
    # One Tesla station may serve multiple my-sites → rows are expanded 1:N.
    if my_mapping is not None and not my_mapping.empty:
        site_cols = [c for c in _MY_SITE_COLS if c in my_mapping.columns]
        df = df.merge(my_mapping[site_cols], on="tesla_station_key", how="left")
        added = [c for c in site_cols if c != "tesla_station_key"]
        log.info("  Added my-site columns: %s", added)

    stem = f"pricing_{ts}"
    df.to_parquet(out_dir / f"{stem}.parquet", index=False)
    df.to_csv(out_dir / f"{stem}.csv", index=False, encoding="utf-8-sig")
    n_ok   = int(df["pricing_available"].sum())
    n_fail = int((~df["pricing_available"]).sum())
    log.info("Saved %d rows → %s (.parquet + .csv)", len(df), stem)
    log.info("  pricing_available=True  (stations with data):  %d", n_ok)
    log.info("  pricing_available=False (blocked/not found): %d", n_fail)

    # Quick summary
    priced = df[df["pricing_available"]]
    if not priced.empty:
        guest = priced[priced["vehicle_type"] == "NTSLA"]
        log.info("  Non-Tesla guest rows: %d", len(guest))
        if not guest.empty:
            kwh_prices = guest[guest["price_component"] == "per_kwh"]["price"]
            if not kwh_prices.empty:
                log.info("  Guest $/kWh: min=%.3f  mean=%.3f  max=%.3f",
                         kwh_prices.min(), kwh_prices.mean(), kwh_prices.max())


# ══════════════════════════════════════════════════════════════════════════
#  CLI
# ══════════════════════════════════════════════════════════════════════════

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Fetch Tesla pricing via real Chrome (bypasses Akamai)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--stations",      default=None,               metavar="PATH")
    p.add_argument("--out-dir",       default=str(cfg.PRICING_DIR), metavar="DIR")
    p.add_argument("--log-dir",       default=str(cfg.LOG_DIR),   metavar="DIR")
    p.add_argument("--chrome-port",   type=int, default=9222,     metavar="PORT")
    p.add_argument("--chrome-exe",    default=None,               metavar="PATH")
    p.add_argument("--throttle",      type=float, default=cfg.DEFAULT_THROTTLE_S, metavar="SECS")
    p.add_argument("--max-stations",  type=int, default=None,     metavar="N")
    p.add_argument("--skip-launch",   action="store_true",
                   help="Connect to already-running Chrome (skip launch)")
    p.add_argument("--debug",         action="store_true")
    return p


# ══════════════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════════════

def main() -> int:
    import logging
    args = build_parser().parse_args()
    log  = setup_logger("02b_pricing_playwright", args.log_dir,
                        level=logging.DEBUG if args.debug else logging.INFO)
    ts   = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    log.info("Loading Tesla stations from: %s", args.stations or cfg.MAPPING_DIR)
    stations_df = resolve_stations(args.stations)
    log.info("  Stations: %d", len(stations_df))

    my_mapping = resolve_my_mapping()
    if my_mapping is not None:
        log.info("  My-site mapping loaded: %d rows (for zip enrichment)", len(my_mapping))
    else:
        log.warning("  my_to_tesla_mapping_*.parquet not found — my_zip column will be absent")

    # ── Launch Chrome ──────────────────────────────────────────────────────
    chrome_proc = None
    if not args.skip_launch:
        try:
            log.info("Launching Chrome with --remote-debugging-port=%d ...", args.chrome_port)
            chrome_proc = launch_chrome(args.chrome_port, args.chrome_exe)
            time.sleep(3)
        except FileNotFoundError as exc:
            log.error("%s", exc)
            return 1

    # ── Prompt ────────────────────────────────────────────────────────────
    print()
    print("=" * 65)
    print("  Chrome has opened on the Tesla FindUs map.")
    print()
    print("  1. Wait for the map to load with Supercharger pins.")
    print("  2. If you see a cookie popup or CAPTCHA — complete it.")
    print("  3. Press ENTER here to start collecting pricing.")
    print("=" * 65)
    print()
    input("  Press ENTER when the map is loaded ... ")
    print()

    # ── Connect via CDP ───────────────────────────────────────────────────
    from playwright.sync_api import sync_playwright

    log.info("Connecting to Chrome on port %d ...", args.chrome_port)
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(
                f"http://localhost:{args.chrome_port}"
            )
        except Exception as exc:
            log.error("Cannot connect to Chrome: %s", exc)
            if chrome_proc:
                chrome_proc.terminate()
            return 1

        pages = browser.contexts[0].pages if browser.contexts else []
        page  = next((p for p in pages if "tesla.com" in p.url), pages[0] if pages else None)
        if page is None:
            log.error("No open pages found.")
            browser.close()
            if chrome_proc:
                chrome_proc.terminate()
            return 1

        log.info("Connected. Active page: %s", page.url)

        # Quick sanity test
        log.info("Sanity test on locationSlug=YakimaWAsupercharger ...")
        ok, data, err, status = _fetch_station(page, "YakimaWAsupercharger", log)
        log.info("  Test → status=%s, available=%s, err=%s", status, ok, err)
        if not ok:
            log.error(
                "Test fetch failed. The Akamai session may not be established.\n"
                "Try scrolling/clicking on the map in Chrome, then re-run."
            )
            browser.close()
            if chrome_proc:
                chrome_proc.terminate()
            return 1

        # ── Full collection ────────────────────────────────────────────────
        records = collect_pricing(
            stations_df, page,
            throttle_s=args.throttle,
            snapshot_ts=ts,
            log=log,
            max_stations=args.max_stations,
        )
        browser.close()

    if chrome_proc:
        chrome_proc.terminate()

    if not records:
        log.warning("No records collected.")
        return 1

    save_pricing(records, Path(args.out_dir), ts, log, my_mapping=my_mapping)
    log.info("Next: python 03_merge_for_model.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
