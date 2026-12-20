"""The swing camera: a rolling buffer of a USB camera's frames, cut into a clip at each swing.

A high-speed USB camera (a UVC webcam sending MJPEG, e.g. 1200p at 120 fps) stands down the
line behind the golfer. ffmpeg reads it and hands over two streams:

    every frame, as the camera's own JPEG (never decoded)  -> the rolling buffer (RingBuffer)
    a tiny grey copy, 64x48 at 60 fps                      -> the swing detector (SwingDetector)

A swing is a short, sharp burst of motion. When one ends, the frames from `pre_seconds` before
its peak (the moment of impact, near enough) to `post_seconds` after are cut out of the buffer
and encoded to an MP4 that any browser (the TV, an iPad) plays in slow motion.

GSPro's shots arrive from bay-api's event stream (/v1/events, `shot.recorded`, sent once the
ball has come to rest, with `fired_at`). Each one is matched to the swing clip it belongs to,
which then carries the player, hole, club, ball speed and carry. A shot with no swing clip
(the detector missed it, or `trigger = "shots"`) is cut from the buffer around its `fired_at`,
which is why the buffer holds `buffer_seconds` (20 s: a drive's flight and roll, and some).
A swing that no shot claims is a practice swing.

Standard library only; ffmpeg does the camera and the encoding. See swingcam_server.py.
"""
import collections
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

# The standard Huffman tables (JPEG spec, Annex K.3) as one DHT segment. Many UVC cameras send
# MJPEG frames without them (the spec lets the decoder assume these); a browser will not show
# such a frame, so the live view puts them back (ensure_dht).
STANDARD_DHT = bytes.fromhex(
    "ffc401a20000010501010101010100000000000000000102030405060708090a0b010003010101010101010101000000"
    "0000000102030405060708090a0b100002010303020403050504040000017d0102030004110512213141061351610722"
    "7114328191a1082342b1c11552d1f02433627282090a161718191a25262728292a3435363738393a434445464748494a"
    "535455565758595a636465666768696a737475767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8"
    "a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9"
    "fa1100020102040403040705040400010277000102031104052131061241510761711322328108144291a1b1c1092333"
    "52f0156272d10a162434e125f11718191a262728292a35363738393a434445464748494a535455565758595a63646566"
    "6768696a737475767778797a82838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9ba"
    "c2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae2e3e4e5e6e7e8e9eaf2f3f4f5f6f7f8f9fa")

MOTION_W, MOTION_H = 64, 48


def log(*args):
    print("[swingcam]", *args, flush=True)


# ── JPEG frames ─────────────────────────────────────────────────────────────

def _segments(jpeg):
    """(marker, start, length) of each header segment, up to and including SOS."""
    i = 2
    n = len(jpeg)
    while i + 4 <= n and jpeg[i] == 0xFF:
        marker = jpeg[i + 1]
        if marker == 0xFF:          # fill byte
            i += 1
            continue
        length = int.from_bytes(jpeg[i + 2:i + 4], "big")
        yield marker, i, length
        if marker == 0xDA:          # start of scan: the image data follows
            return
        i += 2 + length


def ensure_dht(jpeg):
    """The frame with the standard Huffman tables put in if it has none (see STANDARD_DHT)."""
    sos = None
    for marker, start, _ in _segments(jpeg):
        if marker == 0xC4:
            return jpeg
        if marker == 0xDA:
            sos = start
    if sos is None:
        return jpeg
    return jpeg[:sos] + STANDARD_DHT + jpeg[sos:]


def jpeg_size(jpeg):
    """(width, height) from the frame header, or None."""
    for marker, start, _ in _segments(jpeg):
        if marker in (0xC0, 0xC1, 0xC2):
            h = int.from_bytes(jpeg[start + 5:start + 7], "big")
            w = int.from_bytes(jpeg[start + 7:start + 9], "big")
            return w, h
    return None


class JpegSplitter:
    """Cuts a stream of back-to-back JPEGs (ffmpeg's `-f mjpeg` output) into frames.

    Inside the image data a 0xFF byte is always followed by 0x00 or a restart marker, so the
    first FF D9 after FF D8 ends the frame."""

    def __init__(self):
        self.buf = bytearray()
        self.scan = 0           # where to resume looking for the end of the current frame

    def feed(self, data):
        self.buf += data
        frames = []
        while True:
            start = self.buf.find(b"\xff\xd8")
            if start < 0:
                del self.buf[:-1]               # keep a lone FF that may begin the next frame
                self.scan = 0
                return frames
            if start:
                del self.buf[:start]
                self.scan = 0
            end = self.buf.find(b"\xff\xd9", max(2, self.scan))
            if end < 0:
                self.scan = max(2, len(self.buf) - 1)
                return frames
            frames.append(bytes(self.buf[:end + 2]))
            del self.buf[:end + 2]
            self.scan = 0


# ── the rolling buffer ──────────────────────────────────────────────────────

class RingBuffer:
    """The last `seconds` of frames, as (arrival time, JPEG bytes)."""

    def __init__(self, seconds):
        self.seconds = seconds
        self.frames = collections.deque()
        self.lock = threading.Lock()
        self.new_frame = threading.Condition(self.lock)
        self.size = None

    def add(self, t, jpeg):
        with self.lock:
            self.frames.append((t, jpeg))
            while self.frames and self.frames[0][0] < t - self.seconds:
                self.frames.popleft()
            if self.size is None:
                self.size = jpeg_size(jpeg)
            self.new_frame.notify_all()

    def between(self, t0, t1):
        with self.lock:
            return [f for f in self.frames if t0 <= f[0] <= t1]

    def at(self, t):
        """The frame showing the moment t (the last one taken at or before it), or None."""
        with self.lock:
            for f in reversed(self.frames):
                if f[0] <= t:
                    return f
        return None

    def oldest(self):
        with self.lock:
            return self.frames[0][0] if self.frames else None

    def latest(self):
        with self.lock:
            return self.frames[-1] if self.frames else None

    def fps(self, window=2.0):
        """Frames per second over the last `window` seconds, as they arrived."""
        with self.lock:
            if len(self.frames) < 2:
                return 0.0
            t_end = self.frames[-1][0]
            n = 0
            t_start = t_end
            for t, _ in reversed(self.frames):
                if t < t_end - window:
                    break
                n += 1
                t_start = t
            return (n - 1) / (t_end - t_start) if t_end > t_start else 0.0


# ── the swing detector ──────────────────────────────────────────────────────

def motion_energy(a, b):
    """How much two grey frames differ: the mean absolute difference per pixel (0..255), after
    taking out any change of overall brightness (lights flickering at the camera's frame rate)."""
    n = len(a)
    shift = (sum(a) - sum(b)) / n
    return sum(abs(x - y - shift) for x, y in zip(a, b)) / n


class SwingDetector:
    """Finds swings in a stream of motion energies.

    A burst starts when the energy (above a slowly adapting floor) reaches `threshold` and ends
    after `quiet_s` below half of it. It is a swing when it lasted between `min_s` and `max_s`
    and its peak reached 1.5 x threshold; the peak is taken as the moment of impact. Someone
    walking about makes a long burst (not a swing); a waggle a weak one (not a swing either).
    """

    def __init__(self, on_swing, threshold=4.0, min_s=0.2, max_s=4.0, quiet_s=0.35, cooldown_s=1.0):
        self.on_swing = on_swing
        self.threshold = threshold
        self.min_s, self.max_s, self.quiet_s, self.cooldown_s = min_s, max_s, quiet_s, cooldown_s
        self.floor = None
        self.burst = None           # [start, last_above, peak_energy, peak_t]
        self.cooldown_until = 0.0
        self.history = collections.deque(maxlen=4000)      # (t, energy above the floor)
        self.history_lock = threading.Lock()                 # read by the page and the clip writer

    def feed(self, t, energy):
        if self.floor is None:
            self.floor = energy
        level = max(0.0, energy - self.floor)
        with self.history_lock:
            self.history.append((t, level))
        if self.burst is None:
            # the floor follows the room's own noise, only while nothing is moving
            self.floor += 0.005 * (energy - self.floor) if level < self.threshold / 2 else 0.0
            if level >= self.threshold and t >= self.cooldown_until:
                self.burst = [t, t, level, t]
            return
        b = self.burst
        if level >= self.threshold / 2:
            b[1] = t
        if level > b[2]:
            b[2], b[3] = level, t
        if t - b[1] >= self.quiet_s:
            self.burst = None
            length = b[1] - b[0]
            if self.min_s <= length <= self.max_s and b[2] >= 1.5 * self.threshold:
                self.cooldown_until = t + self.cooldown_s
                self.on_swing(b[3], b[2])

    def samples(self):
        with self.history_lock:
            return list(self.history)

    def level(self, since):
        """The highest level since `since`: what the setup meter shows."""
        return max((e for t, e in self.samples() if t >= since), default=0.0)

    def peak_between(self, t0, t1):
        """(t, level) of the strongest motion in [t0, t1], or None if nothing moved."""
        best = None
        for t, e in self.samples():
            if t0 <= t <= t1 and (best is None or e > best[1]):
                best = (t, e)
        return best if best and best[1] >= self.threshold / 2 else None


# ── ffmpeg: the camera ──────────────────────────────────────────────────────

def default_source():
    return {"win32": "dshow", "darwin": "avfoundation"}.get(sys.platform, "v4l2")


def list_dshow_cameras(ffmpeg="ffmpeg"):
    """The names of the DirectShow video devices (Windows)."""
    out = _ffmpeg_listing([ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"])
    names = re.findall(r'"([^"]+)"\s*\(video\)', out)
    if names:
        return names
    # older ffmpeg: a "DirectShow video devices" heading, then one quoted name per device
    names, in_video = [], False
    for line in out.splitlines():
        if "DirectShow video devices" in line:
            in_video = True
        elif "DirectShow audio devices" in line:
            in_video = False
        elif in_video and "Alternative name" not in line:
            m = re.search(r'"([^"]+)"', line)
            if m:
                names.append(m.group(1))
    return names


def list_dshow_modes(camera, ffmpeg="ffmpeg"):
    """[(codec, width, height, max_fps)] the camera offers (Windows)."""
    out = _ffmpeg_listing([ffmpeg, "-hide_banner", "-list_options", "true", "-f", "dshow",
                           "-i", "video=" + camera])
    modes = set()
    for m in re.finditer(r"(?:vcodec|pixel_format)=(\w+)\s+min s=\d+x\d+ fps=[\d.]+\s+max s=(\d+)x(\d+) fps=([\d.]+)",
                         out):
        modes.add((m.group(1), int(m.group(2)), int(m.group(3)), float(m.group(4))))
    return sorted(modes, key=lambda x: (x[0] != "mjpeg", -x[1] * x[2], -x[3]))


def pick_mode(modes, fps):
    """The largest MJPEG size that runs at `fps`; failing that, the fastest MJPEG mode.
    Returns (width, height, fps) or None."""
    mjpeg = [m for m in modes if m[0] == "mjpeg"]
    if not mjpeg:
        return None
    fast = [m for m in mjpeg if m[3] >= fps - 0.5]
    if fast:
        best = max(fast, key=lambda m: m[1] * m[2])
        return best[1], best[2], fps
    best = max(mjpeg, key=lambda m: (m[3], m[1] * m[2]))
    return best[1], best[2], best[3]


def _ffmpeg_listing(cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return (p.stderr + p.stdout).decode("utf-8", "replace")


ROTATE_FILTERS = {0: [], 90: ["transpose=1"], 180: ["hflip", "vflip"], 270: ["transpose=2"]}


def view_filters(rotate=0, mirror=False):
    """ffmpeg filters that turn the camera's picture the way it is mounted."""
    return ROTATE_FILTERS.get(int(rotate) % 360, []) + (["hflip"] if mirror else [])


def demo_graph(fps):
    """A synthetic camera for trying everything without one: a 'club' (a bar) that swings back
    slowly, comes down fast and follows through, every 12 seconds, over a still backdrop."""
    # phase p in seconds within each 12 s cycle; the swing is p = 3..5
    p = "mod(t,12)"
    # backswing eases out to a stop at the top; the downswing speeds up into impact (p = 4.15)
    x = (f"if(between({p},3,3.9),300+260*(1-pow(1-({p}-3)/0.9,2)),"
         f"if(between({p},3.9,4.15),560-480*pow(({p}-3.9)/0.25,2),"
         f"if(between({p},4.15,4.7),80+160*(1-pow(1-({p}-4.15)/0.55,2)),"   # follow-through
         f"if(between({p},4.7,6),240+({p}-4.7)/1.3*60,300))))")              # back to address
    return (f"color=c=0x1d4a37:s=640x480:r={fps},"
            "drawbox=x=0:y=380:w=640:h=100:color=0x2f6b4c:t=fill,"
            "drawbox=x=300:y=120:w=40:h=200:color=0xe8d8c0:t=fill[bg];"
            f"color=c=white:s=44x230:r={fps}[club];"
            f"[bg][club]overlay=x='{x}':y=180:eval=frame:shortest=1")


class StreamClock:
    """When each frame of a steady stream was taken, from when it reached us.

    Frames reach this program late, and in bursts when it is busy (the pipe fills while Python
    is elsewhere), so their arrival times jitter by tens of milliseconds: too much to time a
    0.25 s downswing. The stream itself is steady, so frame n was taken at base + n / fps, where
    base is the earliest any frame could have been taken: the smallest arrival - n / fps seen.
    `fps` None: the rate is measured over the last few seconds (a camera slows down in dim
    light), starting from `hint`. A long stall (dropped frames) starts the count again."""

    def __init__(self, fps=None, window=6.0, hint=None):
        self.fps = float(fps or hint or 0) or None
        self.measure = fps is None
        self.window = window
        self.n = 0
        self.base = None
        self.arrivals = collections.deque()

    def stamp(self, arrival):
        if self.measure:
            self.arrivals.append((arrival, self.n))
            while self.arrivals[0][0] < arrival - self.window:
                self.arrivals.popleft()
            t0, n0 = self.arrivals[0]
            span = arrival - t0
            if (self.fps is None and span >= 2.0) or span >= self.window - 0.5:
                rate = (self.n - n0) / span
                if rate > 0 and (not self.fps or abs(rate - self.fps) / self.fps > 0.02):
                    self._rebase(arrival, rate)
            if self.fps is None:
                self.n += 1
                return arrival          # not enough to go on yet
        ideal = self.n / self.fps
        offset = arrival - ideal
        if self.base is None or offset < self.base or offset - self.base > 0.3:
            self.base = offset
        else:
            self.base += 0.003 / self.fps       # lets a camera clock a little fast catch up
        self.n += 1
        return self.base + ideal

    def _rebase(self, arrival, rate):
        """A new rate: count from here."""
        self.fps, self.n, self.base = rate, 0, None
        self.arrivals.clear()
        self.arrivals.append((arrival, 0))


class Camera(threading.Thread):
    """Runs ffmpeg on the camera and feeds `on_frame(t, jpeg)` and `on_motion(t, grey)`.
    Restarts ffmpeg when it stops (camera unplugged, busy) and says why in `self.error`."""

    def __init__(self, settings, on_frame, on_motion):
        super().__init__(daemon=True, name="swingcam-camera")
        self.s = settings
        self.on_frame, self.on_motion = on_frame, on_motion
        self.state, self.error = "starting", ""
        self.camera_name, self.mode = settings.get("camera", ""), None
        self.proc = None
        self.stopping = False
        self.started = 0.0
        self.quick = False           # restarted on purpose (a new swing zone): no waiting

    # the input half of the ffmpeg command
    def input_args(self):
        s = self.s
        source = s.get("source") or default_source()
        fps = float(s.get("framerate", 120))
        size = s.get("video_size", "")
        if source == "demo":
            return ["-re", "-f", "lavfi", "-i", demo_graph(int(fps))], False
        if source == "dshow":
            if not self.camera_name:
                names = list_dshow_cameras(s["ffmpeg"])
                if not names:
                    raise RuntimeError("no camera found (is it plugged in?)")
                self.camera_name = names[0]
                log("using camera %r (set [swingcam] camera to choose another)" % self.camera_name)
            if not size:
                mode = pick_mode(list_dshow_modes(self.camera_name, s["ffmpeg"]), fps)
                if mode:
                    size, fps = "%dx%d" % mode[:2], mode[2]
                    log("camera mode %s at %g fps" % (size, fps))
            args = ["-f", "dshow", "-rtbufsize", "512M", "-vcodec", "mjpeg"]
            args += ["-video_size", size] if size else []
            return args + ["-framerate", "%g" % fps, "-i", "video=" + self.camera_name], True
        if source == "v4l2":
            args = ["-f", "v4l2", "-input_format", "mjpeg", "-framerate", "%g" % fps]
            args += ["-video_size", size] if size else []
            return args + ["-i", self.camera_name or "/dev/video0"], True
        if source == "avfoundation":
            args = ["-f", "avfoundation", "-framerate", "%g" % fps]
            args += ["-video_size", size] if size else []
            return args + ["-i", self.camera_name or "0"], False
        if source == "file":     # a recorded .mjpeg, for testing: played at its own speed
            return ["-re", "-f", "mjpeg", "-framerate", "%g" % fps, "-i", self.camera_name], True
        raise RuntimeError("unknown [swingcam] source %r" % source)

    def command(self, motion_port):
        inp, is_mjpeg = self.input_args()
        # The full frames are passed through untouched when the camera sends MJPEG; the
        # detector's copy is decoded at 1/4 size (-lowres 2), which costs next to nothing.
        pre = ["-lowres", "2"] if is_mjpeg else []
        frames = ["-c:v", "copy"] if is_mjpeg else ["-c:v", "mjpeg", "-q:v", "3", "-pix_fmt", "yuvj420p"]
        motion_fps = self.s.get("motion_fps", 60)
        vf = motion_filters(self.s.get("rotate", 0), self.s.get("mirror", False), self.s.get("motion_zone"))
        vf += ["fps=%s" % motion_fps, "scale=%d:%d" % (MOTION_W, MOTION_H), "format=gray"]
        return ([self.s["ffmpeg"], "-hide_banner", "-loglevel", "error", "-nostdin"] + pre + inp +
                ["-map", "0:v"] + frames + ["-f", "mjpeg", "pipe:1",
                 "-map", "0:v", "-vf", ",".join(vf),
                 "-f", "rawvideo", "tcp://127.0.0.1:%d" % motion_port])

    def run(self):
        # No camera plugged in is a normal state (the rest of the sim runs without it): it is
        # looked for again every few seconds, and said once, not on every try.
        said = None
        while not self.stopping:
            started = time.time()
            try:
                self._run_once()
            except Exception as e:      # noqa: BLE001 -- keep trying; the status page says why
                self.error = str(e)
            if self.stopping:
                break
            self.state = "error"
            ran = time.time() - started > 10
            if ran or self.error != said:
                log("camera stopped: %s (trying again every few seconds)" % (self.error or "ffmpeg exited"))
                said = self.error
            if ran:
                said = None
            if self.quick:
                self.quick, said = False, self.error
                time.sleep(0.3)
                continue
            time.sleep(3 if ran else 10)

    def _run_once(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(20)
        cmd = self.command(listener.getsockname()[1])
        self.state, self.error = "starting", ""
        self.started = time.time()            # the page reconnects its live picture when this changes
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         stdin=subprocess.DEVNULL, bufsize=0)
        except OSError as e:
            listener.close()
            raise RuntimeError("cannot run ffmpeg (%s): install it and put it on PATH, "
                               "or set [swingcam] ffmpeg" % e) from e
        errors = collections.deque(maxlen=20)
        threading.Thread(target=lambda: [errors.append(l.decode("utf-8", "replace").strip())
                                         for l in self.proc.stderr], daemon=True).start()
        threading.Thread(target=self._read_motion, args=(listener,), daemon=True).start()
        splitter = JpegSplitter()
        frame_clock = StreamClock(hint=self.s.get("framerate"))     # the camera's own rate, measured
        out = self.proc.stdout
        while True:
            chunk = out.read(65536)
            if not chunk:
                break
            frames = splitter.feed(chunk)
            if frames:
                self.state = "running"
                now = time.time()
                for f in frames:
                    self.on_frame(frame_clock.stamp(now), f)
        self.proc.wait()
        # "[dshow @ 0x5581...] Could not find video device": the address differs on each try
        lines = [re.sub(r"\[[^\]]* @ 0x[0-9a-f]+\]\s*", "", e) for e in errors if e]
        self.error = " / ".join(dict.fromkeys(lines))[-400:] or "ffmpeg exited (%s)" % self.proc.returncode

    def _read_motion(self, listener):
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        finally:
            listener.close()
        size = MOTION_W * MOTION_H
        buf = bytearray()
        clock = StreamClock(self.s.get("motion_fps", 60))    # ffmpeg's fps filter: exactly this
        with conn:
            while True:
                data = conn.recv(65536)
                if not data:
                    return
                buf += data
                while len(buf) >= size:
                    frame = bytes(buf[:size])
                    del buf[:size]
                    self.on_motion(clock.stamp(time.time()), frame)

    def restart(self):
        """Start ffmpeg again at once, with the settings as they are now."""
        if self.proc and self.proc.poll() is None:
            self.quick = True
            self.proc.kill()

    def stop(self):
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


# ── bay-api's shots ─────────────────────────────────────────────────────────

class ShotFeed(threading.Thread):
    """Listens to bay-api's /v1/events and calls on_shot(shot) for each `shot.recorded`, with
    the shot's detail from /v1/shots/{id}. Reconnects, and resumes, when bay-api restarts."""

    def __init__(self, host, port, on_shot, token=""):
        super().__init__(daemon=True, name="swingcam-shots")
        self.host, self.port, self.on_shot, self.token = host, port, on_shot, token
        self.state = "connecting"
        self.last_id = None

    def headers(self):
        h = {"Accept": "text/event-stream"}
        if self.token:
            h["Authorization"] = "Bearer " + self.token
        return h

    def run(self):
        while True:
            try:
                self._listen()
            except Exception as e:      # noqa: BLE001
                if self.state != "waiting":
                    log("bay-api events: %s (retrying)" % e)
                self.state = "waiting"
            time.sleep(5)

    def _listen(self):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=45)
        path = "/v1/events" + ("?since=%s" % self.last_id if self.last_id else "")
        conn.request("GET", path, headers=self.headers())
        resp = conn.getresponse()
        if resp.status != 200:
            raise RuntimeError("HTTP %s" % resp.status)
        self.state = "connected"
        event, data = None, []
        while True:
            line = resp.fp.readline()
            if not line:
                raise RuntimeError("stream closed")
            line = line.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if data and event == "shot.recorded":
                    self._shot(json.loads("\n".join(data)))
                event, data = None, []
            elif line.startswith("id:"):
                self.last_id = line[3:].strip()
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip())

    def _shot(self, ev):
        d = ev.get("data") or {}
        shot = {"id": d.get("shot_id"), "player": d.get("player"), "hole": d.get("hole"),
                "fired_at": d.get("fired_at") or ev.get("at")}
        try:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
            conn.request("GET", "/v1/shots/%s" % shot["id"], headers={k: v for k, v in self.headers().items()
                                                                     if k == "Authorization"})
            r = conn.getresponse()
            if r.status == 200:
                shot.update(shot_summary(json.loads(r.read())))
        except Exception as e:      # noqa: BLE001 -- the clip still gets the bare shot
            log("shot detail: %s" % e)
        self.on_shot(shot)


class RangeFeed(threading.Thread):
    """GSPro's driving range sends no shot event, so bay-api never hears of range shots. The
    scoreboard reads them (from bay-capture's copies of GSPro's round file) and serves them at
    /range/shots, each with seen_at: when it first saw it, a second or two after impact. While the
    scoreboard is in Range mode this asks every second and calls on_shot for each new one."""

    def __init__(self, port, on_shot, lag=2.0, every=1.0, host="127.0.0.1"):
        super().__init__(daemon=True, name="swingcam-range")
        self.host, self.port, self.on_shot, self.lag, self.every = host, port, on_shot, lag, every
        self.state = "connecting"
        self.seen = None            # shot ids already there; None until the first answer

    def poll(self):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=4)
        conn.request("GET", "/range/shots")
        r = conn.getresponse()
        body = r.read()
        if r.status != 200:
            raise RuntimeError("/range/shots answered %s" % r.status)
        return json.loads(body)

    def step(self, data):
        """One answer: the new shots go to on_shot. Returns how many."""
        shots = [s for s in (data.get("shots") or []) if isinstance(s, dict) and s.get("id")]
        if self.seen is None:               # those there already were hit before we listened
            self.seen = {s["id"] for s in shots}
            return 0
        n = 0
        for s in shots:
            if s["id"] in self.seen:
                continue
            self.seen.add(s["id"])
            if s.get("mouse") or not isinstance(s.get("seen_at"), (int, float)):
                continue
            if data.get("mode") != "range":
                continue
            self.on_shot(range_shot(s, self.lag))
            n += 1
        return n

    def run(self):
        while True:
            try:
                self.step(self.poll())
                self.state = "connected"
            except Exception:       # noqa: BLE001 -- the scoreboard restarting, or not running
                self.state = "waiting for the scoreboard"
            time.sleep(self.every)


LAUNCH_RE = re.compile(r"LaunchExt Vars:\s*sp\s*([-\d.]+),\s*el\s*([-\d.]+),\s*az\s*([-\d.]+),"
                       r"\s*ts\s*([-\d.]+)")


def parse_iso(t):
    """bay-capture's created_at (ISO 8601, UTC) as epoch seconds; None if it is not one."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class ShotFiredFeed(threading.Thread):
    """The moment of each shot, from GSPro's own log: bay-capture copies Player.log's lines into
    its database (raw_events_beta) within a fraction of a second, and GSPro writes
    "Shot Fired!" (then "LaunchExt Vars: sp <ball mph>, el, az, ts ...") as the ball launches.
    That is seconds before bay-api or the range hear of the shot (they wait for the ball to stop),
    so the swing is named, and replayed, at once; the later shot adds its club and carry."""

    def __init__(self, db_path, on_shot, lag=0.5, every=0.25, stale=10.0):
        super().__init__(daemon=True, name="swingcam-fired")
        self.db_path, self.on_shot, self.lag, self.every, self.stale = Path(db_path), on_shot, lag, every, stale
        self.state = "connecting"
        self.last_id = None

    def rows(self):
        con = sqlite3.connect("file:%s?mode=ro" % self.db_path.as_posix(), uri=True, timeout=1)
        try:
            if self.last_id is None:        # what was logged before we listened is not news
                self.last_id = con.execute("SELECT COALESCE(MAX(id), 0) FROM raw_events_beta").fetchone()[0]
                return []
            return con.execute("SELECT id, line, created_at FROM raw_events_beta WHERE id > ? ORDER BY id "
                               "LIMIT 500", (self.last_id,)).fetchall()
        finally:
            con.close()

    def step(self, rows, now=None):
        """New log rows: a shot for each "Shot Fired!" (with the LaunchExt numbers after it).
        Lines read in a catch-up (an old log re-read) carry the catch-up's time: skipped."""
        now = time.time() if now is None else now
        sent = 0
        pending = None
        for rid, line, created in rows:
            self.last_id = max(self.last_id or 0, rid)
            line = line or ""
            if "Shot Fired!" in line:
                if pending:
                    sent += self._send(pending, now)
                pending = {"row": rid, "at": parse_iso(created)}
                continue
            m = LAUNCH_RE.search(line)
            if m and pending and "ball_speed_mph" not in pending:
                sp, el, az, ts = (float(x) for x in m.groups())
                pending.update(ball_speed_mph=round(sp, 1), vla_deg=el, hla_deg=az, spin_rpm=round(ts))
                sent += self._send(pending, now)
                pending = None
        if pending:
            sent += self._send(pending, now)
        return sent

    def _send(self, p, now):
        if p["at"] is None or abs(now - p["at"]) > self.stale:
            return 0
        shot = {k: v for k, v in p.items() if k not in ("row", "at")}
        shot.update(id="fired-%d" % p["row"], fired_at=p["at"] - self.lag, fired_log=True)
        self.on_shot(shot)
        return 1

    def run(self):
        while True:
            try:
                rows = self.rows()
                if rows:
                    self.step(rows)
                self.state = "connected"
            except Exception:       # noqa: BLE001 -- bay-capture not there, or the file busy
                self.state = "waiting for bay-capture's database"
            time.sleep(self.every)


def merged_shot(first, later):
    """GSPro's log's shot (its id, its time) with what the later report knows added."""
    out = dict(first)
    out.update({k: v for k, v in later.items() if v is not None and k not in ("id", "fired_at", "range")})
    out["merged"] = later.get("id")
    return out


def range_shot(s, lag=2.0):
    """A /range/shots shot as a clip keeps it."""
    return {k: v for k, v in {
        "id": "range-%s" % s["id"], "range": True, "player_name": "Range",
        "fired_at": s["seen_at"] - lag, "club": s.get("club"), "club_speed_mph": s.get("club_mph"),
        "club_path_deg": s.get("path_deg"), "ball_speed_mph": s.get("ball_mph"),
        "vla_deg": s.get("launch_deg"), "hla_deg": s.get("dir_deg"), "spin_rpm": s.get("spin_rpm"),
        "carry_yd": s.get("carry_yd"),
    }.items() if v is not None}


def shot_summary(s):
    """What a clip keeps of a /v1/shots/{id} answer."""
    club, launch, result = s.get("club") or {}, s.get("launch") or {}, s.get("result") or {}
    return {k: v for k, v in {
        "id": s.get("id"), "round_id": s.get("round_id"), "player": s.get("player"),
        "player_name": s.get("player_name"), "hole": s.get("hole"), "shot_in_hole": s.get("shot_in_hole"),
        "fired_at": s.get("fired_at"), "club": club.get("name"), "club_speed_mph": club.get("speed_mph"),
        "club_path_deg": club.get("path_deg"), "ball_speed_mph": launch.get("ball_speed_mph"),
        "vla_deg": launch.get("vla_deg"), "hla_deg": launch.get("hla_deg"),
        "spin_rpm": launch.get("total_spin_rpm"), "carry_yd": result.get("carry_yd"),
        "surface": result.get("first_bounce_surface"), "putt": result.get("putt"),
    }.items() if v is not None}


# ── swing analysis ──────────────────────────────────────────────────────────

def _smoothed(samples, half=0.03):
    """Each (t, level) averaged with its neighbours within `half` seconds."""
    out, lo, hi, total = [], 0, 0, 0.0
    for t, _ in samples:
        while hi < len(samples) and samples[hi][0] <= t + half:
            total += samples[hi][1]
            hi += 1
        while samples[lo][0] < t - half:
            total -= samples[lo][1]
            lo += 1
        out.append((t, total / (hi - lo)))
    return out


def analyse_swing(samples, impact, t0, t1, threshold, hz=60):
    """The swing's phases from the motion in front of the camera, as seconds into the clip.

    samples: (time, motion level) pairs; impact: the moment of impact; t0..t1: the clip.
      address  the club starts back: the last still moment before the backswing
      top      the top of the backswing: the stillest moment shortly before impact, where the
               club turns round
      impact   the peak of the motion (the swing detector's own estimate)
      finish   the body comes to rest after the follow-through
    Tempo is backswing time : downswing time (tour players are near 3 : 1), given only when both
    look like a real swing's. `motion` is the curve itself at `hz`, for the page to draw.
    Returns None when there is no motion to read (the clip was cut for a shot with no camera
    motion recorded)."""
    pts = [(t, e) for t, e in samples if t0 - 0.2 <= t <= t1 + 0.2]
    if len(pts) < 10:
        return None
    sm = _smoothed(pts)
    quiet = max(0.15 * threshold, 0.3)
    window = [p for p in sm if impact - 0.7 <= p[0] <= impact - 0.12]
    top = min(window, key=lambda p: (p[1], -p[0]))[0] if window else None
    address = None
    if top is not None:
        # back from the fastest part of the backswing to the stillness before it: the club is
        # slow both at address and near the top, so start from between them
        back = [p for p in sm if top - 2.5 <= p[0] <= top - 0.1]
        if back:
            fastest = max(back, key=lambda p: p[1])[0]
            address = next((t for t, e in reversed(sm) if t < fastest and e < quiet), None)
    after = [p for p in sm if impact + 0.05 <= p[0] <= impact + 1.2]
    through = max(after, key=lambda p: p[1])[0] if after else impact
    finish = next((t for t, e in sm if t > max(through, impact + 0.2) and e < quiet), None)

    def at(t):
        return None if t is None else round(min(max(t - t0, 0.0), t1 - t0), 3)

    tempo = None
    if address is not None and top is not None:
        back, down = top - address, impact - top
        if 0.35 <= back <= 2.5 and 0.12 <= down <= 0.7:
            tempo = {"backswing_s": round(back, 3), "downswing_s": round(down, 3),
                     "ratio": round(back / down, 1)}
    curve, i = [], 0
    for k in range(int((t1 - t0) * hz) + 1):
        t = t0 + k / hz
        while i + 1 < len(sm) and sm[i + 1][0] <= t:
            i += 1
        curve.append(round(sm[i][1], 1) if sm[i][0] <= t + 0.05 else 0.0)
    return {"positions": {"address": at(address), "top": at(top), "impact": at(impact), "finish": at(finish)},
            "tempo": tempo, "motion": curve, "motion_hz": hz}


def clean_details(d):
    """A page's changes to a clip's own details: favorite (a star) and a short note."""
    if not isinstance(d, dict):
        return None
    out = {}
    if "favorite" in d:
        if not isinstance(d["favorite"], bool):
            return None
        out["favorite"] = d["favorite"]
    if "note" in d:
        if not isinstance(d["note"], str) or len(d["note"]) > 500:
            return None
        out["note"] = d["note"].strip()
    return out or None


VIEW_DEFAULTS = {"mode": "replay", "delay_seconds": 3, "speed": 0.25, "skeleton": False, "grid": False,
                 "drawings": True, "tempo": True, "ghost": False, "ghost_opacity": 0.5,
                 # hits_only: replay only swings that hit a ball (a GSPro shot, round or range) and
                 # clips saved by hand; loop: keep replaying, or play once and stop
                 "hits_only": True, "loop": False}
VIEW_CHOICES = {"mode": ("replay", "delay", "live"), "delay_seconds": (2, 3, 5, 8),
                "speed": (0.125, 0.25, 0.5, 1)}


def clean_view(d):
    """Changes to what the TV shows (from the iPad's Camera tab), checked; None if not valid."""
    if not isinstance(d, dict) or not d:
        return None
    out = {}
    for k, v in d.items():
        if k not in VIEW_DEFAULTS:
            return None
        if k in VIEW_CHOICES:
            if v not in VIEW_CHOICES[k] or isinstance(v, bool):
                return None
        elif k == "ghost_opacity":
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0.1 <= v <= 0.9:
                return None
        elif not isinstance(v, bool):
            return None
        out[k] = v
    return out


def write_stills(ffmpeg, frames, folder, indices, filters, height=360):
    """key-<name>.jpg: the frame at each key position, small, for the page's strip."""
    vf = ",".join(list(filters) + ["scale=-2:%d" % height])
    for name, i in indices.items():
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "mjpeg",
                        "-i", "pipe:0", "-frames:v", "1", "-q:v", "4", "-vf", vf,
                        str(folder / ("key-%s.jpg" % name))], input=frames[i][1], capture_output=True)


SHAPES = {"line": 2, "circle": 2, "angle": 3}


def clean_drawings(shapes):
    """The drawings a page sent for a clip, checked: lines, circles and angles, their points as
    fractions of the picture (0..1). None if they are not that."""
    if not isinstance(shapes, list) or len(shapes) > 50:
        return None
    out = []
    for sh in shapes:
        if not isinstance(sh, dict) or sh.get("type") not in SHAPES:
            return None
        pts = sh.get("points")
        if not isinstance(pts, list) or len(pts) != SHAPES[sh["type"]]:
            return None
        clean = []
        for p in pts:
            if not (isinstance(p, list) and len(p) == 2 and
                    all(isinstance(v, (int, float)) and -0.5 <= v <= 1.5 for v in p)):
                return None
            clean.append([round(float(p[0]), 4), round(float(p[1]), 4)])
        color = sh.get("color", "#f5c95c")
        if not (isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color)):
            return None
        out.append({"type": sh["type"], "points": clean, "color": color})
    return out


# ── the skeleton view's pose model ──────────────────────────────────────────
# The skeleton is drawn by the page, in the browser, with Google's MediaPipe pose landmarker
# (Apache 2.0). Its code and model are too big for the repository, so they are fetched once
# into local/pose and served from here.

POSE_VERSION = "1.4.0"
POSE_PACKAGE = "https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-%s.tgz" % POSE_VERSION
POSE_MODEL = ("https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_full/"
              "float16/latest/pose_landmarker_full.task")
POSE_FILES = {   # served name: name inside the npm package (None: the model)
    "vision_bundle.mjs": "package/vision_bundle.mjs",
    "vision_wasm_internal.js": "package/wasm/vision_wasm_internal.js",
    "vision_wasm_internal.wasm": "package/wasm/vision_wasm_internal.wasm",
    "LICENSE": "package/LICENSE",
    "pose_landmarker_full.task": None,
}


def pose_ready(folder):
    return all((Path(folder) / n).is_file() for n in POSE_FILES)


def fetch_pose(folder):
    """Download the pose landmarker into `folder` (about 25 MB, once). True when it is there."""
    import io
    import tarfile
    import urllib.request
    folder = Path(folder)
    if pose_ready(folder):
        return True
    folder.mkdir(parents=True, exist_ok=True)
    log("fetching the skeleton view's pose model (once, about 25 MB)…")
    with urllib.request.urlopen(POSE_PACKAGE, timeout=120) as r:
        package = tarfile.open(fileobj=io.BytesIO(r.read()), mode="r:gz")
    for name, member in POSE_FILES.items():
        if member:
            data = package.extractfile(member).read()
            (folder / (name + ".part")).write_bytes(data)
            os.replace(folder / (name + ".part"), folder / name)
    with urllib.request.urlopen(POSE_MODEL, timeout=120) as r:
        (folder / "model.part").write_bytes(r.read())
    os.replace(folder / "model.part", folder / "pose_landmarker_full.task")
    log("pose model ready")
    return True


# ── clips ───────────────────────────────────────────────────────────────────

class ClipStore:
    """The saved clips: one folder each (clip.mp4, poster.jpg, meta.json), newest kept."""

    def __init__(self, folder, keep=200):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.keep = keep
        self.lock = threading.RLock()
        self.clips = {}
        for meta in sorted(self.folder.glob("*/meta.json")):
            try:
                m = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if m.get("status") == "encoding":       # cut short by a restart
                m["status"] = "failed"
            self.clips[m["id"]] = m
        self.version = 0

    def new_id(self, t):
        base = time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + "-%03d" % int((t % 1) * 1000)
        cid, n = base, 1
        with self.lock:
            while cid in self.clips:
                n += 1
                cid = "%s-%d" % (base, n)
            self.clips[cid] = {"id": cid}
        return cid

    def path(self, cid, name=""):
        if not re.fullmatch(r"[0-9A-Za-z-]+", cid or ""):
            return None
        return self.folder / cid / name

    def save(self, meta):
        with self.lock:
            self.clips[meta["id"]] = meta
            self.version += 1
            d = self.folder / meta["id"]
            d.mkdir(exist_ok=True)
            tmp = d / "meta.json.tmp"
            tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
            os.replace(tmp, d / "meta.json")

    def update(self, cid, **changes):
        with self.lock:
            meta = dict(self.clips.get(cid) or {})
            if not meta.get("created_at"):
                return None
            meta.update(changes)
            self.save(meta)
            return meta

    def set_reference(self, cid):
        """The swing to compare others with: one at a time, never pruned. None clears it."""
        with self.lock:
            if cid is not None and not (self.clips.get(cid) or {}).get("created_at"):
                return False
            for m in list(self.clips.values()):
                if m.get("reference") and m["id"] != cid:
                    self.update(m["id"], reference=False)
            if cid is not None:
                self.update(cid, reference=True)
            return True

    def reference(self):
        with self.lock:
            return next((m["id"] for m in self.clips.values() if m.get("reference")), None)

    def get(self, cid):
        with self.lock:
            m = self.clips.get(cid)
            return dict(m) if m and m.get("created_at") else None

    def recent(self, limit=50):
        with self.lock:
            clips = [dict(m) for m in self.clips.values() if m.get("created_at")]
        clips.sort(key=lambda m: m["created_at"], reverse=True)
        return clips[:limit]

    def prune(self, hits_only=False):
        """The newest `keep` clips stay. Kept for good: the reference, favorites (☆) and clips saved
        by hand (the button). hits_only: only clips with a shot count (swings no shot claimed go
        on their own, a minute later), so practice swings never push a hit out."""
        with self.lock:
            old = sorted((m for m in self.clips.values() if m.get("created_at") and not m.get("reference")
                          and not m.get("favorite") and m.get("trigger") != "manual"
                          and (m.get("shot") or not hits_only)),
                         key=lambda m: m["created_at"], reverse=True)[self.keep:]
            for m in old:
                del self.clips[m["id"]]
                self.version += 1
        for m in old:
            shutil.rmtree(self.folder / m["id"], ignore_errors=True)


def encode_clip(ffmpeg, frames, fps, folder, impact_index, filters, encode_args, max_height=0):
    """Write clip.mp4 (H.264, every frame, tagged at the camera's real frame rate so a player
    slows it down with its playback speed) and poster.jpg (the impact frame)."""
    vf = list(filters)
    if max_height:
        vf.append("scale=-2:'min(%d,ih)'" % int(max_height))
    data = b"".join(f for _, f in frames)
    base = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    poster = subprocess.run(base + ["-f", "mjpeg", "-i", "pipe:0", "-frames:v", "1", "-q:v", "3"] +
                            (["-vf", ",".join(vf)] if vf else []) + [str(folder / "poster.jpg")],
                            input=frames[impact_index][1], capture_output=True)
    if poster.returncode:
        raise RuntimeError("poster: " + poster.stderr.decode("utf-8", "replace")[-300:])
    tmp = folder / "clip.tmp.mp4"
    p = subprocess.run(base + ["-f", "mjpeg", "-framerate", "%d" % round(fps), "-i", "pipe:0"] +
                       (["-vf", ",".join(vf)] if vf else []) + list(encode_args) +
                       ["-pix_fmt", "yuv420p", "-g", "15", "-movflags", "+faststart", "-an", str(tmp)],
                       input=data, capture_output=True)
    if p.returncode:
        raise RuntimeError(p.stderr.decode("utf-8", "replace")[-300:])
    os.replace(tmp, folder / "clip.mp4")


# ── the swing camera ────────────────────────────────────────────────────────

DEFAULTS = {
    "ffmpeg": "ffmpeg", "source": "", "camera": "", "video_size": "", "framerate": 120,
    "rotate": 0, "mirror": False, "buffer_seconds": 20, "pre_seconds": 2.0, "post_seconds": 1.5,
    "trigger": "both", "motion_threshold": 4.0, "motion_fps": 120, "keep_practice": True,
    "keep_clips": 5, "clips_dir": "local/swingcam", "max_height": 0,
    "encode": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22"],
    "shot_lag_seconds": 0.5, "match_before": 6.0, "match_after": 2.0, "motion_zone": [],
    "motion_gap": 1, "swing_cooldown": 3.0, "range_lag_seconds": 2.0,
    "gspro_log_db": "", "fired_lag_seconds": 0.5, "fired_match": 1.5,
}


def clean_zone(z):
    """The swing zone: [x, y, w, h] as fractions of the picture (as shown, turned the way the
    camera is mounted), or [] for the whole picture. ValueError if it is not one."""
    if z is None or z == []:
        return []
    if (not isinstance(z, (list, tuple)) or len(z) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in z)):
        raise ValueError("zone: [x, y, w, h] as fractions, or []")
    x, y, w, h = (float(v) for v in z)
    if not (0 <= x < 1 and 0 <= y < 1 and 0.05 <= w <= 1 and 0.05 <= h <= 1
            and x + w <= 1.001 and y + h <= 1.001):
        raise ValueError("zone: inside the picture, at least 5% each way")
    return [round(x, 3), round(y, 3), round(min(w, 1 - x), 3), round(min(h, 1 - y), 3)]


def clean_detector(d):
    """Changes to the swing detector from the page: the zone and the threshold. None if not valid."""
    if not isinstance(d, dict) or not d or set(d) - {"zone", "threshold", "gap"}:
        return None
    out = {}
    try:
        if "zone" in d:
            out["zone"] = clean_zone(d["zone"])
    except ValueError:
        return None
    if "threshold" in d:
        t = d["threshold"]
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0.5 <= t <= 100:
            return None
        out["threshold"] = round(float(t), 2)
    if "gap" in d:
        g = d["gap"]
        if isinstance(g, bool) or not isinstance(g, int) or not 1 <= g <= 12:
            return None
        out["gap"] = g
    return out


def motion_filters(rotate=0, mirror=False, zone=None):
    """The detector's copy: turned like the picture, then cut to the swing zone, if there is one."""
    vf = view_filters(rotate, mirror)
    if zone:
        x, y, w, h = zone
        vf = vf + ["crop=trunc(iw*%g/2)*2:trunc(ih*%g/2)*2:trunc(iw*%g):trunc(ih*%g)" % (w, h, x, y)]
    return vf


class SwingCam:
    """The buffer, the detector, the shot matching and the clips, together.

    trigger: "both"   a clip at each swing the camera sees, named by GSPro's shot when one comes;
                      a shot the camera missed is cut from the buffer at its fired_at
             "motion" a clip at each swing the camera sees; GSPro's shots only name them
             "shots"  a clip for each GSPro shot only (practice swings are never saved)
    """

    def __init__(self, settings, encoder=encode_clip):
        self.s = dict(DEFAULTS, **settings)
        self.trigger = self.s["trigger"]
        self.ring = RingBuffer(float(self.s["buffer_seconds"]))
        self.detector = SwingDetector(self._swing, threshold=float(self.s["motion_threshold"]),
                                      cooldown_s=float(self.s["swing_cooldown"]))
        self.store = ClipStore(self.s["clips_dir"], int(self.s["keep_clips"]))
        self.encoder = encoder
        self.camera = None
        self.feed = None
        self.range_feed = None
        self.fired_feed = None
        # motion_gap: compare each frame with the one this many frames before. At 120 fps one
        # frame apart a golfer who fills little of the zone moves too little to stand out from
        # the sensor's noise; a few frames apart the swing grows and the noise does not.
        self.gap = max(1, min(12, int(self.s.get("motion_gap", 1))))
        self.greys = collections.deque(maxlen=self.gap + 1)
        self.recent_energy = collections.deque(maxlen=3)
        self.lock = threading.Lock()
        self.jobs = []                          # clips waiting for their post-impact frames
        self.work = threading.Condition(self.lock)
        self.started_at = time.time()
        self.swings_seen = 0
        self.view_file = Path(self.s["clips_dir"]) / "view.json"
        self.view = dict(VIEW_DEFAULTS)
        try:
            self.view.update(clean_view(json.loads(self.view_file.read_text(encoding="utf-8"))) or {})
        except (OSError, ValueError):
            pass
        # the swing zone and threshold set from the page (Live view) win over config.toml's
        self.detector_file = Path(self.s["clips_dir"]) / "detector.json"
        try:
            saved = clean_detector(json.loads(self.detector_file.read_text(encoding="utf-8"))) or {}
        except (OSError, ValueError):
            saved = {}
        try:
            self.s["motion_zone"] = clean_zone(saved.get("zone", self.s["motion_zone"]))
        except ValueError:
            self.s["motion_zone"] = []
        if "threshold" in saved:
            self.detector.threshold = saved["threshold"]
        if "gap" in saved:
            self.gap = saved["gap"]
            self.greys = collections.deque(maxlen=self.gap + 1)
        threading.Thread(target=self._worker, daemon=True, name="swingcam-clips").start()

    # inputs
    def on_frame(self, t, jpeg):
        self.ring.add(t, jpeg)

    def on_motion(self, t, grey):
        self.greys.append(grey)
        prev = self.greys[0] if len(self.greys) > self.gap else None
        if prev is not None and len(prev) == len(grey):
            # per 1/60 s, so the threshold means the same whatever motion_fps is
            e = motion_energy(prev, grey) * float(self.s["motion_fps"]) / 60
            # the median of the last three: one odd frame (a flash, a dropped frame) is not a swing
            self.recent_energy.append((t, e))
            if len(self.recent_energy) == 3:
                mid_t = self.recent_energy[1][0]
                self.detector.feed(mid_t, sorted(x[1] for x in self.recent_energy)[1])

    def _swing(self, impact_t, level):
        self.swings_seen += 1
        if self.trigger in ("both", "motion"):
            log("swing at %s (motion %.1f)" % (time.strftime("%H:%M:%S", time.localtime(impact_t)), level))
            if self._covered(impact_t):     # GSPro's log was quicker: that swing's clip is coming
                return
            self.cut(impact_t, "motion")

    def _covered(self, t, within=1.5):
        """A shot's clip (being written, or saved) already around moment t."""
        with self.lock:
            if any(j.get("shot") and abs(j["impact_at"] - t) <= within for j in self.jobs):
                return True
        return any(m.get("shot") and abs(m["impact_at"] - t) <= within for m in self.store.recent(10)
                   if isinstance(m.get("impact_at"), (int, float)))

    def on_shot(self, shot):
        """A GSPro shot: name the swing clip it belongs to, or cut one around its fired_at.
        Returns the clip's id, or None."""
        fired = shot.get("fired_at") or time.time()
        # the same shot told again (bay-api or the range, once the ball stopped): its club and
        # carry go to the clip GSPro's log already named, found by the ball speed
        if not shot.get("fired_log"):
            merged = self._merge_shot(shot, fired)
            if merged:
                return merged
        if shot.get("fired_log"):           # the log's time is good to a fraction of a second
            lo, hi = fired - float(self.s["fired_match"]), fired + float(self.s["fired_match"])
        elif shot.get("range"):             # the range's time is only when the ball stopped
            lo, hi = fired - float(self.s["match_before"]), fired + float(self.s["match_after"])
            if self.fired_feed and self.fired_feed.state == "connected":
                return None                 # the log would have named its swing; don't guess
        else:
            lo, hi = fired - float(self.s["match_before"]), fired + float(self.s["match_after"])
        with self.lock:             # a clip still being written takes the shot with it
            for j in sorted(self.jobs, key=lambda j: abs(j["impact_at"] - fired)):
                if j["trigger"] != "manual" and j.get("shot") is None and lo <= j["impact_at"] <= hi:
                    j["shot"] = shot
                    log("shot %s matched clip %s" % (shot.get("id"), j["id"]))
                    return j["id"]
        best = None
        for m in self.store.recent(20):
            if m.get("shot") or m.get("trigger") == "manual" or not (lo <= m["impact_at"] <= hi):
                continue
            if best is None or abs(m["impact_at"] - fired) < abs(best["impact_at"] - fired):
                best = m
        if best:
            self.store.update(best["id"], shot=shot)
            log("shot %s matched clip %s" % (shot.get("id"), best["id"]))
            return best["id"]
        if self.trigger == "motion" or (shot.get("range") and not shot.get("fired_log")):
            return None
        peak = self.detector.peak_between(fired - 1.5, fired + 0.5) if shot.get("fired_log") else \
            self.detector.peak_between(fired - 3.0, fired + 0.5)
        impact = peak[0] if peak else fired - float(self.s["shot_lag_seconds"])
        oldest = self.ring.oldest()
        if oldest is None or impact - float(self.s["pre_seconds"]) < oldest:
            log("shot %s: its swing is no longer in the buffer (raise buffer_seconds)" % shot.get("id"))
            return None
        return self.cut(impact, "shot", shot=shot)

    def _merge_shot(self, shot, fired):
        """Add a later report of a shot (club, carry...) to the clip named from GSPro's log, matched
        by ball speed (within 0.2 mph) among log-named clips up to 25 s before. Returns the id."""
        sp = shot.get("ball_speed_mph")
        if sp is None:
            return None

        def same(old):
            o = old or {}
            return (o.get("fired_log") and o.get("ball_speed_mph") is not None
                    and abs(o["ball_speed_mph"] - sp) <= 0.2 and not o.get("merged"))
        with self.lock:
            for j in self.jobs:
                if same(j.get("shot")) and fired - 25 <= j["impact_at"] <= fired + 3:
                    j["shot"] = merged_shot(j["shot"], shot)
                    return j["id"]
        for m in self.store.recent(20):
            if same(m.get("shot")) and fired - 25 <= m["impact_at"] <= fired + 3:
                self.store.update(m["id"], shot=merged_shot(m["shot"], shot))
                log("shot %s added to clip %s" % (shot.get("id"), m["id"]))
                return m["id"]
        return None

    def cut(self, impact_t, trigger, shot=None, pre=None, post=None):
        """Queue a clip from impact - pre to impact + post; it is written once those frames are in."""
        pre = float(self.s["pre_seconds"] if pre is None else pre)
        post = float(self.s["post_seconds"] if post is None else post)
        cid = self.store.new_id(impact_t)
        job = {"id": cid, "impact_at": impact_t, "t0": impact_t - pre, "t1": impact_t + post,
               "trigger": trigger, "shot": shot}
        with self.lock:
            self.jobs.append(job)
            self.work.notify()
        return cid

    def capture_now(self, seconds=None):
        """The manual button: the last few seconds, as they are."""
        span = float(seconds or float(self.s["pre_seconds"]) + float(self.s["post_seconds"]))
        return self.cut(time.time(), "manual", pre=span, post=0.0)

    def _worker(self):
        while True:
            with self.lock:
                while not any(j["t1"] <= time.time() for j in self.jobs):
                    self.work.wait(timeout=0.1)
                job = min((j for j in self.jobs if j["t1"] <= time.time()), key=lambda j: j["t1"])
            try:
                self._write(job)
            except Exception as e:      # noqa: BLE001
                log("clip %s failed: %s" % (job["id"], e))
            finally:
                with self.lock:
                    if job in self.jobs:
                        self.jobs.remove(job)
            self.store.prune(hits_only=not self.s["keep_practice"] and self.trigger != "motion")
            self._drop_practice()

    def _write(self, job):
        # the matched shot may land while this clip is being written: re-read it at the end
        frames = self.ring.between(job["t0"], job["t1"])
        meta = {"id": job["id"], "created_at": time.time(), "impact_at": job["impact_at"],
                "trigger": job["trigger"], "shot": job.get("shot"), "status": "encoding",
                "frames": len(frames)}
        if len(frames) < 10:
            meta.update(status="failed", error="no camera frames for that moment")
            self.store.save(meta)
            return
        duration = frames[-1][0] - frames[0][0]
        fps = (len(frames) - 1) / duration if duration > 0 else float(self.s["framerate"])
        # A whole number: ffmpeg turns 119.94 into a time base it then fills with copies of frames.
        fps = max(1, int(round(fps)))
        if abs(fps - float(self.s["framerate"])) / float(self.s["framerate"]) < 0.06:
            fps = int(round(float(self.s["framerate"])))     # timing wobble: the camera's own rate
        impact_index = min(range(len(frames)), key=lambda i: abs(frames[i][0] - job["impact_at"]))
        size = jpeg_size(frames[0][1]) or (0, 0)
        rot = int(self.s["rotate"]) % 180 == 90
        meta.update(fps=round(fps, 3), duration=round(len(frames) / fps, 3),
                    impact_offset=round(impact_index / fps, 3), impact_frame=impact_index,
                    width=size[1] if rot else size[0], height=size[0] if rot else size[1])
        t0, t1 = frames[0][0], frames[-1][0]
        analysis = analyse_swing(self.detector.samples(), job["impact_at"], t0, t1, self.detector.threshold)
        if analysis:
            analysis["positions"]["impact"] = meta["impact_offset"]      # the very frame the player marks
            meta["analysis"] = analysis
        self.store.save(meta)
        folder = self.store.path(job["id"])
        started = time.time()
        try:
            self.encoder(self.s["ffmpeg"], frames, fps, folder, impact_index,
                         view_filters(self.s["rotate"], self.s["mirror"]), self.s["encode"],
                         int(self.s["max_height"] or 0))
        except Exception as e:      # noqa: BLE001
            self.store.update(job["id"], status="failed", error=str(e)[-300:])
            raise
        if analysis:
            keys = {name: min(len(frames) - 1, int(round(off * fps)))
                    for name, off in analysis["positions"].items() if off is not None}
            try:
                write_stills(self.s["ffmpeg"], frames, folder, keys,
                             view_filters(self.s["rotate"], self.s["mirror"]))
            except OSError as e:
                log("key frames for %s: %s" % (job["id"], e))
        changes = {"status": "ready", "encode_seconds": round(time.time() - started, 2)}
        with self.lock:             # from here a shot finds the clip in the store instead
            self.jobs.remove(job)
            if isinstance(job.get("shot"), dict):
                changes["shot"] = job["shot"]
        self.store.update(job["id"], **changes)
        log("clip %s saved (%s, %d frames, %.1fs to encode)" % (job["id"], job["trigger"], len(frames),
                                                                  changes["encode_seconds"]))

    def _drop_practice(self):
        """With keep_practice off, a swing clip no shot claimed within a minute goes."""
        if self.s["keep_practice"] or self.trigger == "shots":
            return
        cutoff = time.time() - 60
        for m in self.store.recent(50):
            if m["trigger"] == "motion" and not m.get("shot") and m["impact_at"] < cutoff:
                with self.store.lock:
                    self.store.clips.pop(m["id"], None)
                    self.store.version += 1
                shutil.rmtree(self.store.path(m["id"]), ignore_errors=True)

    def start(self, api_host="127.0.0.1", api_port=None, api_token="", demo_shots=False,
              scoreboard_port=None, gspro_log_db=None):
        self.camera = Camera(self.s, self.on_frame, self.on_motion)
        self.camera.start()
        if demo_shots:
            self.feed = DemoShots(self)
        elif api_port:
            self.feed = ShotFeed(api_host, api_port, self.on_shot, api_token)
            self.feed.start()
        db = self.s["gspro_log_db"] or gspro_log_db
        if db and not demo_shots:
            self.fired_feed = ShotFiredFeed(db, self.on_shot, float(self.s["fired_lag_seconds"]))
            self.fired_feed.start()
        if scoreboard_port and not demo_shots:
            self.range_feed = RangeFeed(scoreboard_port, self.on_shot, float(self.s["range_lag_seconds"]))
            self.range_feed.start()

    def set_view(self, changes):
        with self.lock:
            self.view.update(changes)
            view = dict(self.view)
        tmp = self.view_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(view), encoding="utf-8")
        os.replace(tmp, self.view_file)
        return view

    def set_detector(self, changes):
        """A new swing zone (the camera's detector copy restarts, cut to it) and/or threshold."""
        with self.lock:
            if "threshold" in changes:
                self.detector.threshold = changes["threshold"]
            new_zone = "zone" in changes and changes["zone"] != self.s["motion_zone"]
            if new_zone:
                self.s["motion_zone"] = changes["zone"]
            if "gap" in changes and changes["gap"] != self.gap:
                self.gap = changes["gap"]
                self.greys = collections.deque(self.greys, maxlen=self.gap + 1)
            saved = {"zone": self.s["motion_zone"], "threshold": self.detector.threshold, "gap": self.gap}
        Path(self.s["clips_dir"]).mkdir(parents=True, exist_ok=True)
        tmp = self.detector_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(saved), encoding="utf-8")
        os.replace(tmp, self.detector_file)
        if new_zone:
            # a different picture: the room's noise floor and the last frame no longer apply
            self.greys.clear()
            self.recent_energy.clear()
            self.detector.floor, self.detector.burst = None, None
            if self.camera:
                self.camera.restart()
        log("swing detector: zone %s, threshold %g, gap %d" % (saved["zone"] or "whole picture",
                                                               saved["threshold"], saved["gap"]))
        return saved

    def status(self):
        now = time.time()
        latest = self.store.recent(1)
        cam = self.camera
        size = self.ring.size
        return {
            "camera": {"state": cam.state if cam else "off", "error": cam.error if cam else "",
                       "name": cam.camera_name if cam else "", "since": round(cam.started, 2) if cam else 0, "fps": round(self.ring.fps(), 1),
                       "width": size[0] if size else None, "height": size[1] if size else None,
                       "buffered_seconds": round(now - (self.ring.oldest() or now), 1)},
            "motion": {"level": round(self.detector.level(now - 0.5), 2),
                       "peak": round(self.detector.level(now - 5.0), 2),
                       "threshold": self.detector.threshold, "swings": self.swings_seen,
                       "zone": list(self.s["motion_zone"]), "gap": self.gap},
            "shots": {"state": self.feed.state if self.feed else "off",
                      "range": self.range_feed.state if self.range_feed else "off",
                      "gspro_log": self.fired_feed.state if self.fired_feed else "off"},
            "keep_practice": bool(self.s["keep_practice"]),
            "trigger": self.trigger, "rotate": int(self.s["rotate"]) % 360, "mirror": bool(self.s["mirror"]),
            "saving": len(self.jobs),
            "latest": latest[0] if latest else None, "version": self.store.version,
            "latest_hit": next((m for m in self.store.recent(30)
                                if m.get("shot") or m.get("trigger") in ("manual", "shot")), None),
            "reference": self.store.reference(), "view": dict(self.view),
        }


class DemoShots:
    """--demo: a made-up GSPro shot a few seconds after each swing, so the clips get names."""
    PLAYERS = ["Kevin", "Dan", "Mike"]
    CLUBS = [("Driver", 158, 244), ("7 Iron", 118, 162), ("PW", 98, 118), ("3 Wood", 148, 221)]

    def __init__(self, cam):
        self.cam, self.n = cam, 0
        self.state = "demo"
        original = cam.detector.on_swing

        def swing(t, level):
            original(t, level)
            threading.Timer(2.5, self.shot, args=(t,)).start()
        cam.detector.on_swing = swing

    def shot(self, impact):
        self.n += 1
        club, ball, carry = self.CLUBS[self.n % len(self.CLUBS)]
        self.cam.on_shot({
            "id": "demo-%d" % self.n, "player": self.n % 3, "player_name": self.PLAYERS[self.n % 3],
            "hole": 1 + self.n // 3, "shot_in_hole": 1, "fired_at": impact + 0.4, "club": club,
            "ball_speed_mph": ball + self.n % 5, "carry_yd": carry - self.n % 7,
            "club_speed_mph": round(ball / 1.45, 1), "club_path_deg": round((self.n % 7 - 3) * 0.8, 1)})
