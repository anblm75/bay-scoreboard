"""The swing camera without a camera: frames, the swing detector, matching GSPro's shots to
swings, and the clip service's HTTP. One test runs ffmpeg when it is installed.

    python -m unittest tests.test_swingcam
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["GSPRO_SCOREBOARD_CONFIG"] = str(Path(__file__).parent / "no_such_override.toml")   # defaults only

import swingcam  # noqa: E402
import swingcam_server  # noqa: E402

FFMPEG = shutil.which("ffmpeg")


def fake_jpeg(w=640, h=480, body=b"\x12\x34" * 50):
    """A frame's shape without Huffman tables, as many UVC cameras send them."""
    sof = b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08" + h.to_bytes(2, "big") + w.to_bytes(2, "big") + b"\x03" + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sos = b"\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    return b"\xff\xd8" + app0 + sof + sos + body + b"\xff\xd9"


class Frames(unittest.TestCase):
    def test_splitter_finds_each_frame_whatever_the_chunks(self):
        frames = [fake_jpeg(body=bytes([i]) * (100 + i) + b"\xff\x00") for i in range(20)]
        stream = b"junk" + b"".join(frames)
        for size in (1, 7, 64, 1000, len(stream)):
            sp, out = swingcam.JpegSplitter(), []
            for i in range(0, len(stream), size):
                out += sp.feed(stream[i:i + size])
            self.assertEqual(out, frames, size)

    def test_missing_huffman_tables_are_put_back_once(self):
        j = fake_jpeg()
        fixed = swingcam.ensure_dht(j)
        self.assertIn(swingcam.STANDARD_DHT, fixed)
        self.assertLess(fixed.index(swingcam.STANDARD_DHT), fixed.index(b"\xff\xda"))
        self.assertEqual(swingcam.ensure_dht(fixed), fixed)

    def test_size(self):
        self.assertEqual(swingcam.jpeg_size(fake_jpeg(1920, 1200)), (1920, 1200))

    @unittest.skipUnless(FFMPEG, "ffmpeg not installed")
    def test_the_tables_are_the_ones_ffmpeg_assumes(self):
        jpeg = subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48", "-frames:v", "1",
                               "-huffman", "default", "-f", "mjpeg", "pipe:1"], capture_output=True).stdout
        start = jpeg.index(b"\xff\xc4")
        length = int.from_bytes(jpeg[start + 2:start + 4], "big")
        stripped = jpeg[:start] + jpeg[start + 2 + length:]
        decode = lambda j: subprocess.run([FFMPEG, "-v", "error", "-f", "mjpeg", "-i", "pipe:0", "-f", "rawvideo",
                                           "pipe:1"], input=j, capture_output=True).stdout
        self.assertEqual(decode(swingcam.ensure_dht(stripped)), decode(jpeg))
        self.assertGreater(len(decode(jpeg)), 1000)

    def test_picking_the_camera_mode(self):
        modes = [("mjpeg", 1920, 1200, 90.0), ("mjpeg", 1280, 800, 120.0), ("mjpeg", 640, 400, 210.0),
                 ("yuyv422", 1920, 1200, 5.0)]
        self.assertEqual(swingcam.pick_mode(modes, 120), (1280, 800, 120))
        self.assertEqual(swingcam.pick_mode(modes, 60), (1920, 1200, 60))
        self.assertEqual(swingcam.pick_mode(modes, 240), (640, 400, 210.0))
        self.assertIsNone(swingcam.pick_mode([("yuyv422", 640, 480, 30.0)], 120))


class Detector(unittest.TestCase):
    def run_levels(self, levels, fps=60):
        swings = []
        d = swingcam.SwingDetector(lambda t, e: swings.append((round(t, 3), e)), threshold=4)
        for i, e in enumerate(levels):
            d.feed(i / fps, e)
        return swings, d

    def test_a_swing_is_found_at_its_peak(self):
        still, back, down, through = [0.5] * 120, [3.0] * 50, [6, 10, 14, 11, 8], [5, 4, 3, 2.5, 2.2] * 4
        swings, d = self.run_levels(still + back + down + through + still)
        self.assertEqual(len(swings), 1)
        self.assertAlmostEqual(swings[0][0], (120 + 50 + 2) / 60, places=3)
        self.assertAlmostEqual(d.peak_between(0, 10)[0], swings[0][0], places=3)

    def test_walking_about_is_not_a_swing(self):
        swings, _ = self.run_levels([0.5] * 60 + [9] * 400 + [0.5] * 60)
        self.assertEqual(swings, [])

    def test_a_waggle_is_not_a_swing(self):
        swings, _ = self.run_levels([0.5] * 60 + [4.5] * 30 + [0.5] * 60)
        self.assertEqual(swings, [])

    def test_flicker_is_not_motion(self):
        a = bytes([100]) * 3072
        b = bytes([130]) * 3072
        self.assertEqual(swingcam.motion_energy(a, b), 0)


class Matching(unittest.TestCase):
    """SwingCam with frames fed by hand and the encoder replaced by one that writes stubs."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def make(self, **settings):
        def encoder(ffmpeg, frames, fps, folder, impact_index, filters, args, max_height):
            (folder / "poster.jpg").write_bytes(frames[impact_index][1])
            (folder / "clip.mp4").write_bytes(b"mp4")
        cam = swingcam.SwingCam(dict(clips_dir=self.dir, pre_seconds=0.5, post_seconds=0.3, **settings),
                                encoder=encoder)
        now = time.time()
        for i in range(int(4 * 120)):        # the last four seconds, at 120 fps
            cam.on_frame(now - 4 + i / 120, fake_jpeg())
        return cam, now

    def wait(self, cam, n):
        for _ in range(100):
            clips = [c for c in cam.store.recent() if c.get("status") == "ready"]
            if len(clips) >= n and not cam.jobs:
                return clips
            time.sleep(0.05)
        self.fail("clips not written: %s" % cam.store.recent())

    def test_a_swing_is_named_by_the_shot_that_follows(self):
        cam, now = self.make()
        cam._swing(now - 1.0, 9)
        clip = self.wait(cam, 1)[0]
        self.assertEqual(clip["trigger"], "motion")
        self.assertIsNone(clip["shot"])
        self.assertAlmostEqual(clip["impact_offset"], 0.5, places=1)
        self.assertEqual(cam.on_shot({"id": "s1", "player_name": "Kevin", "fired_at": now - 0.6}), clip["id"])
        self.assertEqual(cam.store.get(clip["id"])["shot"]["player_name"], "Kevin")
        saved = json.loads((Path(self.dir) / clip["id"] / "meta.json").read_text())
        self.assertEqual(saved["shot"]["id"], "s1")

    def test_a_shot_while_its_clip_is_being_written_is_kept(self):
        cam, now = self.make()
        cid = cam.cut(now + 0.2, "motion")          # its last frames are still to come
        self.assertEqual(cam.on_shot({"id": "s2", "fired_at": now + 0.4}), cid)
        for i in range(60):
            cam.on_frame(now + i / 120, fake_jpeg())
        clip = self.wait(cam, 1)[0]
        self.assertEqual(clip["shot"]["id"], "s2")

    def test_a_shot_the_camera_missed_is_cut_from_the_buffer(self):
        cam, now = self.make()
        cid = cam.on_shot({"id": "s3", "fired_at": now - 1.5})
        clip = self.wait(cam, 1)[0]
        self.assertEqual((clip["id"], clip["trigger"], clip["shot"]["id"]), (cid, "shot", "s3"))

    def test_motion_only_never_cuts_for_a_shot(self):
        cam, now = self.make(trigger="motion")
        self.assertIsNone(cam.on_shot({"id": "s4", "fired_at": now - 1.5}))

    def test_shots_only_ignores_swings(self):
        cam, now = self.make(trigger="shots")
        cam._swing(now - 1.0, 9)
        self.assertEqual(cam.jobs, [])

    def test_a_shot_long_gone_from_the_buffer_is_skipped(self):
        cam, now = self.make()
        self.assertIsNone(cam.on_shot({"id": "s5", "fired_at": now - 30}))

    def test_the_manual_button_is_never_taken_by_a_shot(self):
        cam, now = self.make()
        cid = cam.capture_now(1.0)
        clip = self.wait(cam, 1)[0]
        self.assertEqual((clip["id"], clip["trigger"]), (cid, "manual"))
        other = cam.on_shot({"id": "s6", "fired_at": now - 0.2})
        self.assertNotEqual(other, cid)

    def test_favorites_are_kept_too(self):
        cam, now = self.make(keep_clips=1)
        cam._swing(now - 3, 9)
        first = self.wait(cam, 1)[0]["id"]
        cam.store.update(first, favorite=True)
        for k in range(1, 3):
            cam._swing(now - 3 + k * 0.6, 9)
        for _ in range(60):
            if len([c for c in cam.store.recent() if c.get("status") == "ready"]) >= 2 and not cam.jobs:
                break
            time.sleep(0.05)
        time.sleep(0.2)
        self.assertIn(first, [c["id"] for c in cam.store.recent()])

    def test_clips_saved_by_hand_are_kept(self):
        cam, now = self.make(keep_clips=1)
        cid = cam.capture_now(1.0)
        self.wait(cam, 1)
        for k in range(2):
            cam._swing(now - 3 + k * 0.6, 9)
        for _ in range(60):
            if len([c for c in cam.store.recent() if c.get("status") == "ready"]) >= 2 and not cam.jobs:
                break
            time.sleep(0.05)
        time.sleep(0.2)
        ids = [c["id"] for c in cam.store.recent()]
        self.assertIn(cid, ids)
        self.assertEqual(len(ids), 2)       # the hand-saved clip and the newest swing

    def test_five_swings_kept_by_default(self):
        self.assertEqual(swingcam.DEFAULTS["keep_clips"], 5)

    def test_old_clips_go_but_not_the_reference(self):
        cam, now = self.make(keep_clips=2)
        cam._swing(now - 3, 9)
        first = self.wait(cam, 1)[0]["id"]
        cam.store.set_reference(first)
        for k in range(1, 4):
            cam._swing(now - 3 + k * 0.6, 9)
        for _ in range(60):
            if len([c for c in cam.store.recent() if c.get("status") == "ready"]) >= 3 and not cam.jobs:
                break
            time.sleep(0.05)
        time.sleep(0.2)
        ids = [c["id"] for c in cam.store.recent()]
        self.assertEqual(len(ids), 3)       # the newest two, and the reference
        self.assertIn(first, ids)
        self.assertEqual(len(list(Path(self.dir).iterdir())), 3)


class Analysis(unittest.TestCase):
    """Tempo and key positions from a motion curve shaped like a real swing."""

    @staticmethod
    def swing(address=1.0, top=1.9, impact=2.15, finish=2.7, hz=120):
        out = []
        for i in range(int(4 * hz)):
            t = i / hz
            if t < address:
                e = 0.1
            elif t < top:            # the takeaway speeds up, then slows to a stop at the top
                u = (t - address) / (top - address)
                e = 0.2 + 6 * (1 - abs(2 * u - 1))
            elif t < impact:         # the downswing speeds up into impact
                e = 0.3 + 18 * ((t - top) / (impact - top)) ** 2
            elif t < finish:         # the follow-through slows down
                e = 18 * (1 - (t - impact) / (finish - impact)) + 0.1
            else:
                e = 0.1
            out.append((100 + t, e))
        return out

    def test_tempo_and_positions(self):
        a = swingcam.analyse_swing(self.swing(), 102.15, 100.0, 103.5, threshold=4)
        p = a["positions"]
        self.assertAlmostEqual(p["address"], 1.0, delta=0.06)
        self.assertAlmostEqual(p["top"], 1.9, delta=0.06)
        self.assertAlmostEqual(p["impact"], 2.15, places=3)
        self.assertAlmostEqual(p["finish"], 2.7, delta=0.1)
        self.assertAlmostEqual(a["tempo"]["ratio"], 0.9 / 0.25, delta=0.5)
        self.assertEqual(len(a["motion"]), int(3.5 * 60) + 1)

    def test_no_motion_no_analysis(self):
        self.assertIsNone(swingcam.analyse_swing([], 102.0, 100.0, 103.5, 4))

    def test_not_a_swing_no_tempo(self):
        still = [(100 + i / 120, 0.1) for i in range(420)]
        a = swingcam.analyse_swing(still, 102.0, 100.0, 103.5, 4)
        self.assertIsNone(a["tempo"])


class Clock(unittest.TestCase):
    def test_bursty_arrivals_give_steady_times(self):
        import math
        clock = swingcam.StreamClock(120)
        stamps = []
        for n in range(1200):
            taken = 50 + n / 120
            arrival = math.ceil(taken / 0.1) * 0.1 + 0.004     # handed over ten times a second, in bursts
            stamps.append(clock.stamp(arrival))
        steps = [b - a for a, b in zip(stamps[200:], stamps[201:])]
        self.assertAlmostEqual(min(steps), 1 / 120, delta=0.0005)
        self.assertAlmostEqual(max(steps), 1 / 120, delta=0.0005)
        self.assertAlmostEqual(stamps[-1] - (50 + 1199 / 120), 0.004, delta=0.01)

    def test_the_rate_is_measured_when_not_given(self):
        clock = swingcam.StreamClock()
        for n in range(1000):
            clock.stamp(10 + n / 90 + (0.02 if n % 7 == 0 else 0))
        self.assertAlmostEqual(clock.fps, 90, delta=1)


class Drawings(unittest.TestCase):
    def test_only_shapes_go_through(self):
        ok = [{"type": "line", "points": [[0.1, 0.2], [0.5, 0.6]]},
              {"type": "angle", "points": [[0.1, 0.2], [0.5, 0.6], [0.3, 0.3]], "color": "#ff8a7d"}]
        self.assertEqual(len(swingcam.clean_drawings(ok)), 2)
        for bad in ([{"type": "script", "points": []}], [{"type": "line", "points": [[0, 0]]}],
                    [{"type": "circle", "points": [[0, 0], ["x", 1]]}],
                    [{"type": "line", "points": [[0, 0], [1, 1]], "color": "red;}"}], "nope", [{}] * 51):
            self.assertIsNone(swingcam.clean_drawings(bad), bad)


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.cam = swingcam.SwingCam(dict(clips_dir=cls.dir))
        cls.cam.on_frame(time.time(), fake_jpeg())
        folder = Path(cls.dir) / "20261215-120000-000"
        folder.mkdir()
        (folder / "clip.mp4").write_bytes(bytes(range(256)) * 4)
        cls.cam.store.save({"id": folder.name, "created_at": 1.0, "impact_at": 1.0, "status": "ready",
                            "trigger": "motion", "shot": None})
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), swingcam_server.make_handler(cls.cam, (7485,)))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def get(self, path, headers=None, method="GET"):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), headers=headers or {},
                                     method=method)
        return urllib.request.urlopen(req, timeout=5)

    def test_status_and_clips(self):
        s = json.loads(self.get("/api/status").read())
        self.assertTrue(s["latest"]["id"])
        self.assertEqual((s["camera"]["width"], s["camera"]["height"]), (640, 480))
        ids = [c["id"] for c in json.loads(self.get("/api/clips").read())["data"]]
        self.assertIn("20261215-120000-000", ids)
        self.assertIsNone(json.loads(self.get("/api/clips/20261215-120000-000").read())["shot"])

    def test_byte_ranges_for_safari(self):
        r = self.get("/clips/20261215-120000-000/clip.mp4", {"Range": "bytes=0-1"})
        self.assertEqual((r.status, r.read(), r.headers["Content-Range"]), (206, b"\x00\x01", "bytes 0-1/1024"))
        r = self.get("/clips/20261215-120000-000/clip.mp4")
        self.assertEqual((r.status, len(r.read()), r.headers["Accept-Ranges"]), (200, 1024, "bytes"))

    def test_bad_paths_are_404(self):
        for path in ("/clips/../meta.json/clip.mp4", "/clips/nope/clip.mp4", "/api/clips/nope",
                     "/clips/20261215-120000-000/meta.json"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.get(path)
            self.assertEqual(e.exception.code, 404, path)

    def test_the_scoreboard_page_may_read_it_but_no_other_site(self):
        r = self.get("/api/status", {"Origin": "http://127.0.0.1:7485"})
        self.assertEqual(r.headers["Access-Control-Allow-Origin"], "http://127.0.0.1:7485")
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get("/api/status", {"Origin": "http://evil.example"})
        self.assertEqual(e.exception.code, 403)

    def test_live_frame_has_its_tables(self):
        self.assertIn(swingcam.STANDARD_DHT, self.get("/live.jpg").read())

    def post(self, path, body):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), data=json.dumps(body).encode(),
                                     method="POST")
        return urllib.request.urlopen(req, timeout=5)

    def test_drawings_are_kept_with_the_clip(self):
        shapes = [{"type": "circle", "points": [[0.5, 0.3], [0.55, 0.3]]}]
        self.post("/api/clips/20261215-120000-000/drawings", {"shapes": shapes})
        clip = json.loads(self.get("/api/clips/20261215-120000-000").read())
        self.assertEqual(clip["drawings"][0]["type"], "circle")
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.post("/api/clips/20261215-120000-000/drawings", {"shapes": [{"type": "rect"}]})
        self.assertEqual(e.exception.code, 400)

    def test_one_reference_swing(self):
        self.assertEqual(json.loads(self.post("/api/reference", {"id": "20261215-120000-000"}).read())["reference"],
                         "20261215-120000-000")
        self.assertEqual(json.loads(self.get("/api/status").read())["reference"], "20261215-120000-000")
        self.assertIsNone(json.loads(self.post("/api/reference", {"id": None}).read())["reference"])
        with self.assertRaises(urllib.error.HTTPError):
            self.post("/api/reference", {"id": "nope"})

    def test_a_star_and_a_note(self):
        clip = json.loads(self.post("/api/clips/20261215-120000-000/details", {"favorite": True, "note": " smooth "}).read())
        self.assertEqual((clip["favorite"], clip["note"]), (True, "smooth"))
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.post("/api/clips/20261215-120000-000/details", {"favorite": "yes"})
        self.assertEqual(e.exception.code, 400)
        r = self.get("/clips/20261215-120000-000/clip.mp4?download=1")
        self.assertIn("attachment", r.headers["Content-Disposition"])

    def test_the_tv_view_is_set_and_checked(self):
        v = json.loads(self.post("/api/view", {"skeleton": True, "mode": "delay", "delay_seconds": 5}).read())
        self.assertEqual((v["skeleton"], v["mode"], v["delay_seconds"], v["speed"]), (True, "delay", 5, 0.25))
        self.assertEqual(json.loads(self.get("/api/status").read())["view"]["mode"], "delay")
        for bad in ({"mode": "party"}, {"speed": 3}, {"skeleton": 1}, {"ghost_opacity": 2}, {"nope": True}, {}):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.post("/api/view", bad)
            self.assertEqual(e.exception.code, 400, bad)
        self.post("/api/view", {"mode": "replay", "skeleton": False})

    def test_detector_endpoint(self):
        z = json.loads(self.post("/api/detector", {"zone": [0.2, 0.2, 0.5, 0.6]}).read())
        self.assertEqual(z["zone"], [0.2, 0.2, 0.5, 0.6])
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.post("/api/detector", {"zone": [0, 0, 3, 3]})
        self.assertEqual(e.exception.code, 400)
        self.post("/api/detector", {"zone": []})

    def test_delayed_stream_is_served(self):
        r = self.get("/delayed.mjpg?seconds=0.5&fps=5")
        self.assertIn("multipart/x-mixed-replace", r.headers["Content-Type"])
        r.close()

    def test_pose_files_only_by_name(self):
        for path in ("/pose/../swingcam.py", "/pose/vision_bundle.mjs"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.get(path)
            self.assertEqual(e.exception.code, 404)

    def test_save_now(self):
        cid = json.loads(self.get("/api/capture?seconds=1", method="POST").read())["id"]
        self.assertTrue(cid)


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
class Zone(unittest.TestCase):
    def test_clean_zone(self):
        self.assertEqual(swingcam.clean_zone([]), [])
        self.assertEqual(swingcam.clean_zone(None), [])
        self.assertEqual(swingcam.clean_zone([0.33, 0.15, 0.3, 0.58]), [0.33, 0.15, 0.3, 0.58])
        for bad in ([0, 0, 0.01, 0.5], [0.9, 0, 0.5, 0.5], [0, 0, 1], "x", [True, 0, 0.5, 0.5], [-0.1, 0, 0.5, 0.5]):
            with self.assertRaises(ValueError):
                swingcam.clean_zone(bad)

    def test_clean_detector(self):
        self.assertEqual(swingcam.clean_detector({"threshold": 6}), {"threshold": 6.0})
        self.assertEqual(swingcam.clean_detector({"zone": []}), {"zone": []})
        self.assertEqual(swingcam.clean_detector({"gap": 4}), {"gap": 4})
        for bad in ({"gap": 0}, {"gap": 2.5}, {"gap": True}, {}, {"threshold": 0}, {"threshold": True}, {"zone": [0, 0, 2, 2]}, {"other": 1}, []):
            self.assertIsNone(swingcam.clean_detector(bad))

    def test_motion_filters(self):
        self.assertEqual(swingcam.motion_filters(0, False, []), [])
        vf = swingcam.motion_filters(0, True, [0.25, 0.1, 0.5, 0.8])
        self.assertEqual(vf[0], "hflip")
        self.assertEqual(vf[1], "crop=trunc(iw*0.5/2)*2:trunc(ih*0.8/2)*2:trunc(iw*0.25):trunc(ih*0.1)")

    def test_zone_in_the_ffmpeg_command(self):
        cam = swingcam.Camera(dict(swingcam.DEFAULTS, source="demo", motion_zone=[0.3, 0.1, 0.4, 0.8]),
                              None, None)
        vf = cam.command(9999)[cam.command(9999).index("tcp://127.0.0.1:9999") - 4 + 1]
        self.assertTrue(vf.startswith("crop=") and vf.endswith("format=gray"), vf)

    def test_set_detector_saved_and_restored(self):
        d = tempfile.mkdtemp()
        try:
            cam = swingcam.SwingCam(dict(clips_dir=d))
            out = cam.set_detector({"zone": [0.3, 0.1, 0.4, 0.8], "threshold": 2.5})
            self.assertEqual(out, {"zone": [0.3, 0.1, 0.4, 0.8], "threshold": 2.5, "gap": 1})
            self.assertEqual(cam.status()["motion"]["zone"], [0.3, 0.1, 0.4, 0.8])
            again = swingcam.SwingCam(dict(clips_dir=d))
            self.assertEqual((again.s["motion_zone"], again.detector.threshold), ([0.3, 0.1, 0.4, 0.8], 2.5))
            self.assertIn("peak", again.status()["motion"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Gap(unittest.TestCase):
    def test_a_wider_gap_compares_with_an_older_frame(self):
        d = tempfile.mkdtemp()
        try:
            n = swingcam.MOTION_W * swingcam.MOTION_H
            frames = [bytes([v]) * (n // 2) + bytes([0]) * (n - n // 2) for v in (0, 10, 20, 30, 40, 50, 60)]
            got = {}
            for gap in (1, 3):
                cam = swingcam.SwingCam(dict(clips_dir=d, motion_gap=gap, motion_fps=60))
                fed = []
                cam.detector.feed = lambda t, e, fed=fed: fed.append(e)
                for i, f in enumerate(frames):
                    cam.on_motion(i / 60, f)
                got[gap] = fed
            self.assertTrue(got[1] and got[3])
            self.assertGreater(max(got[3]), 2 * max(got[1]))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Range(unittest.TestCase):
    def shot(self, sid, seen, **kw):
        return dict({"id": sid, "club": "Driver", "ball_mph": 80.9, "carry_yd": 91.8, "mouse": False,
                     "seen_at": seen}, **kw)

    def test_only_new_struck_shots_in_range_mode_are_sent(self):
        got = []
        feed = swingcam.RangeFeed(7485, got.append, lag=2.0)
        self.assertEqual(feed.step({"mode": "range", "shots": [self.shot("a", 100.0)]}), 0)   # already there
        n = feed.step({"mode": "range", "shots": [self.shot("a", 100.0), self.shot("b", 200.0),
                                                   self.shot("m", 201.0, mouse=True)]})
        self.assertEqual(n, 1)
        self.assertEqual((got[0]["id"], got[0]["fired_at"], got[0]["club"], got[0]["carry_yd"], got[0]["range"]),
                         ("range-b", 198.0, "Driver", 91.8, True))
        self.assertEqual(feed.step({"mode": "play", "shots": [self.shot("c", 300.0)]}), 0)

    def test_a_range_shot_names_the_swing_before_it(self):
        d = tempfile.mkdtemp()
        try:
            cam = swingcam.SwingCam(dict(clips_dir=d))
            cam.store.save({"id": "x", "created_at": 1.0, "impact_at": 1000.0, "status": "ready",
                            "trigger": "motion", "shot": None})
            cid = cam.on_shot(swingcam.range_shot(self.shot("b", 1002.2)))
            self.assertEqual(cid, "x")
            self.assertEqual(cam.status()["latest_hit"]["id"], "x")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_defaults(self):
        self.assertEqual(swingcam.DEFAULTS["swing_cooldown"], 3.0)
        self.assertEqual((swingcam.VIEW_DEFAULTS["hits_only"], swingcam.VIEW_DEFAULTS["loop"]), (True, False))
        self.assertEqual(swingcam.clean_view({"hits_only": False, "loop": True}), {"hits_only": False, "loop": True})


class Fired(unittest.TestCase):
    ROWS = [(10, ' * ------- Shot Fired! ------- *', '2026-12-20T15:25:08.185364+00:00'),
            (11, 'LaunchExt Vars: sp 129.77, el 14.13, az 1.19, ts 2899.94, sa -5.62, cy 0, id 4',
             '2026-12-20T15:25:08.185364+00:00'),
            (12, 'Physics Settings: Green Firmness 1', '2026-12-20T15:25:08.185364+00:00')]

    def test_shot_fired_lines_become_shots(self):
        got = []
        feed = swingcam.ShotFiredFeed("x.sqlite", got.append, lag=0.5)
        at = swingcam.parse_iso(self.ROWS[0][2])
        self.assertEqual(feed.step(self.ROWS, now=at + 0.3), 1)
        self.assertEqual((got[0]["id"], got[0]["ball_speed_mph"], got[0]["vla_deg"], got[0]["fired_log"]),
                         ("fired-10", 129.8, 14.13, True))
        self.assertAlmostEqual(got[0]["fired_at"], at - 0.5, places=3)
        self.assertEqual(feed.last_id, 12)

    def test_a_caught_up_old_log_is_skipped(self):
        got = []
        feed = swingcam.ShotFiredFeed("x.sqlite", got.append)
        at = swingcam.parse_iso(self.ROWS[0][2])
        self.assertEqual(feed.step(self.ROWS, now=at + 3600), 0)

    def test_the_log_names_the_swing_and_the_range_shot_adds_club_and_carry(self):
        d = tempfile.mkdtemp()
        try:
            cam = swingcam.SwingCam(dict(clips_dir=d))
            # the real swing (impact 1000.0) and, 12 s later, someone walking off (1012.0)
            for cid, t in (("real", 1000.0), ("walk", 1012.0)):
                cam.store.save({"id": cid, "created_at": t, "impact_at": t, "status": "ready",
                                "trigger": "motion", "shot": None})
            self.assertEqual(cam.on_shot({"id": "fired-10", "fired_at": 1000.3, "fired_log": True,
                                          "ball_speed_mph": 129.8}), "real")
            rs = swingcam.range_shot({"id": "r1", "club": "Driver", "ball_mph": 129.8, "carry_yd": 205.1,
                                      "seen_at": 1013.0})
            self.assertEqual(cam.on_shot(rs), "real")
            shot = cam.store.get("real")["shot"] if hasattr(cam.store, "get") else cam.store.clips["real"]["shot"]
            self.assertEqual((shot["id"], shot["club"], shot["carry_yd"], shot["fired_at"]),
                             ("fired-10", "Driver", 205.1, 1000.3))
            self.assertIsNone(cam.store.clips["walk"].get("shot"))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_a_range_shot_with_the_log_listening_never_guesses(self):
        d = tempfile.mkdtemp()
        try:
            cam = swingcam.SwingCam(dict(clips_dir=d))
            cam.fired_feed = type("F", (), {"state": "connected"})()
            cam.store.save({"id": "walk", "created_at": 1.0, "impact_at": 1011.0, "status": "ready",
                            "trigger": "motion", "shot": None})
            rs = swingcam.range_shot({"id": "r2", "club": "PW", "ball_mph": 80.0, "seen_at": 1013.0})
            self.assertIsNone(cam.on_shot(rs))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class NoDoubles(unittest.TestCase):
    def test_a_swing_already_cut_from_the_log_is_not_cut_again(self):
        d = tempfile.mkdtemp()
        try:
            cam = swingcam.SwingCam(dict(clips_dir=d))
            t = time.time() + 100          # not due yet: the jobs wait
            cam.cut(t, "shot", shot={"id": "fired-1", "fired_log": True})
            cam._swing(t + 0.05, 9.0)
            self.assertEqual(len(cam.jobs), 1)
            cam._swing(t + 10, 9.0)
            self.assertEqual(len(cam.jobs), 2)
            cam.jobs.clear()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_practice_swings_do_not_push_hits_out(self):
        d = tempfile.mkdtemp()
        try:
            store = swingcam.ClipStore(d, keep=2)
            for i in range(4):
                store.save({"id": "hit%d" % i, "created_at": 10.0 + i, "impact_at": 10.0 + i, "status": "ready",
                            "trigger": "shot", "shot": {"id": "s%d" % i}})
            for i in range(5):
                store.save({"id": "prac%d" % i, "created_at": 20.0 + i, "impact_at": 20.0 + i, "status": "ready",
                            "trigger": "motion", "shot": None})
            store.prune(hits_only=True)
            ids = set(store.clips)
            self.assertEqual({i for i in ids if i.startswith("hit")}, {"hit2", "hit3"})
            self.assertEqual(len([i for i in ids if i.startswith("prac")]), 5)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Encode(unittest.TestCase):
    def test_a_clip_and_its_poster(self):
        frames = subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=120",
                                 "-frames:v", "60", "-c:v", "mjpeg", "-f", "mjpeg", "pipe:1"], capture_output=True).stdout
        jpegs = swingcam.JpegSplitter().feed(frames)
        self.assertEqual(len(jpegs), 60)
        with tempfile.TemporaryDirectory() as d:
            swingcam.encode_clip(FFMPEG, [(i / 120, j) for i, j in enumerate(jpegs)], 120, Path(d), 30,
                                 swingcam.view_filters(90), swingcam.DEFAULTS["encode"])
            self.assertTrue((Path(d) / "poster.jpg").stat().st_size > 100)
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height,r_frame_rate,nb_frames",
                                    "-of", "json", str(Path(d) / "clip.mp4")], capture_output=True)
            if probe.returncode == 0:
                st = json.loads(probe.stdout)["streams"][0]
                self.assertEqual((st["width"], st["height"], st["r_frame_rate"]), (240, 320, "120/1"))


if __name__ == "__main__":
    unittest.main()
