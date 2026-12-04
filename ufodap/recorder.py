"""Event recording.

An event folder holds everything collected while a trigger was active:
  <cam>_annotated.mp4   video with the text overlay (PTZ, FOV, frame no, time, target)
  <cam>_raw.mp4         untouched camera stream (real cameras; stream copy, full quality)
  <cam>_path.mp4        path of target detections, circles at sharp turns
  <cam>_track.csv       per-frame PTZ and target values
  frames/               full-resolution JPEG frames every N frames
  triangulation.csv, air_traffic.csv, rf_spectrum.csv, sensors.csv, weather.csv
  system_config.json    the configuration in force; event.json the summary
Folder names gain tags (SHARPTURN, TRI, ADSB, UNID, SIM) once the event closes.
"""
import csv
import datetime
import glob
import json
import logging
import math
import os
import queue
import shutil
import subprocess
import threading
import time

import cv2
import numpy as np

log = logging.getLogger("ufodap.rec")
NOWIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def utc_iso(t, ms=True):
    d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z" if ms else d.strftime("%Y-%m-%dT%H:%M:%SZ")


def encoder_args(codec, crf):
    if codec == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", str(crf)]
    if codec == "libx264":
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf)]
    return ["-c:v", codec]


class ClipWriter(threading.Thread):
    """Feeds JPEG frames to ffmpeg at a constant frame rate (duplicating to fill gaps)."""

    def __init__(self, ffmpeg, path, fps, codec="libx264", crf=23):
        super().__init__(daemon=True, name=f"clip-{os.path.basename(path)}")
        self.path, self.fps = path, fps
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "image2pipe", "-c:v", "mjpeg",
               "-framerate", str(fps), "-i", "-", *encoder_args(codec, crf), "-pix_fmt", "yuv420p",
               "-movflags", "+faststart", path]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NOWIN)
        self.q = queue.Queue(maxsize=600)
        self.t0 = None
        self.written = 0
        self.dropped = 0
        self.start()

    def push(self, ts, jpeg):
        try:
            self.q.put_nowait((ts, jpeg))
        except queue.Full:
            self.dropped += 1

    def close(self):
        self.q.put(None)

    def run(self):
        try:
            while True:
                item = self.q.get()
                if item is None:
                    break
                ts, jpg = item
                if self.t0 is None:
                    self.t0 = ts
                n = int(round((ts - self.t0) * self.fps)) + 1 - self.written
                if self.written == 0:
                    n = 1
                n = min(n, self.fps * 2)
                for _ in range(max(0, n)):
                    self.proc.stdin.write(jpg)
                self.written += max(0, n)
            self.proc.stdin.close()
        except (BrokenPipeError, OSError) as e:
            log.error("clip writer %s: %s", self.path, e)
        err = self.proc.communicate()[1]
        if self.proc.returncode:
            log.error("ffmpeg failed for %s: %s", self.path, (err or b"")[-300:])


class RawSegmentBuffer(threading.Thread):
    """Continuously stream-copies a real camera into short .ts segments so any event
    can be exported later at full native quality, including the pre-trigger time."""

    SEG_S = 2

    def __init__(self, ffmpeg, url, work_dir, keep_s=400):
        super().__init__(daemon=True, name="raw-seg")
        self.ffmpeg, self.url, self.dir, self.keep_s = ffmpeg, url, work_dir, keep_s
        os.makedirs(work_dir, exist_ok=True)
        self.running = True
        self.proc = None

    def run(self):
        pattern = os.path.join(self.dir, "seg_%Y%m%d_%H%M%S.ts")
        while self.running:
            cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", self.url,
                   "-map", "0:v", "-c", "copy", "-f", "segment", "-segment_time", str(self.SEG_S),
                   "-reset_timestamps", "1", "-strftime", "1", pattern]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         creationflags=NOWIN)
            while self.running and self.proc.poll() is None:
                self._cleanup()
                time.sleep(5)
            if self.running:
                time.sleep(3)

    def _segments(self):
        out = []
        for p in sorted(glob.glob(os.path.join(self.dir, "seg_*.ts"))):
            try:
                t = time.mktime(time.strptime(os.path.basename(p)[4:19], "%Y%m%d_%H%M%S"))
                out.append((t, p))
            except ValueError:
                pass
        return out

    def _cleanup(self):
        now = time.time()
        for t, p in self._segments():
            if now - t > self.keep_s:
                try:
                    os.remove(p)
                except OSError:
                    pass

    def export(self, t0, t1, out_path):
        """Concatenate segments covering [t0, t1] (blocks until they are closed)."""
        while time.time() < t1 + self.SEG_S * 2 + 1:
            time.sleep(0.5)
        segs = self._segments()
        pick = [p for i, (t, p) in enumerate(segs)
                if t <= t1 and (segs[i + 1][0] if i + 1 < len(segs) else t + self.SEG_S * 3) >= t0]
        if not pick:
            return False
        lst = out_path + ".txt"
        with open(lst, "w") as f:
            for p in pick:
                f.write(f"file '{p.replace(os.sep, '/')}'\n")
        r = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                            "-i", lst, "-c", "copy", "-movflags", "+faststart", out_path],
                           capture_output=True, creationflags=NOWIN)
        os.remove(lst)
        return r.returncode == 0

    def stop(self):
        self.running = False
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


TRACK_COLS = ["utc", "unix_t", "frame_no", "state", "target_id", "px", "py", "box_w", "box_h", "target_az",
              "target_el", "ang_rate_dps", "cam_az", "cam_el", "zoom", "hfov", "ptz_active", "classification"]


class EventRecorder:
    def __init__(self, cfg, data_dir, ffmpeg, event_id, t_start, reason, simulated, project="project"):
        self.cfg = cfg
        self.rc = cfg["record"]
        self.ffmpeg = ffmpeg
        self.id = event_id
        self.t_start = t_start
        self.t_end = None
        self.reason = reason
        self.simulated = simulated
        day = datetime.datetime.fromtimestamp(t_start, datetime.timezone.utc).strftime("%Y-%m-%d")
        self.parent = os.path.join(data_dir, "projects", project, day)
        self.dir = os.path.join(self.parent, event_id)
        os.makedirs(os.path.join(self.dir, "frames"), exist_ok=True)
        self.writers, self.csvs, self.files = {}, {}, {}
        self.frame_counts = {}
        self.saver_q = queue.Queue(maxsize=60)
        self.saver = threading.Thread(target=self._saver, daemon=True)
        self.saver.start()
        self.tri_rows = []
        self.air_rows = []
        self.log = [(t_start, f"EVENT OPEN: {reason}")]
        self.thumb = None      # best annotated frame of the target, chosen by the mission
        self.last_jpeg = None
        self.lock = threading.Lock()
        with open(os.path.join(self.dir, "system_config.json"), "w", encoding="utf-8") as f:
            json.dump(_redact(cfg), f, indent=2)

    def add_camera(self, cam_id, preroll):
        if self.ffmpeg:
            w = ClipWriter(self.ffmpeg, os.path.join(self.dir, f"{cam_id}_annotated.mp4"), self.rc["fps"],
                           self.rc["codec"], self.rc["crf"])
            for ts, jpg in preroll:
                w.push(ts, jpg)
            self.writers[cam_id] = w
        fh = open(os.path.join(self.dir, f"{cam_id}_track.csv"), "w", newline="", encoding="utf-8")
        self.files[cam_id] = fh
        self.csvs[cam_id] = csv.writer(fh)
        self.csvs[cam_id].writerow(TRACK_COLS)
        self.frame_counts[cam_id] = 0

    def on_frame(self, cam_id, ts, jpeg, raw_frame, row):
        with self.lock:
            if cam_id not in self.csvs:
                return
            if cam_id in self.writers:
                self.writers[cam_id].push(ts, jpeg)
            if self.last_jpeg is None or cam_id == next(iter(self.csvs)):
                self.last_jpeg = jpeg
            self.csvs[cam_id].writerow(row)
            self.frame_counts[cam_id] += 1
            n = self.frame_counts[cam_id]
        if raw_frame is not None and self.rc["frame_interval"] > 0 and n % self.rc["frame_interval"] == 1:
            try:
                self.saver_q.put_nowait((os.path.join(self.dir, "frames", f"{cam_id}_{n:06d}.jpg"), raw_frame))
            except queue.Full:
                pass

    def _saver(self):
        while True:
            item = self.saver_q.get()
            if item is None:
                return
            cv2.imwrite(item[0], item[1], [cv2.IMWRITE_JPEG_QUALITY, 92])

    def add_log(self, t, msg):
        self.log.append((t, msg))

    # ------------------------------------------------------------ finalize
    def finish(self, t_end, summary, rf, sensors, weather, raw_buffers, track_histories, on_done):
        self.t_end = t_end
        th = threading.Thread(target=self._finalize, daemon=True, name=f"final-{self.id}",
                              args=(summary, rf, sensors, weather, raw_buffers, track_histories, on_done))
        th.start()
        return th

    def _finalize(self, summary, rf, sensors, weather, raw_buffers, track_histories, on_done):
        t0 = self.t_start - self.rc["pre_s"]
        with self.lock:
            writers = list(self.writers.values())
            for fh in self.files.values():
                fh.close()
            self.csvs = {}
        for w in writers:
            w.close()
        for w in writers:
            w.join(timeout=120)
        self.saver_q.put(None)
        self.saver.join(timeout=30)
        try:
            self._write_tables(t0, rf, sensors, weather)
        except Exception:
            log.exception("writing event tables")
        if self.ffmpeg and self.rc.get("path_video"):
            for cam_id, hist in track_histories.items():
                try:
                    render_path_video(self.ffmpeg, os.path.join(self.dir, f"{cam_id}_path.mp4"), hist,
                                      summary["cameras"].get(cam_id, {}).get("turns", []), cam_id, self.rc["fps"],
                                      self.simulated)
                except Exception:
                    log.exception("path video")
        for cam_id, buf in raw_buffers.items():
            try:
                buf.export(t0, self.t_end, os.path.join(self.dir, f"{cam_id}_raw.mp4"))
            except Exception:
                log.exception("raw export")
        try:
            jpg = self.thumb or self.last_jpeg
            if jpg:
                img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                h, w = img.shape[:2]
                cv2.imwrite(os.path.join(self.dir, "thumb.jpg"), cv2.resize(img, (480, int(480 * h / w)),
                                                                            interpolation=cv2.INTER_AREA),
                            [cv2.IMWRITE_JPEG_QUALITY, 82])
        except Exception:
            log.exception("thumbnail")
        tags = summary.get("tags", [])
        summary["files"] = sorted(os.path.relpath(p, self.dir).replace(os.sep, "/")
                                  for p in glob.glob(os.path.join(self.dir, "**", "*"), recursive=True)
                                  if os.path.isfile(p))
        summary["log"] = [{"utc": utc_iso(t), "msg": m} for t, m in self.log]
        with open(os.path.join(self.dir, "event.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2, default=_json_default)
        final_dir = self.dir
        if tags:
            final_dir = self.dir + "_" + "_".join(tags)
            try:
                os.replace(self.dir, final_dir)
            except OSError:
                final_dir = self.dir
        log.info("event %s closed -> %s", self.id, final_dir)
        on_done(self.id, final_dir, summary)

    def _write_tables(self, t0, rf, sensors, weather):
        if self.tri_rows:
            with open(os.path.join(self.dir, "triangulation.csv"), "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["utc", "unix_t", "east_m", "north_m", "up_m", "lat", "lon", "alt_msl_m", "range_a_m",
                            "range_b_m", "miss_m", "convergence_deg", "speed_mps", "quality"])
                w.writerows(self.tri_rows)
        if self.air_rows:
            with open(os.path.join(self.dir, "air_traffic.csv"), "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["utc", "hex", "callsign", "lat", "lon", "alt_ft", "gs_kt", "track", "squawk",
                            "az_from_A", "el_from_A", "range_A_km"])
                w.writerows(self.air_rows)
        if rf is not None:
            rows = rf.rows_since(t0)
            if rows:
                with open(os.path.join(self.dir, "rf_spectrum.csv"), "w", newline="") as f:
                    w = csv.writer(f)
                    c = rf.c
                    w.writerow([f"settings: trigger_db={c['trigger_db']} f_min_mhz={c['f_start_mhz']} "
                                f"f_max_mhz={c['f_stop_mhz']} gain_db={c['gain_db']} source={rf.status}"])
                    w.writerow(["utc"] + [f"{f:.2f}MHz" for f in rf.freqs])
                    for t, r in rows:
                        w.writerow([utc_iso(t)] + [f"{v:.1f}" for v in r])
        if sensors is not None:
            rows = sensors.rows_since(t0)
            if rows:
                keys = sorted({k for _, d in rows for k in d})
                with open(os.path.join(self.dir, "sensors.csv"), "w", newline="") as f:
                    w = csv.writer(f)
                    w.writerow(["utc"] + keys)
                    for t, d in rows:
                        w.writerow([utc_iso(t)] + [d.get(k, "") for k in keys])
        if weather is not None and weather.history:
            rows = list(weather.history)
            keys = sorted({k for _, d in rows for k in d})
            with open(os.path.join(self.dir, "weather.csv"), "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["utc", "source"] + keys)
                for t, d in rows[-20:]:
                    w.writerow([utc_iso(t), weather.status] + [d.get(k, "") for k in keys])


def _redact(cfg, deep=True):
    """Copy of the config safe to store with recordings: no camera password, remote PIN or push topic.
    deep=False keeps the PIN and topic (for the local operator's own settings screen)."""
    c = json.loads(json.dumps(cfg))
    for cam in c.get("cameras", []):
        if cam.get("rtsp", {}).get("password"):
            cam["rtsp"]["password"] = "****"
    if deep:
        if c.get("remote", {}).get("pin"):
            c["remote"]["pin"] = "****"
        if c.get("notify", {}).get("ntfy_topic"):
            c["notify"]["ntfy_topic"] = "****"
    return c


def _json_default(o):
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    return str(o)


def render_path_video(ffmpeg, path, hist, turns, cam_id, fps, simulated, size=(1280, 720)):
    """Animated plot of the target's az/el path; sharp turns get a circle."""
    if len(hist) < 4:
        return
    W, H = size
    ts = np.array([h[0] for h in hist])
    az0 = hist[0][1]
    az = np.array([((h[1] - az0 + 180) % 360) - 180 for h in hist])
    el = np.array([h[2] for h in hist])
    pad = 0.15
    span = max(np.ptp(az), np.ptp(el), 0.2)
    cx, cy = (az.max() + az.min()) / 2, (el.max() + el.min()) / 2
    scale = min(W, H - 120) / (span * (1 + 2 * pad))
    X = (W / 2 + (az - cx) * scale).astype(int)
    Y = ((H + 60) / 2 - (el - cy) * scale).astype(int)
    w = ClipWriter(ffmpeg, path, fps)
    n_frames = int(min(60 * fps, max(fps * 3, (ts[-1] - ts[0]) * fps)))
    turn_ts = [t[0] for t in turns]
    base = np.zeros((H, W, 3), np.uint8)
    base[:] = (14, 10, 8)
    step = 10 ** math.floor(math.log10(span / 4 + 1e-9))
    for g in np.arange(math.floor((cx - span) / step) * step, cx + span, step):
        x = int(W / 2 + (g - cx) * scale)
        cv2.line(base, (x, 60), (x, H), (40, 36, 30), 1)
        cv2.putText(base, f"{(g + az0) % 360:.2f}", (x + 3, H - 8), cv2.FONT_HERSHEY_PLAIN, 0.9, (90, 90, 80), 1)
    for g in np.arange(math.floor((cy - span) / step) * step, cy + span, step):
        y = int((H + 60) / 2 - (g - cy) * scale)
        cv2.line(base, (0, y), (W, y), (40, 36, 30), 1)
        cv2.putText(base, f"{g:.2f}", (4, y - 3), cv2.FONT_HERSHEY_PLAIN, 0.9, (90, 90, 80), 1)
    for i in range(n_frames):
        tt = ts[0] + (ts[-1] - ts[0]) * i / max(1, n_frames - 1)
        k = int(np.searchsorted(ts, tt, side="right"))
        img = base.copy()
        cv2.rectangle(img, (0, 0), (W, 56), (24, 18, 14), -1)
        cv2.putText(img, f"UFO DAP  PATH OF TARGET DETECTIONS  {cam_id.upper()}", (16, 24),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (230, 220, 120), 1, cv2.LINE_AA)
        cv2.putText(img, f"{utc_iso(tt)}   AZ/EL degrees   turns >= threshold circled"
                    + ("   [SIMULATION]" if simulated else ""), (16, 46), cv2.FONT_HERSHEY_PLAIN, 1.0,
                    (160, 160, 150), 1, cv2.LINE_AA)
        if k >= 2:
            pts = np.stack([X[:k], Y[:k]], 1).reshape(-1, 1, 2)
            cv2.polylines(img, [pts], False, (60, 200, 255), 2, cv2.LINE_AA)
            cv2.circle(img, (int(X[k - 1]), int(Y[k - 1])), 5, (255, 255, 255), -1, cv2.LINE_AA)
        for tt_turn, taz, tel, ang in turns:
            if tt_turn <= tt:
                j = int(np.searchsorted(ts, tt_turn))
                j = min(j, len(X) - 1)
                cv2.circle(img, (int(X[j]), int(Y[j])), 18, (80, 80, 255), 2, cv2.LINE_AA)
                cv2.putText(img, f"{ang:.0f} deg", (int(X[j]) + 20, int(Y[j]) - 8), cv2.FONT_HERSHEY_PLAIN, 1.0,
                            (120, 120, 255), 1, cv2.LINE_AA)
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        w.push(ts[0] + i / fps, jpg.tobytes())
    w.close()
    w.join(timeout=120)
