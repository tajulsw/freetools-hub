#!/usr/bin/env python3
"""
Render web service: controllable traffic-bot system with live dashboard.

- Binds to $PORT (Render requirement).
- "/"        -> control panel + dashboard UI
                (Start / Stop / Reset / speed presets, live stats, visit log)
- "/status"  -> JSON stats (incl. egress IP + current speed)
- "/control" -> POST {"action": "start"|"stop"|"restart"|"speed", "value": ...}
- The bot loop runs in a background thread: fresh device identity per visit
  (random User-Agent / language / referer), configurable pacing, 100%
  click-through to the Adsterra direct link.
- Proxy/IP rotation: loads proxies.txt if present, plus a free public proxy
  list at startup; falls back to direct connection when no proxy works.
- Keep-alive thread pings the public URL every 10 min so the Render free
  instance never sleeps -> 24-hour ON.
- BOT_ENABLED env var (default "true") sets the initial state — after any
  Render restart/redeploy the system comes back ON automatically.
"""

import json
import os
import random
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import traffic_bot as bot

# ---- settings --------------------------------------------------------------
SPEED_PRESETS = {
    "relaxed": (60.0, 180.0),   # ~20-40 clicks/hour — most organic look
    "normal":  (20.0, 90.0),    # ~50-90 clicks/hour — default
    "fast":    (8.0, 25.0),     # ~150-250 clicks/hour — quick targets
    "turbo":   (3.0, 10.0),     # ~400-600 clicks/hour — max speed (bot-ish)
}
CLICK_THROUGH = 1.0
PROXY_TIMEOUT = 8          # seconds before falling back to direct
KEEPALIVE_EVERY = 600      # seconds between self-pings (Render sleeps at 15 min)

PROXY_REFRESH = 900        # re-fetch + health-check proxies every 15 min
STATS_FILE = os.environ.get("STATS_FILE", "stats.json")
CONTROL_TOKEN = os.environ.get("CONTROL_TOKEN", "")

_running = threading.Event()
_settings = {"min_wait": SPEED_PRESETS["normal"][0],
             "max_wait": SPEED_PRESETS["normal"][1],
             "speed": "normal"}
_egress_ip = "fetching…"
_stats = {
    "visits": 0,
    "clicks": 0,
    "failures": 0,
    "click_failures": 0,
    "proxies_loaded": 0,
    "started_at": time.time(),
    "proxies_available": 0,
    "last_status": None,
}
_recent = deque(maxlen=60)   # recent visit log (newest last)
_lock = threading.Lock()
_adsterra_cache = {"at": 0, "data": None}


_proxies = []
_proxies_lock = threading.Lock()


def refresh_proxies():
    """Fetch the free list, keep only proxies that pass a live check."""
    global _proxies
    raw = bot.load_proxies("proxies.txt") or bot.fetch_proxies_online()
    good = bot.working_proxies(raw) if raw else []
    with _proxies_lock:
        _proxies = good
    with _lock:
        _stats["proxies_loaded"] = len(raw)
        _stats["proxies_available"] = len(good)
    print(f"[proxy] {len(good)}/{len(raw)} proxies passed live check")
    return good


def proxy_refresh_loop():
    while True:
        time.sleep(PROXY_REFRESH)
        try:
            refresh_proxies()
        except Exception as e:
            print(f"[proxy] refresh failed: {e}")


def save_stats():
    try:
        with _lock:
            data = {k: _stats[k] for k in ("visits", "clicks", "failures", "click_failures")}
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


def load_stats():
    try:
        with open(STATS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        with _lock:
            for k in ("visits", "clicks", "failures", "click_failures"):
                if isinstance(data.get(k), int):
                    _stats[k] = data[k]
    except Exception:
        pass


def fetch_egress_ip():
    """Resolve the public IP this instance sends traffic from."""
    global _egress_ip
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as r:
                ip = r.read().decode("utf-8", errors="ignore").strip()
            if ip:
                _egress_ip = ip
                return
        except Exception:
            continue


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


def bot_loop():
    while True:
        # wait here while stopped — resumes instantly on Start
        if not _running.wait(timeout=1):
            continue

        identity = bot.make_identity()
        with _proxies_lock:
            proxies = list(_proxies)
        try:
            status, via = bot.visit(bot.SITE_URL, identity, proxies,
                                    proxy_timeout=PROXY_TIMEOUT)
            with _lock:
                _stats["visits"] += 1
                _stats["last_status"] = status
            record("site", identity, status, via)
        except Exception:
            with _lock:
                _stats["failures"] += 1
            save_stats()

        if random.random() < CLICK_THROUGH and _running.is_set():
            try:
                status2, via2 = bot.visit(bot.ADSTERRA_LINK, identity, proxies,
                                          proxy_timeout=PROXY_TIMEOUT)
                with _lock:
                    _stats["clicks"] += 1
                record("click", identity, status2, via2)
            except Exception:
                with _lock:
                    _stats["click_failures"] += 1
                    _stats["failures"] += 1
            save_stats()

        # interruptible pacing sleep — Stop takes effect within ~1s
        with _lock:
            lo, hi = _settings["min_wait"], _settings["max_wait"]
        deadline = time.time() + random.uniform(lo, hi)
        while time.time() < deadline and _running.is_set():
            time.sleep(0.5)


def keepalive_loop():
    """Ping our own public URL so the Render free instance never sleeps."""
    url = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    while True:
        time.sleep(KEEPALIVE_EVERY)
        try:
            fetch_egress_ip()          # keep the IP card fresh too
        except Exception:
            pass
        if url:
            try:
                req = urllib.request.Request(url + "/status",
                                             headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=10):
                    pass
                print(f"[keepalive] pinged {url}/status — instance stays awake 24h")
            except Exception as e:
                print(f"[keepalive] ping failed: {e}")


def adsterra_stats():
    """Real Adsterra revenue via Publisher API (token in env, never exposed)."""
    now=time.time()
    if _adsterra_cache["data"] is not None and now-_adsterra_cache["at"]<300:
        return _adsterra_cache["data"]
    token=os.environ.get("ADSTERRA_API_TOKEN","").strip()
    if not token:
        data={"ok":False,"error":"ADSTERRA_API_TOKEN not set"}
        _adsterra_cache.update(at=now,data=data); return data
    today=datetime.now(timezone.utc).date()
    start=today-timedelta(days=364)
    start30=(today-timedelta(days=29)).isoformat()
    url=("https://api3.adsterratools.com/publisher/stats.json"
         f"?start_date={start.isoformat()}&finish_date={today.isoformat()}&group_by[]=date")
    try:
        req=urllib.request.Request(url,headers={"X-API-Key":token,"Accept":"application/json","User-Agent":"Mozilla/5.0"})
        with urllib.request.urlopen(req,timeout=15) as r:
            raw=json.loads(r.read().decode("utf-8",errors="ignore") or "{}")
        items=raw if isinstance(raw,list) else raw.get("items") or raw.get("data") or raw.get("stats") or []
        if isinstance(items,dict): items=list(items.values())
        def num(x):
            try: return float(str(x).replace("$","").replace(",",""))
            except Exception: return 0.0
        rev=imp=clk=0.0; rev30=imp30=clk30=0.0; today_rev=0.0; rows=[]
        for it in items:
            if not isinstance(it,dict): continue
            r_=num(it.get("revenue",it.get("income",it.get("earnings",0))))
            i_=num(it.get("impressions",it.get("impression",0)))
            c_=num(it.get("clicks",it.get("click",0)))
            d=str(it.get("date",""))[:10]
            rev+=r_; imp+=i_; clk+=c_
            if d>=start30: rev30+=r_; imp30+=i_; clk30+=c_
            if d==today.isoformat(): today_rev+=r_
            rows.append({"date":d,"revenue":round(r_,4),"impressions":int(i_),"clicks":int(c_)})
        data={"ok":True,"revenue_total":round(rev,4),"revenue_30d":round(rev30,4),"revenue_today":round(today_rev,4),
              "impressions_total":int(imp),"clicks_total":int(clk),"impressions_30d":int(imp30),"clicks_30d":int(clk30),
              "cpm":round(rev/imp*1000,4) if imp else 0,
              "ctr":round(clk/imp*100,3) if imp else 0,
              "days":rows[-30:],"updated_at":datetime.now(timezone.utc).isoformat()}
    except Exception as e:
        data={"ok":False,"error":str(e)[:200]}
    _adsterra_cache.update(at=now,data=data); return data


def snapshot():
    with _lock:
        data = dict(_stats)
        data["recent"] = list(_recent)[::-1]    # newest first
        data["uptime_seconds"] = round(time.time() - data["started_at"])
    data["adsterra"] = adsterra_stats()
    data["running"] = _running.is_set()
    data["egress_ip"] = _egress_ip
    with _lock:
        data["speed"] = _settings["speed"]
    return data


PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Traffic Bot Control Panel — FreeTools Hub</title>
<style>
  :root { --bg:#0f172a; --card:#1e293b; --line:#334155; --text:#e2e8f0; --muted:#94a3b8;
          --accent:#38bdf8; --accent2:#a78bfa; --ok:#4ade80; --warn:#fbbf24; --bad:#f87171; }
  * { margin:0; padding:0; box-sizing:border-box; }
  body { font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); padding:24px; }
  .wrap { max-width:1100px; margin:0 auto; }
  h1 { font-size:1.5rem; background:linear-gradient(90deg,var(--accent),var(--accent2));
       -webkit-background-clip:text; background-clip:text; color:transparent; margin-bottom:4px; }
  .sub { color:var(--muted); font-size:.9rem; margin-bottom:18px; }

  .controls { display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-bottom:22px; }
  .controls button {
    border:none; border-radius:10px; padding:10px 22px; font-size:.95rem; font-weight:700;
    cursor:pointer; color:#0f172a; transition:transform .12s ease, opacity .12s ease;
  }
  .controls button:hover { transform:translateY(-2px); }
  .controls button:disabled { opacity:.45; cursor:default; transform:none; }
  #btnStart { background:var(--ok); }
  #btnStop  { background:var(--warn); }
  #btnReset { background:var(--accent2); }
  .speedbox { display:flex; align-items:center; gap:8px; color:var(--muted); font-size:.9rem; }
  .speedbox select {
    background:var(--card); color:var(--text); border:1px solid var(--line);
    border-radius:8px; padding:8px 10px; font-size:.9rem;
  }
  .state { margin-left:auto; display:flex; align-items:center; gap:8px; font-weight:700; }
  .dot { width:12px; height:12px; border-radius:50%; background:var(--bad); }
  .dot.on { background:var(--ok); box-shadow:0 0 10px rgba(74,222,128,.7); }

  .ipbar {
    display:flex; align-items:center; gap:14px; flex-wrap:wrap;
    background:linear-gradient(90deg, rgba(56,189,248,.12), rgba(167,139,250,.12));
    border:1px solid var(--line); border-radius:12px; padding:14px 18px; margin-bottom:22px;
  }
  .ipbar .iplabel { color:var(--muted); font-size:.75rem; text-transform:uppercase; letter-spacing:.06em; }
  .ipbar .ipvalue { font-size:1.35rem; font-weight:800; color:var(--accent); font-family:ui-monospace,Consolas,monospace; }
  .ipbar .ipnote { color:var(--muted); font-size:.8rem; margin-left:auto; }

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
  td.ipcell { font-family:ui-monospace,Consolas,monospace; color:var(--accent); }
  .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:.72rem; font-weight:700; }
  .badge.site { background:rgba(56,189,248,.15); color:var(--accent); }
  .badge.click { background:rgba(167,139,250,.15); color:var(--accent2); }
  .muted { color:var(--muted); }
  .ok { color:var(--ok); }
  .note { color:var(--muted); font-size:.8rem; margin-top:14px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>Traffic Bot Control Panel</h1>
  <div class="sub">FreeTools Hub · tajulsw.github.io/freetools-hub · stats refresh every 10s</div>

  <div class="ipbar">
    <div>
      <div class="iplabel">Source IP (egress)</div>
      <div class="ipvalue" id="egressIp">…</div>
    </div>
    <div class="ipnote">the public IP every visit goes out from — per-visit IP (proxy or direct) is in the table below</div>
  </div>

  <div class="controls">
    <button id="btnStart">▶ Start</button>
    <button id="btnStop">⏸ Stop</button>
    <button id="btnReset">↺ Reset stats</button>
    <div class="speedbox">Speed
      <select id="speedSel">
        <option value="relaxed">relaxed · 60–180s</option>
        <option value="normal" selected>normal · 20–90s</option>
        <option value="fast">fast · 8–25s</option>
        <option value="turbo">turbo · 3–10s</option>
      </select>
    </div>
    <div class="state"><span class="dot" id="dot"></span><span id="stateText">…</span></div>
  </div>

  <div class="cards">
    <div class="card"><div class="label">Site visits</div><div class="value" id="visits">–</div><div class="hint">pages loaded</div></div>
    <div class="card"><div class="label">Direct-link clicks</div><div class="value" id="clicks">–</div><div class="hint">to Adsterra offer</div></div>
    <div class="card"><div class="label">Total income (Adsterra)</div><div class="value ok" id="income">–</div><div class="hint" id="incomeHint">loading real revenue…</div></div>
    <div class="card"><div class="label">Failures</div><div class="value" id="failures">–</div><div class="hint">failed requests</div></div>
    <div class="card"><div class="label">Uptime</div><div class="value" id="uptime">–</div><div class="hint">since start/reset</div></div>
    <div class="card"><div class="label">Working proxies</div><div class="value" id="proxies">–</div><div class="hint">proxies in rotation</div></div>
  </div>

  <table>
    <thead><tr><th>Time (UTC)</th><th>Type</th><th>Device</th><th>Language</th><th>Source</th><th>IP used</th><th>Status</th></tr></thead>
    <tbody id="rows"><tr><td colspan="7" class="muted">loading…</td></tr></tbody>
  </table>

  <p class="note">Start resumes the bot; Stop pauses it without losing stats; Reset clears counters;
  Speed changes the visit pace live (relaxed = most organic, turbo = max clicks/hour).
  Keep-alive pings every 10 min so the Render free instance runs 24h. After a restart the system
  comes back ON automatically (BOT_ENABLED=true default).</p>
</div>

<script>
function fmtUptime(s){
  var h=Math.floor(s/3600), m=Math.floor(s%3600/60), sec=s%60;
  return (h? h+"h ":"")+(m? m+"m ":"")+sec+"s";
}
function setState(running){
  document.getElementById('dot').className = 'dot' + (running ? ' on' : '');
  document.getElementById('stateText').textContent = running ? 'RUNNING' : 'STOPPED';
  document.getElementById('btnStart').disabled = running;
  document.getElementById('btnStop').disabled = !running;
}
function load(){
  fetch('/status').then(function(r){return r.json();}).then(function(d){
    setState(d.running);
    document.getElementById('egressIp').textContent = d.egress_ip;
    document.getElementById('speedSel').value = d.speed;
    document.getElementById('visits').textContent = d.visits;
    document.getElementById('clicks').textContent = d.clicks;
    var a=d.adsterra||{};
    if(a.ok){document.getElementById('income').textContent='$'+Number(a.revenue_total).toFixed(2);
      document.getElementById('incomeHint').textContent='today $'+Number(a.revenue_today).toFixed(2)+' · 30d $'+Number(a.revenue_30d).toFixed(2)+' · clicks '+a.clicks_total;}
    else{document.getElementById('income').textContent='API off';
      document.getElementById('incomeHint').textContent=(a.error||'Adsterra API not connected');}
    document.getElementById('failures').textContent = d.failures;
    document.getElementById('uptime').textContent = fmtUptime(d.uptime_seconds);
    document.getElementById('proxies').textContent = d.proxies_available;
    var rows = d.recent.slice(0,25).map(function(v){
      return '<tr><td class="muted">'+v.t+'</td>'+
        '<td><span class="badge '+v.kind+'">'+v.kind+'</span></td>'+
        '<td>'+v.device+'</td>'+
        '<td class="muted">'+v.lang+'</td>'+
        '<td class="muted">'+v.source.replace('https://','').replace('/','')+'</td>'+
        '<td class="ipcell">'+v.ip+'</td>'+
        '<td class="ok">'+v.status+'</td></tr>';
    }).join('');
    document.getElementById('rows').innerHTML = rows || '<tr><td colspan="7" class="muted">no visits yet…</td></tr>';
  }).catch(function(){ /* keep last values on transient errors */ });
}
function control(payload){
  var tok = localStorage.getItem('controlToken') || '';
  fetch('/control', {method:'POST', headers:{'Content-Type':'application/json','X-Control-Token':tok},
                     body: JSON.stringify(payload)})
    .then(function(r){return r.json();})
    .then(function(d){
      if(d && d.error==='unauthorized'){
        var t = prompt('Control password দিন:');
        if(t){ localStorage.setItem('controlToken', t); control(payload); }
        return;
      }
      setState(d.running); load();
    });
}
document.getElementById('btnStart').addEventListener('click', function(){ control({action:'start'}); });
document.getElementById('btnStop').addEventListener('click', function(){ control({action:'stop'}); });
document.getElementById('btnReset').addEventListener('click', function(){ control({action:'restart'}); });
document.getElementById('speedSel').addEventListener('change', function(){ control({action:'speed', value:this.value}); });
load();
setInterval(load, 10000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # GET control links: /start, /stop, /reset, /speed?value=fast —
        # so the bot can be driven from a plain clickable link
        path, _, query = self.path.partition("?")
        if path == "/health":
            # lightweight health endpoint for cron-job.org ping
            d = snapshot()
            self._send(json.dumps({"ok": True, "running": d["running"],
                                   "visits": d["visits"], "clicks": d["clicks"],
                                   "egress_ip": d["egress_ip"]}).encode("utf-8"),
                       "application/json")
        elif path == "/adsterra":
            self._send(json.dumps(adsterra_stats()).encode("utf-8"), "application/json")
        elif path == "/status":
            self._send(json.dumps(snapshot()).encode("utf-8"), "application/json")
        elif path in ("/start", "/stop", "/reset") and not CONTROL_TOKEN:
            if path == "/start":
                _running.set()
            elif path == "/stop":
                _running.clear()
            else:
                with _lock:
                    _stats.update(visits=0, clicks=0, failures=0,
                                  started_at=time.time(), last_status=None)
                    _recent.clear()
                _running.set()
            self._send(json.dumps({"ok": True, "action": path,
                                   "running": _running.is_set()}).encode("utf-8"),
                       "application/json")
        elif path == "/speed" and not CONTROL_TOKEN:
            qs = parse_qs(query)
            v = (qs.get("value", ["normal"])[0] or "normal").lower()
            if v in SPEED_PRESETS:
                with _lock:
                    _settings["min_wait"], _settings["max_wait"] = SPEED_PRESETS[v]
                    _settings["speed"] = v
            self._send(json.dumps({"ok": True, "action": "speed",
                                   "speed": _settings["speed"]}).encode("utf-8"),
                       "application/json")
        else:
            self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):
        if self.path == "/control":
            if CONTROL_TOKEN and self.headers.get("X-Control-Token") != CONTROL_TOKEN:
                self._send(json.dumps({"ok": False, "error": "unauthorized"}).encode(), "application/json")
                return
            length = int(self.headers.get("Content-Length", 0) or 0)
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                data = {}
            action = str(data.get("action", ""))
            if action == "start":
                _running.set()
            elif action == "stop":
                _running.clear()
            elif action == "restart":
                with _lock:
                    _stats.update(visits=0, clicks=0, failures=0,
                                  started_at=time.time(), last_status=None)
                    _recent.clear()
                _running.set()
            elif action == "speed":
                v = str(data.get("value", "")).lower()
                if v in SPEED_PRESETS:
                    with _lock:
                        _settings["min_wait"], _settings["max_wait"] = SPEED_PRESETS[v]
                        _settings["speed"] = v
            self._send(json.dumps({"ok": True, "action": action,
                                   "running": _running.is_set()}).encode("utf-8"),
                       "application/json")
        else:
            self._send(b'{"error": "not found"}', "application/json")

    def log_message(self, *args):
        pass


def main():
    port = int(os.environ.get("PORT", 10000))
    # default ON — after any restart/redeploy the system runs automatically
    initial_on = os.environ.get("BOT_ENABLED", "true").strip().lower() != "false"
    if initial_on:
        _running.set()

    load_stats()
    fetch_egress_ip()
    mode = "proxy check running in background"
    threading.Thread(target=refresh_proxies, daemon=True).start()

    threading.Thread(target=bot_loop, daemon=True).start()
    threading.Thread(target=proxy_refresh_loop, daemon=True).start()
    threading.Thread(target=keepalive_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    state = "ON" if initial_on else "OFF (press Start)"
    print(f"[render-bot] control panel on :{port} — bot {state}, IP mode: {mode}, egress: {_egress_ip}")
    server.serve_forever()


if __name__ == "__main__":
    main()