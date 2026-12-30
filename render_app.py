#!/usr/bin/env python3
"""
Render-ready web service wrapper for the traffic bot.

- Binds to $PORT (Render requirement) and serves a small JSON status page.
- Runs the traffic loop in a background thread: every visit gets a fresh
  device identity (random User-Agent / language / referer) and visits are
  paced randomly between 20-90 seconds.
- Direct connection mode (no proxy) by default, per request.

Deploy on Render:
  runtime: python, start command: `python render_app.py`
"""

import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import traffic_bot as bot

# ---- bot settings (no proxies: direct connection) -------------------------
MIN_WAIT = 20.0
MAX_WAIT = 90.0
CLICK_THROUGH = 0.6
PROXIES = []  # empty -> direct IP, no proxy rotation

_stats = {"visits": 0, "clicks": 0, "failures": 0, "started_at": time.time()}
_lock = threading.Lock()


def bot_loop():
    while True:
        identity = bot.make_identity()
        try:
            status, _via = bot.visit(bot.SITE_URL, identity, PROXIES)
            with _lock:
                _stats["visits"] += 1
                _stats["last_status"] = status
        except Exception:
            with _lock:
                _stats["failures"] += 1
        if random.random() < CLICK_THROUGH:
            try:
                bot.visit(bot.ADSTERRA_LINK, identity, PROXIES)
                with _lock:
                    _stats["clicks"] += 1
            except Exception:
                pass
        time.sleep(random.uniform(MIN_WAIT, MAX_WAIT))


class StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with _lock:
            payload = dict(_stats)
        payload["uptime_seconds"] = round(time.time() - payload["started_at"])
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep Render logs quiet
        pass


def main():
    port = int(os.environ.get("PORT", 10000))
    t = threading.Thread(target=bot_loop, daemon=True)
    t.start()
    server = ThreadingHTTPServer(("0.0.0.0", port), StatusHandler)
    print(f"[render-bot] listening on :{port} — traffic loop running (direct mode, no proxy)")
    server.serve_forever()


if __name__ == "__main__":
    main()