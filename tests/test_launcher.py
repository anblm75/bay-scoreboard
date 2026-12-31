"""The sim launcher: picking screens, and a launch's steps against a stand-in PC.

    python -m unittest tests.test_launcher
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("GSPRO_SCOREBOARD_CONFIG", str(Path(__file__).parent / "no_such_override.toml"))

import launcher  # noqa: E402
import scoreboard_config as cfg  # noqa: E402

SCREENS = [
    {"number": 1, "x": 0, "y": 0, "width": 1920, "height": 1080, "primary": True, "model": "Hitting projector",
     "id": "BNQ6804"},
    {"number": 2, "x": 1920, "y": 0, "width": 1920, "height": 1080, "primary": False, "model": "Floor projector",
     "id": "HSI0001"},
    {"number": 3, "x": 3840, "y": 0, "width": 3840, "height": 2160, "primary": False, "model": "TV",
     "id": "BBY3942"},
]
SB = cfg.get("server.port")


class FakePC:
    def __init__(self, up=(), lines=(), gspro_running=False):
        self.up = set(up)
        self.lines = list(lines)
        self.gspro_running = gspro_running
        self.started, self.posts, self.placed, self.stopped = [], [], [], []
        self.on_start = None
        self.place_result = ""

    def port_open(self, port, timeout=0.5):
        return port in self.up

    def command_lines(self):
        return self.lines

    def processes(self):
        return [(1000 + i, l) for i, l in enumerate(self.lines)]

    def stop_pid(self, pid):
        self.stopped.append(pid)

    def place_window(self, pids, display):
        self.placed.append((pids, display["number"]))
        return self.place_result

    def running(self, exe):
        return self.gspro_running

    def start(self, args, cwd=None, console=False):
        self.started.append(args)
        if self.on_start:
            self.on_start(args)
        return None

    def stop(self, proc):
        pass

    def post(self, url, body):
        self.posts.append((url, body))
        return {"mode": body["mode"]} if url.endswith("/mode") else {}

    def get(self, url):
        return {"mode": "play"}

    def sleep(self, s):
        pass


class Env(unittest.TestCase):
    """Screens, a GSPro, a Chrome, a services script and a saved-choices file, all made up."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.gspro = t / "GSPro.exe"
        self.chrome = t / "chrome.exe"
        self.svc = t / "start_managed.bat"
        for f in (self.gspro, self.chrome, self.svc):
            f.write_text("")
        os.environ["GSPRO_LAUNCHER_DISPLAYS"] = json.dumps(SCREENS)
        self._saved, launcher.SAVED = launcher.SAVED, t / "launcher.json"
        self.over = {"gspro": str(self.gspro), "chrome": str(self.chrome), "services": [str(self.svc)],
                     "services_timeout": 0.01, "wait_for": ["server"],
                     "keep_windows": False}
        self._cfg = dict(cfg.CFG["launcher"])
        cfg.CFG["launcher"].update(self.over)

    def tearDown(self):
        cfg.CFG["launcher"].clear()
        cfg.CFG["launcher"].update(self._cfg)
        launcher.SAVED = self._saved
        os.environ.pop("GSPRO_LAUNCHER_DISPLAYS", None)
        self.tmp.cleanup()


class Screens(Env):
    def test_resolve(self):
        r = launcher.resolve_display
        self.assertEqual(r("auto", SCREENS)["number"], 3)
        self.assertEqual(r("2", SCREENS)["number"], 2)
        self.assertEqual(r(2, SCREENS)["number"], 2)
        self.assertEqual(r("primary", SCREENS)["number"], 1)
        self.assertIsNone(r("off", SCREENS))
        self.assertIsNone(r("9", SCREENS))
        self.assertIsNone(r("auto", SCREENS[:1]))          # only the main screen: never over GSPro

    def test_screens_are_kept_by_monitor_id_not_windows_number(self):
        # Saved as screen 2 (the floor projector); after a restart Windows numbers it 1: the page follows it.
        self.assertEqual(launcher.screen_key("2", SCREENS), "HSI0001")
        self.assertEqual(launcher.screen_key("auto", SCREENS), "auto")
        renumbered = [dict(SCREENS[1], number=1), dict(SCREENS[0], number=2), SCREENS[2]]
        self.assertEqual(launcher.resolve_display("HSI0001", renumbered)["x"], 1920)
        self.assertEqual(launcher.resolve_display("hsi0001", renumbered)["number"], 1)
        self.assertIsNone(launcher.resolve_display("XYZ9999", renumbered))   # unplugged: left closed
        no_ids = [{k: v for k, v in d.items() if k != "id"} for d in SCREENS]
        self.assertEqual(launcher.screen_key("2", no_ids), "2")              # no ID to keep: the number

    def test_saved_choice_wins(self):
        self.assertEqual(launcher.windows_wanted()["tv"]["display"], "off")
        launcher.save_screens({"tv": 3, "floor": "2"})
        w = launcher.windows_wanted()
        self.assertEqual((w["floor"]["display"], w["tv"]["display"]), ("2", "3"))

    def test_chrome_window_lands_on_its_screen(self):
        args = launcher.chrome_window("chrome", "http://x/floor", "p", SCREENS[1])
        self.assertIn("--window-position=1920,0", args)
        self.assertIn("--window-size=1920,1080", args)
        self.assertIn("--kiosk", args)


class Launching(Env):
    def test_cold_start_runs_everything_in_order(self):
        pc = FakePC()
        pc.on_start = lambda args: pc.up.add(SB)              # the services come up once started
        launcher.save_screens({"floor": "2", "tv": "3"})
        st = launcher.Launch("range", pc).run()
        self.assertTrue(st["ok"], st)
        self.assertEqual([s["state"] for s in st["steps"]], ["done"] * 4)
        self.assertEqual(Path(pc.started[0][-1]).name, "start_managed.bat")
        self.assertIn(("http://127.0.0.1:%d/mode" % SB, {"mode": "range"}), pc.posts)
        self.assertIn(("http://127.0.0.1:%d/range/session" % SB, {"action": "new"}), pc.posts)
        apps = [a for a in pc.started if any(x.startswith("--app=") for x in a)]
        self.assertEqual(len(apps), 2)
        self.assertIn("--window-position=1920,0", apps[0])
        self.assertIn("--window-position=3840,0", apps[1])
        self.assertEqual(pc.started[-1][0], str(self.gspro))     # GSPro last

    def test_swing_camera_is_started_through_the_bay_ops_panel(self):
        # bay-ops' session start leaves the swing camera out: the launcher asks the panel for it.
        cam = cfg.get("swingcam.port")
        cfg.CFG["launcher"].update({"wait_for": ["server", "swingcam"], "others_wait": 0})
        pc = FakePC(up={SB}, gspro_running=True)
        real_post = pc.post

        def post(url, body):
            if url.endswith("/api/service/start"):
                pc.up.add(cam)
            return real_post(url, body)
        pc.post = post
        st = launcher.Launch("play", pc).run()
        self.assertIn(("http://127.0.0.1:7481/api/service/start", {"key": "swingcam"}), pc.posts)
        self.assertEqual(st["steps"][0]["state"], "done", st)

    def test_second_launch_only_switches_the_mode(self):
        url = "http://127.0.0.1:%d/floor" % SB
        pc = FakePC(up={SB}, lines=["chrome.exe chrome --kiosk --app=%s" % url], gspro_running=True)
        st = launcher.Launch("play", pc).run()
        self.assertTrue(st["ok"])
        self.assertEqual(pc.started, [])
        self.assertEqual(st["steps"][0]["detail"], "Already running")
        self.assertIn("already open", st["steps"][2]["detail"])
        self.assertNotIn("/range/session", "".join(u for u, _ in pc.posts))

    def test_an_open_page_is_brought_back_onto_its_screen(self):
        # minimised, or left on another screen after Windows renumbered them: restored, not skipped
        launcher.save_screens({"floor": "HSI0001", "tv": "off"})
        url = "http://127.0.0.1:%d/floor" % SB
        pc = FakePC(up={SB}, lines=["chrome.exe chrome --kiosk --app=%s" % url], gspro_running=True)
        pc.place_result = "restored and moved"
        st = launcher.Launch("play", pc).run()
        self.assertEqual(pc.started, [])
        self.assertEqual(pc.placed, [([1000], 2)])
        self.assertIn("Floor already open (restored and moved to screen 2)", st["steps"][2]["detail"])

    def test_a_page_is_found_by_its_query_too(self):
        # the camera monitor's /replay?tv and the TV's /range/history?tv: found again, never taken for another page
        procs = [(1, "chrome --app=http://127.0.0.1:%d/replay?tv" % SB),
                 (2, 'chrome --app="http://192.168.4.74:%d/range/history?tv"' % SB),
                 (3, "chrome --app=http://127.0.0.1:%d/replay" % SB)]
        self.assertEqual(launcher.page_pids(procs, "/replay?tv"), [1])
        self.assertEqual(launcher.page_pids(procs, "/range/history?tv"), [2])
        self.assertEqual(launcher.page_pids(procs, "/replay"), [3])
        self.assertEqual(launcher.page_pids(procs, "/range/history"), [])

    def test_a_launch_starts_one_keeper(self):
        cfg.CFG["launcher"]["keep_windows"] = True
        launcher.save_screens({"floor": "HSI0001", "tv": "off"})
        url = "http://127.0.0.1:%d/floor" % SB
        pc = FakePC(up={SB}, lines=["chrome.exe chrome --kiosk --app=%s" % url], gspro_running=True)
        launcher.Launch("play", pc).run()
        keepers = [a for a in pc.started if launcher.KEEPER_FLAG in a]
        self.assertEqual(len(keepers), 1)
        self.assertTrue(keepers[0][1].endswith("launcher.py"))
        pc.lines.append("pythonw.exe pythonw C:\\Sim\\bay-scoreboard\\launcher.py --keep-windows")
        launcher.Launch("range", pc).run()                    # one is running: no second keeper
        self.assertEqual(len([a for a in pc.started if launcher.KEEPER_FLAG in a]), 1)

    def test_the_keeper_puts_a_minimised_page_back(self):
        launcher.save_screens({"floor": "HSI0001", "tv": "BBY3942"})
        pc = FakePC(lines=["chrome.exe chrome --kiosk --app=http://127.0.0.1:%d/floor" % SB,
                           "chrome.exe chrome --kiosk --app=http://127.0.0.1:%d/tv" % SB])
        state = {}
        pc.place_result = ""
        self.assertEqual(launcher.keep_once(pc, state), {})                       # all in place
        pc.place_result = "restored"
        self.assertEqual(launcher.keep_once(pc, state), {"floor": "restored", "tv": "restored"})
        self.assertEqual(pc.placed[-2:], [([1000], 2), ([1001], 3)])

    def test_the_keeper_stops_when_the_sim_is_off(self):
        pc = FakePC()                                           # scoreboard never answers
        t = [0.0]
        real = launcher.time.monotonic
        launcher.time.monotonic = lambda: t[0]
        pc.sleep = lambda s: t.__setitem__(0, t[0] + s)
        try:
            launcher.keep_windows(pc, interval=10)              # returns once it has been gone a minute
        finally:
            launcher.time.monotonic = real
        self.assertGreater(t[0], 60)

    def test_floor_opened_by_bay_ops_on_another_host_name_counts(self):
        pc = FakePC(up={SB}, lines=['chrome.exe "chrome" --app="http://192.168.4.83:%d/floor"' % SB],
                    gspro_running=True)
        st = launcher.Launch("play", pc).run()
        self.assertEqual(pc.started, [])
        self.assertIn("already open", st["steps"][2]["detail"])

    def test_services_that_never_answer_stop_the_launch(self):
        pc = FakePC()
        st = launcher.Launch("play", pc).run()
        self.assertFalse(st["ok"])
        self.assertEqual([s["state"] for s in st["steps"]], ["fail", "skip", "skip", "skip"])
        self.assertFalse(any(a[0] == str(self.gspro) for a in pc.started))

    def test_no_gspro_found_is_a_warning(self):
        cfg.CFG["launcher"]["gspro"] = str(Path(self.tmp.name) / "missing.exe")
        st = launcher.Launch("play", FakePC(up={SB})).run()
        self.assertTrue(st["ok"])
        self.assertEqual(st["steps"][3]["state"], "warn")


class Features(Env):
    """Launcher v2: each feature picked on its own."""

    def apps(self, pc):
        return [next(x for x in a if x.startswith("--app=")) for a in pc.started if any(x.startswith("--app=") for x in a)]

    def test_just_gspro_starts_nothing_else(self):
        pc = FakePC()                                           # the sim is off, and stays off
        st = launcher.Launch("play", pc, features=["gspro"]).run()
        self.assertTrue(st["ok"], st)
        self.assertEqual([s["state"] for s in st["steps"]], ["skip", "skip", "skip", "done"])
        self.assertEqual(pc.started, [[str(self.gspro)]])
        self.assertEqual(pc.posts, [])
        self.assertEqual(st["addresses"], [])

    def test_floor_only_opens_the_floor_and_not_gspro(self):
        launcher.save_screens({"floor": "HSI0001", "tv": "BBY3942"})
        pc = FakePC(up={SB})
        st = launcher.Launch("range", pc, features=["floor"]).run()
        self.assertEqual(self.apps(pc), ["--app=http://127.0.0.1:%d/floor" % SB])
        self.assertEqual(st["steps"][3]["state"], "skip")
        self.assertFalse(pc.gspro_running or any(a[0] == str(self.gspro) for a in pc.started))

    def test_tv_shows_the_camera_or_the_scoreboard_or_history(self):
        launcher.save_screens({"floor": "off", "tv": "BBY3942"})
        for feats, score, page in ((["camera", "scoreboard"], "scoreboard", "/tv"),
                                   (["scoreboard"], "scoreboard", "/scoreboard"),
                                   (["scoreboard"], "history", "/range/history?tv")):
            pc = FakePC(up={SB}, gspro_running=True)
            launcher.Launch("play", pc, features=feats, score=score).run()
            self.assertEqual(self.apps(pc), ["--app=http://127.0.0.1:%d%s" % (SB, page)], feats)
            self.assertEqual(launcher.windows_wanted()["tv"]["url"], page)   # the keeper follows it

    def test_a_different_tv_page_replaces_the_open_one(self):
        launcher.save_screens({"floor": "off", "tv": "BBY3942"})
        pc = FakePC(up={SB}, lines=["chrome.exe chrome --kiosk --app=http://127.0.0.1:%d/tv" % SB])
        launcher.Launch("play", pc, features=["scoreboard"]).run()
        self.assertEqual(pc.stopped, [1000])
        self.assertEqual(self.apps(pc), ["--app=http://127.0.0.1:%d/scoreboard" % SB])

    def test_a_camera_monitor_shows_the_camera_and_the_tv_keeps_the_scoreboard(self):
        launcher.save_screens({"floor": "off", "tv": "BBY3942", "camera": "HSI0001"})
        pc = FakePC(up={SB}, gspro_running=True)
        st = launcher.Launch("play", pc, features=["camera", "scoreboard"]).run()
        self.assertEqual(sorted(self.apps(pc)), ["--app=http://127.0.0.1:%d/replay?tv" % SB,
                                                 "--app=http://127.0.0.1:%d/scoreboard" % SB])
        self.assertIn("Camera on screen", st["steps"][2]["detail"])
        pc = FakePC(up={SB}, gspro_running=True)                # camera alone: the TV keeps its camera view
        launcher.Launch("play", pc, features=["camera"]).run()
        self.assertEqual(sorted(self.apps(pc)), ["--app=http://127.0.0.1:%d/replay?tv" % SB,
                                                 "--app=http://127.0.0.1:%d/tv" % SB])
        pc = FakePC(up={SB}, gspro_running=True)                # Range: the scoreboard would show the camera too
        launcher.Launch("range", pc, features=["camera", "scoreboard"]).run()
        self.assertIn("--app=http://127.0.0.1:%d/range/history?tv" % SB, self.apps(pc))
        pc = FakePC(up={SB}, gspro_running=True)                # no camera picked: no camera window
        launcher.Launch("play", pc, features=["scoreboard"]).run()
        self.assertEqual(self.apps(pc), ["--app=http://127.0.0.1:%d/scoreboard" % SB])

    def test_addresses_for_the_picked_features(self):
        cfg.CFG["launcher"]["address"] = "192.168.4.108"
        a = launcher.addresses({"camera", "scoreboard", "ipad", "floor", "gspro"}, "history")
        self.assertEqual([x["url"] for x in a], ["http://192.168.4.108:%d/replay" % SB,
                                                  "http://192.168.4.108:%d/range/history?tv" % SB,
                                                  "http://192.168.4.108:%d/" % cfg.get("ipad.port")])
        self.assertTrue(a[0]["alt"].endswith(".local:%d/replay" % SB))
        self.assertEqual(launcher.addresses({"floor", "gspro"}), [])

    def test_a_changed_address_is_flagged(self):
        cfg.CFG["launcher"]["address"] = "192.168.4.108"
        self.assertFalse(launcher.address_check()["changed"])
        launcher.save_data(address="192.168.4.93")
        self.assertTrue(launcher.address_check()["changed"])


class Window(Env):
    def test_routes(self):
        app = launcher.App(FakePC(up={SB}, gspro_running=True))
        app.server = ThreadingHTTPServer(("127.0.0.1", 0), launcher.make_handler(app))
        threading.Thread(target=app.server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % app.server.server_address[1]

        def post(path, body):
            req = urllib.request.Request(base + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(req).read())
        try:
            self.assertIn(b"What do you want to start", urllib.request.urlopen(base + "/").read())
            s = json.loads(urllib.request.urlopen(base + "/state").read())
            self.assertEqual(len(s["displays"]), 3)
            self.assertEqual(s["windows"]["floor"]["resolved"], 3)
            s = post("/screens", {"floor": "2", "tv": "3", "evil": "x"})
            self.assertEqual((s["windows"]["floor"]["resolved"], s["windows"]["tv"]["resolved"]), (2, 3))
            self.assertEqual(launcher.load_saved()["displays"], {"floor": "HSI0001", "tv": "BBY3942"})
            with self.assertRaises(urllib.error.HTTPError):
                post("/launch", {"mode": "golf"})
            with self.assertRaises(urllib.error.HTTPError):
                post("/launch", {"mode": "play", "features": ["golf"]})
            s = json.loads(urllib.request.urlopen(base + "/state").read())
            self.assertIn("practice", s["presets"])
            self.assertEqual(s["links"]["history"][0]["name"], "Range history")
            post("/launch", {"mode": "play", "features": ["gspro", "scoreboard"], "score": "scoreboard"})
            for _ in range(50):
                if app.launch.done:
                    break
                threading.Event().wait(0.05)
            self.assertTrue(app.launch.ok)
            self.assertEqual(launcher.load_saved()["last"], {"features": ["gspro", "scoreboard"], "score": "scoreboard",
                                                             "mode": "play"})
            self.assertEqual(json.loads(urllib.request.urlopen(base + "/state").read())["last"]["features"],
                             ["gspro", "scoreboard"])
        finally:
            app.server.shutdown()


class StartingPrograms(unittest.TestCase):
    """bay-ops' start_managed.bat must run when the launcher is pythonw (the desktop shortcut)."""

    def test_console_child_gets_no_std_handles(self):
        # Passing stdin alone made Windows hand the child pythonw's null stdout/stderr: cmd quit at once.
        for is_win in ((True, False) if os.name == "nt" else (False,)):     # STARTUPINFO is Windows-only
            kw = launcher.start_kwargs(console=True, is_win=is_win)
            for h in ("stdin", "stdout", "stderr"):
                self.assertNotIn(h, kw)

    def test_windowless_child_has_every_handle_on_devnull(self):
        kw = launcher.start_kwargs(console=False, is_win=False)
        for h in ("stdin", "stdout", "stderr"):
            self.assertEqual(kw[h], subprocess.DEVNULL)

    @unittest.skipUnless(os.name == "nt" and shutil.which("pythonw"), "Windows with pythonw only")
    def test_bat_runs_from_pythonw_with_no_std_handles(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "svc.bat").write_text('@echo off\necho hi\necho ran> "%~dp0ran.txt"\n')
            (t / "go.py").write_text(
                "import sys, time\nsys.path.insert(0, %r)\nimport launcher\n"
                "p = launcher.PC().start(['cmd', '/c', %r], cwd=%r, console=True)\n"
                "p.wait(20)\n" % (str(Path(launcher.__file__).parent), str(t / "svc.bat"), str(t)))
            # DETACHED_PROCESS and no std handles: what Explorer gives the Golf Sim shortcut.
            si = subprocess.STARTUPINFO()
            subprocess.run([shutil.which("pythonw"), str(t / "go.py")], startupinfo=si, close_fds=True,
                           creationflags=subprocess.DETACHED_PROCESS, timeout=30)
            self.assertTrue((t / "ran.txt").exists(), "start_managed.bat-style script did not run")


if __name__ == "__main__":
    unittest.main()
