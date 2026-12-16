"""Swing lines on the range floor: the club path and face of the last shot, the face estimate, and
clearing them when the next ball is down.

    python -m unittest tests.test_swing_lines
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("GSPRO_SCOREBOARD_CONFIG", str(Path(__file__).parent / "no_such_override.toml"))

import range_data  # noqa: E402
import swing_lines  # noqa: E402
from tests.test_range import make_db, record  # noqa: E402


def add_readings(path, rows, handed=None):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS club_readings (id INTEGER PRIMARY KEY AUTOINCREMENT, ball_speed REAL,"
                " hla REAL, club_speed REAL, club_path REAL, face_to_target_raw REAL, created_at TEXT,"
                " captured_epoch REAL)")
    for r in rows:
        con.execute("INSERT INTO club_readings (ball_speed, hla, club_speed, club_path, face_to_target_raw,"
                    " created_at, captured_epoch) VALUES (?,?,?,?,?,?,?)", r)
    if handed:
        con.execute("CREATE TABLE wire_player_info (id INTEGER PRIMARY KEY, handed TEXT)")
        con.execute("INSERT INTO wire_player_info (handed) VALUES (?)", (handed,))
    con.commit()
    con.close()


HEART = b'{"ShotDataOptions":{"ContainsBallData":false,"LaunchMonitorIsReady":true,"LaunchMonitorBallDetected":%s,"IsHeartBeat":true}}'
SHOT = b'{"ShotNumber":7,"BallData":{"Speed":150.0},"ShotDataOptions":{"ContainsBallData":true,"ContainsClubData":true}}'


class Estimate(unittest.TestCase):
    def test_face_from_start_and_path(self):
        # an iron: start = 0.75 face + 0.25 path
        self.assertAlmostEqual(swing_lines.estimate_face(1.0, 4.0, 18), 0.0)
        self.assertAlmostEqual(swing_lines.estimate_face(-1.5, -3.0, 0), (-1.5 + 0.45) / 0.85)
        self.assertIsNone(swing_lines.estimate_face(1.0, None))

    def test_words_for_a_right_hander(self):
        self.assertEqual(swing_lines.describe(2.1, -1.0), ("2.1° in-to-out", "1.0° closed", "draw"))
        self.assertEqual(swing_lines.describe(-3.0, 0.5), ("3.0° out-to-in", "0.5° open", "fade"))
        self.assertEqual(swing_lines.describe(0.0, 0.4)[2], "straight")

    def test_words_for_a_left_hander(self):
        self.assertEqual(swing_lines.describe(2.1, -1.0, "LH"), ("2.1° out-to-in", "1.0° open", "fade"))


class Readings(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Path(self.dir.name) / "gspro.sqlite"
        now = time.time()
        add_readings(self.db, [
            (150.2, -1.4, 105.0, 3.2, 0.0, "2026-12-16T13:00:00+00:00", now - 20),   # this shot
            (149.0, 2.0, 104.0, -1.0, 0.0, "2026-12-16T13:00:00+00:00", now - 60),   # another
            (150.0, -1.5, 105.0, 9.0, 0.0, "2026-12-16T12:00:00+00:00", now - 7200), # too old
        ], handed="RH")

    def tearDown(self):
        self.dir.cleanup()

    def test_pairs_the_shot_by_ball_speed_and_start(self):
        got = swing_lines.ClubReadings(self.db).find(150.0, -1.5)
        self.assertEqual(got["path_deg"], 3.2)
        self.assertIsNone(got["face_deg"])          # 0.0 is the Launch Pro's "not measured"

    def test_nothing_close(self):
        self.assertIsNone(swing_lines.ClubReadings(self.db).find(120.0, -1.5))
        self.assertIsNone(swing_lines.ClubReadings(Path(self.dir.name) / "none.sqlite").find(150.0, -1.5))

    def test_swing_for_a_shot(self):
        sw = swing_lines.swing_for({"id": "a", "ball_mph": 150.0, "dir_deg": -1.5, "club_index": 0},
                                   swing_lines.ClubReadings(self.db))
        self.assertTrue(sw["club_data"])
        self.assertEqual(sw["path_deg"], 3.2)
        self.assertEqual(sw["face_deg"], round((-1.5 - 0.15 * 3.2) / 0.85, 1))
        self.assertEqual(sw["path_text"], "3.2° in-to-out")
        self.assertFalse(sw["face_measured"])

    def test_no_club_data(self):
        sw = swing_lines.swing_for({"id": "a", "ball_mph": 120.0, "dir_deg": 1.0}, swing_lines.ClubReadings(self.db))
        self.assertFalse(sw["club_data"])
        self.assertIsNone(sw["path_deg"])
        self.assertIsNone(sw["face_deg"])


class Ball(unittest.TestCase):
    def test_heartbeats(self):
        w = swing_lines.BallWatch(None)
        self.assertFalse(w.state()["signal"])
        w.feed(b"\x00junk" + HEART % b"true", now=100)
        w.feed(b"\x01" + SHOT, now=105)
        self.assertEqual(w.state(now=105)["shot_at"], 105)
        self.assertFalse(w.state(now=105)["detected"])
        w.feed(HEART % b"false", now=106)
        self.assertEqual(w.state(now=106)["placed_at"], 100)
        w.feed(HEART % b"true", now=112)
        st = w.state(now=112)
        self.assertTrue(st["signal"] and st["detected"])
        self.assertEqual(st["placed_at"], 112)
        self.assertFalse(w.state(now=200)["signal"])       # nothing heard for a while

    def test_a_message_cut_in_two(self):
        w = swing_lines.BallWatch(None)
        msg = HEART % b"true"
        w.feed(msg[:40], now=1)
        w.feed(msg[40:], now=2)
        self.assertEqual(w.state(now=2)["placed_at"], 2)
        w.feed(b"\x00" * 10, now=3)                          # not counted twice
        self.assertEqual(w.state(now=3)["placed_at"], 2)

    def test_a_launch_monitor_that_never_sees_a_ball_is_no_signal(self):
        w = swing_lines.BallWatch(None)
        w.feed(HEART % b"false", now=1)
        self.assertFalse(w.state(now=2)["signal"])

    def test_reads_the_growing_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "wire.pcapng"
            p.write_bytes(b"\x00" * 10000)
            w = swing_lines.BallWatch(p)
            w.poll()
            with open(p, "ab") as f:
                f.write(HEART % b"true")
            w.poll()
            self.assertTrue(w.state()["detected"])
            p.write_bytes(HEART % b"false")                  # bay-capture started a new archive
            w.poll()
            self.assertFalse(w.state()["detected"] is True)


class Showing(unittest.TestCase):
    SW = {"path_deg": 1.0}

    def test_until_the_next_ball(self):
        ball = {"signal": True, "detected": True, "placed_at": 99.5}          # the ball that was hit
        self.assertEqual(swing_lines.showing(self.SW, 100, ball, 20, now=130), (True, "shown"))
        ball = {"signal": True, "detected": True, "placed_at": 108}
        self.assertEqual(swing_lines.showing(self.SW, 100, ball, 20, now=130), (False, "ball-placed"))

    def test_timer_without_the_signal(self):
        self.assertEqual(swing_lines.showing(self.SW, 100, {"signal": False}, 20, now=110), (True, "shown"))
        self.assertEqual(swing_lines.showing(self.SW, 100, {"signal": False}, 20, now=121), (False, "timed-out"))
        self.assertEqual(swing_lines.showing(self.SW, 100, {"signal": False}, 0, now=999), (True, "shown"))

    def test_no_shot(self):
        self.assertEqual(swing_lines.showing(self.SW, None, None, 20), (False, "no-shot"))


class InRange(unittest.TestCase):
    def test_range_shots_carry_the_swing_and_the_switch(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            make_db(d / "gspro.sqlite", [("currentRound.dat", [record(1)])])
            r = range_data.Range(d / "gspro.sqlite", d / "state.json")
            first = r.shots()
            self.assertIsNone(first["swing"]["shot_at"])     # from before this start: not drawn
            self.assertFalse(first["swing"]["show"])
            con = sqlite3.connect(d / "gspro.sqlite")
            con.execute("INSERT INTO raw_round_files (name, content, created_at) VALUES (?, ?, ?)",
                        ("currentRound.dat", zlib.compress(json.dumps([record(1), record(2)]).encode()), "x"))
            con.commit()
            con.close()
            add_readings(d / "gspro.sqlite", [(150.0, -1.5, 104.0, 2.5, 0.0, "x", time.time())])
            sw = r.shots()["swing"]
            self.assertEqual(sw["shot_id"], "shot--1-2")
            self.assertEqual(sw["path_deg"], 2.5)
            self.assertTrue(sw["show"])
            self.assertEqual(r.set_swing_lines(False), {"swing_lines": False})
            self.assertEqual(r.shots()["swing"]["why"], "off")
            self.assertFalse(range_data.Range(d / "gspro.sqlite", d / "state.json").mode()["swing_lines"])
            with self.assertRaises(ValueError):
                r.set_swing_lines("yes")

    def test_demo(self):
        with tempfile.TemporaryDirectory() as d:
            r = range_data.Range(None, Path(d) / "state.json", demo=True)
            r.shots()
            self.assertIsNotNone(r.shots()["swing"]["path_deg"])


if __name__ == "__main__":
    unittest.main()
