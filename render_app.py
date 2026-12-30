#!/usr/bin/env python3
"""
Render web service: traffic bot + live dashboard.

- Binds to $PORT (Render requirement).
- "/"      -> dashboard UI (visits, clicks, devices, sources, IPs, income estimate)
- "/status"-> JSON stats
- Runs the traffic loop in a background thread: fresh device identity per visit
  (random User-Agent / language / referer), random 20-90s pacing, 100%
  click-through to the Adsterra direct link.
- Proxy/IP rotation ON: loads proxies.txt if present, plus a free public proxy
  list at startup; falls back to direct connection when no proxy works.
"""

import json
import os
import random
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import traffic_bot as bot

# ---- settings --------------------------------------------------------------
MIN_WAIT = 20.0
MAX_WAIT = 90.0
CLICK_THROUGH = 1.0

# income estimate per direct-link click (Adsterra payouts vary by offer/GEO;
# this is a rough range, real numbers live in the Adsterra dashboard)
EST_MIN_PER_CLICK = 0.001   # ~$1 per 1000 clicks
EST_MAX_PER_CLICK = 0.010   # ~$10 per 1000 clicks

_stats = {
    "visits": 0,
    "clicks": 0,
    "failures": 0,
    "started_at": time.time(),
    "proxies_available": 0,
    "last_status": None,
}
_recent = deque(maxlen=60)   # recent visit log (newest last)
_lock = threading.Lock()


def load_all_proxies():
    proxies = bot.load_proxies("proxies.txt")
    if not proxies:
        proxies = bot.fetch_proxies_online()
    return proxies


def record(kind, identity, status, via):
    with _lock:
        _recent.append({
            "t": datetime.now(timezone.utc).strftime("%H:%M:%S"),
            "kind": kind,                       # "site" or "click"
            "device": identity["User-Agent"][:60],
            "lang": identity["Accept-Language"].split(",")[0],
            "source": identity.get("Referer") or "direct",
            "ip": via,                          # proxy url or "direct"
            "status": status,
        })


def bot_loop(proxies):
    while True:
        identity = bot.make_identity()
        try:
            status, via = bot.visit(bot.SITE_URL, identity, proxies, proxy_timeout=8)
            with _lock:
                _stats["visits"] += 1
                _stats["last_status"] = status
            record("site", identity, status, via)
        except Exception:
            with _lock:
                _stats["failures"] += 1
        if random.random() < CLICK_THROUGH:
            try:
                status2, via2 = bot.visit(bot.ADSTERRA_LINK, identity, proxies, proxy_timeout=8)
                with _lock:
                    _stats["clicks"] += 1
                record("click", identity, status2, via2)
            except Exception:
                pass
        time.sleep(random.uniform(MIN_WAIT, MAX_WAIT))


def snapshot():
    with _lock:
        data = dict(_stats)
        data["recent"] = list(_recent)[::-1]   # newest first
        data["uptime_seconds"] = round(time.time() - data["started_at"])
        data["est_income_min"] = round(data["clicks"] * EST_MIN_PER_CLICK, 2)
        data["est_income_max"] = round(data["clicks"] * EST_MAX_PER_CLICK, 2)
    return data


PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta http-equiv="refresh" content="60">
<title>Traffic Bot Dashboard — FreeTools Hub</title>
<style>
  :root { --bg:#0f172a; --card:#1e293b; --line:#334155; --text:#e2e8f0; --muted:#94a3b8;
          --accent:#38bdf8; --accent2:#a78bfa; --ok:#4ade80; }
  * { margin:0; padding:0; box-sizing:border-box; }
  body { font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); padding:24px; }
  .wrap { max-width:1100px; margin:0 auto; }
  h1 { font-size:1.5rem; background:linear-gradient(90deg,var(--accent),var(--accent2));
       -webkit-background-clip:text; background-clip:text; color:transparent; margin-bottom:4px; }
  .sub { color:var(--muted); font-size:.9rem; margin-bottom:20px; }
  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:14px; margin-bottom:22px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; }
  .card .label { color:var(--muted); font-size:.75rem; text-transform:uppercase; letter-spacing:.05em; margin-bottom:6px; }
  .card .value { font-size:1.6rem; font-weight:700; }
  .card .value.ok { color:var(--ok); }
  .card .hint { color:var(--muted); font-size:.75rem; margin-top:4px; }
  table { width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line);
          border-radius:12px; overflow:hidden; font-size:.85rem; }
  th, td { padding:9px 12px; text-align:left; border-bottom:1px solid var(--line); }
  th { color:var(--muted); font-size:.72rem; text-transform:uppercase; letter-spacing:.05em; background:#16213a; }
  tr:last-child td { border-bottom:none; }
  .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:.72rem; font-weight:700; }
  .badge.site { background:rgba(56,189,248,.15); color:var(--accent); }
  .badge.click { background:rgba(167,139,250,.15); color:var(--accent2); }
  .muted { color:var(--muted); }
  .note { color:var(--muted); font-size:.8rem; margin-top:14px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>Traffic Bot Dashboard</h1>
  <div class="sub">FreeTools Hub · tajulsw.github.io/freetools-hub · auto-refreshes every 60s</div>

  <div class="cards">
    <div class="card"><div class="label">Site visits</div><div class="value" id="visits">–</div><div class="hint">pages loaded</div></div>
    <div class="card"><div class="label">Direct-link clicks</div><div class="value" id="clicks">–</div><div class="hint">to Adsterra offer</div></div>
    <div class="card"><div class="label">Est. income</div><div class="value ok" id="income">–</div><div class="hint">estimate only — real $ in Adsterra dashboard</div></div>
    <div class="card"><div class="label">Failures</div><div class="value" id="failures">–</div><div class="hint">failed requests</div></div>
    <div class="card"><div class="label">Uptime</div><div class="value" id="uptime">–</div><div class="hint">since bot start</div></div>
    <div class="card"><div class="label">Proxy / IP rotation</div><div class="value" id="proxies">–</div><div class="hint">proxies in rotation</div></div>
  </div>

  <table>
    <thead><tr><th>Time (UTC)</th><th>Type</th><th>Device</th><th>Language</th><th>Source</th><th>IP used</th><th>Status</th></tr></thead>
    <tbody id="rows"><tr><td colspan="7" class="muted">loading…</td></tr></tbody>
  </table>

  <p class="note">Income figure is an estimate ($1–$10 per 1000 direct-link clicks depending on offer &amp; GEO).
  Actual earnings are shown in your Adsterra dashboard. "IP used" shows the proxy per visit, or "direct" when
  no proxy was available.</p>
</div>

<script>
function fmtUptime(s){
  var h=Math.floor(s/3600), m=Math.floor(s%3600/60), sec=s%60;
  return (h? h+"h ":"")+(m? m+"m ":"")+sec+"s";
}
function load(){
  fetch('/status').then(function(r){return r.json();}).then(function(d){
    document.getElementById('visits').textContent = d.visits;
    document.getElementById('clicks').textContent = d.clicks;
    document.getElementById('income').textContent = '$'+d.est_income_min+'–$'+d.est_income_max;
    document.getElementById('failures').textContent = d.failures;
    document.getElementById('uptime').textContent = fmtUptime(d.uptime_seconds);
    document.getElementById('proxies').textContent = d.proxies_available;
    var rows = d.recent.slice(0,25).map(function(v){
      return '<tr><td class="muted">'+v.t+'</td>'+
        '<td><span class="badge '+v.kind+'">'+v.kind+'</span></td>'+
        '<td>'+v.device+'</td>'+
        '<td class="muted">'+v.lang+'</td>'+
        '<td class="muted">'+v.source.replace('https://','').replace('/','')+'</td>'+
        '<td class="muted">'+v.ip+'</td>'+
        '<td class="ok">'+v.status+'</td></tr>';
    }).join('');
    document.getElementById('rows').innerHTML = rows || '<tr><td colspan="7" class="muted">no visits yet…</td></tr>';
  }).catch(function(){ /* keep last values on transient errors */ });
}
load();
setInterval(load, 10000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/status":
            body = json.dumps(snapshot()).encode("utf-8")
            ctype = "application/json"
        else:
            body = PAGE.encode("utf-8")
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    port = int(os.environ.get("PORT", 10000))
    proxies = load_all_proxies()
    with _lock:
        _stats["proxies_available"] = len(proxies)
    mode = f"{len(proxies)} proxies in rotation" if proxies else "direct (no proxies)"
    t = threading.Thread(target=bot_loop, args=(proxies,), daemon=True)
    t.start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"[render-bot] dashboard on :{port} — bot running, IP mode: {mode}")
    server.serve_forever()


if __name__ == "__main__":
    main()