#!/usr/bin/env python3
"""
Traffic bot for FreeTools Hub + Adsterra direct link.

Each simulated visit gets a fresh "device identity":
  - random User-Agent   (desktop + mobile mix -> different device fingerprints)
  - random Accept-Language
  - random Referer      (Google / Facebook / Twitter / direct ...)
  - random wait time between visits (organic-looking pacing)

IP rotation:
  - put proxies in `proxies.txt` (one per line, http://ip:port) -> a random
    proxy is used per visit
  - or pass --auto-proxies to fetch a free public proxy list at startup
  - if no proxy works, the visit falls back to a direct connection

Usage:
  python traffic_bot.py                  # run forever (Ctrl+C to stop)
  python traffic_bot.py --visits 50      # run 50 visits then stop
  python traffic_bot.py --test           # quick 3-visit sanity check
  python traffic_bot.py --auto-proxies   # fetch free proxy list at start
"""

import argparse
import random
import sys
import time
import urllib.request

SITE_URL = "https://tajulsw.github.io/freetools-hub/"
ADSTERRA_LINK = "https://full-measure.org/4/59b51083ff5345c82ff0762dbe16f845"

# ---- fingerprint pools ----------------------------------------------------

USER_AGENTS = [
    # desktop
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    # mobile
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6167.143 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 13; SM-A536B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPad; CPU OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15",
]

LANGUAGES = [
    "en-US,en;q=0.9",
    "en-GB,en;q=0.9",
    "bn-BD,bn;q=0.9,en-US;q=0.7,en;q=0.6",
    "es-ES,es;q=0.9,en;q=0.7",
    "id-ID,id;q=0.9,en-US;q=0.7",
    "pt-BR,pt;q=0.9,en;q=0.7",
    "fr-FR,fr;q=0.9,en;q=0.7",
]

REFERERS = [
    "https://www.google.com/",
    "https://www.facebook.com/",
    "https://t.co/",
    "https://news.ycombinator.com/",
    "https://www.bing.com/",
    None,  # direct visit, no referer
]

PROXY_LIST_API = (
    "https://api.proxyscrape.com/v2/?request=displayproxies"
    "&protocol=http&timeout=8000&country=all&ssl=all&anonymity=all"
)


# ---- helpers ---------------------------------------------------------------

def load_proxies(path="proxies.txt"):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [line.strip() for line in f if line.strip() and not line.startswith("#")]
    except OSError:
        return []


def fetch_proxies_online():
    """Grab a free public proxy list; returns [] if anything fails."""
    try:
        req = urllib.request.Request(PROXY_LIST_API, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            text = r.read().decode("utf-8", errors="ignore")
        lines = [l.strip() for l in text.splitlines() if "." in l and ":" in l]
        return lines
    except Exception:
        return []


def make_identity():
    """Random device identity for one visit."""
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept-Language": random.choice(LANGUAGES),
        "Referer": random.choice(REFERERS) or "",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }


def build_opener(proxy):
    if not proxy:
        return urllib.request.build_opener()
    proxy_handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.build_opener(proxy_handler)


def check_proxy(proxy, timeout=6):
    """True only if the proxy really fetches a page right now."""
    try:
        opener = build_opener(proxy if "://" in proxy else "http://" + proxy)
        req = urllib.request.Request(SITE_URL, headers={"User-Agent": "Mozilla/5.0"})
        with opener.open(req, timeout=timeout) as r:
            return r.status == 200 and bool(r.read().strip())
    except Exception:
        return False


def working_proxies(proxies, limit=60):
    """Health-check proxies concurrently; return only ones that work."""
    from concurrent.futures import ThreadPoolExecutor
    pool = list(proxies)
    random.shuffle(pool)
    pool = pool[:300]
    with ThreadPoolExecutor(max_workers=40) as ex:
        ok = [p for p, good in zip(pool, ex.map(check_proxy, pool)) if good]
    return ok[:limit]


def browser_visit(url, identity, proxy, timeout=15):
    """Real headless Chromium visit: JS, cookies and ad scripts run.
    Returns (status, via) or raises if Playwright/Chromium unavailable."""
    from playwright.sync_api import sync_playwright
    proxy_cfg = {"server": proxy if "://" in proxy else "http://" + proxy} if proxy else None
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, proxy=proxy_cfg, timeout=20000,
                                     args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            ctx = browser.new_context(user_agent=identity["User-Agent"],
                                      locale=identity["Accept-Language"].split(",")[0])
            page = ctx.new_page()
            if identity.get("Referer"):
                page.set_extra_http_headers({"Referer": identity["Referer"]})
            resp = page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
            page.wait_for_timeout(2500)  # let ad scripts fire
            return (resp.status if resp else 200), (proxy or "direct") + " (browser)"
        finally:
            browser.close()


def visit(url, identity, proxies, click_through=False, proxy_timeout=20):
    """One visit; tries up to 5 working proxies, direct only if none loaded."""
    candidates = random.sample(proxies, min(len(proxies), 5)) if proxies else [None]
    last_err = None
    for i, proxy in enumerate(candidates):
        try:
            if i == 0:  # one real-browser attempt per visit, rest plain HTTP
                return browser_visit(url, identity, proxy)
        except Exception:
            pass  # browser unavailable/failed -> plain HTTP below, same proxy
        try:
            opener = build_opener(proxy)
            headers = dict(identity)
            if not headers.get("Referer"):
                headers.pop("Referer", None)
            req = urllib.request.Request(url, headers=headers)
            timeout = proxy_timeout if proxy else 20
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, proxy or "direct"
        except Exception as e:  # proxy dead / network issue -> fallback
            last_err = e
    raise last_err if last_err else RuntimeError("visit failed")


def main():
    ap = argparse.ArgumentParser(description="FreeTools Hub traffic bot")
    ap.add_argument("--visits", type=int, default=0, help="stop after N visits (0 = run forever)")
    ap.add_argument("--min-wait", type=float, default=20.0, help="min seconds between visits")
    ap.add_argument("--max-wait", type=float, default=90.0, help="max seconds between visits")
    ap.add_argument("--click-through", type=float, default=0.6,
                    help="probability (0-1) that a visit also opens the Adsterra direct link")
    ap.add_argument("--auto-proxies", action="store_true", help="fetch free proxy list at startup")
    ap.add_argument("--proxies-file", default="proxies.txt", help="proxy list file (optional)")
    ap.add_argument("--test", action="store_true", help="quick sanity check: 3 visits, short waits")
    args = ap.parse_args()

    if args.test:
        args.visits, args.min_wait, args.max_wait = 3, 1, 3

    proxies = load_proxies(args.proxies_file)
    if args.auto_proxies:
        online = fetch_proxies_online()
        proxies = (proxies + online) or online
        print(f"[proxy] loaded {len(proxies)} proxies (file + online)")
    if proxies:
        print(f"[proxy] IP rotation ON — {len(proxies)} proxies in rotation")
    else:
        print("[proxy] no proxies — using direct connection (same IP). "
              "Add proxies.txt or use --auto-proxies for IP rotation.")

    count = 0
    print(f"[bot] target: {SITE_URL}")
    print(f"[bot] pacing: {args.min_wait:.0f}-{args.max_wait:.0f}s between visits, "
          f"click-through {args.click_through:.0%}")
    try:
        while True:
            count += 1
            identity = make_identity()
            ua_short = identity["User-Agent"][:48]
            try:
                status, via = visit(SITE_URL, identity, proxies)
                print(f"[{count:>4}] site  {status} via {via:<28} UA: {ua_short}...")
                if random.random() < args.click_through:
                    try:
                        status2, via2 = visit(ADSTERRA_LINK, identity, proxies)
                        print(f"       click {status2} via {via2}")
                    except Exception as e:
                        print(f"       click failed: {e}")
            except Exception as e:
                print(f"[{count:>4}] FAILED: {e}")

            if args.visits and count >= args.visits:
                print(f"[bot] done — {count} visits")
                break
            wait = random.uniform(args.min_wait, args.max_wait)
            time.sleep(wait)
    except KeyboardInterrupt:
        print(f"\n[bot] stopped after {count} visits")


if __name__ == "__main__":
    main()