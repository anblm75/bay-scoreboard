"""bay-scoreboard's swing camera service: records a slow-motion clip of every swing.

    python swingcam_server.py                  # http://<this PC>:7487/
    python swingcam_server.py --list-cameras   # the cameras ffmpeg sees, and their modes (Windows)
    python swingcam_server.py --demo           # a made-up camera and made-up shots, for trying it

Needs ffmpeg on PATH (or [swingcam] ffmpeg). The pages that show the clips are the
scoreboard's: /replay (the replay page, for the TV or an iPad) and the TV tab, which pops each
new swing up over the picture. How it works: swingcam.py.

    /api/status            camera, swing detector and shots, and the newest clip
    /api/clips?limit=N     the newest clips, newest first;   /api/clips/<id>   one clip
    /clips/<id>/clip.mp4   the clip (byte ranges, so Safari plays it);  /clips/<id>/poster.jpg
    /live.mjpg             the camera live, ~15 fps, for aiming it
    /clips/<id>/key-<address|top|impact|finish>.jpg   the swing's key positions, small
    POST /api/capture      save the last few seconds now (?seconds=N)
    POST /api/clips/<id>/drawings  {"shapes": [...]}  the lines, circles and angles drawn on it
    POST /api/reference    {"id": ...}   the swing to compare others with (null clears it)
    /health
"""
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import scoreboard_config as cfg
import swingcam
import webguard

ROOT = Path(__file__).resolve().parent
FILES = {"clip.mp4": "video/mp4", "poster.jpg": "image/jpeg",
         **{"key-%s.jpg" % k: "image/jpeg" for k in ("address", "top", "impact", "finish")}}


def settings():
    s = dict(cfg.get("swingcam", {}))
    clips = Path(s.get("clips_dir") or swingcam.DEFAULTS["clips_dir"])
    s["clips_dir"] = str(clips if clips.is_absolute() else ROOT / clips)
    return s


def make_handler(cam, page_ports=()):
    class Handler(webguard.Guard, BaseHTTPRequestHandler):
        PEER_PORTS = tuple(page_ports)
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.cors_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, code, message):
            self._json({"error": {"code": code, "message": message}}, code)

        def do_OPTIONS(self):
            self.send_response(204)
            self.cors_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            parts = [p for p in url.path.split("/") if p]
            if url.path == "/health":
                return self._json({"ok": True, "camera": cam.status()["camera"]["state"]})
            if url.path == "/api/status":
                return self._json(cam.status())
            if parts[:2] == ["api", "clips"]:
                if len(parts) == 2:
                    limit = max(1, min(500, int((q.get("limit") or ["50"])[0] or 50)))
                    return self._json({"data": cam.store.recent(limit)})
                clip = cam.store.get(parts[2]) if len(parts) == 3 else None
                return self._json(clip) if clip else self._error(404, "No clip with that id.")
            if len(parts) == 3 and parts[0] == "clips" and parts[2] in FILES:
                path = cam.store.path(parts[1], parts[2])
                if path is None or not path.is_file():
                    return self._error(404, "No such file.")
                return self._file(path, FILES[parts[2]])
            if url.path == "/live.mjpg":
                return self._live(float((q.get("fps") or ["15"])[0] or 15))
            if url.path == "/live.jpg":
                latest = cam.ring.latest()
                if not latest:
                    return self._error(503, "The camera is not sending pictures.")
                return self._bytes(swingcam.ensure_dht(latest[1]), "image/jpeg")
            if url.path == "/":
                return self._json({"service": "bay-scoreboard swing camera",
                                   "replay page": "the scoreboard's /replay"})
            self._error(404, "Not found.")

        def do_POST(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if 0 < length <= 65536 else b""
            parts = [p for p in url.path.split("/") if p]
            if parts[:2] == ["api", "clips"] and len(parts) == 4 and parts[3] == "drawings":
                try:
                    shapes = swingcam.clean_drawings(json.loads(body or b"{}").get("shapes"))
                except (ValueError, AttributeError):
                    shapes = None
                if shapes is None:
                    return self._error(400, "Send {\"shapes\": [...]}: lines, circles and angles.")
                meta = cam.store.update(parts[2], drawings=shapes)
                return self._json(meta) if meta else self._error(404, "No clip with that id.")
            if url.path == "/api/reference":
                try:
                    cid = json.loads(body or b"{}").get("id")
                except (ValueError, AttributeError):
                    return self._error(400, "Send {\"id\": ...}.")
                if not cam.store.set_reference(cid):
                    return self._error(404, "No clip with that id.")
                return self._json({"reference": cam.store.reference()})
            if url.path == "/api/capture":
                if not cam.ring.latest():
                    return self._error(503, "The camera is not sending pictures.")
                seconds = float((q.get("seconds") or ["0"])[0] or 0) or None
                return self._json({"id": cam.capture_now(seconds)})
            self._error(404, "Not found.")

        def _bytes(self, body, ctype):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.cors_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path, ctype):
            """The file, or the byte range asked for: Safari will not play a video without."""
            size = path.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("Range", "")
            partial = rng.startswith("bytes=")
            if partial:
                try:
                    a, b = rng[6:].split(",")[0].split("-")
                    if a:
                        start, end = int(a), min(int(b), size - 1) if b else size - 1
                    else:
                        start = max(0, size - int(b))
                except ValueError:
                    partial = False
                    start, end = 0, size - 1
                if partial and (start > end or start >= size):
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "public, max-age=86400")   # a clip never changes
            if partial:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.cors_headers()
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            if self.command == "HEAD":
                return
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def do_HEAD(self):
            self.do_GET()

        def _live(self, fps):
            fps = max(1.0, min(30.0, fps))
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.cors_headers()
            self.end_headers()
            self.close_connection = True
            last = 0.0
            try:
                while True:
                    with cam.ring.new_frame:
                        cam.ring.new_frame.wait(timeout=2)
                    latest = cam.ring.latest()
                    if not latest or latest[0] <= last:
                        continue
                    last = latest[0]
                    jpeg = swingcam.ensure_dht(latest[1])
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                     % len(jpeg) + jpeg + b"\r\n")
                    time.sleep(1.0 / fps)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    return Handler


def list_cameras(ffmpeg):
    if sys.platform != "win32":
        print("Listing cameras is for Windows (DirectShow). On Linux: v4l2-ctl --list-devices,")
        print("and  ffmpeg -f v4l2 -list_formats all -i /dev/video0  for the modes.")
        return
    names = swingcam.list_dshow_cameras(ffmpeg)
    if not names:
        print("ffmpeg sees no camera. Is it plugged in, and is ffmpeg installed?")
    for name in names:
        print('"%s"' % name)
        for codec, w, h, fps in swingcam.list_dshow_modes(name, ffmpeg):
            print("    %-8s %4dx%-4d up to %g fps" % (codec, w, h, fps))
    print("\nPut the name in config.toml under [swingcam] camera = \"...\" (and video_size, framerate).")


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="The swing camera service (see the module docstring).")
    ap.add_argument("--port", type=int, help="override [swingcam] port")
    ap.add_argument("--demo", action="store_true", help="a made-up camera and made-up shots")
    ap.add_argument("--list-cameras", action="store_true", help="the cameras ffmpeg sees, and their modes")
    args = ap.parse_args(argv)
    s = settings()
    if args.list_cameras:
        return list_cameras(s.get("ffmpeg", "ffmpeg"))
    if args.demo:
        s.update(source="demo", framerate=120, clips_dir=str(ROOT / "local" / "swingcam-demo"))
    cam = swingcam.SwingCam(s)
    cam.start(api_port=None if args.demo else cfg.get("api.port"), api_token=s.get("api_token", ""),
              demo_shots=args.demo)
    port = args.port or s.get("port", 7487)
    pages = tuple(s.get("page_ports", (cfg.get("server.port"), 7484)))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(cam, pages))
    server.daemon_threads = True
    print("bay-scoreboard swing camera: http://localhost:%d/  (clips in %s)" % (port, s["clips_dir"]),
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if cam.camera:
            cam.camera.stop()


if __name__ == "__main__":
    main()
