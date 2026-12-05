"""Data Acquisition Unit: one camera's pipeline (video -> detect -> track -> PTZ follow -> overlay)."""
import logging
import math
import threading
import time
from collections import deque

import cv2
import numpy as np

from . import geo, hud, osdclean
from .detect import SkyDetector
from .track import MultiTracker, TargetLock
from .viewer import ViewRenderer

log = logging.getLogger("ufodap.dau")


class DAU(threading.Thread):
    def __init__(self, cam_cfg, cfg, site_id, site, site_enu, source, ptz, mission):
        super().__init__(daemon=True, name=f"dau-{cam_cfg['id']}")
        self.cfg, self.cam = cfg, cam_cfg
        self.id, self.name, self.model = cam_cfg["id"], cam_cfg["name"], cam_cfg["model"]
        self.site_id, self.site_name, self.site_enu = site_id, site["name"], site_enu
        self.source, self.ptz, self.mission = source, ptz, mission
        self.simulated = getattr(source, "simulated", False)
        self.W, self.H = cfg["processing"]["width"], cfg["processing"]["height"]
        self.det = SkyDetector(cfg, self.W, self.H)
        self.mt = MultiTracker(cfg)
        self.tc, self.fc = cfg["track"], cfg["follow"]
        self.armed = False  # GO LIVE arms detection; standby only watches
        self.follow = True
        self.auto_zoom = cfg["follow"].get("auto_zoom", True)
        self.debug_view = False
        self.sky_overlay = False         # label planets, stars, Moon and satellites on the video
        self.sky_all = False             # label every catalogue star in view, not just named and bright ones
        self.sky_const = False           # constellation stick figures and names
        self.tap = None                  # a star check collecting frames
        self.taps = []                   # other consumers of full frames (star photography)
        self.photo = None                # a photography session holding the camera
        self.lock = None
        self.pending_lock = None
        self.no_autolock_until = 0.0
        self.manual = False              # operator is steering by hand: no auto-lock, no follow, no return home
        self.ignored_tracks = set()
        self.skip_hex = {}
        self.cue_hint = None
        self.last_lock_end = time.time()
        self.went_home = True
        self.frame_no = 0
        self.proc_fps = 0.0
        self.proc_ms = 0.0
        self.native_res = (self.W, self.H)
        self.pose = {"az": 0, "el": 0, "zoom": 1, "hfov": 58, "moving": False}
        self.head_rate = 0.0          # deg/s the follow last asked of the head
        self.slaved_until = 0.0       # the other camera of a pair is steering this one onto its target
        self.tracks = []
        self.jpeg = None
        self.jpeg_seq = 0
        self.jpeg_cond = threading.Condition()
        self.ring = deque()
        self.ring_s = cfg["record"]["pre_s"]
        self.q = cfg["processing"].get("jpeg_quality", 80)
        self.running = True
        self.connected = False
        self.last_identify = 0.0
        self.last_turns = 0.0
        self.calibrating = False
        self.last_gray = None
        # Real video arrives late; frames are time-stamped back to when they were taken.
        self.video_latency = 0.0 if self.simulated else float(cam_cfg.get("video_latency_s", 0.3))
        self.stalls = 0
        self.last_frame_wall = time.time()
        self.track_err = None
        self.viewer = ViewRenderer(self, cfg["processing"].get("view_jpeg_quality", 85))

    def start(self):
        self.viewer.start()
        super().start()

    # ------------------------------------------------------------ commands
    def lock_at(self, x, y, source="manual"):
        if self.manual:
            return
        self.pending_lock = (float(x), float(y), source)

    def release(self, ignore=True, why="released by operator"):
        lk = self.lock
        if lk:
            self.mission.on_lock_end(self, lk, why)
        self.lock = None
        self.head_rate = 0.0
        self.no_autolock_until = time.time() + 3.0
        if ignore:
            self.ignored_tracks.update(t.id for t in self.tracks if t.confirmed)
        self.ptz.stop()
        self._widen()

    def _widen(self):
        """Back out to the wide view where the camera points, once a lock has ended zoomed in: searching for
        the next target, or the same one again, needs the whole view."""
        p = self.pose
        if p.get("zoom", 1.0) > 1.05 and self.follow and not self.manual and not self.calibrating and not self.photo:
            self.ptz.goto(p["az"], p["el"], 1.0)

    def mode_label(self):
        if self.lock:
            if self.lock.misses > 0:
                return "COAST"
            if not self.follow:
                return "TRACK"
            return "ACQUIRE" if getattr(self.lock, "phase", "ACQUIRE") == "ACQUIRE" else "FOLLOW"
        if self.manual:
            return "MANUAL"
        return "SEARCH" if self.armed else "STANDBY"

    def preroll(self):
        return list(self.ring)

    # ------------------------------------------------------------ loop
    def run(self):
        seq = 0
        t_fps, n_fps = time.time(), 0
        while self.running:
            r = self.source.read(seq, timeout=1.0)
            if r is None:
                self.connected = False
                self._no_signal()
                continue
            if not self.connected and self.frame_no:
                self.stalls += 1
            self.connected = True
            seq, ts, proc, full, meta = r
            self.last_frame_wall = ts
            ts -= self.video_latency
            t0 = time.perf_counter()
            if proc is None:
                proc = cv2.resize(full, (self.W, self.H), interpolation=cv2.INTER_AREA)
                self.native_res = (full.shape[1], full.shape[0])
                fresh = True                           # decoded frames are fresh images only this thread reads
            else:
                fresh = False
            hide = self.cam.get("hide_text")
            if hide:                                   # text the camera burns in and will not switch off
                proc = osdclean.clean(proc, hide, inplace=fresh)
                # the full-size frame only goes to the recorder: clean it only while recording
                if full is not None and getattr(self.mission, "recorder", None):
                    full = osdclean.clean(full, hide, inplace=fresh)
            try:
                self._process(ts, proc, full if full is not None else proc, meta)
                tap = self.tap
                if tap:                                # the star check collects full frames with their pose
                    tap(ts, full if full is not None else proc, self.pose)
                for t_ in list(self.taps):             # star photography
                    t_(ts, full if full is not None else proc, self.pose)
            except Exception:
                log.exception("%s: processing error", self.id)
            self.proc_ms = 0.9 * self.proc_ms + 0.1 * (time.perf_counter() - t0) * 1000
            n_fps += 1
            now = time.time()
            if now - t_fps >= 1.0:
                self.proc_fps = n_fps / (now - t_fps)
                t_fps, n_fps = now, 0

    def _process(self, ts, proc, full, meta):
        self.frame_no = self.frame_no % 9999 + 1
        pose = meta.get("pose") or self.ptz.status(ts)
        self.pose = pose
        W, H, hfov = self.W, self.H, pose["hfov"]
        gray = SkyDetector.preprocess(proc)
        self.last_gray = gray
        moving = pose["moving"]
        if moving:
            self.det.reset()
            self.mt.clear()
            self.tracks = []
        else:
            dets = self.det.detect_motion(gray)
            self.tracks = self.mt.update(dets, ts)
            for tr in self.tracks:
                if tr.confirmed:
                    az, el = geo.pixel_to_azel(tr.x, tr.y, W, H, pose["az"], pose["el"], hfov)
                    tr.azel.append((ts, az, el))

        # Acquire
        if self.pending_lock:
            x, y, src = self.pending_lock
            self.pending_lock = None
            if self.lock:
                self.mission.on_lock_end(self, self.lock, "operator re-designated")
            self.lock = TargetLock(x, y, ts, source=src)
            self.lock.add_azel(ts, *geo.pixel_to_azel(x, y, W, H, pose["az"], pose["el"], hfov))
            self.mission.on_lock_start(self, self.lock)
        if self.lock is None and self.armed and not self.manual and not self.calibrating and ts > self.no_autolock_until:
            best = self._pick_candidate(ts)
            if best:
                self.lock = TargetLock(best.x, best.y, ts, best.w, best.h, best.vx, best.vy, "auto", best)
                self.lock.add_azel(ts, *geo.pixel_to_azel(best.x, best.y, W, H, pose["az"], pose["el"], hfov))
                self.ignored_tracks.add(best.id)
                self.mission.on_lock_start(self, self.lock)

        lk = self.lock
        if lk:
            self._update_lock(lk, ts, gray, pose)
        elif self.follow and not self.manual and not self.went_home and not self.calibrating and not self.photo \
                and ts > self.slaved_until - self.video_latency \
                and ts - self.last_lock_end > self.fc.get("return_home_s", 10):
            self.ptz.go_home()
            self.went_home = True

        aircraft = self.mission.aircraft_cache
        img = proc.copy()
        if self.viewer.active() and not self.debug_view:
            # Night view / full resolution for the page. The overlay is drawn once, on a canvas of 1s (its text
            # shadows are 0), and laid over both the normal picture and the one the renderer makes.
            canvas = np.ones((self.H, self.W, 3), np.uint8)
            hud.draw(canvas, self, pose, ts, self.tracks, self.lock, aircraft, self.mission.recording,
                     self.mission.hud_state)
            for y0, y1 in ((0, 30), (self.H - 30, self.H)):         # the bars: darken the picture instead
                band = canvas[y0:y1]
                band[cv2.inRange(band, (0, 0, 0), (0, 0, 0)) > 0] = 1
                img[y0:y1] = cv2.multiply(img[y0:y1], (0.45, 0.45, 0.45, 0))
            mask = cv2.bitwise_not(cv2.inRange(canvas, (1, 1, 1), (1, 1, 1)))
            cv2.copyTo(canvas, mask, img)
            self.viewer.submit(full if full is not None else proc, canvas, mask)
        else:
            if self.debug_view and self.det.diff_vis is not None:
                dv = np.clip(self.det.diff_vis * (255.0 / max(1.0, self.det.last_threshold * 2)), 0, 255).astype(np.uint8)
                img = cv2.applyColorMap(dv, cv2.COLORMAP_INFERNO)
            hud.draw(img, self, pose, ts, self.tracks, self.lock, aircraft, self.mission.recording,
                     self.mission.hud_state)
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.q])
        jpg = jpg.tobytes()
        with self.jpeg_cond:
            self.jpeg = jpg
            self.jpeg_seq += 1
            self.jpeg_cond.notify_all()
        self.ring.append((ts, jpg))
        while self.ring and ts - self.ring[0][0] > self.ring_s:
            self.ring.popleft()
        lk = self.lock
        row = [hud.utc_iso(ts), f"{ts:.3f}", self.frame_no, self.mode_label(),
               lk.id if lk else "", f"{lk.x:.1f}" if lk else "", f"{lk.y:.1f}" if lk else "",
               f"{lk.w:.1f}" if lk else "", f"{lk.h:.1f}" if lk else "",
               f"{lk.az:.4f}" if lk else "", f"{lk.el:.4f}" if lk else "", f"{lk.rate[2]:.3f}" if lk else "",
               f"{pose['az']:.4f}", f"{pose['el']:.4f}", f"{pose['zoom']:.2f}", f"{hfov:.3f}",
               int(bool(pose.get("cmd_active"))), lk.classification if lk else ""]
        self.mission.on_frame(self, ts, jpg, full, row, lk)

    def _update_lock(self, lk, ts, gray, pose):
        W, H, hfov = self.W, self.H, pose["hfov"]
        pred = None
        if len(lk.azel) >= 2:
            raz, rel, _ = lk.rate
            dt = min(1.0, ts - lk.azel[-1][0])
            p = geo.azel_to_pixel(lk.az + raz * dt, lk.el + rel * dt, W, H, pose["az"], pose["el"], hfov)
            if p and -50 < p[0] < W + 50 and -50 < p[1] < H + 50:
                pred = p
        px, py = pred or lk.predict(ts)
        size = max(lk.w, lk.h)
        roi = self.tc["lock_roi_px"] + size * 2 + min(lk.misses, 4) * 6
        # While the head moves, any error in the video delay misplaces the prediction by speed x that error.
        roi += min(200.0, getattr(self, "head_rate", 0.0) * self.tc.get("lock_roi_slew_s", 0.2) / hfov * W)
        dets = self.det.detect_local(gray, px, py, roi, obj_size=size)
        dets = self._drop_fixed_sky(lk, dets, ts, pose)
        found = lk.update(dets, ts, max(25.0, size * 2), pred)
        if not found:
            lk.last_miss_t = ts
        if found:
            az, el = geo.pixel_to_azel(lk.x, lk.y, W, H, pose["az"], pose["el"], hfov)
            lk.add_azel(ts, az, el)
        if ts - self.last_turns > 0.5:
            self.last_turns = ts
            lk.turns = geo.find_sharp_turns(lk.azel, self.tc["sharp_turn_deg"], self.tc["sharp_turn_window_s"])
        if ts - self.last_identify > 0.25:
            self.last_identify = ts
            self.mission.identify(self, lk, ts)
        why = self._implausible(lk, ts, pose)
        if why:
            lk.rejected = why
            self.mission.on_lock_end(self, lk, f"rejected: {why}")
            self._drop_lock(ts)
            # Straight back home: the camera may be pointing at the ground. No new lock until it is there.
            if self.follow and not self.manual and not self.calibrating:
                self.ptz.go_home()
                self.went_home = True
            self.no_autolock_until = ts + 5.0
            return
        rel_s = self.fc.get("release_identified_s", 0)
        lost = lk.misses > self.tc["lock_max_misses"] or not (-80 < lk.x < W + 80 and -80 < lk.y < H + 80)
        if rel_s and lk.identified_since and ts - lk.identified_since > rel_s:
            self.mission.on_lock_end(self, lk, f"identified as {lk.classification}, released")
            if lk.match and lk.match.get("hex"):
                self.skip_hex[lk.match["hex"]] = ts + self.fc.get("skip_identified_s", 180)
            self._drop_lock(ts)
            return
        if lost:
            self.mission.on_lock_end(self, lk, "target lost")
            self._drop_lock(ts)
            return
        self.track_err = (round(geo.wrap180(lk.az - pose["az"]) * math.cos(math.radians(lk.el)) / hfov, 4),
                          round((lk.el - pose["el"]) / hfov, 4))
        if self.follow and not self.calibrating and lk.misses < 15 and len(lk.azel) >= 2:
            self._follow(lk, pose, ts)

    def _implausible(self, lk, ts, pose):
        """Why a held lock cannot be a real object in the sky, or None. Real aircraft, satellites, meteors
        and anything else worth recording stay above the horizon, move at a sane angular rate along a path,
        and don't drag the camera round in circles. A lock on grain, or one riding the camera's own motion,
        breaks these within a second or two."""
        tc = self.tc
        if lk.misses == 0 and lk.hits > 3 and lk.el < tc.get("min_target_el", 0.0):
            return f"below the horizon (EL {lk.el:.1f})"
        tot = lk.rate[2]
        if tot > tc.get("max_target_rate_dps", 10.0) and lk.hits > 5:
            lk.fast_since = getattr(lk, "fast_since", None) or ts
            if ts - lk.fast_since > 0.5:
                return f"moving implausibly fast ({tot:.0f} deg/s)"
        else:
            lk.fast_since = None
        # Path: distance travelled against ground covered, over the last 6 s, sampled every ~0.2 s.
        if ts - getattr(lk, "path_checked", 0.0) > 0.5:
            lk.path_checked = ts
            pts, last_t = [], -1.0
            for t_, a_, e_ in lk.azel:
                if ts - t_ <= 6.0 and t_ - last_t >= 0.2:
                    pts.append((a_, e_))
                    last_t = t_
            if len(pts) >= 10:
                travel = sum(geo.ang_sep(a1, e1, a2, e2) for (a1, e1), (a2, e2) in zip(pts, pts[1:]))
                net = geo.ang_sep(*pts[0], *pts[-1])
                if travel > max(30.0, pose["hfov"]) and travel > tc.get("max_path_ratio", 3.0) * net:
                    return f"erratic path ({travel:.0f} deg travelled, {net:.0f} deg covered)"
        # Camera travel caused by this lock.
        prev = getattr(lk, "last_pose", None)
        if prev:
            lk.head_travel = getattr(lk, "head_travel", 0.0) + \
                abs(geo.wrap180(pose["az"] - prev[0])) * math.cos(math.radians(min(80.0, abs(pose["el"])))) + \
                abs(pose["el"] - prev[1])
        lk.last_pose = (pose["az"], pose["el"])
        if getattr(lk, "head_travel", 0.0) > tc.get("max_head_travel_deg", 300.0):
            return f"dragged the camera {lk.head_travel:.0f} deg"
        return None

    def _drop_fixed_sky(self, lk, dets, ts, pose):
        """Remove detections that sit still on the sky (stars, planets) while the locked target moves.

        As the head follows the target, the stars behind it sweep through the search region. Each one
        is a clean point, and the lock could step onto one and then hold it, steering the camera at a
        star. Anything found again at the same az/el as 0.4 s or more ago, while the target itself has
        moved well clear of that spot, is the sky and not the target."""
        W, H, hfov = self.W, self.H, pose["hfov"]
        pts = []
        for d in dets:
            a = geo.pixel_to_azel(d.cx, d.cy, W, H, pose["az"], pose["el"], hfov)
            pts.append(a)
        lk.sky_hist.append((ts, [p for p in pts if p]))
        if len(lk.azel) < 2 or not dets:
            return dets
        tol = max(0.01, 3.0 * hfov / W)          # ~3 px
        moved_min = 8.0 * hfov / W                # the target must have moved ~8 px on the sky
        old = np.array([(t, a, e) for t, ps in lk.sky_hist if 0.4 <= ts - t <= 3.0 for a, e in ps])
        if not len(old):
            return dets
        hist = np.array([(t, a, e) for t, a, e in lk.azel if ts - t <= 3.5])
        if not len(hist):
            return dets
        out = []
        for d, p in zip(dets, pts):
            if p:
                cosel = math.cos(math.radians(p[1]))
                near = ((np.abs(old[:, 2] - p[1]) <= tol) &
                        (np.abs((old[:, 1] - p[0] + 180.0) % 360.0 - 180.0) * cosel <= tol))
                if near.any():
                    # Where was the target at those moments? If it was here too, this is the target
                    # itself standing still, not the sky.
                    i = np.abs(hist[:, 0][None, :] - old[near, 0][:, None]).argmin(axis=1)
                    th = hist[i]
                    if (np.hypot(((th[:, 1] - p[0] + 180.0) % 360.0 - 180.0) * cosel, th[:, 2] - p[1])
                            > moved_min).any():
                        continue
            out.append(d)
        return out

    def _pick_candidate(self, ts):
        """Best confirmed candidate, skipping aircraft already identified and released."""
        self.skip_hex = {h: u for h, u in self.skip_hex.items() if u > ts}
        cands = sorted((t for t in self.tracks if t.confirmed and t.misses == 0 and t.id not in self.ignored_tracks),
                       key=lambda t: -t.hits * t.contrast)
        hint = self.cue_hint if self.cue_hint and self.cue_hint[2] > ts else None
        if hint:
            # After a cue from another site, take the candidate nearest the cued direction.
            near = [(geo.ang_sep(t.azel[-1][1], t.azel[-1][2], hint[0], hint[1]), t) for t in cands if t.azel]
            near = [n for n in near if n[0] < max(4.0, self.pose["hfov"] * 0.4)]
            cands = [t for _, t in sorted(near, key=lambda n: n[0])] or cands
        for tr in cands:
            if self.skip_hex and tr.azel:
                m = self.mission.adsb.match(self.site_id, tr.azel[-1][1], tr.azel[-1][2], ts)
                if m and m[0]["hex"] in self.skip_hex:
                    self.ignored_tracks.add(tr.id)
                    continue
            return tr
        return None

    def _drop_lock(self, ts):
        self.lock = None
        self.head_rate = 0.0
        self.last_lock_end = ts
        self.went_home = False
        self.no_autolock_until = ts + 1.0
        self.ptz.stop()
        self._widen()
        self.det.reset()
        self.mt.clear()

    def _follow(self, lk, pose, ts=None):
        """Point the head at the locked target in two phases.

        ACQUIRE: a new lock is usually well off centre. The head comes round gently, at no more than a tenth of
        the view per second and at a low gain, so it neither overshoots nor smears the target out of the
        search window, and it stops if the target goes missing rather than carry on at a guessed rate.
        TRACK: once the target has sat near the centre for a moment, the full gain and feed-forward hold it
        there, and the zoom closes in a step at a time for as long as the target is slow and steady enough."""
        fc = self.fc
        t = ts if ts is not None else lk.t
        # The feed-forward rate comes from a longer stretch of track than the lock's own: steadier, and much
        # less able to feed the head's own motion back into itself when the video delay is not quite right.
        raz, rel, tot = geo.angular_rate(lk.azel, fc.get("ff_rate_span_s", 1.2)) if len(lk.azel) >= 3 else lk.rate
        hf = pose["hfov"]
        lag = max(float(self.cam["ptz"].get("lag_s", 0.0)), float(fc.get("min_head_lag_s", 0.35)))
        # Aim where the target will be once the head has reacted (its lag + the frame delay).
        lead = lag + self.video_latency + float(fc.get("lead_s", 0.0))
        trusted = lk.hits > 8                      # enough of a track to believe its rate
        if not trusted:
            raz = rel = 0.0
        err_az = geo.wrap180(lk.az + raz * lead - pose["az"])
        err_el = lk.el + rel * lead - pose["el"]
        cosel = math.cos(math.radians(lk.el))
        off = math.hypot(err_az * cosel, err_el) / hf          # pointing error as a fraction of the view
        # Phase
        if not hasattr(lk, "phase"):
            lk.phase, lk.centred_since, lk.phase_t, lk.err_hist = "ACQUIRE", None, t, deque(maxlen=120)
        if lk.misses == 0:
            lk.err_hist.append((t, off * hf))
        if lk.phase == "ACQUIRE":
            if off < fc.get("acquire_centre_frac", 0.08) and lk.misses == 0 and trusted:
                lk.centred_since = lk.centred_since or t
                if t - lk.centred_since >= fc.get("acquire_settle_s", 0.8):
                    lk.phase, lk.phase_t = "TRACK", t
                    self.mission.say(self.name, f"TGT-{lk.id:03d} centred, tracking")
            else:
                lk.centred_since = None
        elif off > fc.get("reacquire_frac", 0.3):
            lk.phase, lk.phase_t, lk.centred_since = "ACQUIRE", t, None
        acquiring = lk.phase == "ACQUIRE"
        db = hf * fc["deadband_frac"]
        if abs(err_az) * cosel < db and abs(err_el) < db and tot < db:
            err_az = err_el = 0.0
        # Stability: the head answers a command only after the video delay plus its own lag. Gain x that delay
        # must stay well below ~1.5 or each correction overshoots further than the last; lower still while
        # acquiring, so the first approach comes in without passing the target.
        tau = self.video_latency + lag
        loop_gain = fc.get("acquire_loop_gain", 0.35) if acquiring else fc.get("max_loop_gain", 0.6)
        kp = min(fc["kp"], loop_gain / max(0.05, tau))
        kff = fc["kff"] if trusted else 0.0
        if lk.misses >= 3:
            kp = 0.0          # coasting: don't chase a guessed position
            if acquiring:
                kff = 0.0     # nor carry on round the sky after something only just found: wait for it
        rate_az = kp * err_az + kff * raz
        rate_el = kp * err_el + kff * rel
        # Never slew much faster than the target itself moves: a small, slow object 20 deg away is not worth
        # whipping the camera across the sky for, and a runaway can't build up. While acquiring the head
        # crosses the view no faster than ~a tenth of it a second, slow enough to keep the target in sight.
        slew = fc.get("acquire_slew_frac", 0.1) if acquiring else fc.get("track_slew_frac", 0.25)
        cap = fc.get("max_slew_factor", 1.5) * min(tot, self.tc.get("max_target_rate_dps", 10.0)) + slew * hf
        sp = math.hypot(rate_az * math.cos(math.radians(pose["el"])), rate_el)
        if sp > cap > 0:
            rate_az, rate_el = rate_az * cap / sp, rate_el * cap / sp
        if pose["el"] <= fc.get("min_el", -2.0) and rate_el < 0:
            rate_el = 0.0     # never into the ground
        self.head_rate = math.hypot(rate_az * math.cos(math.radians(pose["el"])), rate_el)
        zoom_rate = self._auto_zoom(lk, pose, off, t) if self.auto_zoom else 0.0
        self.ptz.set_rates(rate_az, rate_el, zoom_rate, hold=0.4)

    def zoom_limit(self, lk, pose):
        """The most zoom this target allows: the view must stay wide enough that the target takes several
        seconds to cross half of it, and that the tracking wobble stays a small part of it."""
        fc = self.fc
        tot = lk.rate[2]
        hf, z = pose["hfov"], max(1.0, pose["zoom"])
        recent = [e for t_, e in lk.err_hist if lk.t - t_ <= 3.0]
        wobble = math.sqrt(sum(e * e for e in recent) / len(recent)) if recent else hf
        need = max(2.0 * tot * fc.get("zoom_cross_s", 4.0),      # deg of view the target's speed needs
                   wobble / fc.get("zoom_wobble_frac", 0.05),
                   float(fc.get("zoom_min_hfov_deg", 1.5)))
        return max(1.0, min(float(fc.get("auto_zoom_max", 12.0)), z * hf / need))

    def _auto_zoom(self, lk, pose, off, t):
        """Close in a step at a time on a centred, steady target; back out at once when it slips."""
        fc = self.fc
        z = pose["zoom"]
        zs = getattr(lk, "zoom", None)
        if zs is None:
            zs = lk.zoom = {"until": 0.0, "dir": 0, "next": t + fc.get("zoom_dwell_s", 1.8), "limit": 1.0}
        frac = max(lk.w, lk.h) / self.W
        want = fc.get("auto_zoom_target_frac", 0.035)
        limit = self.zoom_limit(lk, pose)
        zs["limit"] = limit
        slipping = lk.misses >= 2 or off > fc.get("zoom_out_frac", 0.2) or lk.phase != "TRACK"
        if z > 1.05 and (slipping or z > limit * 1.25 or frac > want * 2.5):
            zs.update(dir=-1, until=t + 0.3, next=t + fc.get("zoom_dwell_s", 1.8))
            return -1.0
        if t < zs["until"]:
            return zs["dir"] * fc.get("zoom_in_rate", 0.2)
        if zs["dir"]:
            zs["dir"] = 0
        steady = (lk.phase == "TRACK" and t - lk.phase_t > 1.0 and lk.misses == 0 and off < 0.06
                  and t - getattr(lk, "last_miss_t", 0.0) > 1.5)
        if steady and t >= zs["next"] and z < limit / 1.2 and frac < want:
            # one step: a short pulse of zoom (the head carries on for a moment after it), then a pause to see
            # that the lock held and the wobble stayed small before the next
            zs.update(dir=1, until=t + fc.get("zoom_pulse_s", 1.2),
                      next=t + fc.get("zoom_pulse_s", 1.2) + fc.get("zoom_dwell_s", 1.8))
            return fc.get("zoom_in_rate", 0.2)
        return 0.0

    def _no_signal(self):
        img = np.zeros((self.H, self.W, 3), np.uint8)
        img[:] = (20, 14, 12)
        hud.text(img, f"{self.name}  NO SIGNAL", (self.W // 2 - 150, self.H // 2), 0.9, hud.RED, 2)
        err = getattr(self.source, "error", "") or "waiting for video"
        hud.text(img, f"{getattr(self.source, 'label', '')}  {err}", (40, self.H // 2 + 40), 0.5, hud.DIM)
        ok, jpg = cv2.imencode(".jpg", img)
        with self.jpeg_cond:
            self.jpeg = jpg.tobytes()
            self.jpeg_seq += 1
            self.jpeg_cond.notify_all()

    def wait_jpeg(self, after, timeout=2.0):
        with self.jpeg_cond:
            self.jpeg_cond.wait_for(lambda: self.jpeg_seq > after, timeout)
            return self.jpeg_seq, self.jpeg

    def state(self):
        lk = self.lock
        p = self.pose
        return {
            "id": self.id, "name": self.name, "site": self.site_id, "site_name": self.site_name,
            "model": self.model, "simulated": self.simulated, "connected": self.connected,
            "source": getattr(self.source, "label", ""), "src_fps": round(getattr(self.source, "fps_meas", 0), 1),
            "fps": round(self.proc_fps, 1), "proc_ms": round(self.proc_ms, 1), "frame_no": self.frame_no,
            "native_res": list(self.native_res), "proc_res": [self.W, self.H],
            "pose": {"az": round(p["az"], 3), "el": round(p["el"], 3), "zoom": round(p["zoom"], 2),
                     "hfov": round(p["hfov"], 3), "moving": bool(p.get("moving")),
                     "cmd_active": bool(p.get("cmd_active")), "ok": bool(p.get("ok", True)),
                     "raw": p.get("raw")},
            "ptz_kind": getattr(self.ptz, "kind", "?"), "ptz_error": getattr(self.ptz, "error", ""),
            "ptz_poll_ms": round(getattr(self.ptz, "poll_ms", 0.0)), "ptz_errors": getattr(self.ptz, "errors", 0),
            "video_latency_s": self.video_latency, "stalls": self.stalls,
            "reconnects": getattr(self.source, "reconnects", 0), "src_error": getattr(self.source, "error", ""),
            "calibrating": self.calibrating, "calibrated": self.cam["ptz"].get("calibrated_utc"),
            "track_err": self.track_err if lk else None,
            "manual": self.manual, "max_zoom": float(self.cam["ptz"].get("max_zoom", 25.0)),
            "armed": self.armed, "follow": self.follow, "auto_zoom": self.auto_zoom, "debug": self.debug_view, "sky": self.sky_overlay, "sky_all": self.sky_all, "sky_const": self.sky_const,
            "focus_locked": getattr(self, "focus_locked", None),
            "mode": self.mode_label(),
            "candidates": len(self.tracks), "confirmed": sum(1 for t in self.tracks if t.confirmed),
            "noise_sigma": round(self.det.last_sigma, 2), "threshold": round(self.det.last_threshold, 1),
            "lock": None if not lk else {
                "id": lk.id, "x": round(lk.x, 1), "y": round(lk.y, 1), "w": round(lk.w, 1), "h": round(lk.h, 1),
                "az": round(lk.az, 4), "el": round(lk.el, 4), "rate": [round(v, 3) for v in lk.rate],
                "duration": round(lk.duration, 1), "misses": lk.misses, "hits": lk.hits,
                "turns": [{"az": round(a, 3), "el": round(e, 3), "deg": round(d, 0)} for _, a, e, d in lk.turns],
                "classification": lk.classification, "source": lk.source,
                "ruleouts": getattr(lk, "ruleouts", {}), "polarity": lk.polarity,
                "track": [[round(a, 4), round(e, 4)] for _, a, e in list(lk.azel)[-300::3]],
            },
        }
