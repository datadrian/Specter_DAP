"""Real camera video source: RTSP pulled by OpenCV/FFmpeg on a reader thread.

The reader always holds the newest decoded frame so processing never falls behind
real time; consumers wait on a sequence number.
"""
import logging
import os
import threading
import time

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
import cv2  # noqa: E402

log = logging.getLogger("ufodap.source")


def rtsp_url(cam_cfg, redact=False):
    r = cam_cfg["rtsp"]
    pw = "****" if redact else r["password"]
    auth = f"{r['user']}:{pw}@" if r.get("user") else ""
    return f"rtsp://{auth}{r['host']}:{r['port']}{r['path']}"


class RTSPSource(threading.Thread):
    simulated = False

    def __init__(self, cam_cfg, name):
        super().__init__(daemon=True, name=f"rtsp-{name}")
        self.url = rtsp_url(cam_cfg)
        self.label = rtsp_url(cam_cfg, redact=True)
        self.cond = threading.Condition()
        self.frame, self.seq, self.ts = None, 0, 0.0
        self.running = True
        self.connected = False
        self.fps_meas = 0.0
        self.native_res = (0, 0)
        self.error = ""
        self.reconnects = 0
        self.opened = 0

    def run(self):
        while self.running:
            cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG,
                                   [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 6000])
            if not cap.isOpened():
                self.connected = False
                self.error = "cannot open stream"
                log.warning("%s: cannot open %s, retrying", self.name, self.label)
                time.sleep(3)
                continue
            self.connected, self.error = True, ""
            self.opened += 1
            self.reconnects = max(0, self.opened - 1)
            log.info("%s: streaming %s", self.name, self.label)
            t_fps, n_fps = time.time(), 0
            while self.running:
                ok, f = cap.read()
                if not ok:
                    self.error = "stream read failed"
                    log.warning("%s: read failed, reconnecting", self.name)
                    break
                now = time.time()
                with self.cond:
                    self.frame, self.ts = f, now
                    self.seq += 1
                    self.native_res = (f.shape[1], f.shape[0])
                    self.cond.notify_all()
                n_fps += 1
                if now - t_fps >= 1.0:
                    self.fps_meas = n_fps / (now - t_fps)
                    t_fps, n_fps = now, 0
            cap.release()
            self.connected = False
            time.sleep(1)

    def read(self, after_seq, timeout=1.0):
        """Returns (seq, ts, proc_frame, full_frame, meta) or None on timeout."""
        with self.cond:
            self.cond.wait_for(lambda: self.seq > after_seq or not self.running, timeout)
            if self.seq <= after_seq or self.frame is None:
                return None
            return self.seq, self.ts, None, self.frame, {"simulated": False}

    def stop(self):
        self.running = False
