"""Practice history: the per-club summary of each range session, and saving it as it is hit.

    python -m unittest tests.test_range_history
"""
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import range_data  # noqa: E402
import range_history as rh  # noqa: E402


def shot(i, club="7 Iron", idx=19, carry=150.0, off=0.0, axis=0.0, seen=None, **kw):
    return {"id": "s%d" % i, "club": club, "club_index": idx, "carry_yd": carry, "total_yd": carry + 8,
            "offline_yd": off, "ball_mph": 112.0, "club_mph": 80.0, "launch_deg": 17.0, "spin_rpm": 6000,
            "apex_ft": 80, "dir_deg": 1.0, "axis_deg": axis, "seen_at": seen, "mouse": False, **kw}


class Summary(unittest.TestCase):
    def test_per_club_numbers(self):
        shots = [shot(1, carry=148, off=-4, axis=-5), shot(2, carry=152, off=12, axis=12), shot(3, carry=150, off=2, axis=1),
                 shot(4, club="Driver", idx=0, carry=240), shot(5, mouse=True, carry=999)]
        clubs = rh.summarize(shots)
        self.assertEqual([c["club"] for c in clubs], ["Driver", "7 Iron"])          # bag order
        iron = clubs[1]
        self.assertEqual(iron["n"], 3)                                                # the mouse shot left out
        self.assertEqual(iron["carry"], 150.0)
        self.assertEqual(iron["carry_sd"], 2.0)
        self.assertEqual((iron["carry_min"], iron["carry_max"]), (148, 152))
        self.assertEqual(iron["roll"], 8.0)
        self.assertEqual(iron["on_line_pct"], 67)                                     # 2 of 3 within 10 yd
        self.assertEqual((iron["left"], iron["right"]), (-4, 12))
        self.assertEqual(iron["smash"], 1.4)
        self.assertEqual(iron["shapes"], {"draw": 1, "slice": 1, "straight": 1})

    def test_tempo_and_favorites_from_the_swing_camera(self):
        t = 1_000_000.0
        shots = [shot(1, seen=t), shot(2, seen=t + 60), shot(3, seen=None)]
        clips = [{"id": "c1", "impact_at": t - 4, "status": "ready", "favorite": True, "analysis": {"tempo": {"ratio": 3.2}}},
                 {"id": "c2", "impact_at": t + 56, "status": "ready", "analysis": {"tempo": {"ratio": 2.8}}},
                 {"id": "c3", "impact_at": t + 200, "status": "ready", "favorite": True}]     # no shot near it
        c = rh.summarize(shots, clips)[0]
        self.assertEqual(c["tempo"], 3.0)
        self.assertEqual(c["tempo_n"], 2)
        self.assertEqual([f["clip"] for f in c["favorites"]], ["c1"])

    def test_club_data_is_optional(self):
        c = rh.summarize([shot(1, club_mph=None), shot(2, club_mph=None)])[0]
        self.assertIsNone(c["club_mph"])
        self.assertIsNone(c["smash"])
        self.assertIsNone(c["path_deg"])


class Saving(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.h = rh.History(Path(self.dir.name) / "local" / "history.sqlite")

    def tearDown(self):
        self.dir.cleanup()

    def test_too_few_balls_are_not_kept(self):
        self.assertIsNone(self.h.save("k", [shot(1), shot(2)], clips=[]))
        self.assertEqual(self.h.sessions(), [])

    def test_a_session_is_rewritten_not_repeated(self):
        sid = self.h.save("k", [shot(i, seen=1000 + i) for i in range(3)], clips=[])
        self.assertEqual(self.h.save("k", [shot(i, seen=1000 + i) for i in range(5)], clips=[]), sid)
        [s] = self.h.sessions()
        self.assertEqual((s["balls"], s["started_at"], s["ended_at"]), (5, 1000, 1004))

    def test_days_note_and_delete(self):
        old = self.h.save("old", [shot(i, seen=time.time() - 40 * 86400) for i in range(3)], clips=[])
        new = self.h.save("new", [shot(i) for i in range(3)], clips=[])
        self.assertEqual([s["id"] for s in self.h.sessions(days=30)], [new])
        self.assertEqual([s["id"] for s in self.h.sessions()], [new, old])
        self.assertTrue(self.h.set_note(new, "worked on takeaway"))
        self.assertEqual(self.h.session(new)["note"], "worked on takeaway")
        self.assertTrue(self.h.delete(old))
        self.assertFalse(self.h.delete(old))

    def test_saved_in_the_background_as_shots_arrive(self):
        shots = [shot(i) for i in range(4)]
        self.h.offer("k", shots)
        for _ in range(50):
            if self.h.sessions():
                break
            time.sleep(0.05)
        self.assertEqual(self.h.sessions()[0]["balls"], 4)

    def test_demo_seed(self):
        rh.seed_demo(self.h, lambda i: range_data.DEFAULT_CLUBS[i])
        self.assertGreater(len(self.h.sessions()), 5)


class ClubData(unittest.TestCase):
    def test_found_in_a_club_data_object(self):
        out = range_data.club_data({"ClubData": {"Speed": 85.5, "Path": -2.1, "FaceToTarget": 1.0}}, {})
        self.assertEqual(out, {"club_mph": 85.5, "path_deg": -2.1, "face_deg": 1.0})

    def test_missing_or_silly_is_blank(self):
        self.assertEqual(range_data.club_data({}, {"cs": 0}), {"club_mph": None, "path_deg": None, "face_deg": None})
        self.assertIsNone(range_data.club_data({"ClubSpeed": 900}, {})["club_mph"])


class RangeSavesItsSession(unittest.TestCase):
    def test_shots_name_the_session_and_offer_it(self):
        offered = []

        class Fake:
            def offer(self, key, shots):
                offered.append((key, len(shots)))

        with tempfile.TemporaryDirectory() as d:
            r = range_data.Range(None, Path(d) / "s.json", demo=True, history=Fake())
            out = r.shots()
            self.assertEqual(out["history_key"], out["shots"][0]["id"])
            self.assertEqual(offered[0][0], out["history_key"])
            self.assertIsNotNone(out["shots"][0]["club_mph"])          # the demo sends club data


if __name__ == "__main__":
    unittest.main()
