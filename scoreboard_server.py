"""bay-scoreboard: the dashboard pages (Scoreboard, Shot List, History, TV, Ops, Verify,
League) as their own service.

    python scoreboard_server.py [--port N]       # http://<this PC>:7485/

Static pages only. The data comes from bay-api (/v1, read through web/data.js), fetched by the
page from the host it was opened on; the TV picture from bay-tv; the Ops tab from the Ops panel.
The Verify page alone reads bay-capture's API, where its marks are saved. /config tells
the page where each is.

    /  /scoreboard  /shots  /history  /tv  /ops    the dashboard (one page, one URL per tab)
    /verify                                        mark each shot right or wrong against GSPro
    /league                                        an embedded standings page ([league] embed_url)
    /replay                                        the swing camera's slow-motion replays (swingcam_server.py)
    /manifest.webmanifest, /icon-*.png             installable as an app
    /config   the ports and settings the pages need     /health

Split out of bay-capture (dashboard/index.html, verify.html, league.html) on 2026-11-18.
Standard library only.
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import scoreboard_config as cfg
import webguard

WEB = Path(__file__).resolve().parent / "web"

# One dashboard page, one URL per tab: the page opens the tab named by the path, so reloads
# keep the tab, Back works, and a display can bookmark /tv.
DASHBOARD = ("/", "/index.html", "/scoreboard", "/shots", "/history", "/tv", "/ops")
PAGES = {**{p: "index.html" for p in DASHBOARD},
         "/verify": "verify.html", "/verify.html": "verify.html",
         "/league": "league.html", "/league.html": "league.html",
         "/replay": "replay.html", "/replay.html": "replay.html"}
STATIC = {"/data.js": ("data.js", "text/javascript; charset=utf-8"),
          "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
          "/icon-192.png": ("icon-192.png", "image/png"),
          "/icon-512.png": ("icon-512.png", "image/png"),
          # the custom look: one stylesheet over the pages' own, and its fonts (SIL OFL, web/fonts/OFL-*.txt).
          # theme.css is the one in use; the others are spare looks, kept to switch to.
          "/theme.css": ("theme.css", "text/css; charset=utf-8"),
          "/theme-clubhouse.css": ("theme-clubhouse.css", "text/css; charset=utf-8"),
          "/fonts/lexend.woff2": ("fonts/lexend.woff2", "font/woff2"),
          "/theme-broadcast.css": ("theme-broadcast.css", "text/css; charset=utf-8"),
          "/fonts/playfair.woff2": ("fonts/playfair.woff2", "font/woff2"),
          **{f"/fonts/{n}.woff2": (f"fonts/{n}.woff2", "font/woff2")
             for n in ("barlow-400", "barlow-500", "barlow-600", "barlow-700",
                       "barlowcond-500", "barlowcond-600", "barlowcond-700", "barlowcond-800")}}


def client_config() -> dict:
    """The ports of everything the pages talk to, and the league page. Nothing secret:
    every device on the LAN can read it."""
    return {"ports": {"api": cfg.get("api.port"), "data": cfg.get("datacollect.port"),
                      "ops": cfg.get("ops.port"), "tv": cfg.get("tv.port"), "floor": cfg.get("floor.port"),
                      "swingcam": cfg.get("swingcam.port", 7487)},
            "league": {"embed_url": cfg.get("league.embed_url", "")},
            "replay": {"speed": cfg.get("replay.speed", 0.25), "show_on_tv": cfg.get("replay.show_on_tv", True),
                       "tv_seconds": cfg.get("replay.tv_seconds", 30),
                       "tv_corner": cfg.get("replay.tv_corner", "bottom-right")}}


class Handler(webguard.Guard, BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, body: bytes, ctype: str, cache="no-cache, no-store, must-revalidate"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.cors_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in PAGES:
            return self._send((WEB / PAGES[path]).read_bytes(), "text/html; charset=utf-8")
        if path in STATIC:
            name, ctype = STATIC[path]
            # the data layer changes with the pages: never held back by a cache
            cache = "no-cache, no-store, must-revalidate" if name.endswith((".js", ".css")) else "public, max-age=3600"
            return self._send((WEB / name).read_bytes(), ctype, cache=cache)
        if path == "/config":
            return self._send(json.dumps(client_config()).encode(), "application/json")
        if path == "/health":
            return self._send(json.dumps({"ok": True, "pages": sorted(set(PAGES.values()))}).encode(),
                              "application/json")
        self.send_response(404)
        self.end_headers()


def serve(port=None):
    port = port or cfg.get("server.port")
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"bay-scoreboard: http://localhost:{port}/  (scoreboard, shots, history, tv, ops, verify, league)",
          flush=True)
    server.serve_forever()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Serve the dashboard pages (see the module docstring).")
    ap.add_argument("--port", type=int, help="override [server] port (a spare port for testing)")
    serve(ap.parse_args().port)
