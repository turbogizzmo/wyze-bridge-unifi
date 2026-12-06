#!/usr/bin/env python3
"""Local motion detection on a bridge stream, for cameras whose motion only
reaches the Wyze cloud (e.g. the Bulb Cam Pro over Agora).

Reads the stream from the bridge's MediaMTX with ffmpeg as small grayscale
frames, compares each frame with the one DIFF_GAP frames earlier inside a
zone, and calls a webhook (e.g. a Home Assistant webhook trigger) when
something moves. Everything stays on the local network.

Lighting changes are ignored: the per-frame mean change in the zone is
subtracted first, and a change covering more than MAX_FRACTION of the zone
or a zone-wide brightness jump larger than LIGHT_MEAN, is treated as a light
switching (the Bulb Cam Pro's own light changes color) rather than motion.

Settings (environment):
  RTSP_URL       stream to watch (required)
  LISTEN_PORT    serve motion events over HTTP on this port (default 8765, 0 = off):
                   GET /events  a Server-Sent Events stream, one "motion" event
                                per detection plus a comment line every 15 s
                   GET /status  JSON with the last motion time
                 Home Assistant opens /events itself, so this works even when
                 the camera's network may not open connections to HA.
  WEBHOOK_URL    URL to POST {"camera", "fraction", "ts"} to on motion (optional)
  CAMERA_NAME    name sent with the webhook (default "camera")
  WIDTH, HEIGHT  analysis size (default 160x90)
  FPS            analysis frame rate (default 5)
  ZONE           x1,y1,x2,y2 as fractions of the frame (default whole frame)
  EXCLUDE        ;-separated x1,y1,x2,y2 boxes to ignore (e.g. the timestamp)
  PIXEL_DELTA    per-pixel change in gray levels that counts (default 22)
  MIN_FRACTION   share of zone pixels that must change (default 0.006)
  MAX_FRACTION   above this the change is lighting, not motion (default 0.35)
  LIGHT_MEAN     a zone-wide brightness shift above this many gray levels in
                 one frame is lighting, not motion (default 10)
  CONFIRM        consecutive frames above MIN_FRACTION needed (default 2)
  DIFF_GAP       compare with the frame this many frames back (default 2)
  COOLDOWN       minimum seconds between webhook calls (default 2)
  LIGHT_SETTLE   seconds to ignore after a lighting change (default 3)
  DEBUG          1 to print the change fraction of every frame
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def env(name, default=None, cast=str):
    value = os.environ.get(name)
    return cast(value) if value not in (None, "") else default


RTSP_URL = env("RTSP_URL")
WEBHOOK_URL = env("WEBHOOK_URL")
CAMERA = env("CAMERA_NAME", "camera")
W, H = env("WIDTH", 160, int), env("HEIGHT", 90, int)
FPS = env("FPS", 5, float)
PIXEL_DELTA = env("PIXEL_DELTA", 22, int)
MIN_FRACTION = env("MIN_FRACTION", 0.006, float)
MAX_FRACTION = env("MAX_FRACTION", 0.35, float)
LIGHT_MEAN = env("LIGHT_MEAN", 10, float)
CONFIRM = env("CONFIRM", 2, int)
DIFF_GAP = env("DIFF_GAP", 2, int)
COOLDOWN = env("COOLDOWN", 2, float)
LIGHT_SETTLE = env("LIGHT_SETTLE", 3, float)
DEBUG = env("DEBUG", "0") == "1"
LISTEN_PORT = env("LISTEN_PORT", 8765, int)

_listeners = set()
_listeners_lock = threading.Lock()
_last_motion = {"ts": None, "fraction": None}


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def box(text):
    x1, y1, x2, y2 = (float(v) for v in text.split(","))
    return int(x1 * W), int(y1 * H), int(x2 * W), int(y2 * H)


def zone_indexes():
    x1, y1, x2, y2 = box(env("ZONE", "0,0,1,1"))
    excludes = [box(b) for b in env("EXCLUDE", "").split(";") if b.strip()]
    idx = []
    for y in range(max(0, y1), min(H, y2)):
        for x in range(max(0, x1), min(W, x2)):
            if not any(ex1 <= x < ex2 and ey1 <= y < ey2 for ex1, ey1, ex2, ey2 in excludes):
                idx.append(y * W + x)
    return idx


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/status":
            body = json.dumps({"camera": CAMERA, "last_motion": _last_motion,
                               "listeners": len(_listeners)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/events":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        q = queue.Queue(maxsize=50)
        with _listeners_lock:
            _listeners.add(q)
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    msg = ": keepalive\n\n"
                self.wfile.write(msg.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with _listeners_lock:
                _listeners.discard(q)

    def log_message(self, fmt, *args):
        if DEBUG:
            log("http " + fmt % args)


def serve():
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"serving motion events on port {LISTEN_PORT}")


def send(fraction):
    _last_motion.update(ts=time.time(), fraction=round(fraction, 4))
    data = json.dumps({"camera": CAMERA, "fraction": round(fraction, 4), "ts": time.time()})
    with _listeners_lock:
        for q in list(_listeners):
            try:
                q.put_nowait(f"event: motion\ndata: {data}\n\n")
            except queue.Full:
                pass
    if not WEBHOOK_URL:
        return
    body = data.encode()
    req = urllib.request.Request(WEBHOOK_URL, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=3).read()
    except Exception as err:  # keep watching even if HA is down
        log(f"webhook failed: {err}")


def frames():
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
           "-i", RTSP_URL, "-an", "-vf", f"fps={FPS},scale={W}:{H},format=gray",
           "-f", "rawvideo", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    size = W * H
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                return
            yield buf
    finally:
        proc.kill()
        proc.wait()


def watch(idx):
    history = deque(maxlen=DIFF_GAP)
    n = len(idx)
    streak = 0
    last_sent = 0.0
    settle_until = 0.0
    last_light = 0.0
    for frame in frames():
        if len(history) == DIFF_GAP:
            ref = history[0]
            diffs = [frame[i] - ref[i] for i in idx]
            mean = sum(diffs) / n
            changed = sum(1 for d in diffs if abs(d - mean) > PIXEL_DELTA)
            fraction = changed / n
            now = time.time()
            if fraction > MAX_FRACTION or abs(mean) > LIGHT_MEAN:
                settle_until = now + LIGHT_SETTLE
                streak = 0
                tag = "light"
            elif now < settle_until:
                streak = 0
                tag = "settle"
            elif fraction >= MIN_FRACTION:
                streak += 1
                tag = "move"
            else:
                streak = 0
                tag = ""
            if DEBUG:
                log(f"{fraction:.4f} mean={mean:+.1f} {tag}")
            elif tag == "light" and now - last_light > 10:
                last_light = now
                log(f"lighting change ignored ({fraction:.3f}, mean {mean:+.1f})")
            if streak >= CONFIRM and now - last_sent >= COOLDOWN:
                last_sent = now
                log(f"motion {fraction:.4f}")
                send(fraction)
        history.append(frame)


def main():
    if not RTSP_URL:
        sys.exit("RTSP_URL is required")
    idx = zone_indexes()
    if LISTEN_PORT:
        serve()
    log(f"watching {CAMERA}: {len(idx)} zone pixels at {W}x{H} {FPS} fps")
    while True:
        try:
            watch(idx)
        except Exception as err:
            log(f"stream error: {err}")
        log("stream ended, reconnecting in 5 s")
        time.sleep(5)


if __name__ == "__main__":
    main()
