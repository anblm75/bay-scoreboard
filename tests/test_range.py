"""Range practice: reading GSPro's range session out of bay-capture's database, the Play / Range
mode, and the routes the floor, the TV and the iPad use.

    python -m unittest tests.test_range
"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("GSPRO_SCOREBOARD_CONFIG", str(Path(__file__).parent / "no_such_override.toml"))

import range_data  # noqa: E402
import range_history  # noqa: E402
import scoreboard_server  # noqa: E402


def record(n, round_id=-1, club=0, carry_m=200.0, side_m=4.0, ball=150.0, putt=False):
    """A currentRound.dat shot record with the fields GSPro writes (trimmed)."""
    pos = [{"x": carry_m * i / 10, "y": 30 * (1 - ((i - 5) / 5) ** 2) - (0.5 if i == 10 else 0),
            "z": side_m * (i / 10) ** 2} for i in range(11)]
    return {
        "ShotID": "shot-%d-%d" % (round_id, n), "RoundID": round_id, "GlobalShotNumber": n, "ClubIndex": club,
        "BallSpeed": ball, "TotalDistance": carry_m + 15, "StartingPOS": {"x": 10.0, "y": 5.0, "z": 20.0},
        "activeShot": {"sd": {"tdpoint": {"x": 10.0 + carry_m, "y": 5.0, "z": 20.0}, "isPutt": putt}},
        "GhostData": {"sp": ball, "el": 12.0, "az": -1.5, "ts": 2600.0, "sa": 4.0, "mouse": False,
                      "atShotData": {"pos": pos}},
    }


def make_db(path, snapshots):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE raw_round_files (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, mtime TEXT,"
                " sha1 TEXT, content BLOB, created_at TEXT)")
    for name, recs in snapshots:
        con.execute("INSERT INTO raw_round_files (name, content, created_at) VALUES (?, ?, ?)",
                    (name, zlib.compress(json.dumps(recs).encode()), "2026-12-15T20:00:00+00:00"))
    con.commit()
    con.close()


class ParseShot(unittest.TestCase):
    def test_the_numbers(self):
        s = range_data.parse_shot(record(1, carry_m=200, side_m=-9.144), lambda i: "Driver")
        self.assertEqual(s["club"], "Driver")
        self.assertAlmostEqual(s["carry_yd"], 218.7, places=1)
        self.assertAlmostEqual(s["total_yd"], 235.1, places=1)
        self.assertAlmostEqual(s["offline_yd"], -9.9, delta=0.6)     # lands left: negative
        self.assertEqual(s["ball_mph"], 150.0)
        self.assertEqual(s["launch_deg"], 12.0)
        self.assertEqual(s["spin_rpm"], 2600)
        self.assertEqual(s["apex_ft"], 98)

    def test_putts_and_junk_are_not_shots(self):
        self.assertIsNone(range_data.parse_shot(record(1, putt=True), str))
        self.assertIsNone(range_data.parse_shot({"nope": 1}, str))
        self.assertIsNone(range_data.parse_shot("x", str))

    def test_missing_flight_data_leaves_blanks(self):
        r = record(1)
        r["GhostData"] = {}
        r["activeShot"] = {}
        s = range_data.parse_shot(r, str)
        self.assertEqual(s["ball_mph"], 150.0)            # BallSpeed still there
        self.assertIsNone(s["carry_yd"])
        self.assertIsNone(s["offline_yd"])

    def test_snapshot_round_id(self):
        self.assertEqual(range_data.snapshot_round_id(zlib.compress(json.dumps([record(1)]).encode())), -1)
        self.assertIsNone(range_data.snapshot_round_id(b"not zlib"))


class RangeSession(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.db, self.state = d / "gspro.sqlite", d / "local" / "range_state.json"
        make_db(self.db, [
            ("currentRound.dat", [record(1), record(2)]),                       # an older range snapshot
            ("currentRound.dat", [record(1), record(2, club=21), record(3, club=21)]),
            ("Settings.vgs", []),
            ("currentRound.dat", [record(1, round_id=381)]),                    # a round after it
        ])

    def tearDown(self):
        self.dir.cleanup()

    def rng(self, **kw):
        return range_data.Range(self.db, self.state, **kw)

    def test_reads_the_newest_range_snapshot_not_the_round(self):
        out = self.rng().shots()
        self.assertEqual([s["n"] for s in out["shots"]], [1, 2, 3])
        self.assertEqual([s["club"] for s in out["shots"]], ["Driver", "9 Iron", "9 Iron"])
        self.assertIsNone(out["message"])
        self.assertEqual(out["mode"], "play")

    def test_club_names_from_config_win(self):
        out = self.rng(clubs={"21": "PW"}).shots()
        self.assertEqual(out["shots"][1]["club"], "PW")

    def test_new_session_hides_what_was_hit_and_survives_a_restart(self):
        r = self.rng()
        r.new_session()
        self.assertEqual(r.shots()["shots"], [])
        self.assertEqual(self.rng().shots()["hidden"], 3)
        r.all_shots()
        self.assertEqual(len(r.shots()["shots"]), 3)

    def test_mode_is_kept(self):
        r = self.rng()
        self.assertEqual(r.set_mode("range")["mode"], "range")
        self.assertEqual(self.rng().mode()["mode"], "range")
        with self.assertRaises(ValueError):
            r.set_mode("golf")

    def test_no_database(self):
        out = range_data.Range(Path(self.dir.name) / "none.sqlite", self.state).shots()
        self.assertEqual(out["shots"], [])
        self.assertIn("not found", out["message"])

    def test_demo(self):
        out = range_data.Range(None, self.state, demo=True).shots()
        self.assertGreaterEqual(len(out["shots"]), 14)
        self.assertTrue(out["demo"])


class FakeFloor(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/config"):
            body, ctype = json.dumps({"api_port": 7486, "floor": {"hit_area": {"x": 1, "y": 2, "w": 3, "h": 4}}}).encode(), "application/json"
        elif self.path.startswith("/"):
            body, ctype = b"<!doctype html><html><head><title>GSPro Floor</title></head><body></body></html>", "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        d = Path(cls.dir.name)
        make_db(d / "gspro.sqlite", [("currentRound.dat", [record(1), record(2)])])
        cls.saved = scoreboard_server.RANGE
        cls.history = range_history.History(d / "history.sqlite")
        scoreboard_server.RANGE = range_data.Range(d / "gspro.sqlite", d / "state.json", history=cls.history)
        cls.floor = ThreadingHTTPServer(("127.0.0.1", 0), FakeFloor)
        threading.Thread(target=cls.floor.serve_forever, daemon=True).start()
        cls.saved_floor = scoreboard_server.cfg.CFG["floor"]["port"]
        scoreboard_server.cfg.CFG["floor"]["port"] = cls.floor.server_address[1]
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), scoreboard_server.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.floor.shutdown()
        scoreboard_server.RANGE = cls.saved
        scoreboard_server.cfg.CFG["floor"]["port"] = cls.saved_floor
        cls.dir.cleanup()

    def call(self, path, body=None, origin=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        if origin:
            req.add_header("Origin", origin)
        return urllib.request.urlopen(req, timeout=5)

    def test_pages(self):
        self.assertIn(b"Floor", self.call("/floor").read())
        self.assertIn(b"swing camera", self.call("/range/tv").read())
        self.assertIn(b"RangeData", self.call("/range.js").read())
        self.assertIn(b"Every shot", self.call("/range").read())

    def test_shots(self):
        out = json.loads(self.call("/range/shots").read())
        self.assertEqual(len(out["shots"]), 2)

    def test_the_ipad_switches_the_mode(self):
        out = json.loads(self.call("/mode", {"mode": "range"}, origin="http://127.0.0.1:7484").read())
        self.assertEqual(out["mode"], "range")
        self.assertEqual(json.loads(self.call("/mode").read())["mode"], "range")
        self.call("/mode", {"mode": "play"})

    def test_other_web_pages_cannot(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/mode", {"mode": "range"}, origin="http://127.0.0.1:9999")
        self.assertEqual(e.exception.code, 403)

    def test_the_ipad_switches_the_swing_lines(self):
        out = json.loads(self.call("/range/swing-lines", {"on": False}, origin="http://127.0.0.1:7484").read())
        self.assertEqual(out, {"swing_lines": False})
        self.assertFalse(json.loads(self.call("/mode").read())["swing_lines"])
        self.assertIn("swing", json.loads(self.call("/range/shots").read()))
        with self.assertRaises(urllib.error.HTTPError):
            self.call("/range/swing-lines", {"on": "no"})
        self.call("/range/swing-lines", {"on": True})

    def test_bad_mode(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/mode", {"mode": "golf"})
        self.assertEqual(e.exception.code, 400)

    def test_new_session(self):
        out = json.loads(self.call("/range/session", {"action": "new"}).read())
        self.assertEqual(out["shots"], [])
        self.call("/range/session", {"action": "all"})

    def test_view_is_set_from_the_ipad(self):
        out = json.loads(self.call("/range/view", {"chart": "all", "tv": "history"}, origin="http://127.0.0.1:7484").read())
        self.assertEqual((out["chart"], out["tv"]), ("all", "history"))
        self.assertEqual(json.loads(self.call("/range/view").read())["chart"], "all")
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/range/view", {"chart": "sideways"})
        self.assertEqual(e.exception.code, 400)
        self.call("/range/view", {"chart": "club", "tv": "live"})

    def test_history_routes(self):
        sid = self.history.save("k1", [{"id": i, "club": "7 Iron", "club_index": 19, "carry_yd": 150 + i,
                                        "offline_yd": 2, "mouse": False} for i in range(4)], clips=[])
        self.assertIn(b"Practice history", self.call("/range/history").read())
        out = json.loads(self.call("/range/history/sessions?days=30").read())
        self.assertEqual([s["id"] for s in out["sessions"]], [sid])
        self.assertEqual(out["sessions"][0]["clubs"][0]["carry"], 151.5)
        self.call("/range/history/sessions/%d" % sid, {"note": "worked on takeaway"})
        self.assertEqual(self.history.session(sid)["note"], "worked on takeaway")
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/range/history/sessions/%d" % sid, {"nope": 1})
        self.assertEqual(e.exception.code, 400)
        self.call("/range/history/sessions/%d" % sid, {"delete": True})
        self.assertIsNone(self.history.session(sid))

    def test_golfer_routes(self):
        g = json.loads(self.call("/range/golfers", {"name": "Kevin", "pick": True}, origin="http://127.0.0.1:7484").read())
        out = json.loads(self.call("/range/golfers").read())
        self.assertEqual(out["current"]["id"], g["id"])
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/range/golfers", {"name": "KEVIN"})
        self.assertEqual(e.exception.code, 400)
        self.call("/range/golfers/%d" % g["id"], {"name": "Kev"})
        self.assertEqual(json.loads(self.call("/range/golfers").read())["golfers"][0]["name"], "Kev")
        sid = self.history.save("g1", [{"id": i, "club": "7 Iron", "carry_yd": 150, "mouse": False} for i in range(3)],
                                clips=[], golfer=g["id"])
        self.assertEqual(len(json.loads(self.call("/range/history/sessions?golfer=%d" % g["id"]).read())["sessions"]), 1)
        self.assertEqual(json.loads(self.call("/range/history/sessions?golfer=none").read())["sessions"], [])
        self.call("/range/history/sessions/%d" % sid, {"golfer": None})
        self.assertEqual(len(json.loads(self.call("/range/history/sessions?golfer=none").read())["sessions"]), 1)
        self.call("/range/golfer", {"id": None})
        self.call("/range/golfers/%d" % g["id"], {"delete": True})
        self.history.delete(sid)
        self.call("/range/session", {"action": "all"})

    def test_floor_config_and_page_come_from_bay_floor(self):
        fc = json.loads(self.call("/floor/config").read())
        self.assertTrue(fc["ok"])
        self.assertEqual(fc["floor"]["hit_area"]["w"], 3)
        page = self.call("/floor/play/").read()
        self.assertIn(b"GSPro Floor", page)
        self.assertIn(b"/floor/play", page)                   # its own /config etc. sent on to bay-floor
        self.assertEqual(json.loads(self.call("/floor/play/config").read())["api_port"], 7486)


if __name__ == "__main__":
    unittest.main()
