"""Swing lines for the range floor: the club path and the club face of the last shot, drawn through
the ball after the swing and cleared when the next ball is set down in the hitting area.

Where the numbers come from:

    path   measured by the launch monitor (ClubData.Path in the Open Connect message GSPro gets),
           which bay-capture's wire collector stores in club_readings. Only with club data (the
           Launch Pro's club data subscription and the club stickers); without it there is no path.
    face   measured (ClubData.FaceToTarget) when the launch monitor sends a real one. The Launch Pro
           has no face camera and sends 0, so the face is worked back from the ball instead: the
           ball starts mostly where the face points and a little along the path,
               start direction ~= k * face + (1 - k) * path
           with k about 0.85 for woods, 0.75 for irons and 0.70 for wedges. An estimate, usually
           within a degree or two, and labelled as one on the floor.

Angles are degrees from the target line, + right / - left, as GSPro gives them. For a right-handed
golfer a path right of target is in-to-out and a face right of target is open; for a left-hander
both are the other way round.

When the next ball is down: the launch monitor's heartbeat to GSPro says whether it sees a ball
(ShotDataOptions.LaunchMonitorBallDetected). bay-capture's wire collector does not store heartbeats,
but its packet archive (wire_capture.pcapng, written by dumpcap as packets arrive) has them, so
BallWatch reads the end of that file as it grows. If no heartbeat with that flag turns up, the lines
clear a set number of seconds after the shot instead ([range.swing] clear_after).

Standard library only.
"""
import math
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

# How far the start direction follows the face (the rest follows the path), by GSPro's bag order
# (range_data.DEFAULT_CLUBS): woods and hybrids, irons, wedges.
FACE_SHARE = ((0, 12, 0.85), (13, 21, 0.75), (22, 25, 0.70))


def face_share(club_index):
    if isinstance(club_index, int):
        for lo, hi, k in FACE_SHARE:
            if lo <= club_index <= hi:
                return k
    return 0.8


def estimate_face(start_deg, path_deg, club_index=None):
    """The face angle to the target that starts the ball at start_deg with this path."""
    if start_deg is None or path_deg is None:
        return None
    k = face_share(club_index)
    return (start_deg - (1 - k) * path_deg) / k


def _iso_epoch(s):
    try:
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


class ClubReadings:
    """The launch monitor's club numbers for a range shot, from bay-capture's club_readings.

    Range shots never get a row in GSPro's log, so their readings stay unmatched there; this pairs
    one with a shot by its ball speed and start direction, among the readings of the last half hour."""

    def __init__(self, db_path):
        self.db_path = Path(db_path) if db_path else None

    def _con(self):
        if not self.db_path or not self.db_path.is_file():
            return None
        try:
            return sqlite3.connect("file:%s?mode=ro" % self.db_path.as_posix(), uri=True, timeout=2)
        except sqlite3.Error:
            return None

    def find(self, ball_mph, start_deg, now=None):
        """{path_deg, face_deg (measured, or None), club_mph, strike_at} or None."""
        if ball_mph is None or start_deg is None:
            return None
        con = self._con()
        if con is None:
            return None
        now = now or time.time()
        try:
            rows = con.execute(
                "SELECT ball_speed, hla, club_speed, club_path, face_to_target_raw, created_at, captured_epoch "
                "FROM club_readings ORDER BY id DESC LIMIT 60").fetchall()
        except sqlite3.Error:
            return None
        finally:
            con.close()
        best = None
        for speed, hla, club_mph, path, face, created_at, captured in rows:
            at = captured or _iso_epoch(created_at)
            if speed is None or hla is None or at is None or now - at > 30 * 60:
                continue
            d_speed, d_hla = abs(speed - ball_mph), abs(hla - start_deg)
            if d_speed > 1.0 or d_hla > 0.6:
                continue
            score = d_speed + 2 * d_hla
            if best is None or score < best[0]:
                measured_face = face if club_mph and face not in (None, 0, 0.0) else None
                best = (score, {"path_deg": path if club_mph else None, "face_deg": measured_face,
                                "club_mph": club_mph, "strike_at": at})
        return best[1] if best else None

    def handed(self):
        """'LH' when GSPro last told the launch monitor a left-handed golfer is up, else 'RH'."""
        con = self._con()
        if con is None:
            return "RH"
        try:
            row = con.execute("SELECT handed FROM wire_player_info ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            row = None
        finally:
            con.close()
        return "LH" if row and str(row[0] or "").upper().startswith("L") else "RH"


_DETECTED = re.compile(rb'"LaunchMonitorBallDetected"\s*:\s*(true|false)', re.I)
_SHOT = re.compile(rb'"ContainsBallData"\s*:\s*true', re.I)


class BallWatch:
    """Whether the launch monitor sees a ball, from the end of bay-capture's packet archive.

    state() -> {"signal": the flag has been heard lately, "detected": True/False/None,
                "placed_at": when a ball last appeared, "shot_at": when a shot message last went by}
    """
    HEARD_FOR = 30          # seconds the flag counts as heard after the last heartbeat with it

    def __init__(self, pcap_path, every=0.4):
        self.path = Path(pcap_path) if pcap_path else None
        self.every = every
        self.lock = threading.Lock()
        self.offset = None
        self.tail = b""
        self.detected = None
        self.heard_at = None
        self.placed_at = None
        self.shot_at = None
        self.ever_true = False
        self.thread = None

    def feed(self, data, now=None):
        """New bytes of the archive, in order. Messages are short JSON over loopback; a message cut
        across two reads is caught by keeping the last few hundred bytes."""
        now = now or time.time()
        buf = self.tail + data
        cut = max(0, len(buf) - 400)
        with self.lock:
            # Only matches that end in the new bytes (the kept tail was looked at last time).
            events = sorted([(m.end(), "flag", m.group(1).lower() == b"true") for m in _DETECTED.finditer(buf)]
                            + [(m.end(), "shot", None) for m in _SHOT.finditer(buf)])
            for end, kind, value in events:
                if end <= len(self.tail):
                    continue
                if kind == "shot":
                    self.shot_at = now
                    self.detected = False
                    continue
                self.heard_at = now
                if value and self.detected is not True:
                    self.placed_at = now
                if value:
                    self.ever_true = True
                self.detected = value
        self.tail = buf[cut:]

    def poll(self):
        if not self.path:
            return
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if self.offset is None or size < self.offset:
            # first look, or bay-capture started a new archive: begin near its end
            self.offset, self.tail = max(0, size - 4096) if self.offset is None else 0, b""
        if size == self.offset:
            return
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(min(size - self.offset, 4 * 1024 * 1024))
        except OSError:
            return
        self.offset += len(data)
        self.feed(data)

    def start(self):
        if self.thread or not self.path:
            return self

        def run():
            while True:
                self.poll()
                time.sleep(self.every)
        self.thread = threading.Thread(target=run, name="ballwatch", daemon=True)
        self.thread.start()
        return self

    def state(self, now=None):
        now = now or time.time()
        with self.lock:
            signal = bool(self.ever_true and self.heard_at and now - self.heard_at < self.HEARD_FOR)
            return {"signal": signal, "detected": self.detected if signal else None,
                    "placed_at": self.placed_at, "shot_at": self.shot_at}


def describe(path_deg, face_deg, handed="RH"):
    """The words the floor shows: ("2.1° in-to-out", "1.0° closed", "draw")."""
    flip = -1 if handed == "LH" else 1
    path_txt = face_txt = shape = None
    if path_deg is not None:
        p = path_deg * flip
        path_txt = "square" if abs(p) < 0.05 else "%.1f° %s" % (abs(p), "in-to-out" if p > 0 else "out-to-in")
    if face_deg is not None:
        f = face_deg * flip
        face_txt = "square" if abs(f) < 0.05 else "%.1f° %s" % (abs(f), "open" if f > 0 else "closed")
    if path_deg is not None and face_deg is not None:
        f2p = (face_deg - path_deg) * flip
        shape = "straight" if abs(f2p) < 1.0 else ("fade" if f2p > 0 else "draw")
    return path_txt, face_txt, shape


def swing_for(shot, readings, handed="RH"):
    """The swing lines' numbers for one range shot (range_data.parse_shot's dict)."""
    start = shot.get("dir_deg")
    found = readings.find(shot.get("ball_mph"), start) if readings else None
    path = (found or {}).get("path_deg")
    measured = (found or {}).get("face_deg")
    face = measured if measured is not None else estimate_face(start, path, shot.get("club_index"))
    path_txt, face_txt, shape = describe(path, face, handed)
    return {
        "shot_id": shot.get("id"), "start_deg": start,
        "path_deg": None if path is None else round(path, 1),
        "face_deg": None if face is None else round(face, 1),
        "face_to_path": None if path is None or face is None else round(face - path, 1),
        "face_measured": measured is not None, "club_data": found is not None and path is not None,
        "club_mph": (found or {}).get("club_mph"), "strike_at": (found or {}).get("strike_at"),
        "path_text": path_txt, "face_text": face_txt, "shape": shape, "handed": handed,
    }


def showing(swing, shot_at, ball, clear_after, now=None):
    """Whether the lines are still up, and why: ("shown" | "ball-placed" | "timed-out" | "no-shot")."""
    now = now or time.time()
    if not swing or not shot_at:
        return False, "no-shot"
    if ball and ball.get("signal"):
        placed = ball.get("placed_at")
        # a ball set down after this shot (the heartbeat before the strike still said "ball")
        if placed and placed > shot_at + 1.5 and ball.get("detected"):
            return False, "ball-placed"
        return True, "shown"
    if clear_after and now - shot_at > clear_after:
        return False, "timed-out"
    return True, "shown"


class DemoReadings:
    """Made-up club numbers for the demo (scoreboard_server.py --demo-range)."""
    def find(self, ball_mph, start_deg, now=None):
        if ball_mph is None:
            return None
        return {"path_deg": round(((int(ball_mph * 10) % 9) - 4) * 0.9, 1), "face_deg": None,
                "club_mph": round(ball_mph / 1.45, 1), "strike_at": None}

    def handed(self):
        return "RH"


class DemoBall:
    """The demo's next ball goes down six seconds after each shot."""
    def __init__(self):
        self.shot_at = None

    def state(self, now=None):
        now = now or time.time()
        placed = self.shot_at + 6 if self.shot_at and now >= self.shot_at + 6 else None
        return {"signal": True, "detected": placed is not None, "placed_at": placed, "shot_at": self.shot_at}
