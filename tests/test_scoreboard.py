"""Tests that need neither GSPro nor bay-capture: the page routes, /config, and that no page
still assumes its data lives on its own origin.

    python -m unittest discover -s tests -t .
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["GSPRO_SCOREBOARD_CONFIG"] = str(Path(__file__).parent / "no_such_override.toml")   # defaults only

import scoreboard_config  # noqa: E402
import scoreboard_server  # noqa: E402

PAGES = sorted((ROOT / "web").glob("*.html"))


class Config(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(scoreboard_config.get("server.port"), 7485)
        self.assertEqual(scoreboard_config.get("datacollect.port"), 7480)


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), scoreboard_server.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def get(self, path):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5)

    def test_every_dashboard_tab_has_its_own_url_and_serves_the_one_page(self):
        pages = {self.get(p).read() for p in scoreboard_server.DASHBOARD}
        self.assertEqual(len(pages), 1)
        self.assertIn(b"GSPro Live", pages.pop())

    def test_verify_and_league_pages(self):
        self.assertIn(b"Verify", self.get("/verify").read())
        self.assertIn(b"standings", self.get("/league").read())

    def test_installable_as_an_app(self):
        r = self.get("/manifest.webmanifest")
        self.assertEqual(r.headers["Content-Type"], "application/manifest+json")
        self.assertEqual(json.loads(r.read())["start_url"], "/")
        for icon in ("/icon-192.png", "/icon-512.png"):
            self.assertTrue(self.get(icon).read().startswith(b"\x89PNG"))

    def test_config_gives_the_ports_the_pages_talk_to(self):
        c = json.loads(self.get("/config").read())
        self.assertEqual(c["ports"], {"api": 7486, "data": 7480, "ops": 7481, "tv": 7482, "floor": 7483, "swingcam": 7487})
        self.assertIn("embed_url", c["league"])

    def test_the_data_layer_is_served(self):
        r = self.get("/data.js")
        self.assertIn("javascript", r.headers["Content-Type"])
        self.assertIn(b"/v1/state", r.read())

    def test_the_dashboard_reads_only_the_public_api(self):
        """Verify alone still talks to the capture project, where its marks are saved."""
        page = self.get("/").read().decode("utf-8")
        for old in ("/api/live", "/api/scoreboard", "/api/shots", "/api/rounds", "/api/hole_map"):
            self.assertNotIn(old, page)
            self.assertNotIn(old.encode(), self.get("/data.js").read())

    def test_unknown_path_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get("/nope")
        self.assertEqual(e.exception.code, 404)


class Pages(unittest.TestCase):
    def test_no_page_reads_data_from_its_own_origin(self):
        """The data lives in bay-capture now: a relative /api/ fetch would 404 here."""
        for page in PAGES:
            html = page.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"fetch\(\s*['\"`]/(api|config)/", html), page.name)   # /config is this server's
            self.assertNotIn("/floor_cast", html, page.name)          # the floor is its own service
            self.assertNotRegex(html, r"//localhost|localhost:", page.name)

    def test_the_data_layer_parses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        r = subprocess.run([node, "--check", str(ROOT / "web" / "data.js")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_every_page_script_parses(self):
        """A stray brace stops a whole page and nothing else would notice."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as d:
            for page in PAGES:
                for i, js in enumerate(re.findall(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.S)):
                    f = Path(d) / f"{page.stem}{i}.js"
                    f.write_text(js, encoding="utf-8")
                    r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
                    self.assertEqual(r.returncode, 0, f"{page.name}: {r.stderr}")


class Handicaps(unittest.TestCase):
    """data.js only reshapes the API's handicaps answer: it must keep the API's figures and drop players
    the API knows nothing of."""

    def run_js(self, body):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        js = ("globalThis.location = { protocol: 'http:', hostname: 'x' };\n"
              + (ROOT / "web" / "data.js").read_text(encoding="utf-8") + "\nglobalThis.V1 = V1;\n" + body)
        r = subprocess.run([node, "-e", js], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_players_with_a_handicap_keep_the_apis_figures(self):
        out = self.run_js("""
          const h = V1.toHandicaps({ gspro_counts: true, players: [
            { index: 3, name: 'A', hcp: -25, source: 'profile', net_strokes: 12, net_to_par: 4, net_holes: 2,
              holes: [{ hole: 1, pops: 2, gspro_pops: 2, source: 'gspro', net: 7 }, { hole: 7, pops: 2, gspro_pops: null, source: 'computed', net: null }] },
            { index: 0, name: 'B', hcp: null, source: null, net_strokes: null, net_to_par: null, net_holes: 0, holes: [] }] });
          console.log(JSON.stringify(h));""")
        self.assertTrue(out["counts"])
        self.assertEqual(list(out["players"]), ["3"])                       # the player with nothing known is left out
        self.assertEqual(out["players"]["3"]["holes"]["7"], {"pops": 2, "gspro_pops": None, "net": None})
        self.assertEqual(out["players"]["3"]["net_strokes"], 12)

    def test_no_handicaps_is_null(self):
        out = self.run_js("""
          console.log(JSON.stringify([V1.toHandicaps(null),
            V1.toHandicaps({ gspro_counts: false, players: [{ index: 0, source: null, holes: [] }] })]));""")
        self.assertEqual(out, [None, None])


if __name__ == "__main__":
    unittest.main()
