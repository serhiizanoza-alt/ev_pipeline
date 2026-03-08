"""
debug_siteids.py — find and validate Tesla pricing API endpoint.

Usage:
  python debug_siteids.py --test-api              # test REST endpoint on sample stations
  python debug_siteids.py --sniff --skip-terminate  # sniff network (Chrome must be running)
  python debug_siteids.py --relaunch --sniff --skip-terminate  # launch Chrome + sniff
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import config as cfg

_CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
_DEBUG_PORT  = 9222
_WARM_UP_URL = "https://www.tesla.com/findus?bounds=28.97186302818663%2C-80.1404545%2C28.15894709653346%2C-82.2498295&search=Alafaya%2C%20FL"

# Confirmed real endpoint (discovered via network sniffing)
REST_API_URL = "https://www.tesla.com/api/findus/get-charger-details"


# ── Chrome launcher ───────────────────────────────────────────────────────────

def _launch_chrome(port: int) -> subprocess.Popen:
    profile_dir = Path(cfg.BASE_DIR) / ".chrome_debug_profile"
    profile_dir.mkdir(exist_ok=True)
    cmd = [_CHROME_EXE, f"--remote-debugging-port={port}",
           f"--user-data-dir={profile_dir}", "--no-first-run",
           "--no-default-browser-check", _WARM_UP_URL]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ── JS fetch helper ───────────────────────────────────────────────────────────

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


def _fetch_get(page, url: str) -> tuple[int, str]:
    result = page.evaluate(_JS_GET, url)
    return result["status"], result.get("body", "")


# ── Test REST API ─────────────────────────────────────────────────────────────

def test_api(page) -> None:
    """
    Test the confirmed REST endpoint with tesla_location_id values.
    locationSlug = supercharge.info locationId field.
    """
    import pandas as pd
    df = pd.read_parquet(
        sorted(Path("data/mapping").glob("tesla_stations_mapped_*.parquet"),
               key=lambda p: p.stat().st_mtime)[-1]
    )

    # Sample: mix of numeric and slug locationIds, various states
    samples = df.sample(min(8, len(df)), random_state=42)

    print(f"\n{'='*80}")
    print(f"  Testing REST endpoint:  {REST_API_URL}")
    print(f"  locationSlug = tesla_location_id  (supercharge.info locationId)")
    print(f"{'='*80}")

    found_pricing = []

    for _, row in samples.iterrows():
        loc_id  = str(row["tesla_location_id"])
        name    = row.get("tesla_name", "")
        city    = row.get("tesla_city", "")
        state   = row.get("tesla_state", "")
        url     = (f"{REST_API_URL}?locationSlug={loc_id}"
                   f"&programType=supercharger&locale=en-US&isInHkMoTw=false")

        status, body = _fetch_get(page, url)

        if status == 200:
            try:
                data = json.loads(body)
                # Find pricing fields anywhere in the response
                body_str  = json.dumps(data)
                has_price = any(k in body_str.lower() for k in
                                ("price", "rate", "cost", "kwh", "$/", "fee"))
                print(f"\n  [{status} OK] {loc_id:>10}  {name} ({city}, {state})")
                # Print relevant keys
                if isinstance(data, dict):
                    top_keys = list(data.keys())[:12]
                    print(f"    top keys: {top_keys}")
                    # Look for nested pricing
                    for k, v in data.items():
                        ks = json.dumps(v).lower()
                        if any(x in ks for x in ("price","rate","kwh","cost","fee")):
                            print(f"    [{k}] → {json.dumps(v)[:300]}")
                elif isinstance(data, list) and data:
                    print(f"    list of {len(data)} items, first keys: {list(data[0].keys())[:8]}")
                if has_price:
                    found_pricing.append({"loc_id": loc_id, "name": name, "data": data})
                    print(f"    *** PRICING DATA DETECTED ***")
            except Exception as exc:
                print(f"\n  [{status}] {loc_id}  {name}  — JSON parse error: {exc}")
                print(f"    body[:300]: {body[:300]}")
        else:
            print(f"\n  [{status}]     {loc_id:>10}  {name} ({city}, {state})")
            if body:
                print(f"    body[:200]: {body[:200]}")
        time.sleep(0.8)

    print(f"\n{'='*80}")
    print(f"  Tested {len(samples)} stations | found pricing in {len(found_pricing)}")

    if found_pricing:
        dump_path = Path("debug_pricing_sample.json")
        dump_path.write_text(
            json.dumps(found_pricing[0]["data"], indent=2, ensure_ascii=False),
            encoding="utf-8"
        )
        print(f"  First pricing response saved to: {dump_path}")


# ── Network sniffer ───────────────────────────────────────────────────────────

_SKIP_EXT    = re.compile(r"\.(js|css|png|jpg|svg|woff|ico|gif|webp)(\?|$)", re.IGNORECASE)
_KEYWORDS    = re.compile(r"pricing|chargingSite|graphql|findus|charger|rates|kwh|api", re.IGNORECASE)


def sniff_mode(page, duration_s: int) -> None:
    intercepted: list[dict] = []

    def on_request(req):
        url = req.url
        if _SKIP_EXT.search(url):
            return
        method = req.method
        body_raw = req.post_data or ""
        if method == "POST" or _KEYWORDS.search(url):
            intercepted.append({"type":"REQ","method":method,"url":url,"body":body_raw[:800]})
            print(f"\n  [REQ  {method}] {url}")
            if body_raw:
                try:
                    bd = json.loads(body_raw)
                    print(f"    op={bd.get('operationName')!r}  vars={json.dumps(bd.get('variables',{}))[:200]}")
                except Exception:
                    print(f"    body: {body_raw[:200]}")

    def on_response(resp):
        url = resp.url
        if _SKIP_EXT.search(url):
            return
        if resp.request.method == "POST" or _KEYWORDS.search(url):
            status = resp.status
            try:    body = resp.text()
            except: body = "<unreadable>"
            intercepted.append({"type":"RESP","status":status,"url":url,"body":body[:2000]})
            print(f"\n  [RESP {status}] {url}")
            try:
                bd = json.loads(body)
                print(f"    JSON keys: {list(bd.keys())[:10] if isinstance(bd,dict) else type(bd).__name__}")
                print(f"    body[:400]: {json.dumps(bd)[:400]}")
            except:
                print(f"    body[:300]: {body[:300]}")

    page.on("request",  on_request)
    page.on("response", on_response)

    print(f"\n{'='*65}")
    print(f"  Sniffing. Click a pin → then press ENTER.")
    print(f"{'='*65}\n")
    try:
        input("  Press ENTER to save dump and exit ... ")
    except EOFError:
        time.sleep(duration_s)

    dump_path = Path("debug_network_dump.json")
    dump_path.write_text(json.dumps(intercepted, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDump saved: {dump_path}  ({len(intercepted)} entries)")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port",           type=int, default=_DEBUG_PORT)
    ap.add_argument("--relaunch",       action="store_true")
    ap.add_argument("--skip-terminate", action="store_true")
    ap.add_argument("--sniff",          action="store_true")
    ap.add_argument("--sniff-secs",     type=int, default=90)
    ap.add_argument("--test-api",       action="store_true")
    args = ap.parse_args()

    if not args.sniff and not args.test_api:
        ap.print_help()
        return

    chrome_proc = None
    if args.relaunch:
        print(f"Launching Chrome on port {args.port}...")
        chrome_proc = _launch_chrome(args.port)
        time.sleep(3)
        print(f"\nChrome opened → navigate to  {_WARM_UP_URL}")
        input("Press ENTER when the map is visible ... ")

    from playwright.sync_api import sync_playwright
    print(f"Connecting to Chrome on port {args.port}...")
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(f"http://localhost:{args.port}")
        except Exception as exc:
            print(f"ERROR: {exc}\nUse --relaunch to start Chrome first.")
            return
        pages = browser.contexts[0].pages if browser.contexts else []
        page  = next((p for p in pages if "tesla.com" in p.url), pages[0] if pages else None)
        if page is None:
            print("No open pages found.")
            browser.close()
            return
        print(f"Connected. Page: {page.url}")

        if args.sniff:
            sniff_mode(page, args.sniff_secs)
        if args.test_api:
            test_api(page)

        browser.close()

    if chrome_proc and not args.skip_terminate:
        chrome_proc.terminate()


if __name__ == "__main__":
    main()
