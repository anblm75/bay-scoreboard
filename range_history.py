"""Range practice history: a short summary of each range session, per club, kept for good.

Every shot of every session is not kept (GSPro and bay-capture already have them). What is kept,
for each session and each club hit in it, is what is worth looking back on:

    distance   carry (average, spread, shortest, longest), total and roll: the gapping chart
    accuracy   average offline, its spread, the share within 10 yards of the target line,
               the furthest left and right
    strike     ball speed, club speed and smash factor (club speed only when the launch monitor
               sends club data to GSPro)
    launch     launch angle, spin, height (apex)
    shape      start line, spin axis, club path and face (when sent), and how many were straight,
               draws, fades, hooks and slices
    swing      the swing camera's tempo (backswing : downswing), and the ★ favorite swings
    session    when, how many balls, and a note ("worked on takeaway")
    golfer     who was hitting: each golfer has a history and averages of their own

Golfers are made and picked on the iPad's Range tab, the range page or the history page (POST
/range/golfers, /range/golfer). Picking who's hitting starts a new session, so one session is
always one golfer. Sessions saved before golfers existed, or with nobody picked, are
"unassigned"; any session can be given to a golfer afterwards. Deleting a golfer keeps their
sessions, unassigned.

A session is saved while it is hit, so nothing is lost if the PC goes off: the summary of the
session on screen is rewritten whenever a shot arrives (and once more a little after, when the
swing camera's tempo for the last shots is ready). A session is GSPro's range session after the
last "New session": the first shot shown names it. Fewer than MIN_BALLS balls are not saved.

Kept in local/range_history.sqlite ([range] history_file). Standard library only.
"""
import contextlib
import json
import math
import random
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

MIN_BALLS = 3
ON_LINE_YD = 10          # "within 10 yards of the target line"
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT UNIQUE NOT NULL,          -- the session's first shot (GSPro ShotID)
    started_at REAL, ended_at REAL, balls INTEGER,
    note TEXT DEFAULT '',
    clubs TEXT NOT NULL,               -- JSON: [per-club summary, in bag order]
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS golfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL COLLATE NOCASE,
    created_at REAL
);
"""
NAME_MAX = 30


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _sd(xs):
    if len(xs) < 2:
        return None
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def _r(v, nd=1):
    return None if v is None else round(v, nd)


def shape(s):
    """The curve, for a right-handed golfer: spin axis - draws, + fades (as the range page says)."""
    a = s.get("axis_deg")
    if a is None:
        return None
    if abs(a) < 2:
        return "straight"
    if a < 0:
        return "hook" if a < -10 else "draw"
    return "slice" if a > 10 else "fade"


def clip_of(shot, clips):
    """The swing camera's clip of a range shot: GSPro's range sends no shot event, so the swing
    seen just before the shot appeared (within 25 s), as the range page matches them."""
    seen = shot.get("seen_at")
    if not seen:
        return None
    tag = "range-%s" % shot.get("id")
    for c in clips:         # the swing camera added the shot to its clip (timed from GSPro's log)
        s = c.get("shot") or {}
        if s.get("merged") == tag or s.get("id") == tag:
            return c
    if any((c.get("shot") or {}).get("fired_log") for c in clips):
        return None         # the log is on: no guessing by time
    best = None
    for c in clips:
        if c.get("status") not in (None, "ready") or not isinstance(c.get("impact_at"), (int, float)):
            continue
        d = seen - c["impact_at"]
        if -5 <= d <= 25 and (best is None or abs(d) < abs(seen - best["impact_at"])):
            best = c
    return best


def summarize(shots, clips=()):
    """Per-club summaries of a session's shots (mouse shots left out), in bag order."""
    groups = {}
    for s in shots:
        if s.get("mouse"):
            continue
        groups.setdefault(s.get("club") or "?", []).append(s)
    out = []
    for club, ss in groups.items():
        def vals(k):
            return [s[k] for s in ss if isinstance(s.get(k), (int, float))]
        carry, off = vals("carry_yd"), vals("offline_yd")
        rolls = [s["total_yd"] - s["carry_yd"] for s in ss
                 if s.get("total_yd") is not None and s.get("carry_yd") is not None]
        smash = [s["ball_mph"] / s["club_mph"] for s in ss if s.get("ball_mph") and s.get("club_mph")]
        shapes = {}
        for s in ss:
            k = shape(s)
            if k:
                shapes[k] = shapes.get(k, 0) + 1
        tempos, favs = [], []
        for s in ss:
            c = clip_of(s, clips)
            if not c:
                continue
            ratio = ((c.get("analysis") or {}).get("tempo") or {}).get("ratio")
            if isinstance(ratio, (int, float)):
                tempos.append(ratio)
            if c.get("favorite"):
                favs.append({"clip": c["id"], "carry_yd": _r(s.get("carry_yd")), "at": c.get("impact_at")})
        idx = [s["club_index"] for s in ss if isinstance(s.get("club_index"), int)]
        out.append({
            "club": club, "club_index": idx[0] if idx else None, "n": len(ss),
            "carry": _r(_mean(carry)), "carry_sd": _r(_sd(carry)),
            "carry_min": _r(min(carry)) if carry else None, "carry_max": _r(max(carry)) if carry else None,
            "total": _r(_mean(vals("total_yd"))), "roll": _r(_mean(rolls)),
            "offline": _r(_mean(off)), "offline_sd": _r(_sd(off)),
            "on_line_pct": round(100 * sum(abs(v) <= ON_LINE_YD for v in off) / len(off)) if off else None,
            "left": _r(min(off)) if off else None, "right": _r(max(off)) if off else None,
            "ball_mph": _r(_mean(vals("ball_mph"))), "club_mph": _r(_mean(vals("club_mph"))),
            "smash": _r(_mean(smash), 2),
            "launch_deg": _r(_mean(vals("launch_deg"))), "spin_rpm": _r(_mean(vals("spin_rpm")), 0),
            "apex_ft": _r(_mean(vals("apex_ft")), 0),
            "dir_deg": _r(_mean(vals("dir_deg"))), "axis_deg": _r(_mean(vals("axis_deg"))),
            "path_deg": _r(_mean(vals("path_deg"))), "face_deg": _r(_mean(vals("face_deg"))),
            "shapes": shapes,
            "tempo": _r(_mean(tempos)), "tempo_n": len(tempos),
            "favorites": favs,
        })
    out.sort(key=lambda c: (c["club_index"] is None, c["club_index"] if c["club_index"] is not None else 0, c["club"]))
    return out


class History:
    """The saved sessions, in a small SQLite file next to the range state."""

    def __init__(self, path, swingcam_port=None):
        self.path = Path(path)
        self.swingcam_port = swingcam_port
        self.lock = threading.Lock()
        self.pending = None             # (key, shots) waiting for the saver
        self.saved = {}                 # key -> (balls, when, tempos known) last written
        self.wake = threading.Event()
        self.thread = None

    @contextlib.contextmanager
    def _db(self):
        """A connection that commits (or rolls back) and is closed when done."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, timeout=5)
        try:
            con.row_factory = sqlite3.Row
            con.executescript(SCHEMA)
            if "golfer_id" not in {r[1] for r in con.execute("PRAGMA table_info(sessions)")}:
                con.execute("ALTER TABLE sessions ADD COLUMN golfer_id INTEGER")    # older files
            with con:
                yield con
        finally:
            con.close()

    # ── saving ──
    def _clips(self):
        if not self.swingcam_port:
            return []
        try:
            url = "http://127.0.0.1:%d/api/clips?limit=200" % self.swingcam_port
            return json.loads(urllib.request.urlopen(url, timeout=1.5).read()).get("data") or []
        except Exception:
            return []

    def save(self, key, shots, clips=None, golfer=None):
        """Write (or rewrite) the summary of the session named `key`, hit by golfer id `golfer`
        (None: nobody picked). Returns its id, or None when it has too few balls to keep."""
        shots = [s for s in shots if not s.get("mouse")]
        if not key or len(shots) < MIN_BALLS:
            return None
        clubs = summarize(shots, self._clips() if clips is None else clips)
        seen = [s["seen_at"] for s in shots if s.get("seen_at")]
        now = time.time()
        with self.lock, self._db() as con:
            row = con.execute("SELECT id, started_at FROM sessions WHERE key = ?", (key,)).fetchone()
            started = min([t for t in [row["started_at"] if row else None, *seen] if t] or [now])
            ended = max(seen) if seen else now
            if row:      # the golfer stays as saved first (or as assigned since)
                con.execute("UPDATE sessions SET started_at=?, ended_at=?, balls=?, clubs=?, updated_at=? WHERE id=?",
                            (started, ended, len(shots), json.dumps(clubs), now, row["id"]))
                return row["id"]
            if golfer is not None and not con.execute("SELECT 1 FROM golfers WHERE id = ?", (golfer,)).fetchone():
                golfer = None
            cur = con.execute("INSERT INTO sessions (key, started_at, ended_at, balls, clubs, updated_at, golfer_id)"
                              " VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (key, started, ended, len(shots), json.dumps(clubs), now, golfer))
            return cur.lastrowid

    def offer(self, key, shots, golfer=None):
        """The range page's newest view of the session: saved in the background when a shot was
        added, and once more 40 s later (the swing camera's tempo takes a few seconds)."""
        n = sum(1 for s in shots if not s.get("mouse"))
        last = self.saved.get(key)
        now = time.time()
        if last and last[0] == n and (last[2] or now - last[1] < 40):
            return
        self.pending = (key, list(shots), n, golfer)
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._saver, daemon=True)
            self.thread.start()
        self.wake.set()

    def _saver(self):
        while True:
            self.wake.wait(60)
            self.wake.clear()
            job, self.pending = self.pending, None
            if not job:
                continue
            key, shots, n, golfer = job
            prev = self.saved.get(key)
            try:
                self.save(key, shots, golfer=golfer)
            except (sqlite3.Error, OSError):
                continue
            # a second write, a little after the last shot, picks up its tempo; then rest
            self.saved[key] = (n, time.time(), bool(prev and prev[0] == n))

    # ── reading ──
    @staticmethod
    def _row(r):
        return {"id": r["id"], "key": r["key"], "started_at": r["started_at"], "ended_at": r["ended_at"],
                "balls": r["balls"], "note": r["note"] or "", "clubs": json.loads(r["clubs"]),
                "golfer": r["golfer_id"]}

    def sessions(self, days=None, golfer="all"):
        """The saved sessions, newest first; only the last `days` days when given. golfer: "all",
        None for the unassigned ones, or a golfer's id."""
        since = time.time() - days * 86400 if days else 0
        sql, args = "SELECT * FROM sessions WHERE COALESCE(ended_at, started_at, 0) >= ?", [since]
        if golfer is None:
            sql += " AND golfer_id IS NULL"
        elif golfer != "all":
            sql += " AND golfer_id = ?"
            args.append(golfer)
        with self.lock, self._db() as con:
            rows = con.execute(sql + " ORDER BY started_at DESC, id DESC", args).fetchall()
        return [self._row(r) for r in rows]

    def assign(self, sid, golfer):
        """Give a session to a golfer (None: unassigned)."""
        with self.lock, self._db() as con:
            if golfer is not None and not con.execute("SELECT 1 FROM golfers WHERE id = ?", (golfer,)).fetchone():
                raise ValueError("no such golfer")
            return con.execute("UPDATE sessions SET golfer_id = ? WHERE id = ?", (golfer, sid)).rowcount > 0

    # ── golfers ──
    @staticmethod
    def _name(name):
        name = " ".join(str(name or "").split())
        if not name or len(name) > NAME_MAX:
            raise ValueError("a golfer's name is 1 to %d characters" % NAME_MAX)
        return name

    def golfers(self):
        """Every golfer, by name, with how much they have saved."""
        with self.lock, self._db() as con:
            rows = con.execute(
                "SELECT g.id, g.name, g.created_at, COUNT(s.id) AS sessions, COALESCE(SUM(s.balls), 0) AS balls,"
                " MAX(s.started_at) AS last_at FROM golfers g LEFT JOIN sessions s ON s.golfer_id = g.id"
                " GROUP BY g.id ORDER BY g.name COLLATE NOCASE").fetchall()
            un = con.execute("SELECT COUNT(*), COALESCE(SUM(balls), 0) FROM sessions WHERE golfer_id IS NULL").fetchone()
        return {"golfers": [dict(r) for r in rows], "unassigned": {"sessions": un[0], "balls": un[1]}}

    def golfer(self, gid):
        with self.lock, self._db() as con:
            r = con.execute("SELECT id, name FROM golfers WHERE id = ?", (gid,)).fetchone()
        return dict(r) if r else None

    def add_golfer(self, name):
        name = self._name(name)
        with self.lock, self._db() as con:
            try:
                cur = con.execute("INSERT INTO golfers (name, created_at) VALUES (?, ?)", (name, time.time()))
            except sqlite3.IntegrityError:
                raise ValueError("there is already a golfer called %s" % name)
            return {"id": cur.lastrowid, "name": name}

    def rename_golfer(self, gid, name):
        name = self._name(name)
        with self.lock, self._db() as con:
            try:
                return con.execute("UPDATE golfers SET name = ? WHERE id = ?", (name, gid)).rowcount > 0
            except sqlite3.IntegrityError:
                raise ValueError("there is already a golfer called %s" % name)

    def delete_golfer(self, gid):
        """The golfer goes; their sessions stay, unassigned."""
        with self.lock, self._db() as con:
            con.execute("UPDATE sessions SET golfer_id = NULL WHERE golfer_id = ?", (gid,))
            return con.execute("DELETE FROM golfers WHERE id = ?", (gid,)).rowcount > 0

    def session(self, sid):
        with self.lock, self._db() as con:
            r = con.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        return self._row(r) if r else None

    def set_note(self, sid, note):
        note = str(note or "")[:500]
        with self.lock, self._db() as con:
            return con.execute("UPDATE sessions SET note = ? WHERE id = ?", (note, sid)).rowcount > 0

    def delete(self, sid):
        with self.lock, self._db() as con:
            return con.execute("DELETE FROM sessions WHERE id = ?", (sid,)).rowcount > 0


def seed_demo(history, clubs_of, days=42, sessions=9):
    """Made-up past sessions for the demo, so the history pages have something to show."""
    if history.sessions():
        return
    rng = random.Random(11)
    golfers = [history.add_golfer("Kevin")["id"], history.add_golfer("Guest")["id"]]
    bag = [(0, 150, 12.5, 2700, 240, 106), (16, 118, 16.5, 5600, 168, 86), (21, 100, 21, 7600, 140, 77),
           (22, 92, 25, 8700, 122, 72)]
    now = time.time()
    for k in range(sessions):
        t0 = now - (days - k * days / sessions) * 86400 - 3600
        shots = []
        for idx, ball, launch, spin, carry, club_mph in rng.sample(bag, 3):
            gain = k * 0.6      # getting a little longer, and straighter
            for _ in range(rng.randint(6, 14)):
                c = carry + gain + rng.gauss(0, 7 - k * 0.3)
                off = rng.gauss(3 - k * 0.3, 9 - k * 0.5)
                b = ball + gain / 2 + rng.gauss(0, 2.5)
                axis = rng.gauss(3 - k * 0.4, 6)
                shots.append({"club": clubs_of(idx), "club_index": idx, "carry_yd": c, "total_yd": c * 1.06,
                              "offline_yd": off, "ball_mph": b, "club_mph": club_mph + rng.gauss(0, 1.5),
                              "launch_deg": launch + rng.gauss(0, 1), "spin_rpm": spin + rng.gauss(0, 300),
                              "apex_ft": carry * 0.4, "dir_deg": rng.gauss(0.5, 2), "axis_deg": axis,
                              "path_deg": rng.gauss(2 - k * 0.3, 2), "face_deg": rng.gauss(1 - k * 0.15, 1.5),
                              "seen_at": t0 + len(shots) * 40})
        clips = [{"id": "demo-%d-%d" % (k, i), "impact_at": s["seen_at"] - 3, "status": "ready",
                  "favorite": i == 4, "analysis": {"tempo": {"ratio": round(rng.gauss(3.0, 0.2), 1)}}}
                 for i, s in enumerate(shots) if i % 2 == 0]
        sid = history.save("demo-past-%d" % k, shots, clips, golfer=None if k < 2 else golfers[k % 3 == 0])
        if k in (2, 6) and sid:
            history.set_note(sid, ["Worked on takeaway", "Ball position for the driver"][k == 6])
