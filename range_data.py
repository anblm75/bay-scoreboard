"""Range practice: GSPro's driving-range shots and the Play / Range mode.

GSPro keeps the range session in currentRound.dat like a round, under RoundID -1 (0 or less), and
bay-capture's course collector stores every snapshot of that file in its database
(raw_round_files). The newest range snapshot holds the whole range session, so this reads that one
snapshot, read-only, and turns each shot into the numbers the range pages draw:

    ball_mph, launch_deg, dir_deg (- left / + right), spin_rpm, axis_deg (- draw / + fade for a
    right-hander), carry_yd and total_yd (GSPro's own flight), offline_yd (- left / + right where the
    ball landed, from the launch monitor's flight), apex_ft, club

GSPro's snapshot names the club only by its place in the bag (ClubIndex). The name comes from, in
order: [range.clubs] in config.toml, the club GSPro told the launch monitor when the shot appeared
(bay-api's /v1/state `club`, only with bay-capture's wire capture), then GSPro's usual bag order.

The mode and the session start are kept in local/range_state.json, so a restart keeps them.
Standard library only.
"""
import json
import math
import random
import re
import sqlite3
import threading
import time
import urllib.request
import zlib
from pathlib import Path

import swing_lines

M_TO_YD = 1.0936133
M_TO_FT = 3.2808399
MODES = ("play", "range")

# GSPro's bag order as ClubIndex counts it (a guess from real shots: index 0 at driver speed, 21 a
# 9 iron, 25 a lob wedge). Check it on the sim with a club or two and put any fix in [range.clubs].
DEFAULT_CLUBS = (["Driver", "2 Wood", "3 Wood", "4 Wood", "5 Wood", "7 Wood", "9 Wood"]
                 + ["%d Hybrid" % n for n in range(2, 8)]
                 + ["%d Iron" % n for n in range(1, 10)]
                 + ["P Wedge", "G Wedge", "S Wedge", "L Wedge", "Putter"])

# What the TV shows in Range mode, set from the iPad (every screen agrees):
#   chart  "club": the landing chart shows the club being hit; "all": every club, a colour each
#   tv     "live": the swing camera and this session's numbers; "history": the practice history
#   club   the club the history opens on (None: the one being hit)
DEFAULT_VIEW = {"chart": "club", "tv": "live", "club": None}
VIEW_CHOICES = {"chart": ("club", "all"), "tv": ("live", "history")}

_ROUND_ID = re.compile(rb'"RoundID"\s*:\s*(-?\d+)')


def _num(v):
    return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else None


def _r(v, nd=1):
    return None if v is None else round(v, nd)


def snapshot_round_id(content):
    """GSPro's RoundID from the start of a compressed snapshot, without parsing all of it."""
    try:
        m = _ROUND_ID.search(zlib.decompressobj().decompress(content, 262144))
    except zlib.error:
        return None
    return int(m.group(1)) if m else None


# Club data (club speed, path, face) is only there when the launch monitor sends it to GSPro; where
# GSPro keeps it in currentRound.dat is not known for sure, so these names are all looked for, in
# the shot record, its GhostData, and a ClubData object in either. Check on the sim with a club-data
# shot: /range/shots shows club_mph, path_deg and face_deg.
_CLUB_KEYS = {"club_mph": ("ClubSpeed", "clubSpeed", "club_speed", "cs", "Speed", "SpeedAtImpact"),
              "path_deg": ("ClubPath", "clubPath", "club_path", "Path", "path", "cp"),
              "face_deg": ("FaceToTarget", "faceToTarget", "face_to_target", "FaceAngle", "faceAngle", "ft")}
_CLUB_RANGE = {"club_mph": (20, 160), "path_deg": (-25, 25), "face_deg": (-25, 25)}


def club_data(rec, ghost):
    places = [rec, ghost]
    for p in (rec, ghost):
        for k in ("ClubData", "clubData", "club_data", "cd"):
            if isinstance(p.get(k), dict):
                places.insert(0, p[k])
    out = {}
    for field, names in _CLUB_KEYS.items():
        lo, hi = _CLUB_RANGE[field]
        out[field] = None
        for p in places:
            for n in names:
                if n in ("Speed", "Path", "path", "SpeedAtImpact") and p in (rec, ghost):
                    continue        # too general outside a ClubData object
                v = _num(p.get(n))
                if v is not None and lo <= v <= hi and (v != 0 or field != "club_mph"):
                    out[field] = _r(v)
                    break
            if out[field] is not None:
                break
    return out


def parse_shot(rec, club_name):
    """One currentRound.dat shot record as the range pages draw it, or None for a record that is
    not a struck ball."""
    if not isinstance(rec, dict) or not rec.get("ShotID"):
        return None
    g = rec.get("GhostData") or {}
    sd = (rec.get("activeShot") or {}).get("sd") or {}
    flight = ((g.get("atShotData") or {}).get("pos")) or []
    start, td = rec.get("StartingPOS") or {}, sd.get("tdpoint") or {}
    if sd.get("isPutt"):
        return None
    carry = None
    if all(_num(p.get(k)) is not None for p in (start, td) for k in ("x", "z")):
        carry = math.hypot(td["x"] - start["x"], td["z"] - start["z"]) * M_TO_YD
    # The launch monitor's flight, along the target line: x ahead, y up, z right. It lands where
    # y comes back down; offline is z there.
    pts = [p for p in flight if isinstance(p, dict) and _num(p.get("y")) is not None]
    apex = max((p["y"] for p in pts), default=None)
    offline = None
    if len(pts) > 1:
        land = pts[-1]
        for a, b in zip(pts, pts[1:]):
            if a["y"] >= 0 > b["y"] and a is not pts[0]:
                f = a["y"] / (a["y"] - b["y"])
                land = {"z": a["z"] + f * (b["z"] - a["z"])}
                break
        offline = _num(land.get("z"))
    total = _num(rec.get("TotalDistance"))
    idx = rec.get("ClubIndex")
    return {
        "id": rec["ShotID"],
        "n": rec.get("GlobalShotNumber"),
        "club_index": idx if isinstance(idx, int) else None,
        "club": club_name(idx),
        "ball_mph": _r(_num(g.get("sp", rec.get("BallSpeed")))),
        "launch_deg": _r(_num(g.get("el"))),
        "dir_deg": _r(_num(g.get("az"))),
        "spin_rpm": _r(_num(g.get("ts")), 0),
        "axis_deg": _r(_num(g.get("sa"))),
        "carry_yd": _r(carry),
        "total_yd": _r(total * M_TO_YD if total is not None else None),
        "offline_yd": _r(offline * M_TO_YD if offline is not None else None),
        "apex_ft": _r(apex * M_TO_FT if apex is not None else None, 0),
        "mouse": bool(g.get("mouse")),
        **club_data(rec, g),
    }


class State:
    """The mode, the session start and the club names learned, saved to a small JSON file."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.data = {"mode": "play", "mode_at": None, "hidden": [], "session_at": None, "clubs": {},
                     "swing_lines": True, "view": dict(DEFAULT_VIEW),
                     "golfer": None}
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if saved.get("mode") in MODES:
                self.data.update({k: saved[k] for k in self.data if k in saved})
        except (OSError, ValueError, AttributeError):
            pass

    def get(self, key):
        with self.lock:
            return self.data[key]

    def update(self, **changes):
        with self.lock:
            self.data.update(changes)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps(self.data), encoding="utf-8")
            except OSError:
                pass       # still applied; only a restart forgets it
            return dict(self.data)


class Range:
    """GSPro's range shots, from bay-capture's database (or made up, for the demo)."""

    def __init__(self, db_path, state_path, clubs=None, api_port=None, api_token="", demo=False,
                 pcap_path=None, clear_after=20, history=None):
        self.history = history          # range_history.History: each session's summary is saved there
        self.db_path = Path(db_path) if db_path else None
        self.state = State(state_path)
        self.clubs = {int(k): v for k, v in (clubs or {}).items() if str(k).lstrip("-").isdigit()}
        self.api_port, self.api_token, self.demo = api_port, api_token, demo
        self.lock = threading.Lock()
        self.newest_checked = None      # raw_round_files id last looked at
        self.records, self.snapshot_at = [], None
        self.seen = {}                  # ShotID -> when this process first saw it
        self.message = None
        self.clear_after = clear_after
        self.swings = {}                # ShotID -> swing lines found with club data (kept)
        self.club_found = {}            # ShotID -> {club_mph, path_deg, face_deg} from club_readings, for the history
        if demo:
            self._demo = _Demo()
            self.readings, self.ball = swing_lines.DemoReadings(), swing_lines.DemoBall()
        else:
            self.readings = swing_lines.ClubReadings(self.db_path)
            self.ball = swing_lines.BallWatch(pcap_path)

    def start(self):
        """Start watching for the next ball (bay-capture's packet archive)."""
        if isinstance(self.ball, swing_lines.BallWatch):
            self.ball.start()
        return self

    # ── club names ──
    def club_name(self, idx):
        if not isinstance(idx, int):
            return None
        learned = self.state.get("clubs")
        if idx in self.clubs:
            return self.clubs[idx]
        if str(idx) in learned:
            return learned[str(idx)]
        return DEFAULT_CLUBS[idx] if 0 <= idx < len(DEFAULT_CLUBS) else "Club %d" % (idx + 1)

    def _learn_clubs(self, new_records):
        """Name each new shot's ClubIndex after the club GSPro last told the launch monitor, when
        bay-api knows it (wire capture) and it was set in the last 15 minutes."""
        if not self.api_port or not new_records:
            return
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/v1/state" % self.api_port)
            if self.api_token:
                req.add_header("Authorization", "Bearer " + self.api_token)
            club = json.loads(urllib.request.urlopen(req, timeout=1.5).read()).get("club")
        except Exception:
            return
        if not club or not club.get("name") or not club.get("set_at"):
            return
        if time.time() - float(club["set_at"]) > 15 * 60:
            return
        idx = {r.get("ClubIndex") for r in new_records if isinstance(r.get("ClubIndex"), int)}
        if len(idx) == 1:
            learned = dict(self.state.get("clubs"))
            learned[str(idx.pop())] = club["name"]
            self.state.update(clubs=learned)

    # ── reading the database ──
    def _refresh(self):
        if self.demo:
            self.records, self.snapshot_at = self._demo.records(), time.time()
            self.message = "Demo: made-up shots"
            return
        if not self.db_path or not self.db_path.is_file():
            self.message = "bay-capture's database was not found ([range] db)"
            return
        try:
            con = sqlite3.connect("file:%s?mode=ro" % self.db_path.as_posix(), uri=True, timeout=2)
        except sqlite3.Error as e:
            self.message = "bay-capture's database could not be opened: %s" % e
            return
        try:
            row = con.execute("SELECT MAX(id) FROM raw_round_files WHERE name = 'currentRound.dat'").fetchone()
            newest = row[0] if row else None
            if newest is None or newest == self.newest_checked:
                if newest is None:
                    self.message = "No GSPro range session stored yet"
                return
            # newest first, until the first range snapshot; anything older than what was read is done
            for rid, content, created_at in con.execute(
                    "SELECT id, content, created_at FROM raw_round_files WHERE name = 'currentRound.dat' "
                    "AND id > ? ORDER BY id DESC LIMIT 60", (self.newest_checked or 0,)):
                rnd = snapshot_round_id(content)
                if rnd is not None and rnd <= 0:
                    try:
                        recs = json.loads(zlib.decompress(content))
                    except (zlib.error, ValueError):
                        continue
                    if isinstance(recs, list):
                        self.records, self.snapshot_at = recs, created_at
                        self.message = None
                        break
            self.newest_checked = newest
            if not self.records:
                self.message = "No GSPro range session stored yet"
        except sqlite3.Error as e:
            self.message = "bay-capture's database could not be read: %s" % e
        finally:
            con.close()

    def shots(self):
        """The current session's shots, oldest first, and what the pages need around them."""
        with self.lock:
            self._refresh()
            now = time.time()
            new = [r for r in self.records if isinstance(r, dict) and r.get("ShotID") and r["ShotID"] not in self.seen]
            first_read = not self.seen
            for r in new:
                self.seen[r["ShotID"]] = None if first_read else now
            if not first_read:
                self._learn_clubs(new)
            hidden = set(self.state.get("hidden"))
            out = []
            for r in self.records:
                if not isinstance(r, dict) or r.get("ShotID") in hidden:
                    continue
                s = parse_shot(r, self.club_name)
                if s:
                    s["seen_at"] = self.seen.get(s["id"])
                    out.append(s)
            out.sort(key=lambda s: (s["n"] is None, s["n"] or 0))
            swing = self._swing(out, now)
            # the launch monitor's club numbers, where club_readings had them (the newest shot's are
            # looked up for the swing lines; each shot is the newest once), fill the shot's blanks
            for s in out:
                for k, v in self.club_found.get(s["id"], {}).items():
                    if s.get(k) is None and v is not None:
                        s[k] = v
            # the session is named by its first shot; it is saved to the history as it goes
            key = next((s["id"] for s in out if not s["mouse"]), None)
            golfer = self.golfer()
            if self.history and key:
                self.history.offer(key, out, golfer=golfer["id"] if golfer else None)
            return {"history_key": key, "golfer": golfer, "mode": self.state.get("mode"), "shots": out, "message": self.message,
                    "swing": swing, "swing_lines": self.state.get("swing_lines"),
                    "session_at": self.state.get("session_at"), "hidden": len(hidden),
                    "snapshot_at": self.snapshot_at, "demo": self.demo}

    def _swing(self, shots, now):
        """The swing lines for the newest struck shot, and whether they are still on the floor."""
        last = next((s for s in reversed(shots) if not s["mouse"]), None)
        if not last:
            return None
        swing = self.swings.get(last["id"])
        if swing is None:
            swing = swing_lines.swing_for(last, self.readings, self.readings.handed())
            if swing["club_data"]:
                self.swings = {last["id"]: swing}
                self.club_found[last["id"]] = {"club_mph": swing["club_mph"], "path_deg": swing["path_deg"],
                                               "face_deg": swing["face_deg"] if swing["face_measured"] else None}
                if len(self.club_found) > 2000:
                    self.club_found = dict(list(self.club_found.items())[-1000:])
        if isinstance(self.ball, swing_lines.DemoBall) and last["seen_at"]:
            self.ball.shot_at = last["seen_at"]
        ball = self.ball.state(now)
        # when the ball was struck: the launch monitor's own message, else the shot GSPro sent on
        # just before this one turned up, else when it turned up (None: from before a restart)
        shot_at = swing["strike_at"]
        seen = last["seen_at"]
        if not shot_at and seen:
            wire = ball.get("shot_at")
            shot_at = wire if wire and seen - 30 <= wire <= seen + 1 else seen
        on = bool(self.state.get("swing_lines"))
        shown, why = swing_lines.showing(swing, shot_at, ball, self.clear_after, now)
        return dict(swing, shot_at=shot_at, show=on and shown, why=why if on else "off",
                    ball_signal=ball["signal"], ball_detected=ball["detected"])

    def set_swing_lines(self, on):
        if not isinstance(on, bool):
            raise ValueError("swing_lines is true or false")
        return {"swing_lines": self.state.update(swing_lines=on)["swing_lines"]}

    def new_session(self):
        """Start the stats again: the shots there are now are left out from here on."""
        with self.lock:
            self._refresh()
            ids = [r["ShotID"] for r in self.records if isinstance(r, dict) and r.get("ShotID")]
            keep = (self.state.get("hidden") + ids)[-5000:]
            return self.state.update(hidden=keep, session_at=time.time())

    def all_shots(self):
        with self.lock:
            return self.state.update(hidden=[], session_at=None)

    # ── who's hitting ──
    def golfer(self):
        """{id, name} of the golfer picked as hitting, or None."""
        gid = self.state.get("golfer")
        if gid is None or not self.history:
            return None
        g = self.history.golfer(gid)
        if g is None:                    # deleted since
            self.state.update(golfer=None)
        return g

    def set_golfer(self, gid):
        """Pick who's hitting (None: nobody). A change starts a new session, so every saved
        session is one golfer's."""
        if gid is not None:
            if not isinstance(gid, int) or isinstance(gid, bool) or not self.history or not self.history.golfer(gid):
                raise ValueError("no such golfer")
        if gid != self.state.get("golfer"):
            self.new_session()
            self.state.update(golfer=gid)
        return {"golfer": self.golfer()}

    def view(self):
        return {**DEFAULT_VIEW, **(self.state.get("view") or {})}

    def set_view(self, changes):
        v = self.view()
        for k, val in changes.items():
            if k in VIEW_CHOICES:
                if val not in VIEW_CHOICES[k]:
                    raise ValueError("%s is one of %s" % (k, ", ".join(VIEW_CHOICES[k])))
                v[k] = val
            elif k == "club":
                if val is not None and (not isinstance(val, str) or len(val) > 40):
                    raise ValueError("club is a club name or null")
                v[k] = val
        self.state.update(view=v)
        return v

    def mode(self):
        return {"mode": self.state.get("mode"), "mode_at": self.state.get("mode_at"),
                "swing_lines": self.state.get("swing_lines")}

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError("mode is play or range")
        d = self.state.update(mode=mode, mode_at=time.time())
        return {"mode": d["mode"], "mode_at": d["mode_at"], "swing_lines": d["swing_lines"]}


class _Demo:
    """Made-up range shots for trying the pages without GSPro: a few clubs, a shot every 9 seconds."""
    CLUBS = [(0, 152, 12.5, 2700, 245), (16, 118, 16.0, 5200, 172), (21, 100, 21.0, 7600, 140),
             (22, 92, 25.0, 8600, 122)]

    def __init__(self):
        self.rng = random.Random(7)
        self.t0 = time.time()
        self.recs = []
        for _ in range(14):
            self._add()

    def _add(self):
        n = len(self.recs) + 1
        idx, ball, launch, spin, carry = self.CLUBS[(n // 5) % len(self.CLUBS)]
        rng = self.rng
        ball += rng.gauss(0, 2.5)
        carry_m = (carry + rng.gauss(0, 6)) / M_TO_YD
        side = rng.gauss(2, 6) / M_TO_YD
        apex = carry_m * math.tan(math.radians(launch + 8)) / 4
        steps = 12
        pos = [{"x": carry_m * i / steps, "y": apex * math.sin(math.pi * i / steps) - (0.2 if i == steps else 0),
                "z": side * (i / steps) ** 2} for i in range(steps + 1)]
        self.recs.append({
            "ShotID": "demo-%04d" % n, "RoundID": -1, "GlobalShotNumber": n, "ClubIndex": idx,
            "BallSpeed": ball, "TotalDistance": carry_m * (1.08 if idx < 10 else 1.03),
            "StartingPOS": {"x": 0, "y": 0, "z": 0},
            "ClubData": {"Speed": round(ball / (1.46 if idx < 10 else 1.36), 1), "Path": round(rng.gauss(1, 2.5), 1),
                         "FaceToTarget": round(rng.gauss(0.5, 2), 1)},
            "activeShot": {"sd": {"tdpoint": {"x": carry_m, "y": 0, "z": side}, "isPutt": False}},
            "GhostData": {"sp": ball, "el": launch + rng.gauss(0, 1), "az": rng.gauss(0.5, 2),
                          "ts": spin + rng.gauss(0, 300), "sa": rng.gauss(2, 5), "mouse": False,
                          "atShotData": {"pos": pos}},
        })

    def records(self):
        while len(self.recs) < 14 + (time.time() - self.t0) // 9:
            self._add()
        return list(self.recs)
