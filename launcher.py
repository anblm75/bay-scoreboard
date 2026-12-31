"""The sim launcher: one window that asks "Play or Range?", then starts everything in order.

    pythonw launcher.py                # the window (the desktop "Golf Sim" shortcut runs this)
    python launcher.py --mode range    # no window: launch straight into a mode, progress printed
    python launcher.py --list-displays # the screens Windows sees, numbered as the launcher numbers them
    python launcher.py --identify      # show each screen's number on the screen itself, for 8 seconds

What a launch does, each step skipped when it is already done, so launching again only switches
the mode:

    1. services   runs [launcher] services (bay-ops' start_managed.bat) unless the scoreboard
                  already answers, then waits for the [launcher] wait_for ports
    2. mode       POST /mode on the scoreboard (and, for Range, a fresh range session)
    3. screens    opens [launcher.windows.*] (the floor, the TV) full screen on their screens,
                  unless a window on that page is already open
    4. GSPro      starts GSPro last, unless it is already running

The window is a page served here on 127.0.0.1:[launcher] port, shown in a Chrome app window.
Its Screens panel lists the screens, flashes their numbers and saves which page goes where
(local/launcher.json, over config.toml).

Standard library only.
"""
import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

if sys.stdout is None and __name__ == "__main__":   # pythonw: keep a log, before anything can fail
    (Path(__file__).resolve().parent / "local").mkdir(exist_ok=True)
    sys.stdout = sys.stderr = open(Path(__file__).resolve().parent / "local" / "launcher.log", "a",
                                   encoding="utf-8", buffering=1)
    print("[launcher] started %s" % time.strftime("%Y-%m-%d %H:%M:%S"), flush=True)

import scoreboard_config as cfg
import webguard

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
LOCAL = ROOT / "local"
SAVED = LOCAL / "launcher.json"
IS_WIN = os.name == "nt"
MODES = ("play", "range")

GSPRO_GUESSES = [r"C:\GSProV1\Core\GSP\GSPro.exe", r"C:\GSProV1\GSPro.exe", r"C:\GSPro\Core\GSP\GSPro.exe",
                 r"C:\Program Files\GSPro\Core\GSP\GSPro.exe"]
CHROME_GUESSES = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                  r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                  os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
                  r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"]


def setting(name, default=None):
    return cfg.get("launcher." + name, default)


def _here(p):
    p = Path(p)
    return p if p.is_absolute() else (ROOT / p).resolve()


# ── Screens ──────────────────────────────────────────────────────────────────────────────────────

def _win_displays():
    """Every monitor Windows has: number (\\\\.\\DISPLAYn), its rectangle in pixels, main or not, model."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    try:                                    # real pixels, not ones scaled by the main screen's zoom
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]

    class DISPLAY_DEVICEW(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32),
                    ("DeviceString", wintypes.WCHAR * 128), ("StateFlags", wintypes.DWORD),
                    ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]

    found = []
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                   ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def each(hmon, _hdc, _rect, _lp):
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            dd = DISPLAY_DEVICEW()
            dd.cb = ctypes.sizeof(dd)
            model, mon_id = "", ""
            if user32.EnumDisplayDevicesW(mi.szDevice, 0, ctypes.byref(dd), 0):
                model = dd.DeviceString
                parts = dd.DeviceID.split("\\")       # MONITOR\HSI0001\{...}\0004: the screen's own ID
                mon_id = parts[1] if len(parts) > 1 else ""
            m = re.search(r"(\d+)$", mi.szDevice)
            found.append({"number": int(m.group(1)) if m else len(found) + 1, "device": mi.szDevice,
                          "x": r.left, "y": r.top, "width": r.right - r.left, "height": r.bottom - r.top,
                          "primary": bool(mi.dwFlags & 1), "model": model, "id": mon_id})
        return True

    user32.EnumDisplayMonitors(None, None, proc_type(each), 0)
    return found


def list_displays():
    """The screens, sorted by number. GSPRO_LAUNCHER_DISPLAYS (JSON) stands in for them (tests, the demo)."""
    fake = os.environ.get("GSPRO_LAUNCHER_DISPLAYS")
    if fake:
        found = json.loads(fake)
    elif IS_WIN:
        found = _win_displays()
    else:
        found = []
    return sorted(found, key=lambda d: d["number"])


def resolve_display(choice, displays):
    """The screen a window goes on, or None to leave it closed.

    choice: "off", "auto", "primary", a monitor ID (e.g. "HSI0001", what the Screens panel saves:
    Windows renumbers its screens between restarts, the monitor's own ID stays) or a screen number."""
    raw = str(choice).strip()
    if raw and not raw.isdigit():
        by_id = [d for d in displays if d.get("id") and d["id"].lower() == raw.lower()]
        if by_id:
            return by_id[0]
    choice = raw.lower()
    if choice in ("", "off", "none", "0") or not displays:
        return None
    if choice == "auto":
        others = [d for d in displays if not d.get("primary")]
        return others[-1] if others else None
    if choice in ("primary", "main"):
        return next((d for d in displays if d.get("primary")), None)
    if choice.isdigit():
        return next((d for d in displays if d["number"] == int(choice)), None)
    return None


def load_saved():
    try:
        return json.loads(SAVED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def screen_key(choice, displays):
    """What to save for a choice: a screen number becomes that screen's monitor ID where it has one."""
    choice = str(choice)
    if choice.isdigit():
        d = resolve_display(choice, displays)
        if d and d.get("id") and sum(1 for o in displays if o.get("id") == d["id"]) == 1:
            return d["id"]
    return choice


def save_screens(choices):
    data = load_saved()
    data.setdefault("displays", {}).update({k: str(v) for k, v in choices.items()})
    SAVED.parent.mkdir(parents=True, exist_ok=True)
    SAVED.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


def windows_wanted():
    """{name: {"url": ..., "display": choice}}: config.toml's, with the choices saved from the window."""
    data = load_saved()
    saved, pages = data.get("displays", {}), data.get("pages", {})
    out = {}
    for name, w in (setting("windows", {}) or {}).items():
        out[name] = {"url": pages.get(name) or w.get("url", "/"), "display": str(saved.get(name, w.get("display", "off"))),
                     "fullscreen": w.get("fullscreen", True)}
    return out


def save_data(**kw):
    data = load_saved()
    data.update(kw)
    SAVED.parent.mkdir(parents=True, exist_ok=True)
    SAVED.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


# ── What can be launched ─────────────────────────────────────────────────────────────────────────

FEATURES = ("gspro", "floor", "camera", "ipad", "scoreboard")
SCORE_VIEWS = {"scoreboard": "/scoreboard", "history": "/range/history?tv"}
PRESETS = {
    "everything": {"features": list(FEATURES), "score": "scoreboard", "mode": "play"},
    "practice": {"features": ["gspro", "floor", "camera", "scoreboard"], "score": "history", "mode": "range"},
    "gspro": {"features": ["gspro"], "score": "scoreboard", "mode": "play"},
}


def camera_screen():
    """True when the swing camera has a monitor of its own ([launcher.windows.camera] not off)."""
    return windows_wanted().get("camera", {}).get("display", "off") != "off"


def tv_page(features, score="scoreboard", mode="play"):
    """The page the TV beside the sim shows: the camera's TV view (/tv: GSPro's picture, swing replays,
    the range camera in Range mode) when the camera is picked, else the scoreboard or range history.
    With a camera monitor of its own, the camera goes there and the TV keeps the scoreboard."""
    if "camera" in features and not ("scoreboard" in features and camera_screen()):
        return (setting("windows", {}) or {}).get("tv", {}).get("url", "/tv")
    if "scoreboard" in features:
        if mode == "range" and score == "scoreboard" and camera_screen():
            # in Range mode the scoreboard page turns into the range page, camera and all; the camera
            # has its own monitor, so the TV shows the practice numbers instead
            return SCORE_VIEWS["history"]
        return SCORE_VIEWS.get(score, "/scoreboard")
    return None


def lan_address():
    """This PC's address on the home network (the route out; nothing is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.255.255", 9))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def addresses(features, score="scoreboard", ip=None):
    """[(name, address, the same by the PC's name)] for the picked features that are opened elsewhere."""
    ip = setting("address", "") or ip or lan_address()
    host = socket.gethostname().lower() + ".local"
    sb, pad = cfg.get("server.port"), cfg.get("ipad.port", 7484)
    out = []
    if "camera" in features:
        out.append(("Swing replay", "/replay", sb))
    if "scoreboard" in features:
        out.append(("Range history", SCORE_VIEWS["history"], sb) if score == "history"
                   else ("Scoreboard", SCORE_VIEWS["scoreboard"], sb))
    if "ipad" in features:
        out.append(("iPad remote", "/", pad))
    return [{"name": n, "url": "http://%s:%d%s" % (ip, port, path), "alt": "http://%s:%d%s" % (host, port, path)}
            for n, path, port in out]


def address_check():
    """The address now, and the one the addresses were last shown with: a change means every saved
    bookmark and QR code is out of date (the fix is a reservation in the router)."""
    now = setting("address", "") or lan_address()
    last = load_saved().get("address")
    return {"address": now, "last": last, "changed": bool(last and last != now),
            "fixed": bool(setting("address", ""))}


# ── The PC: processes and programs (a fake one stands in for it in the tests) ─────────────────────

def find_exe(configured, guesses, which=None):
    if configured:
        p = _here(configured)
        return str(p) if p.is_file() else None
    for g in guesses:
        if g and Path(g).is_file():
            return g
    return shutil.which(which) if which else None


def start_kwargs(console=False, is_win=None):
    """Popen arguments for a program the launcher starts.

    console=True (bay-ops' start_managed.bat): its own minimised console, and no std handles
    passed at all, so it uses that console's. Passing only stdin used to hand the child the
    launcher's stdout and stderr, and under pythonw (the desktop shortcut) those are null:
    cmd.exe then quits at once with exit code 1 and nothing starts.
    console=False (Chrome, GSPro): no window, every std handle on the null device."""
    is_win = IS_WIN if is_win is None else is_win
    if console:
        kw = {}
        if is_win:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 7                               # SW_SHOWMINNOACTIVE
            kw.update(creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=si)
        return kw
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if is_win:
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kw


class PC:
    """What a launch does to this computer."""

    def port_open(self, port, timeout=0.5):
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
                return True
        except OSError:
            return False

    def processes(self):
        """(process id, "name command line") of every running program (Windows: via PowerShell's CIM)."""
        if IS_WIN:
            ps = ("Get-CimInstance Win32_Process | ForEach-Object "
                  "{ [string]$_.ProcessId + ' ' + $_.Name + ' ' + $_.CommandLine }")
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                                 creationflags=subprocess.CREATE_NO_WINDOW).stdout
        else:
            out = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True).stdout
        found = []
        for line in out.splitlines():
            pid, _, rest = line.strip().partition(" ")
            if pid.isdigit():
                found.append((int(pid), rest))
        return found

    def command_lines(self):
        return [line for _, line in self.processes()]

    def place_window(self, pids, display):
        """Bring the windows of these programs back onto `display`: un-minimise without taking the
        focus (GSPro keeps it) and move any that sit on another screen. Returns what it did."""
        if not IS_WIN or not display:
            return ""
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
        pids, hwnds = set(pids), []
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def each(hwnd, _lp):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and user32.GetWindowTextLengthW(hwnd) and \
                    (user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd)) and not user32.GetWindow(hwnd, 4):
                hwnds.append(hwnd)                       # a titled top-level window with no owner
            return True
        user32.EnumWindows(proc_type(each), 0)
        did = set()
        for hwnd in hwnds:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 4)               # SW_SHOWNOACTIVATE: restore, focus stays put
                did.add("restored")
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            if not (display["x"] <= cx < display["x"] + display["width"]
                    and display["y"] <= cy < display["y"] + display["height"]):
                user32.SetWindowPos(hwnd, None, display["x"], display["y"], display["width"], display["height"],
                                    0x0004 | 0x0010)     # SWP_NOZORDER | SWP_NOACTIVATE
                did.add("moved")
        return " and ".join(sorted(did, reverse=True))

    def running(self, exe_name):
        exe_name = exe_name.lower()
        return any(line.lower().split(" ", 1)[0].endswith(exe_name) or ("\\" + exe_name) in line.lower()
                   for line in self.command_lines())

    def start(self, args, cwd=None, console=False):
        return subprocess.Popen(args, cwd=cwd, **start_kwargs(console))

    def stop(self, proc):
        if proc is None or proc.poll() is not None:
            return
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            proc.terminate()

    def stop_pid(self, pid):
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)

    def post(self, url, body):
        req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=5).read() or b"{}")

    def get(self, url):
        return json.loads(urllib.request.urlopen(url, timeout=3).read() or b"{}")

    def sleep(self, s):
        time.sleep(s)


def chrome_window(chrome, url, profile, display=None, size=None, fullscreen=True):
    """Chrome's command line for an app window on `display`. Each window gets its own profile
    folder, so it is its own Chrome and lands where it is told."""
    args = [chrome, "--user-data-dir=" + str(profile), "--app=" + url, "--no-first-run",
            "--no-default-browser-check", "--disable-session-crashed-bubble", "--disable-infobars",
            "--autoplay-policy=no-user-gesture-required"]
    if display:
        w, h = size or (display["width"], display["height"])
        x = display["x"] + max(0, (display["width"] - w) // 2)
        y = display["y"] + max(0, (display["height"] - h) // 2)
        args += ["--window-position=%d,%d" % (x, y), "--window-size=%d,%d" % (w, h)]
    if fullscreen:
        args.append("--kiosk")
    return args


def label(name):
    return {"tv": "TV", "camera": "Camera"}.get(name) or name.replace("_", " ").capitalize()


def page_pids(procs, path):
    """The programs showing this page in an app window: ours, or one bay-ops opened, by any host name."""
    found = []
    for pid, line in procs:
        m = re.search(r"--app=\"?(https?://[^\s\"]+)", line)
        if m:
            u, want = urlparse(m.group(1)), urlparse(path)
            # the query counts: /replay?tv (the camera monitor) is not /replay, nor /range/history?tv /range/history
            if (u.port == cfg.get("server.port") and u.path.rstrip("/") == want.path.rstrip("/")
                    and u.query == want.query):
                found.append(pid)
    return found


# ── Keeping the pages on their screens ───────────────────────────────────────────────────────────
# The floor and TV kiosk windows were found minimised twice in one afternoon, each time after GSPro
# was brought to the front (a full-screen game taking the focus can minimise other full-screen
# windows). A small keeper started with the launch puts them back within a couple of seconds,
# without taking the focus, for as long as the sim runs.

KEEPER_FLAG = "--keep-windows"


def keep_once(pc, state):
    """One look: bring each page's window back onto its screen. Returns what it did, by page.
    state carries the windows' program ids between looks (finding them is the slow part)."""
    now = time.monotonic()
    if not state.get("pids") or now - state.get("at", 0) > float(setting("keeper_refresh", 60)):
        procs = pc.processes()
        state["pids"] = {n: page_pids(procs, w["url"]) for n, w in windows_wanted().items()}
        state["displays"] = list_displays()
        state["at"] = now
    did = {}
    for name, w in windows_wanted().items():
        d = resolve_display(w["display"], state["displays"])
        pids = state["pids"].get(name)
        if d and pids:
            what = pc.place_window(pids, d)
            if what:
                did[name] = what
    return did


def keep_windows(pc=None, interval=None):
    """The keeper: every `interval` seconds until the scoreboard has been gone for a minute."""
    pc = pc or PC()
    interval = float(interval or setting("keeper_interval", 2))
    state, gone_since = {}, None
    print("[keeper] watching the floor and TV windows", flush=True)
    while True:
        if pc.port_open(cfg.get("server.port")):
            gone_since = None
            for name, what in keep_once(pc, state).items():
                print("[keeper] %s %s %s" % (time.strftime("%H:%M:%S"), label(name), what), flush=True)
        else:
            gone_since = gone_since or time.monotonic()
            if time.monotonic() - gone_since > 60:
                print("[keeper] the sim is off: stopping", flush=True)
                return
        pc.sleep(interval)


def start_keeper(pc, procs):
    """Start the keeper unless one is running already."""
    if any(KEEPER_FLAG in line and "launcher.py" in line for _, line in procs):
        return False
    exe = sys.executable
    if IS_WIN and exe.lower().endswith("python.exe") and Path(exe[:-10] + "pythonw.exe").is_file():
        exe = exe[:-10] + "pythonw.exe"
    pc.start([exe, str(ROOT / "launcher.py"), KEEPER_FLAG], cwd=str(ROOT))
    return True


# ── A launch ────────────────────────────────────────────────────────────────────────────────────

STEPS = [("services", "Start the sim services"), ("mode", "Set the mode"),
         ("screens", "Put the pages on their screens"), ("gspro", "Start GSPro")]


SERVICE_NAMES = {"server": "scoreboard", "api": "data service", "tv": "TV picture", "floor": "floor",
                 "ipad": "iPad remote", "swingcam": "swing camera", "ops": "health panel", "datacollect": "capture"}


class Launch:
    """One launch into a mode, step by step; `state()` is what the window shows."""

    def __init__(self, mode, pc=None, log=None, features=None, score="scoreboard"):
        if mode not in MODES:
            raise ValueError("mode is play or range")
        self.mode = mode
        self.features = set(FEATURES if features is None else features) & set(FEATURES)
        self.score = score if score in SCORE_VIEWS else "scoreboard"
        self.sim = bool(self.features - {"gspro"})        # anything but GSPro needs the sim services
        self.pc = pc or PC()
        self.log = log or (lambda s: None)
        self.steps = [{"id": i, "label": l, "state": "todo", "detail": ""} for i, l in STEPS]
        self.done = False
        self.ok = None
        self.opened = []
        self.sb = "http://127.0.0.1:%d" % cfg.get("server.port")

    def state(self):
        return {"mode": self.mode, "steps": self.steps, "done": self.done, "ok": self.ok,
                "features": sorted(self.features), "score": self.score,
                "addresses": addresses(self.features, self.score)}

    def _set(self, sid, state, detail=""):
        for s in self.steps:
            if s["id"] == sid:
                s["state"], s["detail"] = state, detail
        self.log("%-8s %-4s %s" % (sid, state, detail))

    def run(self):
        try:
            for sid, _ in STEPS:
                self._set(sid, "run")
                state, detail = getattr(self, "step_" + sid)()
                self._set(sid, state, detail)
                if state == "fail":
                    for s in self.steps:
                        if s["state"] == "todo":
                            s["state"] = "skip"
                    self.ok = False
                    return self.state()
            self.ok = True
            return self.state()
        except Exception as e:                                # shown in the window, never a silent stop
            for s in self.steps:
                if s["state"] == "run":
                    s["state"], s["detail"] = "fail", str(e)
            self.ok = False
            return self.state()
        finally:
            self.done = True

    # 1
    def step_services(self):
        if not self.sim:
            return "skip", "Not needed for GSPro alone"
        sb_port = cfg.get("server.port")
        started = False
        if not self.pc.port_open(sb_port):
            cmds = setting("services", []) or []
            if isinstance(cmds, str):
                cmds = [cmds]
            if not cmds:
                return "fail", "The scoreboard isn't running and [launcher] services is empty"
            for c in cmds:
                path = _here(c)
                if not path.exists():
                    return "fail", "Can't find %s: set [launcher] services in config.toml" % path
                args = ["cmd", "/c", str(path)] if IS_WIN and path.suffix.lower() in (".bat", ".cmd") else [str(path)]
                self.pc.start(args, cwd=str(path.parent), console=True)
            started = True
        names = [n for n in (setting("wait_for", ["server"]) or ["server"])
                 if not (n == "swingcam" and "camera" not in self.features)
                 and not (n == "ipad" and "ipad" not in self.features)
                 and not (n == "floor" and "floor" not in self.features)]
        names = names or ["server"]
        ports = {n: cfg.get(n + ".port", None) for n in names}
        ports = {n: p for n, p in ports.items() if p}
        deadline = time.monotonic() + float(setting("services_timeout", 120))
        while True:
            up = {n for n, p in ports.items() if self.pc.port_open(p)}
            now = time.monotonic()
            if self.pc.port_open(sb_port):
                # the scoreboard is what the launch needs; the others get a little longer, not the lot
                deadline = min(deadline, now + float(setting("others_wait", 20)))
                if len(up) == len(ports):
                    break
            if now > deadline:
                break
            self._set("services", "run", "Waiting for the %s" % ", ".join(SERVICE_NAMES.get(n, n) for n in sorted(set(ports) - up)))
            self.pc.sleep(1)
        if not self.pc.port_open(sb_port):
            return "fail", "The scoreboard didn't start (port %d). Is bay-ops running?" % sb_port
        missing = sorted(set(ports) - up)
        if "swingcam" in missing:
            # bay-ops' session start has a fixed service list without the swing camera: ask its panel
            try:
                self.pc.post("http://127.0.0.1:%d/api/service/start" % int(setting("ops_port", 7481)),
                             {"key": "swingcam"})
                for _ in range(int(setting("swingcam_wait", 15))):
                    if self.pc.port_open(ports["swingcam"]):
                        missing.remove("swingcam")
                        break
                    self._set("services", "run", "Starting the swing camera")
                    self.pc.sleep(1)
            except Exception:
                pass
        word = "Started" if started else "Already running"
        if missing:
            return "warn", "%s, but not answering: the %s" % (word, ", ".join(SERVICE_NAMES.get(n, n) for n in missing))
        return "done", word

    # 2
    def step_mode(self):
        if not self.sim:
            return "skip", "Not needed for GSPro alone"
        got = self.pc.post(self.sb + "/mode", {"mode": self.mode})
        if got.get("mode") != self.mode:
            return "fail", "The scoreboard said %r" % got
        if self.mode == "range" and setting("new_range_session", True):
            self.pc.post(self.sb + "/range/session", {"action": "new"})
            return "done", "Range, with a fresh session"
        return "done", "Play" if self.mode == "play" else "Range"

    # 3
    def step_screens(self):
        page = tv_page(self.features, self.score, self.mode)
        save_data(pages={"tv": page} if page else {})
        wanted = {n: w for n, w in windows_wanted().items()
                  if (n == "floor" and "floor" in self.features) or (n == "tv" and page)
                  or (n == "camera" and "camera" in self.features) or n not in ("floor", "tv", "camera")}
        if not wanted:
            return "skip", "No screens picked"
        displays = list_displays()
        chrome = find_exe(setting("chrome", ""), CHROME_GUESSES, "chrome")
        procs = None
        notes, opened = [], 0
        for name, w in wanted.items():
            d = resolve_display(w["display"], displays)
            if d is None:
                notes.append("%s off" % label(name))
                continue
            url = self.sb + w["url"]
            if procs is None:
                procs = self.pc.processes()
            pids = page_pids(procs, w["url"])
            if name == "tv":
                # the TV shows one page: close it on another of its pages (picked differently last time)
                others = [pid for other in {tv_page({"camera"})} | set(SCORE_VIEWS.values()) if other != w["url"]
                          for pid in page_pids(procs, other) if pid not in pids]
                for pid in others:
                    self.pc.stop_pid(pid)
            if pids:
                # open already, but maybe minimised or on another screen (Windows renumbers them on a restart)
                did = self.pc.place_window(pids, d)
                notes.append("%s already open%s" % (label(name), " (%s to screen %d)" % (did, d["number"]) if did else ""))
                continue
            if not chrome:
                return "fail", "Can't find Chrome: set [launcher] chrome"
            self.opened.append(self.pc.start(chrome_window(chrome, url, LOCAL / "chrome" / name, d,
                                                           fullscreen=w["fullscreen"])))
            notes.append("%s on screen %d" % (label(name), d["number"]))
            opened += 1
        if setting("keep_windows", True) and (opened or any("already" in n for n in notes)):
            start_keeper(self.pc, procs if procs is not None else self.pc.processes())
        return ("done" if opened or any("already" in n for n in notes) else "skip"), ", ".join(notes)

    # 4
    def step_gspro(self):
        if "gspro" not in self.features:
            return "skip", "Not picked"
        exe = find_exe(setting("gspro", ""), GSPRO_GUESSES)
        if self.pc.running("GSPro.exe"):
            return "done", "Already running"
        if not exe:
            return "warn", "Can't find GSPro: start it yourself, or set [launcher] gspro"
        self.pc.sleep(float(setting("gspro_delay", 3)))
        self.pc.start([exe] + list(setting("gspro_args", []) or []), cwd=str(Path(exe).parent))
        return "done", "Started"


# ── The window ──────────────────────────────────────────────────────────────────────────────────

class App:
    def __init__(self, pc=None):
        self.pc = pc or PC()
        self.launch = None
        self.ui = None                   # the launcher's own Chrome window
        self.identify_procs = []
        self.server = None

    def status(self):
        mode = None
        try:
            mode = self.pc.get("http://127.0.0.1:%d/mode" % cfg.get("server.port")).get("mode")
        except Exception:
            pass
        displays = list_displays()
        wanted = windows_wanted()
        return {"mode": mode, "services_up": mode is not None,
                "displays": displays,
                "windows": {n: {**w, "resolved": (resolve_display(w["display"], displays) or {}).get("number")}
                            for n, w in wanted.items()},
                "launch": self.launch.state() if self.launch else None,
                "close_after": setting("close_after", 4),
                "features": list(FEATURES), "presets": PRESETS,
                "last": load_saved().get("last"),
                "net": address_check(),
                "links": {f: addresses({f}, sc) for f, sc in
                          (("camera", "scoreboard"), ("ipad", "scoreboard"), ("scoreboard", "scoreboard"))}
                         | {"history": addresses({"scoreboard"}, "history")}}

    def start_launch(self, mode, features=None, score="scoreboard"):
        if self.launch and not self.launch.done:
            return self.launch.state()
        self.launch = Launch(mode, self.pc, log=lambda s: print("[launcher]", s, flush=True),
                             features=features, score=score)
        # remembered for "Last time", and the address the links were shown with
        save_data(last={"features": sorted(self.launch.features), "score": self.launch.score, "mode": mode},
                  address=address_check()["address"])
        threading.Thread(target=self.launch.run, daemon=True).start()
        return self.launch.state()

    def identify(self, seconds=8):
        chrome = find_exe(setting("chrome", ""), CHROME_GUESSES, "chrome")
        if not chrome:
            return {"error": "Can't find Chrome"}
        port = self.server.server_address[1]
        for d in list_displays():
            url = "http://127.0.0.1:%d/identify?n=%d&w=%d&h=%d&main=%d&model=%s" % (
                port, d["number"], d["width"], d["height"], d.get("primary", False),
                urllib.request.quote(d.get("model", "")))
            self.identify_procs.append(self.pc.start(chrome_window(
                chrome, url, LOCAL / "chrome" / ("identify-%d" % d["number"]), d)))

        def close():
            time.sleep(seconds)
            while self.identify_procs:
                self.pc.stop(self.identify_procs.pop())
        threading.Thread(target=close, daemon=True).start()
        return {"ok": True}

    def close(self):
        def bye():
            time.sleep(0.3)
            self.pc.stop(self.ui)
            self.server.shutdown()
        threading.Thread(target=bye, daemon=True).start()
        return {"ok": True}


def make_handler(app):
    class Handler(webguard.Guard, BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, body, ctype, status=200):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, status=200):
            self._send(json.dumps(data).encode(), "application/json", status)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/identify"):
                return self._send((WEB / "launcher.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/fonts/lexend.woff2":
                return self._send((WEB / "fonts" / "lexend.woff2").read_bytes(), "font/woff2")
            if u.path == "/qrcode.js":
                return self._send((WEB / "qrcode.js").read_bytes(), "text/javascript; charset=utf-8")
            if u.path in ("/icon-192.png", "/icon-512.png"):
                return self._send((WEB / u.path[1:]).read_bytes(), "image/png")
            if u.path == "/state":
                return self._json(app.status())
            self._send(b"", "text/plain", 404)

        def do_POST(self):
            u = urlparse(self.path)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if 0 <= n <= 65536 else {}
                assert isinstance(body, dict)
            except (ValueError, AssertionError):
                return self._json({"error": "send a JSON object"}, 400)
            if u.path == "/launch":
                if body.get("mode") not in MODES:
                    return self._json({"error": "mode is play or range"}, 400)
                feats = body.get("features")
                if feats is not None and (not isinstance(feats, list) or not set(feats) <= set(FEATURES) or not feats):
                    return self._json({"error": "features: a list of %s" % ", ".join(FEATURES)}, 400)
                return self._json(app.start_launch(body["mode"], feats, body.get("score", "scoreboard")))
            if u.path == "/screens":
                displays = list_displays()
                choices = {k: screen_key(v, displays) for k, v in body.items() if k in windows_wanted()
                           and re.fullmatch(r"auto|off|primary|\d+|[A-Za-z0-9_-]{2,32}", str(v))}
                save_screens(choices)
                return self._json(app.status())
            if u.path == "/identify":
                return self._json(app.identify())
            if u.path == "/close":
                return self._json(app.close())
            self._json({"error": "not found"}, 404)
    return Handler


def run_window(pc=None):
    pc = pc or PC()
    port = int(setting("port", 7489))
    if pc.port_open(port):                       # already open: bring up another view of it
        chrome = find_exe(setting("chrome", ""), CHROME_GUESSES, "chrome")
        if chrome:
            pc.start([chrome, "--user-data-dir=" + str(LOCAL / "chrome" / "launcher"),
                      "--app=http://127.0.0.1:%d/" % port])
        return
    app = App(pc)
    app.server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    chrome = find_exe(setting("chrome", ""), CHROME_GUESSES, "chrome")
    url = "http://127.0.0.1:%d/" % port
    if chrome:
        main = resolve_display("primary", list_displays())
        app.ui = pc.start(chrome_window(chrome, url, LOCAL / "chrome" / "launcher", main,
                                        size=(980, 680), fullscreen=False))
    else:
        import webbrowser
        webbrowser.open(url)
    print("[launcher] %s" % url, flush=True)

    def watch_ui():                              # the window closed by hand: stop serving too
        while app.ui and app.ui.poll() is None:
            time.sleep(1)
        if app.ui and not (app.launch and not app.launch.done):
            app.server.shutdown()
    threading.Thread(target=watch_ui, daemon=True).start()
    app.server.serve_forever()


def main(argv=None):
    ap = argparse.ArgumentParser(description="The sim launcher (see the module docstring).")
    ap.add_argument("--mode", choices=MODES, help="launch straight into this mode, with no window")
    ap.add_argument("--features", help="with --mode: what to start, e.g. gspro,floor,camera,ipad,scoreboard "
                                       "(default: everything)")
    ap.add_argument("--score", choices=sorted(SCORE_VIEWS), default="scoreboard",
                    help="with --features: the scoreboard or the range history")
    ap.add_argument("--list-displays", action="store_true", help="name the screens")
    ap.add_argument("--identify", action="store_true", help="show each screen's number on it")
    ap.add_argument(KEEPER_FLAG, dest="keep", action="store_true",
                    help="keep the floor and TV windows shown on their screens (started by a launch)")
    a = ap.parse_args(argv)
    if sys.stdout is None:                       # pythonw: keep a log instead
        LOCAL.mkdir(exist_ok=True)
        sys.stdout = sys.stderr = open(LOCAL / "launcher.log", "a", encoding="utf-8", buffering=1)
    if a.keep:
        keep_windows()
        return 0
    if a.list_displays:
        wanted = windows_wanted()
        for d in list_displays():
            pages = [n for n, w in wanted.items() if (resolve_display(w["display"], list_displays()) or {}).get("number") == d["number"]]
            print("Screen %d  %dx%d at %d,%d  %s %s%s%s" % (d["number"], d["width"], d["height"], d["x"], d["y"],
                  d.get("model", ""), d.get("id", ""), "  (main)" if d.get("primary") else "",
                  "  <- " + ", ".join(pages) if pages else ""))
        return 0
    if a.identify:
        port = int(setting("port", 7489))
        if PC().port_open(port):                 # the window is open: ask it
            PC().post("http://127.0.0.1:%d/identify" % port, {})
            return 0
        app = App()
        app.server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
        threading.Thread(target=app.server.serve_forever, daemon=True).start()
        app.identify(8)
        time.sleep(9)
        return 0
    if a.mode:
        feats = [f.strip() for f in a.features.split(",")] if a.features else None
        result = Launch(a.mode, log=lambda s: print(s, flush=True), features=feats, score=a.score).run()
        return 0 if result["ok"] else 1
    run_window()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:                            # pythonw shows nothing: put the reason in the log
        import traceback
        if sys.stderr is None:
            LOCAL.mkdir(exist_ok=True)
            sys.stderr = open(LOCAL / "launcher.log", "a", encoding="utf-8")
        print("[launcher] crashed %s" % time.strftime("%Y-%m-%d %H:%M:%S"), file=sys.stderr)
        traceback.print_exc()
        raise
