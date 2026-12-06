"""Camera calibration: measure how the real camera behaves instead of assuming it.

Moves the head in small known steps and measures how far the picture shifts:
  angles   (Dahua only) fit ONVIF's abstract units to the camera's own degree readout
  optics   true field of view at wide angle, pan/tilt direction, tilt scale
  zoom     field of view at each zoom level (the zoom table)
  speed    real degrees/second for a commanded speed, and how late the head and video respond

Needs a scene with detail (horizon, buildings, trees, clouds or a good star field).
Results are returned for review; nothing changes until apply() is called.
"""
import logging
import math
import threading
import time

import cv2
import numpy as np

from . import geo

log = logging.getLogger("ufodap.calibrate")


class CalError(Exception):
    pass


def fit_angles(rows, y0, tilt_scale, tilt_offset):
    """Fit ONVIF units to the camera's degree readout. rows: (raw x, raw y, pan deg, tilt deg).
    Returns (pan_scale, pan_offset, tilt_scale, tilt_offset, worst pan error in deg).

    Pan readings wrap at 360, so they are unwrapped along the raw axis (sorted by raw x), not in the order
    they were taken, then every reading is moved by whole turns to sit nearest the fitted line."""
    rx = np.array([r[0] for r in rows], float)
    ry = np.array([r[1] for r in rows], float)
    pan = np.array([r[2] for r in rows], float)
    tilt = np.array([r[3] for r in rows], float)
    sel = np.abs(ry - y0) < 0.02
    x, p = rx[sel], pan[sel]
    order = np.argsort(x)
    pu = np.empty_like(p)
    pu[order] = np.degrees(np.unwrap(np.radians(p[order])))
    ps, po = np.polyfit(x, pu, 1)
    for _ in range(2):                            # snap each reading to the nearest turn of the line, refit
        pu = p + 360.0 * np.round((po + ps * x - p) / 360.0)
        ps, po = np.polyfit(x, pu, 1)
    pres = float(np.max(np.abs(po + ps * x - pu)))
    ts, to = np.polyfit(ry, tilt, 1) if np.ptp(ry) > 0.05 else (tilt_scale, tilt_offset)
    return float(ps), float(po), float(ts), float(to), pres


class Calibrator(threading.Thread):
    def __init__(self, dau, mission, steps=("angles", "optics", "zoom", "speed")):
        super().__init__(daemon=True, name=f"cal-{dau.id}")
        self.d, self.m, self.steps = dau, mission, steps
        self.ptz, self.p = dau.ptz, dau.cam["ptz"]
        self.progress, self.result = [], {}
        self.state, self.error, self.cancel = "running", "", False
        self.t0 = time.time()

    # ------------------------------------------------------------ helpers
    def note(self, msg, ok=True):
        self.progress.append({"t": round(time.time() - self.t0, 1), "msg": msg, "ok": ok})
        log.info("[%s] %s", self.d.id, msg)

    def _check(self):
        if self.cancel or not self.d.running:
            raise CalError("cancelled")

    def true_pose(self):
        """(t, az, el, zoom) as last measured by the head, without command extrapolation."""
        if hasattr(self.ptz, "hist") and self.ptz.hist:
            return self.ptz.hist[-1]
        p = self.ptz.status()
        return time.time(), p["az"], p["el"], p["zoom"]

    def settle(self, timeout=15.0, quiet=0.7):
        """Wait until the head has stopped and a couple of fresh frames have arrived."""
        t_end, last, still = time.time() + timeout, None, time.time()
        while time.time() < t_end:
            self._check()
            _, az, el, z = self.true_pose()
            cur = (round(az, 2), round(el, 2), round(z, 2))
            if cur != last:
                last, still = cur, time.time()
            if time.time() - still >= quiet and not self.ptz.status().get("moving"):
                break
            time.sleep(0.05)
        time.sleep(0.35)  # video lags the head
        return self.frame()

    def frame(self, n=4):
        """Average of n fresh frames (averaging lifts faint stars out of the sensor noise)."""
        acc = None
        for _ in range(n):
            n0, t_end = self.d.frame_no, time.time() + 3
            while self.d.frame_no == n0 and time.time() < t_end:
                time.sleep(0.005)
            g = self.d.last_gray
            if g is None:
                raise CalError("no video from the camera")
            g = cv2.resize(g, (640, 360), interpolation=cv2.INTER_AREA).astype(np.float32)
            acc = g if acc is None else acc + g
        return acc / n

    def goto(self, az, el, zoom):
        self.ptz.goto(az % 360.0, max(-5.0, min(89.0, el)), zoom)
        time.sleep(0.25)

    # ------------------------------------------------------------ run
    def run(self):
        d = self.d
        was = (d.armed, d.follow)
        d.calibrating, d.armed = True, False
        if d.lock:
            d.release(ignore=False, why="released for calibration")
        _, az0, el0, z0 = self.true_pose()
        self.home = (az0, el0, 1.0)
        try:
            self.note(f"starting at AZ {az0:.1f} EL {el0:.1f}; the camera will move")
            self.goto(az0, el0, 1.0)
            self.settle()
            for step in self.steps:
                self._check()
                getattr(self, "step_" + step)()
            self.state = "done"
            self.note("calibration finished - review the results, then apply")
        except CalError as e:
            self.state, self.error = "failed", str(e)
            self.note(f"stopped: {e}", ok=False)
        except Exception as e:
            log.exception("calibration")
            self.state, self.error = "failed", f"{type(e).__name__}: {e}"
            self.note(f"error: {e}", ok=False)
        finally:
            if self.state != "done":
                self.revert_trial()       # a run that did not finish must not leave its trial angle mapping live
            try:
                self.ptz.stop()
                self.goto(az0, el0, z0)
            except Exception:
                pass
            time.sleep(1.0)
            d.calibrating = False
            d.armed, d.follow = was
            d.det.reset()

    # ------------------------------------------------------------ stars
    def frame_full(self, n=6):
        """Full-size average of n fresh frames, for finding stars."""
        acc = None
        for _ in range(n):
            n0, t_end = self.d.frame_no, time.time() + 3
            while self.d.frame_no == n0 and time.time() < t_end:
                time.sleep(0.005)
            g = self.d.last_gray
            if g is None:
                raise CalError("no video from the camera")
            acc = g.astype(np.float32) if acc is None else acc + g
        return acc / n

    def step_stars(self):
        """Sweep the sky, recognise the bright stars and planets, and work out north and level."""
        from . import starfix
        from .sensors import sun_azel
        site = self.m.cfg["sites"][self.d.site_id]
        lat, lon = site["lat"], site["lon"]
        _, sun_el = sun_azel(time.time(), lat, lon)
        if sun_el > -8 and not self.d.simulated:
            raise CalError(f"the Sun is only {-sun_el:.0f} deg below the horizon - stars are not out yet")
        hfov = geo.hfov_from_cfg(self.p, 1.0)
        vfov = hfov * 9 / 16
        rows = [(e, int(math.ceil(360 / (hfov * 0.8 / max(0.35, math.cos(math.radians(e)))))))
                for e in (12 + vfov / 2, 12 + vfov * 1.35)]
        az0 = self.home[0]
        shots = [(az0 + 360.0 * k / n, e) for e, n in rows for k in range(n)]
        self.note(f"looking at {len(shots)} patches of sky for bright stars")
        dets, seen = [], 0
        for i, (az, el) in enumerate(shots):
            self._check()
            self.goto(az, el, 1.0)
            self.settle(quiet=0.9)
            img = self.frame_full()
            t, paz, pel, _ = self.true_pose()
            t = time.time()
            h, w = img.shape
            found = starfix.detect_stars(img)
            for x, y, flux in found:
                a, e = geo.pixel_to_azel(x, y, w, h, paz, pel, hfov)
                if e > 9:
                    dets.append((a, e, flux, t))
            seen += len(found)
            if (i + 1) % 4 == 0:
                self.note(f"{i + 1}/{len(shots)} patches, {seen} bright points so far")
        r = starfix.solve(dets, lat, lon)
        if not r["ok"]:
            raise CalError(r["error"])
        self.result["stars"] = r
        self.note(f"recognised {r['n']} stars and planets ({', '.join(s.title() for s in r['stars'][:6])}"
                  f"{'...' if r['n'] > 6 else ''}), fit error {r['rms_deg']:.2f} deg")
        self.note(f"north is off by {r['d_az']:+.2f} deg, level by {r['d_el']:+.2f} deg",
                  ok=True if abs(r["d_az"]) < 30 else None)
        if r["level_deg"] is not None and r["level_deg"] > 0.5:
            self.note(f"the mount leans {r['level_deg']:.1f} deg, low side towards bearing {r['level_toward']} - "
                      f"level it for accurate pointing all round the sky", ok=None)

    # ------------------------------------------------------------ the Sun
    def _site(self):
        site = self.m.cfg["sites"][self.d.site_id]
        return site["lat"], site["lon"]

    def step_sky(self):
        """Align from the Sun by day and from the stars at night, whichever the sky allows now."""
        from . import sunfix
        lat, lon = self._site()
        _, el = sunfix.sun_position(time.time(), lat, lon)
        if self.d.simulated:
            world = getattr(self.m, "world", None)
            use_sun = bool(world and world.mode == "day")
        elif el >= sunfix.MIN_EL:
            use_sun = True
        elif el <= -8.0:
            use_sun = False
        else:
            raise CalError(f"twilight (the Sun is {el:+.0f} deg): too bright for stars and the Sun is too low - "
                           f"try again once it is dark, or once the Sun is {sunfix.MIN_EL:.0f} deg up")
        self.note("daytime: aligning from the Sun" if use_sun else "night: aligning from the stars")
        (self.step_sun if use_sun else self.step_stars)()

    def _save_look(self, img, s, tag, why=""):
        """Keep each picture looked at (with the spot found marked), so a failed run can be checked later."""
        try:
            import os
            from . import config as cfgmod
            folder = os.path.join(cfgmod.data_dir(self.m.cfg), "calibration", f"sun-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(self.t0))}")
            os.makedirs(folder, exist_ok=True)
            v = cv2.cvtColor(np.clip(img, 0, 255).astype(np.uint8), cv2.COLOR_GRAY2BGR)
            if s:
                col = (0, 200, 0) if not why else (0, 0, 255)
                cv2.circle(v, (int(s["x"]), int(s["y"])), max(8, int(s["r"])), col, 2)
                cv2.drawMarker(v, (int(s["x"]), int(s["y"])), col, cv2.MARKER_CROSS, 30, 2)
            cv2.putText(v, f"{tag} {why}", (10, v.shape[0] - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
            cv2.imwrite(os.path.join(folder, f"{len(os.listdir(folder)):02d}-{tag}.jpg"), v)
        except Exception as e:                              # never let a diagnostic picture stop the run
            log.debug("could not save calibration picture: %s", e)

    def _look_for_sun(self, sunfix, hfov, lat, lon, tag):
        """Wait for the picture and look for the Sun in it.

        Returns (hit, t, az, el, w, h): hit is None when there is no Sun, or when the bright patch found is
        too far above or below the Sun's real height to be it (a sunlit roof, a reflection, a lens ghost).
        The head's tilt readout is trustworthy to a few degrees; its pan readout may be off by anything.
        """
        self.settle(quiet=0.5)
        img = self.frame_full(n=2)
        t, paz, pel, _ = self.true_pose()
        t = time.time()
        h, w = img.shape
        s = sunfix.find_sun(img)
        why = ""
        if s:
            _, m_el = geo.pixel_to_azel(s["x"], s["y"], w, h, paz, pel, hfov)
            _, t_el = sunfix.sun_position(t, lat, lon)
            if abs(m_el - t_el) > sunfix.MAX_LEVEL_ERR:
                why = f"not the Sun: at EL {m_el:.1f}, the Sun is at {t_el:.1f}"
                self.note(f"bright patch at head AZ {paz:.0f} is {why[13:]} - ignored", ok=None)
        self._save_look(img, s, tag, why)
        return (None if why else s), t, paz, pel, w, h

    def step_sun(self):
        """Find the Sun, centre it, and compare the camera's pointing with where the Sun really is."""
        from . import sunfix
        lat, lon = self._site()
        s_az, s_el = sunfix.sun_position(time.time(), lat, lon)
        if s_el < sunfix.MIN_EL:
            raise CalError(f"the Sun is {'below the horizon' if s_el < 0 else f'only {s_el:.1f} deg up'} - "
                           f"it must be at least {sunfix.MIN_EL:.0f} deg up (at night, align from the stars)")
        if s_el > sunfix.MAX_EL:
            raise CalError(f"the Sun is nearly overhead ({s_el:.0f} deg up), where north cannot be read from it "
                           f"accurately - try again when it is below {sunfix.MAX_EL:.0f} deg")
        hfov = geo.hfov_from_cfg(self.p, 1.0)
        self.note(f"the Sun should be at AZ {s_az:.1f} EL {s_el:.1f}; looking for it at wide angle "
                  f"(the camera only looks at it for a few seconds)")
        # First where the camera already points (you may have aimed it at the Sun), then where the Sun should
        # be, then round the horizon at the Sun's height in case north is badly off.
        step = 0.75 * hfov / max(0.3, math.cos(math.radians(s_el)))
        n = int(math.ceil(360.0 / step))
        offs = [0.0] + [s * k * 360.0 / n for k in range(1, n // 2 + 1) for s in (1, -1)][:n - 1]
        shots = [(None, None)] + [(s_az + o, s_el) for o in offs]
        hit = None
        try:
            for i, (az, el) in enumerate(shots):
                self._check()
                if az is not None:
                    self.goto(az, el, 1.0)
                look = self._look_for_sun(sunfix, hfov, lat, lon, "here" if az is None else f"search{i}")
                if look[0]:
                    hit = look
                    break
                if i and i % 4 == 0:
                    self.note(f"{i} places looked at, no Sun yet")
            if not hit:
                raise CalError("could not find the Sun - is it behind cloud, a building or trees? "
                               "(also check the site position and the PC clock; the pictures looked at are "
                               "saved under calibration in the data folder)")
            if i == 0:
                self.note("the Sun is in the picture where the camera already points")
            elif i > 1:
                self.note(f"found the Sun {geo.wrap180(shots[i][0] - s_az):+.0f} deg from where the camera "
                          f"expected it - north is well off")
            # Centre it: lens errors are smallest in the middle of the picture.
            for k in range(6):
                s, _, paz, pel, w, h = hit
                if abs(s["x"] - w / 2) < 0.006 * w and abs(s["y"] - h / 2) < 0.006 * w and not s["partial"]:
                    break
                az, el = geo.pixel_to_azel(s["x"], s["y"], w, h, paz, pel, hfov)
                self.goto(az, el, 1.0)
                look = self._look_for_sun(sunfix, hfov, lat, lon, f"centre{k}")
                if not look[0]:
                    raise CalError("lost the Sun while centring it (cloud?) - try again")
                hit = look
            s, _, _, _, w, h = hit
            if abs(s["x"] - w / 2) > 0.05 * w or abs(s["y"] - h / 2) > 0.05 * w:
                raise CalError("the Sun would not come to the middle of the picture - the pan or tilt direction "
                               "may be reversed; run CALIBRATE first")
            # Measure a few times and keep the middle answer.
            rows = []
            for k in range(3):
                s, t, paz, pel, w, h = self._look_for_sun(sunfix, hfov, lat, lon, f"measure{k}")
                if not s or s["partial"]:
                    continue
                m_az, m_el = geo.pixel_to_azel(s["x"], s["y"], w, h, paz, pel, hfov)
                t_az, t_el = sunfix.sun_position(t, lat, lon)
                rows.append(sunfix.correction(m_az, m_el, t_az, t_el) + (t_az, t_el, s["r"]))
        finally:
            self.goto(*self.home)                          # look away from the Sun straight away
        if not rows:
            raise CalError("the Sun would not hold still in the picture (cloud?) - try again")
        d_az = float(np.median([r[0] for r in rows]))
        d_el = float(np.median([r[1] for r in rows]))
        spread = max(max(abs(geo.wrap180(r[0] - d_az)) for r in rows), max(abs(r[1] - d_el) for r in rows))
        res = {"ok": True, "d_az": round(geo.wrap180(d_az), 3), "d_el": round(d_el, 3), "n": len(rows),
               "sun_az": round(rows[-1][2], 2), "sun_el": round(rows[-1][3], 2),
               "spread_deg": round(spread, 3), "disc_px": round(2 * rows[-1][4], 1)}
        self.result["sun"] = res
        self.note(f"Sun centred at AZ {res['sun_az']:.2f} EL {res['sun_el']:.2f} ({len(rows)} readings agree to "
                  f"{spread:.2f} deg)")
        self.note(f"north is off by {res['d_az']:+.2f} deg, level by {res['d_el']:+.2f} deg",
                  ok=True if abs(res["d_az"]) < 30 else None)
        self.note("the Sun gives one direction only: level is checked towards the Sun, not all round "
                  "(a night-time star alignment also measures any lean of the mount)", ok=None)

    # ------------------------------------------------------------ steps
    def step_angles(self):
        """Fit ONVIF units to the camera's own degree readout (Dahua)."""
        if self.d.simulated or not hasattr(self.ptz, "client"):
            return
        from .dahua import Dahua, DahuaError
        dh = Dahua.for_camera(self.d.cam)
        if not dh.available():
            self.note("camera has no Dahua angle readout; keeping the ONVIF angle mapping", ok=None)
            return
        x0, y0, _ = self.ptz.raw
        pts = [(x, y0) for x in (-0.6, -0.2, 0.2, 0.6)] + [(x0, max(-1, min(1, y0 + dy))) for dy in (-0.15, 0.15)]
        rows = []
        for x, y in pts + [(x0, y0)]:
            self._check()
            with self.ptz.lock:
                self.ptz.pending_abs = None
            self.ptz.client.absolute_move(self.ptz.profile, x, y, self.ptz.raw[2])
            time.sleep(0.4)
            self.settle(timeout=20)
            try:
                pan, tilt, _ = dh.ptz_degrees()
            except DahuaError as e:
                raise CalError(f"could not read camera angles: {e}")
            rx, ry, _ = self.ptz.raw
            rows.append((rx, ry, pan, tilt))
            self.note(f"  raw {rx:+.3f},{ry:+.3f} -> camera says pan {pan:.2f} tilt {tilt:.2f}")
        fit = fit_angles(rows, y0, self.p["tilt_scale"], self.p["tilt_offset"])
        ps, po, ts, to, pres = fit
        self.result["angles"] = {"pan_offset": round(float(po) % 360, 3), "pan_scale": round(float(ps), 3),
                                 "tilt_offset": round(float(to), 3), "tilt_scale": round(float(ts), 3),
                                 "fit_error_deg": round(pres, 3), "points": len(rows)}
        self.note(f"angle fit: pan {ps:.2f} deg/unit, tilt {ts:.2f} deg/unit, worst error {pres:.2f} deg")
        if pres > self.MAX_ANGLE_ERR or abs(ps) < 30:
            del self.result["angles"]
            raise CalError(f"the camera's angle readout did not fit a straight line (worst error {pres:.1f} deg); "
                           "the angle mapping was left as it was")
        # use the new mapping for the rest of the run
        self._saved_angles = {k: self.p[k] for k in ("pan_offset", "pan_scale", "tilt_offset", "tilt_scale")}
        self.p.update({k: self.result["angles"][k] for k in self._saved_angles})
        self.settle()

    MAX_ANGLE_ERR = 2.0   # deg: worst point off the fitted angle mapping before the fit is refused
    QUALITY = 5.0   # how many deviations the best fit must stand above the other candidates
    PW, PH = 640, 360

    @staticmethod
    def _prep(img):
        """High-pass (drops sky gradients and vignetting) then a light blur (widens the match peak)."""
        return cv2.GaussianBlur(img - cv2.GaussianBlur(img, (0, 0), 6), (0, 0), 1.6)

    def _score(self, A, B, pose_a, pose_b, hfov):
        """How well frame A, re-projected for the head move pose_a -> pose_b at this FOV, matches frame B.

        A pure head rotation maps one picture onto the other exactly (K R K^-1), field rotation
        included, so this works anywhere in the sky and ignores anything fixed to the screen
        (overlay text, hot pixels, vignetting).
        """
        w, h = self.PW, self.PH
        f = w / 2 / math.tan(math.radians(hfov) / 2)
        K = np.array([[f, 0, w / 2], [0, f, h / 2], [0, 0, 1.0]])
        def M(az, el):
            fw, r, u = geo.camera_basis(az, el)
            return np.array([r, -np.asarray(u), fw])
        Hm = K @ M(*pose_b) @ M(*pose_a).T @ np.linalg.inv(K)
        Aw = cv2.warpPerspective(A, Hm, (w, h), flags=cv2.INTER_LINEAR, borderValue=0)
        mask = cv2.warpPerspective(self._ones, Hm, (w, h), flags=cv2.INTER_NEAREST, borderValue=0) > 0.5
        if mask.sum() < 0.2 * w * h:
            return -1.0
        a, b = Aw[mask], B[mask]
        a = a - a.mean(); b = b - b.mean()
        den = math.sqrt(float((a * a).sum()) * float((b * b).sum()))
        return float((a * b).sum() / den) if den > 1e-6 else -1.0

    def _fit(self, a, b, score, lo, hi, n=90):
        """Maximise score(x) over [lo, hi] (log-spaced, then refined). Returns (x, quality)."""
        A, B = self._prep(a), self._prep(b)
        self._ones = np.ones((self.PH, self.PW), np.float32)
        xs = np.exp(np.linspace(math.log(lo), math.log(hi), n))
        sc = np.array([score(A, B, x) for x in xs])
        k = int(sc.argmax())
        rest = np.delete(sc, range(max(0, k - 3), min(n, k + 4)))
        rest = rest[rest > -1]
        q = float((sc[k] - np.median(rest)) / max(1e-4, rest.std())) if len(rest) > 8 and sc[k] > 0.05 else 0.0
        x0, x1 = xs[max(0, k - 1)], xs[min(n - 1, k + 1)]
        for _ in range(3):
            fine = np.linspace(x0, x1, 9)
            fs = [score(A, B, x) for x in fine]
            m = int(np.argmax(fs))
            x0, x1 = fine[max(0, m - 1)], fine[min(8, m + 1)]
        return float((x0 + x1) / 2), q

    def _measure_fov(self, zoom):
        """Pan by a small known angle; find the FOV at which the two pictures line up.

        Returns (hfov_deg, pan_reversed, quality, degrees moved).
        """
        _, az, el, _ = self.true_pose()
        nominal = geo.hfov_from_cfg(self.p, zoom)
        a = self.settle()
        best = None
        for frac in (0.10, 0.06, 0.16):  # retry with other step sizes if the match is unclear
            step = frac * nominal / max(0.25, math.cos(math.radians(el)))
            self.goto(az + step, el, zoom)
            b = self.settle()
            _, az2, el2, _ = self.true_pose()
            moved = geo.wrap180(az2 - az)
            self.goto(az, el, zoom)
            if abs(moved) < step * 0.3:
                raise CalError("the head did not move as commanded (check PTZ control)")
            for sign in (1, -1):
                hf, q = self._fit(a, b, lambda A, B, x: self._score(A, B, (az, el), (az + sign * moved, el2), x),
                                  nominal * 0.5, min(150.0, nominal * 1.9))
                if best is None or q > best[2]:
                    best = (hf, sign < 0, q, moved)
            if best[2] >= self.QUALITY:
                break
            a = self.settle()
        if best[2] < self.QUALITY:
            raise CalError(f"could not line the picture up at zoom {zoom:.0f}x - aim at a scene with more "
                           f"detail (horizon, buildings, trees or a bright star field)")
        return best

    def step_optics(self):
        _, az, el, _ = self.true_pose()
        hfov, pan_reversed, resp, moved = self._measure_fov(1.0)
        self.note(f"wide-angle field of view {hfov:.2f} deg (was {self.p['hfov_wide_deg']:.2f}), match quality {resp:.1f}")
        if pan_reversed:
            self.note("pan direction is reversed relative to the current mapping", ok=None)
        # tilt: find the scale (and sign) of tilt movement that lines the pictures up
        a = self.settle()
        vfov = hfov * self.d.H / self.d.W
        step = 0.14 * vfov * (1 if el < 70 else -1)
        self.goto(az, el + step, 1.0)
        b = self.settle()
        _, _, el2, _ = self.true_pose()
        cmd = el2 - el
        self.goto(az, el, 1.0)
        res = {"hfov_wide_deg": round(hfov, 3), "pan_reversed": bool(pan_reversed), "match_quality": round(resp, 1)}
        best = (float("nan"), 0.0)
        if abs(cmd) > 0.05:
            for sign in (1, -1):
                k, q = self._fit(a, b, lambda A, B, x: self._score(A, B, (az, el), (az, el + sign * x * cmd), hfov), 0.6, 1.6)
                if q > best[1]:
                    best = (sign * k, q)
        ratio = best[0]
        if best[1] < self.QUALITY or not math.isfinite(ratio):
            self.note("could not measure tilt (not enough detail in the picture); tilt scale unchanged", ok=None)
        else:
            res["tilt_ratio"] = round(float(ratio), 4)
            res["tilt_reversed"] = bool(ratio < 0)
            self.note(f"tilt: commanded {cmd:+.2f} deg, picture moved {cmd * ratio:+.2f} deg (ratio {ratio:.3f})")
        self.result["optics"] = res
        self._hfov_meas = hfov

    def step_zoom(self):
        zmax = float(self.p["max_zoom"])
        levels = [z for z in (1, 2, 4, 8, 16, 25, 32) if z < zmax * 0.98] + [zmax]
        _, az, el, _ = self.true_pose()
        table = [[1.0, round(getattr(self, "_hfov_meas", self.p["hfov_wide_deg"]), 3)]]
        for z in levels[1:]:
            self._check()
            self.goto(az, el, z)
            self.settle(timeout=20, quiet=1.2)
            time.sleep(1.0)  # let autofocus finish
            try:
                hfov, _, resp, _ = self._measure_fov(z)
            except CalError as e:
                self.note(f"zoom {z:.0f}x: skipped ({str(e)[:70]})", ok=None)
                continue
            ideal = geo.hfov_for_zoom(table[0][1], z)
            table.append([float(z), round(hfov, 4)])
            self.note(f"zoom {z:.0f}x: field of view {hfov:.3f} deg (ideal lens {ideal:.3f}), quality {resp:.2f}")
        self.goto(az, el, 1.0)
        self.settle(timeout=20, quiet=1.0)
        if len(table) >= 3:
            self.result["zoom"] = {"zoom_table": table}
        else:
            self.note("zoom table not measured (too few zoom levels gave a clear picture shift)", ok=None)

    @staticmethod
    def _changed(ref, g):
        """Size of the brightest changes between two frames (robust to sensor noise)."""
        sm = lambda x: cv2.GaussianBlur(cv2.resize(x, (640, 360), interpolation=cv2.INTER_AREA).astype(np.float32), (0, 0), 1.2)
        return float(np.percentile(np.abs(sm(g) - sm(ref)), 99.9))

    def _run_axis(self, pan_dps, tilt_dps, secs=1.6):
        """Drive at a commanded rate; return (measured dps, head lag s, video lag s)."""
        self.settle()
        ref = self.d.last_gray
        noise = 0.0
        for _ in range(4):  # how much a still picture changes frame to frame
            time.sleep(0.12)
            noise = max(noise, self._changed(ref, self.d.last_gray))
        t_cmd = time.time()
        _, az0, el0, _ = self.true_pose()
        samples, t_img, t_head = [], None, None
        while time.time() - t_cmd < secs:
            self._check()
            self.ptz.set_rates(pan_dps, tilt_dps, 0.0, hold=0.5)
            t, az, el, _ = self.true_pose()
            v = geo.wrap180(az - az0) if pan_dps else el - el0
            samples.append((t, v))
            if t_head is None and abs(v) > 0.08:
                t_head = t
            if t_img is None:
                g = self.d.last_gray
                if g is not None:
                    if self._changed(ref, g) > max(2.5 * noise, noise + 6):
                        t_img = time.time()
            time.sleep(0.03)
        self.ptz.stop()
        ts = np.array([s[0] for s in samples]); vs = np.array([s[1] for s in samples])
        mid = (ts > t_cmd + 0.6) & (ts < t_cmd + secs - 0.05)
        uniq = np.unique(ts[mid])
        if len(uniq) < 3:
            raise CalError("head position did not update fast enough to measure speed")
        rate = float(np.polyfit(ts[mid], vs[mid], 1)[0])
        head_lag = (t_head - t_cmd) if t_head else None
        return rate, head_lag, (t_img - t_cmd) if t_img else None

    def _collect_motion(self):
        """Record every processed frame (arrival time, small grey picture) and the head's readout while the
        speed runs move the head, for measuring the video delay."""
        frames, poses = [], {}

        def tap(ts, full, pose):
            g = cv2.cvtColor(cv2.resize(full, (480, 270), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
            frames.append((ts + self.d.video_latency, g.astype(np.float32)))
            for h in list(getattr(self.ptz, "hist", [])):
                poses[h[0]] = h
        return frames, poses, tap

    @staticmethod
    def video_delay(frames, poses, runs, hfov):
        """The delay that best lines the picture's own motion up with the head's readout.

        frames: [(arrival t, grey)], poses: [(t, az, el, zoom)] from the head, runs: [(t_start, t_end)].
        The shift of the whole picture from frame to frame (phase correlation) gives where the view pointed;
        compared with the readout at arrival - delay, the residual is smallest at the true delay. Returns
        (delay s, how much better the best fit is than a typical one), or (None, 0) if the view had too little
        detail to follow."""
        if len(poses) < 10 or len(frames) < 20:
            return None, 0.0
        P = np.array(sorted(poses.values()))
        ht, haz, hel = P[:, 0], np.degrees(np.unwrap(np.radians(P[:, 1]))), P[:, 2]
        win = cv2.createHanningWindow((480, 270), cv2.CV_32F)
        segs = []
        for t0, t1 in runs:
            fr = [f for f in frames if t0 - 0.3 <= f[0] <= t1 + 0.4]
            if len(fr) < 10:
                continue
            T, X, Y = [fr[0][0]], [0.0], [0.0]
            for (_, a), (tb, b) in zip(fr, fr[1:]):
                (dx, dy), _ = cv2.phaseCorrelate(a, b, win)
                T.append(tb)
                X.append(X[-1] + dx)
                Y.append(Y[-1] + dy)
            segs.append((np.array(T), np.array(X) * hfov / 480, np.array(Y) * hfov / 480))
        if not segs:
            return None, 0.0
        res = []
        delays = np.arange(0.0, 1.6, 0.01)
        for dly in delays:
            err = 0.0
            for T, X, Y in segs:
                m = (T - dly > ht[0]) & (T - dly < ht[-1])
                if m.sum() < 8:
                    err += 1e9
                    continue
                for img, h in ((X[m], np.interp(T[m] - dly, ht, haz)), (Y[m], np.interp(T[m] - dly, ht, hel))):
                    if np.ptp(h) < 0.5:
                        continue
                    A = np.c_[h, np.ones_like(h)]
                    c, *_ = np.linalg.lstsq(A, img, rcond=None)
                    # the picture must move about as far as the head did (opposite way): else it slipped
                    if not 0.6 < abs(c[0]) < 1.6:
                        err += float(np.sum((img - img.mean()) ** 2))
                    else:
                        err += float(np.sum((A @ c - img) ** 2))
            res.append(err)
        res = np.array(res)
        k = int(np.argmin(res))
        if res[k] >= 1e9:
            return None, 0.0
        contrast = float(np.median(res) / max(1e-9, res[k]))
        return float(delays[k]), contrast

    def step_speed(self):
        _, az, el, _ = self.true_pose()
        res, lags_h, lags_v = {}, [], []
        frames, poses, tap = self._collect_motion()
        runs = []
        self.d.taps.append(tap)
        try:
            self._speed_runs(az, el, res, lags_h, lags_v, runs)
        finally:
            if tap in self.d.taps:
                self.d.taps.remove(tap)
        if lags_h:
            res["head_lag_s"] = round(float(np.median(lags_h)), 3)
        if not self.d.simulated:
            dly, contrast = self.video_delay(frames, poses, runs, self.d.pose["hfov"])
            if dly is not None and contrast > 3.0:
                res["video_latency_s"] = round(dly, 3)
            else:
                self.note("video delay: too little detail in view to measure it (point at scenery or a starry "
                          "patch and run again); keeping " + f"{self.d.video_latency:.2f} s", ok=False)
        self.note(f"speed: pan x{res['pan_gain']:.2f}, tilt x{res['tilt_gain']:.2f} of commanded; head lag "
                  f"{res.get('head_lag_s', '?')} s, video delay {res.get('video_latency_s', 'n/a')} s")
        self.result["speed"] = res

    def _speed_runs(self, az, el, res, lags_h, lags_v, runs):
        for axis, speeds in (("pan", (10.0, 30.0)), ("tilt", (8.0, -8.0))):
            gains = []
            for sp in speeds:
                self._check()
                t_run = time.time()
                rate, hl, vl = self._run_axis(sp if axis == "pan" else 0.0, sp if axis == "tilt" else 0.0)
                time.sleep(1.3)                  # let the head stop, and the video show it, before going back
                runs.append((t_run, time.time()))
                gains.append(rate / sp)
                if hl is not None:
                    lags_h.append(hl)
                if vl is not None:
                    lags_v.append(vl)
                self.note(f"{axis} commanded {sp:+.0f} deg/s -> measured {rate:+.2f} deg/s")
                self.goto(az, el, 1.0)
                self.settle()
            g = float(np.mean(gains))
            res[f"{axis}_gain"] = round(g, 4)
            res[f"{axis}_gains"] = [round(x, 3) for x in gains]
            res[f"max_{axis}_dps"] = round(self.p[f"max_{axis}_dps"] * abs(g), 2)

    # ------------------------------------------------------------ results
    def summary(self):
        return {"cam": self.d.id, "state": self.state, "error": self.error, "progress": self.progress[-40:],
                "result": self.result, "elapsed_s": round(time.time() - self.t0)}

    def revert_trial(self):
        if getattr(self, "_saved_angles", None):
            self.p.update(self._saved_angles)
            self._saved_angles = None

    def apply(self):
        """Write the measured values into the camera's settings. Returns the list of changes."""
        p, r, ch = self.p, self.result, []
        _, _, el_now, _ = self.true_pose()

        def setv(k, v):
            if p.get(k) != v:
                ch.append(f"{k}: {p.get(k)} -> {v}")
                p[k] = v
        st = r.get("stars") or r.get("sun")
        if st and self.d.simulated:
            ch.append(f"simulated camera is already aligned (measured {st['d_az']:+.2f} / {st['d_el']:+.2f} deg)")
        elif st:
            setv("north_offset_deg", round((p["north_offset_deg"] + st["d_az"]) % 360.0, 3))
            setv("level_offset_deg", round(p.get("level_offset_deg", 0.0) + st["d_el"], 3))
            p["aligned_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if set(r) <= {"stars", "sun"}:
            return ch
        if "angles" in r:
            self._saved_angles = None  # already live
            ch.append(f"angle mapping fitted to the camera's degree readout ({r['angles']['fit_error_deg']} deg error)")
        o = r.get("optics", {})
        if o.get("hfov_wide_deg"):
            setv("hfov_wide_deg", o["hfov_wide_deg"])
        if o.get("pan_reversed"):
            setv("pan_scale", -p["pan_scale"])
            ch.append("pan direction flipped - re-align to north")
        ratio = o.get("tilt_ratio")
        if ratio and "angles" not in r and (ratio < 0 or abs(ratio - 1) > 0.03) and hasattr(self.ptz, "raw"):
            raw_y = self.ptz.raw[1]
            new_scale = round(p["tilt_scale"] * ratio, 3)
            setv("tilt_offset", round(el_now - p.get("level_offset_deg", 0.0) - new_scale * raw_y, 3))
            setv("tilt_scale", new_scale)
        if "zoom" in r:
            setv("zoom_table", r["zoom"]["zoom_table"])
        s = r.get("speed", {})
        for axis in ("pan", "tilt"):
            if s.get(f"{axis}_gain", 1) < -0.2:        # the head went the other way: flip the speed direction
                setv(f"{axis}_rate_sign", -int(p.get(f"{axis}_rate_sign", 1)))
        for k in ("max_pan_dps", "max_tilt_dps"):
            if s.get(k) and 0.2 < s[k] / p[k] < 5:
                setv(k, s[k])
        if s.get("head_lag_s") is not None:
            setv("lag_s", s["head_lag_s"])
        if s.get("video_latency_s") is not None:
            if self.d.cam.get("video_latency_s") != s["video_latency_s"]:
                ch.append(f"video_latency_s: {self.d.cam.get('video_latency_s')} -> {s['video_latency_s']}")
            self.d.cam["video_latency_s"] = s["video_latency_s"]
            self.d.video_latency = s["video_latency_s"]
        p["calibrated_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return ch
