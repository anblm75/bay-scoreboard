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
    /floor                                         the floor projection to cast: bay-floor's page in Play
                                                   mode, the range practice floor in Range mode
    /range                                         the range session like the Scoreboard: the camera and every shot's numbers
    /range/tv                                      the TV in Range mode: the swing camera and the stats
    /mode      GET the mode (play / range); POST {"mode": ...} changes it (the iPad, the pages)
    /range/shots   the range session's shots (GSPro's range, read from bay-capture's database), and
                   `swing`: the newest shot's club path and face for the floor's swing lines
    POST /range/swing-lines {"on": true | false}   the swing lines on the range floor (the iPad)
    POST /range/session {"action": "new" | "all"}   start the stats again, or show every shot
    /range/history                                 practice history: gapping chart, trends by club, past
                                                   sessions (TV, iPad, phone; ?tv for the TV, set from the iPad)
    /range/history/sessions?days=N                 the saved sessions' per-club summaries, newest first
    POST /range/history/sessions/<id> {"note": "..."} | {"golfer": id|null} | {"delete": true}
    /range/golfers                                 the golfers (each has a history of their own) and who's hitting
    POST /range/golfers {"name": ..., "pick": true}   add a golfer (and pick them as hitting)
    POST /range/golfers/<id> {"name": ...} | {"delete": true}   rename, or delete (their sessions stay, unassigned)
    POST /range/golfer {"id": id|null}             who's hitting; a change starts a new session
    GET/POST /range/view {"chart": "club"|"all", "tv": "live"|"history", "club": name|null}
                                                   what the TV shows in Range mode (the iPad sets it)
    /floor/config  bay-floor's own /config (the hitting area and tiles), fetched here
    /manifest.webmanifest, /icon-*.png             installable as an app
    /config   the ports and settings the pages need     /health

Split out of bay-capture (dashboard/index.html, verify.html, league.html) on 2026-11-18.
Standard library only.
"""
import json
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import range_data
import range_history
import scoreboard_config as cfg
import webguard

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"

# One dashboard page, one URL per tab: the page opens the tab named by the path, so reloads
# keep the tab, Back works, and a display can bookmark /tv.
DASHBOARD = ("/", "/index.html", "/scoreboard", "/shots", "/history", "/tv", "/ops")
PAGES = {**{p: "index.html" for p in DASHBOARD},
         "/verify": "verify.html", "/verify.html": "verify.html",
         "/league": "league.html", "/league.html": "league.html",
         "/replay": "replay.html", "/replay.html": "replay.html",
         "/floor": "floor.html", "/range/tv": "range-tv.html", "/range": "range.html",
         "/range/history": "range-history.html"}
STATIC = {"/data.js": ("data.js", "text/javascript; charset=utf-8"),
          "/range.js": ("range.js", "text/javascript; charset=utf-8"),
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
            "range": {"floor": cfg.get("range.floor", {}), "tv": cfg.get("range.tv", {}),
                      "swing": {k: v for k, v in cfg.get("range.swing", {}).items() if k != "pcap"}},
            "replay": {"speed": cfg.get("replay.speed", 0.25), "show_on_tv": cfg.get("replay.show_on_tv", True),
                       "tv_seconds": cfg.get("replay.tv_seconds", 30),
                       "tv_corner": cfg.get("replay.tv_corner", "bottom-right")}}


def _here(p):
    p = Path(p)
    return p if p.is_absolute() else ROOT / p


def make_range(demo=False):
    demo = demo or cfg.get("range.demo", False)
    # the demo's made-up sessions go in a file of their own, never in the real history
    hist_file = _here(cfg.get("range.history_file", "local/range_history.sqlite"))
    if demo:
        hist_file = hist_file.with_name(hist_file.stem + "_demo" + hist_file.suffix)
    history = range_history.History(hist_file, swingcam_port=cfg.get("swingcam.port", 7487))
    rng = range_data.Range(
        _here(cfg.get("range.db")), _here(cfg.get("range.state_file")),
        clubs=cfg.get("range.clubs", {}), api_port=cfg.get("api.port"),
        api_token=cfg.get("swingcam.api_token", ""), demo=demo, history=history,
        pcap_path=_here(cfg.get("range.swing.pcap")) if cfg.get("range.swing.pcap", "") else None,
        clear_after=cfg.get("range.swing.clear_after", 20))
    if demo:
        range_history.seed_demo(history, rng.club_name)
    return rng


RANGE = make_range()


def floor_config() -> dict:
    """bay-floor's /config, asked for here: its own guard lets only its page and the iPad's read
    it. The range floor draws the hitting area from it, so the box never moves between modes."""
    try:
        url = "http://127.0.0.1:%d/config" % cfg.get("floor.port")
        return {"ok": True, **json.loads(urllib.request.urlopen(url, timeout=2).read())}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# bay-floor's page, served from here for /floor's Play mode: on this origin /floor can copy its
# picture. Its own requests for /config, /state and /health are sent on to bay-floor (this server
# has a /config of its own); /logo.png too.
FLOOR_PLAY = {"/floor/play/": "/", "/floor/play/config": "/config", "/floor/play/state": "/state",
              "/floor/play/health": "/health", "/logo.png": "/logo.png"}
FLOOR_FETCH_SHIM = (b"<script>(() => { const f = window.fetch.bind(window); window.fetch = (u, o) => {"
                    b" try { const url = new URL(u, location.href);"
                    b" if (url.origin === location.origin && /^\\/(config|state|health)$/.test(url.pathname)) {"
                    b" url.pathname = '/floor/play' + url.pathname; u = url.href; } } catch (e) {}"
                    b" return f(u, o); }; })();</script>")


def floor_get(path, query=""):
    """(status, content type, body) of bay-floor's answer at `path`."""
    url = "http://127.0.0.1:%d%s%s" % (cfg.get("floor.port"), path, "?" + query if query else "")
    try:
        r = urllib.request.urlopen(url, timeout=3)
        return r.status, r.headers.get("Content-Type", "application/octet-stream"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, "text/plain", b""
    except Exception:
        return 502, "text/html; charset=utf-8", (
            b"<!doctype html><body style='background:#000'><canvas id='c' width='1920' height='1080'></canvas>"
            b"<script>setTimeout(() => location.reload(), 5000)</script>")


class Handler(webguard.Guard, BaseHTTPRequestHandler):
    PEER_PORTS = (cfg.get("ipad.port", 7484),)      # the iPad's FLOOR tab switches the mode

    def log_message(self, fmt, *args):
        pass

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.cors_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if 0 <= n <= 65536 else None
            assert isinstance(body, dict)
        except (ValueError, AssertionError):
            return self._json({"error": "send a JSON object"}, 400)
        if path == "/mode":
            try:
                return self._json(RANGE.set_mode(body.get("mode")))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if path == "/range/swing-lines":
            try:
                return self._json(RANGE.set_swing_lines(body.get("on")))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if path == "/range/golfer":
            try:
                return self._json(RANGE.set_golfer(body.get("id")))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if path == "/range/golfers" and RANGE.history:
            try:
                g = RANGE.history.add_golfer(body.get("name"))
                if body.get("pick") is True:
                    RANGE.set_golfer(g["id"])
                return self._json(g)
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if path.startswith("/range/golfers/") and RANGE.history:
            try:
                gid = int(path.rsplit("/", 1)[1])
            except ValueError:
                return self._json({"error": "no such golfer"}, 404)
            try:
                if body.get("delete") is True:
                    ok = RANGE.history.delete_golfer(gid)
                elif isinstance(body.get("name"), str):
                    ok = RANGE.history.rename_golfer(gid, body["name"])
                else:
                    return self._json({"error": "send {\"name\": \"...\"} or {\"delete\": true}"}, 400)
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"ok": True}) if ok else self._json({"error": "no such golfer"}, 404)
        if path == "/range/view":
            try:
                return self._json(RANGE.set_view(body))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if path.startswith("/range/history/sessions/") and RANGE.history:
            try:
                sid = int(path.rsplit("/", 1)[1])
            except ValueError:
                return self._json({"error": "no such session"}, 404)
            if body.get("delete") is True:
                ok = RANGE.history.delete(sid)
            elif "golfer" in body:
                g = body["golfer"]
                if g is not None and (not isinstance(g, int) or isinstance(g, bool)):
                    return self._json({"error": "golfer is a golfer's id or null"}, 400)
                try:
                    ok = RANGE.history.assign(sid, g)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
            elif isinstance(body.get("note"), str):
                ok = RANGE.history.set_note(sid, body["note"])
            else:
                return self._json({"error": "send {\"note\": \"...\"}, {\"golfer\": id} or {\"delete\": true}"}, 400)
            return self._json({"ok": True}) if ok else self._json({"error": "no such session"}, 404)
        if path == "/range/session":
            if body.get("action") == "new":
                RANGE.new_session()
            elif body.get("action") == "all":
                RANGE.all_shots()
            else:
                return self._json({"error": "action is new or all"}, 400)
            return self._json(RANGE.shots())
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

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
        if path == "/mode":
            return self._json(RANGE.mode())
        if path == "/range/shots":
            return self._json(RANGE.shots())
        if path == "/range/view":
            return self._json(RANGE.view())
        if path == "/range/golfers" and RANGE.history:
            return self._json({**RANGE.history.golfers(), "current": RANGE.golfer()})
        if path == "/range/history/sessions" and RANGE.history:
            q = parse_qs(urlparse(self.path).query)
            try:
                days = float(q.get("days", ["0"])[0]) or None
            except ValueError:
                days = None
            g = q.get("golfer", ["all"])[0]
            golfer = None if g == "none" else "all" if g in ("all", "") else int(g) if g.isdigit() else "all"
            return self._json({"sessions": RANGE.history.sessions(days, golfer),
                               "min_balls": range_history.MIN_BALLS, "demo": RANGE.demo})
        if path == "/floor/config":
            return self._json(floor_config())
        if path in FLOOR_PLAY:
            status, ctype, body = floor_get(FLOOR_PLAY[path], urlparse(self.path).query)
            if path == "/floor/play/" and status == 200:
                body = body.replace(b"<head>", b"<head>" + FLOOR_FETCH_SHIM, 1)
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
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
    ap.add_argument("--demo-range", action="store_true", help="made-up range shots, to try the range pages")
    a = ap.parse_args()
    if a.demo_range:
        RANGE = make_range(demo=True)
    RANGE.start()
    serve(a.port)
