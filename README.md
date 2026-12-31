# bay-scoreboard

The dashboard pages for the sim: Scoreboard, Shot List, History, the TV tab, the Ops tab, Verify
(mark each shot right or wrong against GSPro's own screen) and League (an embedded standings
page). Static pages served by one small standard-library process; no database, no scoring.

Split out of bay-capture (`dashboard/index.html`, `verify.html`, `league.html`) on
2026-11-18. The data stays there: the pages read bay-capture's `/api/*` from the host they were
opened on. The scoring logic (scoreboard, skins, GIR/FIR, stats) is
[bay-rules](../bay-rules)'s, served by bay-capture's API; these pages are a front end over it.

**Setting up:** with an AI agent, following [SETUP.md](../bay-capture/SETUP.md) in bay-capture.

## Run

```
python scoreboard_server.py            # http://<this PC>:7485/
python scoreboard_server.py --port N   # a spare port, for testing
python scoreboard_config.py            # what settings are in effect
python -m unittest discover -s tests -t .
```

| Path | What |
|---|---|
| `/`, `/scoreboard`, `/shots`, `/history`, `/tv`, `/ops` | the dashboard: one page, one URL per tab, so reloads keep the tab, Back works and a display can bookmark `/tv` |
| `/verify` | shot check; `/league` | embedded standings (`[league] embed_url`) |
| `/replay` | the swing camera's slow-motion replays (`swingcam_server.py`, below) |
| `/floor` | the floor projection to cast, in either mode (Range practice, below) |
| `/range` | the range session like the Scoreboard: the camera and every shot's numbers (the Scoreboard tab opens it in Range mode) |
| `/range/tv` | the TV in Range mode: the swing camera and the session's numbers |
| `/mode`, `/range/shots`, `/range/session`, `/floor/config` | the Play / Range switch and the range session (below) |
| `/manifest.webmanifest`, `/icon-*.png` | installable as an app (no browser bars, Wake Lock on TV displays) |
| `/config` | the ports the pages talk to (bay-api, bay-capture, Ops, bay-tv, bay-floor) and the league page |
| `/data.js` | the dashboard's data layer over `/v1` |
| `/health` | that it is up |

## Swing camera (slow-motion replays)

A USB high-speed camera (a UVC webcam sending MJPEG, e.g. a 1200p / 120 fps global-shutter
one) down the line behind the golfer: about 8 to 10 feet back, in line with the target, at hand
height. `swingcam_server.py` (port 7487) keeps the last 20 seconds of its frames in memory and
saves a clip of every swing:

- **A swing:** a short, sharp burst of movement in front of the camera. The clip runs from 2 s
  before its peak (impact) to 1.5 s after, and is ready about 2 seconds after the swing.
- **GSPro's shot:** bay-api's event stream announces it once the ball stops. It names the swing
  clip it belongs to (player, hole, club, ball speed, carry, club path). If the camera missed
  the swing, the clip is cut from the buffer at the moment GSPro says the ball was hit. A swing
  no shot claims is a practice swing. `[swingcam] trigger` chooses (`both`, `motion`, `shots`).
- **Save last swing** (on `/replay`) saves the last few seconds by hand.

Where the clips show:

- **The TV tab:** each new swing pops up over the picture's corner, looping at ¼ speed, for 30 s
  (a tap hides it). `[replay]` sets the speed, the time, the corner, or turns it off.
- **`/replay`** (the Replay ↗ tab): the player, for the iPad or a second screen. Frame by frame,
  ⅛ to real speed, a jump to impact, the shot's numbers, and the recent swings.
  `/replay?tv` is the same newest swing filling a screen with no buttons.
- **Swing analysis** on `/replay`, worked out from the movement in front of the camera:
  - *Tempo*: backswing and downswing times and their ratio (tour players are near 3 : 1). Also
    on the TV pop-up, the range pages and in the list of swings.
  - *Key positions*: address, top, impact and finish as a strip of stills (tap one to go there),
    and marked on the scrub bar over the swing's motion curve.
  - *Drawing*: lines (with their angle: the shaft, the swing plane, the spine), circles (around
    the head, to see it move) and angles, kept with the clip and shown on every screen.
  - *Compare*: two swings side by side, in step at impact. ☆ Reference makes one swing the one
    others are compared with (it is never deleted).
- **Live view** on `/replay` shows the camera live, to aim it, with a movement meter for setting
  `motion_threshold`.
- **Ball hits only** (the iPad's CAMERA tab, on by default): the TV and `/replay` show a swing by
  themselves only once a ball was hit with it (a GSPro shot, in a round or on the range) or it was
  saved by hand, and play it **once** (Loop on the tab plays it over). The moment of each shot comes from
  GSPro's own log ("Shot Fired!", which bay-capture copies into its database within a fraction of
  a second, `[range] db`), so the swing is named, and replayed, right after the hit, round or range.
  When bay-api or the range (`/range/shots`) reports the shot once the ball stops, its club and carry
  are added to that clip, matched by ball speed. After a swing, nothing else counts as one
  for `swing_cooldown` (3 s), so the follow-through and stepping away are not new swings.
- **Swing zone** (in Live view): drag a box around the golfer and the club's whole swing, and the
  detector watches only that box. A golfer who fills a small part of the picture barely moves the
  whole-picture average, while someone walking near the camera moves a lot of it; inside the box
  it is the other way round. The − / + buttons set the trigger level; both are kept.
- **Skeleton** traces the spine, shoulders, arms, hips and legs on the swing, with the spine's
  tilt and the knee and elbow angles. It runs in the browser (MediaPipe pose, Apache 2.0); the
  model and its code, about 25 MB, are fetched once into `local/pose/` when the server starts, or by hand with
  `python swingcam_server.py --get-pose`. Without it the button says so and nothing else changes.
- **Delay** shows the camera a few seconds behind (2, 3, 5 or 8 s): swing, then turn to the
  screen and watch yourself, no buttons.
- **Overlay**: while comparing, lay the reference swing over this one, see-through, in step at
  impact. **Swing arc** makes one picture of the whole swing, strobe style.
- **Zoom** (pinch, wheel or + / −, drag to move) and a **grid** of guide lines.
- **Favorites and notes**: ☆ a swing to keep it (favorites are never deleted), write a note,
  show only favorites, download the clip or share it from the iPad.
- **What the TV shows** is held by the swing camera (`/api/view`) and set from the iPad remote's
  CAMERA tab: newest swing, delayed or live; the delay; the speed; and skeleton, grid, drawings,
  tempo and the reference's ghost. `/replay?tv` follows it within a second.

```
winget install Gyan.FFmpeg                 # ffmpeg does the camera and the encoding
python swingcam_server.py --list-cameras   # the camera's name, sizes and frame rates
python swingcam_server.py                  # http://<this PC>:7487/
python swingcam_server.py --demo           # a made-up camera and made-up shots, no hardware
```

Set `[swingcam] camera` (and `video_size`, `framerate`, `rotate`) in config.toml. The clips are
in `local/swingcam/`, the newest 5 swings kept (`keep_clips`); ☆ favorites, the reference and clips saved with the button are kept for good. 20 s at 1920x1200 and 120 fps holds about 400 MB of
memory; lower `buffer_seconds` if that is too much (it must outlast a drive's flight and roll).
With an NVIDIA card, `encode = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "23"]` takes the
encoding off the CPU. bay-ops does not start it yet: add it to its `[services.external]`.

## Range practice (Play / Range mode)

Two modes, switched on the iPad's FLOOR tab, the dashboard's **Mode** button, or the range TV's
own buttons (`POST /mode {"mode": "range"}`). The mode is kept over a restart.

- **Play:** the round, as always.
- **Range:** for GSPro's driving range.
  - **The floor** (`/floor`) shows the club and how many balls with it, the last shot's carry, total
    and offline, its ball speed, launch, spin and start line, and the club's averages. The white
    hitting area, its bars, the ball ring and the target line are bay-floor's own settings, so the
    box never moves between modes. A solid **foot alignment line** runs along the golfer's side
    (`[range.floor] foot_offset`, else bay-floor's `[floor.aids] foot_offset` below the ball).
  - **The Scoreboard** (`/range`, for the iPad or any browser): the swing camera, the shot's full
    numbers (carry, total, offline, roll, ball speed, launch, start line, spin, axis, height,
    shape), averages and left-to-right spread by club, every shot in a table (tap one to see its
    swing, at ⅛ to full speed), and where that club's balls landed. The Scoreboard tab goes there
    by itself in Range mode and comes back in Play; `/range?stay` stays put.
  - **The TV tab** shows the swing camera big (the newest swing looping in slow motion, or the
    camera live with `[range.tv] idle = "live"`) with the last shot, the session by club and where
    that club's balls landed. Without the camera it says so and shows the numbers.

The floor page is cast like bay-floor's (Go fullscreen once casting): open `http://<PC>:7485/floor`
for the floor window instead of bay-floor's own address (bay-floor must still run: in Play this page
shows bay-floor's picture, unchanged). Switching modes swaps the picture only, so the cast stays up.

**Where the numbers come from:** GSPro keeps the range session in `currentRound.dat` under RoundID
-1, and bay-capture's course collector stores each snapshot of it (`raw_round_files`). This server
reads the newest range snapshot from bay-capture's database, read-only (`[range] db`). Carry and
total are GSPro's own flight; offline is where the ball landed, left or right of the target line.
**New range session** (iPad or TV) starts the averages again. GSPro names a shot's club only by
its place in the bag: if a club comes up wrong, set it in `[range.clubs]`.

`python scoreboard_server.py --demo-range` makes up shots, to try the pages without GSPro.

## The TV tab's layout

It follows the shape of GSPro's picture, which is never stretched.

- **4:3:** the scoreboard sits beside the picture.
- **16:9 or 16:10:** the picture fills the screen. The ▤ button (bottom right, shown for a few
  seconds after a tap or mouse move) puts the scoreboard beside a smaller picture. Each display
  remembers its choice.

## Where the data comes from

[bay-api](../bay-api)'s `/v1`, read through `web/data.js`, which only renames and regroups the
answers into what the pages draw. It needs bay-capture (collectors and projector),
bay-rules and bay-api running. The Verify page alone reads bay-capture's API.

## Configure

`config.example.toml` has the documented defaults; `config.toml` (git-ignored) this machine's
values (the league embed). Each `[…] port` is the port that service listens on: keep it equal to
that service's own setting. bay-capture's `[ports] scoreboard` holds this service's port.

Wake Lock and "install as app" need a secure origin, so on each Android / DeX device the address
(`http://<PC>:7485`) is added to `chrome://flags` -> "Insecure origins treated as secure". Moving
the pages here changed that origin from `:7480`; bay-capture's old page addresses redirect here.

## The sim launcher

`launcher.py` is the one thing to double-click: a window in the same friendly green look that asks
what to start. Each feature is picked on its own: **GSPro**, **Floor projection**, **Swing camera**,
**iPad control** and **Scoreboard** (the scoreboard or the range history), with presets for
Everything, Range practice, Just GSPro and Last time, and **Play** or **Range**. The addresses of the
picked pages that are opened on another device (swing replay, scoreboard or range history, iPad)
are shown with QR codes, by this PC's address and by its name (`<pc>.local`; many TV browsers
cannot use the name). Set `[launcher] address` to the address reserved in the router; the launcher
warns when the PC's address changes. GSPro alone starts nothing else. The TV beside the sim shows
the camera's TV view when the camera is picked, else the scoreboard or range history. Then, in order:

1. starts the services with bay-ops (`[launcher] services`, its `start_managed.bat`) unless the
   scoreboard already answers, and waits for them;
2. sets the mode (`POST /mode`; Range also starts a fresh range session);
3. opens the floor page (`/floor`) and the TV page (`/tv`) full screen on their own screens, unless
   they are already open;
4. starts GSPro last, unless it is already running.

Launching again while the sim is running only switches the mode. The window closes itself once
everything is up.

    powershell -ExecutionPolicy Bypass -File install_launcher.ps1   # the "Golf Sim" desktop shortcut
    python launcher.py --list-displays    # the screens, numbered as the launcher numbers them
    python launcher.py --identify         # each screen shows its number for 8 seconds
    python launcher.py --mode range       # no window: straight into a mode (a scheduled task, say)
    python launcher.py --mode play --features gspro,floor   # only some features

Which page goes on which screen: the launcher's **Screens** button (it can flash each screen's
number on the screen itself) saves the choice to `local/launcher.json` by each monitor's own ID (Windows renumbers screens between restarts); the defaults are in
`[launcher.windows.*]`. GSPro chooses its own screen in its settings. Screen positions are taken in
real pixels; if a page lands on the wrong screen with Windows display scaling above 100%, set that
screen's scaling to 100%. A log is kept in `local/launcher.log`.

## Demo without GSPro

`python tests/run_fixtures.py --demo` in bay-capture builds a demo database and prints how to
serve bay-api over it and these pages together (`GSPRO_SCOREBOARD_CONFIG=local\demo\scoreboard.toml`,
port 7495).

## Network

Listens on your home network, with no password: anything on that network can open the pages. Do not
forward the port or use guest or public Wi-Fi. Web pages outside the suite are refused
(`webguard.py`); see "Your home network only" in
[bay-capture](../bay-capture/README.md).

## Used by

[bay-ops](../bay-ops) starts and watches it (`[services.external.scoreboard]`) and opens the
Chrome windows on it (`start_managed.bat`, `open_windows.py`).

## Licence

Copyright (C) 2026 hunbelievable.

Code: [GNU AGPL-3.0-or-later](LICENSE). Writing and measurements (this README and `docs/`): [CC BY-SA 4.0](LICENSE-DOCS).
Use it, change it, share it. Anything built from it must be released under the same terms, with its source,
including a modified copy that is run as a hosted service.

GSPro, Uneekor and SGT are trademarks of their respective owners. This project is
independent and not affiliated with or endorsed by any of them.
