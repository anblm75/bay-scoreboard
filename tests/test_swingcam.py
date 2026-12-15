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

    def test_old_clips_go(self):
        cam, now = self.make(keep_clips=2)
        for k in range(4):
            cam._swing(now - 3 + k * 0.6, 9)
        self.wait(cam, 2)
        time.sleep(0.2)
        self.assertEqual(len(cam.store.recent()), 2)
        self.assertEqual(len(list(Path(self.dir).iterdir())), 2)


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

    def test_save_now(self):
        cid = json.loads(self.get("/api/capture?seconds=1", method="POST").read())["id"]
        self.assertTrue(cid)


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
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
