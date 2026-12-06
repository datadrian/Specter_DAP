"""Two cameras working as a pair.

INDEPENDENT: each camera on its own (cameras at different sites still hand unidentified targets over for
             triangulation, as before).
LINKED:      both point the same way. Moving one (jog, aim, zoom, home) moves the other with it.
SPLIT SKY:   each watches its own part of the sky (side by side by default), so together they cover twice
             as much.
In LINKED and SPLIT SKY, whatever either camera locks onto, the other turns to as well: it is steered onto
the target's direction from the first camera's track, and once it is there it takes its own lock and
follows by itself.

MATCH CAMERAS points both at the same spot and compares the pictures (features by day, star patterns at
night) to correct the second camera's north and level so both really point the same way."""
import logging
import math
import threading
import time

import cv2
import numpy as np

from . import geo

log = logging.getLogger("ufodap.pair")

MODES = ("independent", "linked", "split")
CO_LOCATED_M = 100.0          # closer than this the two cameras see the same scene (no parallax to speak of)


def match_views(ga, gb, dots_a=None, dots_b=None):
    """Similarity transform (2x3) taking pixels of picture A onto the same scene in picture B.

    Tries image features first (daytime scenery, clouds, the Moon), then the pattern of stars (dots_a,
    dots_b: (N, 2+) arrays, brightest first). Returns (M, inliers, how) or (None, 0, why)."""
    ua = np.clip(ga, 0, 255).astype(np.uint8)
    ub = np.clip(gb, 0, 255).astype(np.uint8)
    orb = cv2.ORB_create(3000, fastThreshold=10)
    ka, da = orb.detectAndCompute(ua, None)
    kb, db = orb.detectAndCompute(ub, None)
    if da is not None and db is not None and len(ka) >= 20 and len(kb) >= 20:
        pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da, db, k=2)
        good = [m for m, *n in pairs if n and m.distance < 0.75 * n[0].distance]
        if len(good) >= 12:
            pa = np.float32([ka[m.queryIdx].pt for m in good])
            pb = np.float32([kb[m.trainIdx].pt for m in good])
            M, inl = cv2.estimateAffinePartial2D(pa, pb, method=cv2.RANSAC, ransacReprojThreshold=2.0,
                                                 maxIters=4000, confidence=0.999)
            n = int(inl.sum()) if inl is not None else 0
            if M is not None and n >= 15:
                return M, n, "features"
    if dots_a is not None and dots_b is not None and len(dots_a) >= 6 and len(dots_b) >= 6:
        from .skyid import solve_triangles
        a = np.asarray(dots_a, float)[:40, :2]
        b = np.asarray(dots_b, float)[:40, :2]
        M = solve_triangles(b, a, tol=3.0, max_rot=20.0, scale=(0.85, 1.18))
        if M is not None:
            # refine on every star pair that lines up
            q = a @ M[:, :2].T + M[:, 2]
            dist = np.sqrt(((q[:, None] - b[None]) ** 2).sum(-1))
            j = dist.argmin(1)
            ok = dist[np.arange(len(a)), j] < 3.0
            if ok.sum() >= 6:
                M2, _ = cv2.estimateAffinePartial2D(a[ok].astype(np.float32), b[j[ok]].astype(np.float32))
                return (M2 if M2 is not None else M), int(ok.sum()), "stars"
    return None, 0, "too little detail in view to compare (point at scenery by day, or a starry patch at night)"


def pointing_error(M, pose_a, pose_b, w, h):
    """From a match A->B of two cameras told to point the same way: how far B's own idea of its pointing
    is off (add to B's north and level), its roll against A, and its field of view against A's."""
    cx, cy = w / 2.0, h / 2.0
    qx, qy = M[0, 0] * cx + M[0, 1] * cy + M[0, 2], M[1, 0] * cx + M[1, 1] * cy + M[1, 2]
    az_a, el_a = geo.pixel_to_azel(cx, cy, w, h, pose_a["az"], pose_a["el"], pose_a["hfov"])
    az_b, el_b = geo.pixel_to_azel(qx, qy, w, h, pose_b["az"], pose_b["el"], pose_b["hfov"])
    scale = math.hypot(M[0, 0], M[1, 0])
    return {"d_az": geo.wrap180(az_a - az_b), "d_el": el_a - el_b,
            "roll_deg": math.degrees(math.atan2(M[1, 0], M[0, 0])),
            "scale": scale}


class Pair:
    def __init__(self, mission):
        self.m = mission
        self.pc = mission.cfg.setdefault("pair", {})
        self.pc.setdefault("mode", "independent")
        self.pc.setdefault("homes", {})
        self.mode = self.pc["mode"] if self.pc["mode"] in MODES else "independent"
        self.job = None             # MATCH CAMERAS progress
        self.slaved = {}            # camera id -> id of the camera whose target it is being steered onto
        self.last_sync = {}
        self.near_since = {}
        self.cue_lock_t = {}
        self._apply_homes()

    def _apply_homes(self):
        """Patrol positions for the mode the settings start in."""
        cams = self.cams
        if len(cams) < 2:
            return
        for d in cams[1:]:
            if self.mode == "linked":
                d.ptz.home = cams[0].ptz.home
            elif self.mode == "split" and self.pc["homes"].get(d.id):
                h = self.pc["homes"][d.id]
                d.ptz.home = (h["az"], h["el"], h.get("zoom", 1.0))

    # ------------------------------------------------------------ helpers
    @property
    def cams(self):
        return [d for d in self.m.daus if d.cam.get("enabled", True)][:2]

    def active(self):
        return self.mode != "independent" and len(self.cams) >= 2

    def co_located(self, a, b):
        return float(np.linalg.norm(np.asarray(self.m.sites_enu[a.site_id]) -
                                    np.asarray(self.m.sites_enu[b.site_id]))) < CO_LOCATED_M

    def _free(self, d):
        return not (d.manual or d.calibrating or d.photo)

    def _save(self):
        self.pc["mode"] = self.mode
        if self.m.save_config:
            self.m.save_config()

    def _home_of(self, d):
        h = d.cam["ptz"]["home"]
        return float(h["az"]), float(h["el"]), float(h.get("zoom", 1.0))

    # ------------------------------------------------------------ modes
    def set_mode(self, mode):
        if mode not in MODES:
            return {"ok": False, "error": f"unknown mode {mode}"}
        cams = self.cams
        if len(cams) < 2 and mode != "independent":
            return {"ok": False, "error": "needs two cameras"}
        self.mode = mode
        self.slaved.clear()
        lead = cams[0] if cams else None
        for d in cams[1:]:
            if mode == "linked":
                d.ptz.home = lead.ptz.home
                if self._free(d) and not d.lock:
                    p = lead.pose
                    d.ptz.goto(p["az"], p["el"], p["zoom"])
            elif mode == "split":
                h = self.pc["homes"].get(d.id)
                if not h:
                    # side by side: the next view along in azimuth, with a little overlap
                    la, le, _ = self._home_of(lead)
                    h = {"az": round((la + 0.9 * float(d.cam["ptz"]["hfov_wide_deg"])) % 360.0, 2), "el": le,
                         "zoom": 1.0}
                    self.pc["homes"][d.id] = h
                d.ptz.home = (h["az"], h["el"], h.get("zoom", 1.0))
                if self._free(d) and not d.lock:
                    d.ptz.go_home()
            else:
                d.ptz.home = self._home_of(d)
        self._save()
        msg = {"independent": "cameras INDEPENDENT", "linked": "cameras LINKED: they move together",
               "split": "SPLIT SKY: each camera watches its own part of the sky; both turn to any target"}[mode]
        self.m.say("MC", msg)
        return {"ok": True, "mode": mode}

    def set_split_home(self, d):
        """SET HOME on a camera in SPLIT SKY sets that camera's own patrol position."""
        self.pc["homes"][d.id] = {"az": round(d.pose["az"], 2), "el": round(d.pose["el"], 2),
                                  "zoom": round(d.pose["zoom"], 2)}
        self._save()

    def fan_out(self, c):
        """In LINKED mode, the cameras a steering command applies to (the one it was sent to first)."""
        if self.mode != "linked" or len(self.cams) < 2:
            return None
        src = self.m.dau(c["cam"])
        if src not in self.cams:
            return None
        return [src] + [d for d in self.cams if d is not src and self._free(d) and not d.lock]

    # ------------------------------------------------------------ the loop
    def step(self, t):
        if not self.active():
            self.slaved.clear()
            return
        cams = self.cams
        # the camera holding the steadiest target leads; the other turns to it
        src = None
        for d in cams:
            lk = d.lock
            if lk and lk.misses < 3 and lk.hits > 5 and lk.duration >= 1.0 and len(lk.azel) >= 3 and \
                    (src is None or lk.hits > src.lock.hits):
                src = d
        for dst in cams:
            if dst is src:
                continue
            if src is None or dst.lock or not self._free(dst) or not dst.follow:
                if self.slaved.pop(dst.id, None) and not dst.lock:
                    dst.ptz.stop()
                self.near_since.pop(dst.id, None)
                continue
            self._steer_onto(dst, src, t)
        if src is None and self.mode == "linked":
            self._keep_together(t)

    def target_for(self, dst, src):
        """Where dst must point to see src's target (same direction if co-located)."""
        lk = src.lock
        if self.co_located(src, dst):
            return lk.az, lk.el
        if lk.match and lk.match.get("range_km"):
            rng = lk.match["range_km"] * 1000.0
        else:
            rng = float(self.m.cfg["follow"]["cue_range_m"])
        p = np.asarray(self.m.sites_enu[src.site_id]) + geo.dir_from_azel(lk.az, lk.el) * rng
        az, el, _ = geo.azel_range(np.asarray(self.m.sites_enu[dst.site_id]), p)
        return az, el

    def _steer_onto(self, dst, src, t):
        lk = src.lock
        if self.slaved.get(dst.id) != src.id:
            self.slaved[dst.id] = src.id
            self.near_since.pop(dst.id, None)
            self.m.say(dst.name, f"turning to {src.name}'s TGT-{lk.id:03d}")
        fc = dst.fc
        az, el = self.target_for(dst, src)
        raz, rel, tot = geo.angular_rate(lk.azel, fc.get("ff_rate_span_s", 1.2))
        lag = max(float(dst.cam["ptz"].get("lag_s", 0.0)), float(fc.get("min_head_lag_s", 0.35)))
        # src's position is a frame old (its video delay); dst answers after its own head lag
        lead = (t - lk.t) + src.video_latency + lag
        pose = dst.ptz.status()
        hf = pose["hfov"]
        err_az = geo.wrap180(az + raz * lead - pose["az"])
        err_el = el + rel * lead - pose["el"]
        off = math.hypot(err_az * math.cos(math.radians(el)), err_el) / hf
        kp = fc.get("acquire_loop_gain", 0.35) / (lag + dst.video_latency + 0.1)
        ra, re = kp * err_az + raz, kp * err_el + rel
        cap = fc.get("max_slew_factor", 1.5) * min(tot, dst.tc.get("max_target_rate_dps", 10.0)) + 0.15 * hf
        sp = math.hypot(ra * math.cos(math.radians(pose["el"])), re)
        if sp > cap > 0:
            ra, re = ra * cap / sp, re * cap / sp
        if pose["el"] <= fc.get("min_el", -2.0) and re < 0:
            re = 0.0
        # zoom toward src's, no further than this camera's pointing can be trusted
        want = min(src.pose["zoom"], float(self.pc.get("follow_zoom_max", 8.0 if self.pc.get("matched") else 3.0)))
        zr = 0.0
        if pose["zoom"] > want * 1.15 or (off > 0.25 and pose["zoom"] > 1.05):
            zr = -1.0
        elif pose["zoom"] < want / 1.15 and off < 0.08:
            zr = fc.get("zoom_in_rate", 0.2)
        dst.ptz.set_rates(ra, re, zr, hold=0.4)
        dst.cue_hint = (az, el, t + 2.0)
        dst.slaved_until = t + 1.0
        # Once on target, hand over: dst takes its own lock where the target should be in its picture.
        if off < 0.05:
            self.near_since.setdefault(dst.id, t)
            if t - self.near_since[dst.id] > 1.0 and t - self.cue_lock_t.get(dst.id, 0.0) > 4.0:
                p = geo.azel_to_pixel(az, el, dst.W, dst.H, dst.pose["az"], dst.pose["el"], dst.pose["hfov"])
                if p and 0 < p[0] < dst.W and 0 < p[1] < dst.H:
                    self.cue_lock_t[dst.id] = t
                    dst.lock_at(p[0], p[1], source="cue")
        else:
            self.near_since.pop(dst.id, None)

    def _keep_together(self, t):
        """LINKED with no target: once the lead camera stops, bring the other to exactly where it is."""
        lead, *rest = self.cams
        lp = lead.pose
        if lp.get("moving") or lp.get("cmd_active"):
            return
        for d in rest:
            if not self._free(d) or d.lock or d.pose.get("moving") or d.pose.get("cmd_active"):
                continue
            p = d.pose
            off = geo.ang_sep(p["az"], p["el"], lp["az"], lp["el"])
            if (off > 0.05 or abs(p["zoom"] - lp["zoom"]) > 0.03 * lp["zoom"]) and t - self.last_sync.get(d.id, 0) > 2.0:
                self.last_sync[d.id] = t
                d.ptz.goto(lp["az"], lp["el"], lp["zoom"])

    # ------------------------------------------------------------ MATCH CAMERAS
    def match(self):
        cams = self.cams
        if len(cams) < 2:
            return {"ok": False, "error": "needs two cameras"}
        a, b = cams[0], cams[1]
        if not self.co_located(a, b):
            return {"ok": False, "error": f"{a.name} and {b.name} are at different sites, so they see nearby things "
                                          "from different angles. Use STAR ALIGN on each camera instead: the stars "
                                          "are far enough away that both then agree."}
        if self.job and self.job.get("state") == "running":
            return {"ok": False, "error": "already matching"}
        for d in (a, b):
            if not self._free(d):
                return {"ok": False, "error": f"{d.name} is busy (manual, calibrating or taking photos)"}
        self.job = {"state": "running", "progress": [], "t0": time.time()}
        threading.Thread(target=self._match_run, args=(a, b), daemon=True, name="pair-match").start()
        return {"ok": True}

    def _note(self, msg, ok=True):
        self.job["progress"].append({"t": round(time.time() - self.job["t0"], 1), "msg": msg, "ok": ok})
        self.m.say("MC", f"MATCH CAMERAS: {msg}", level="info" if ok else "warn")

    def _grab(self, d, n=4):
        acc = None
        for _ in range(n):
            n0, t_end = d.frame_no, time.time() + 3
            while d.frame_no == n0 and time.time() < t_end:
                time.sleep(0.005)
            g = d.last_gray
            if g is None:
                raise RuntimeError(f"no video from {d.name}")
            acc = g.astype(np.float32) if acc is None else acc + g
        return acc / n, dict(d.pose)

    @staticmethod
    def _settle(cams, timeout=20.0):
        t_end, still = time.time() + timeout, None
        while time.time() < t_end:
            if any(d.ptz.status().get("moving") for d in cams):
                still = None
            elif still is None:
                still = time.time()
            elif time.time() - still > 1.0:
                break
            time.sleep(0.05)
        time.sleep(0.3 + max(d.video_latency for d in cams))

    def _match_run(self, a, b):
        try:
            for d in (a, b):
                if d.lock:
                    d.release(ignore=False, why="matching the cameras")
                d.no_autolock_until = time.time() + 120
            pa = a.ptz.status()
            az, el, z = pa["az"], pa["el"], 1.0
            self._note(f"both cameras to AZ {az:.1f} EL {el:.1f}, wide")
            res = None
            for k in range(3):
                a.ptz.goto(az, el, z)
                b.ptz.goto(az, el, z)
                self._settle((a, b))
                ga, pose_a = self._grab(a)
                gb, pose_b = self._grab(b)
                da = db = None
                try:
                    da = self.m.skyid.dots(a, np.clip(ga, 0, 255).astype(np.uint8))
                    db = self.m.skyid.dots(b, np.clip(gb, 0, 255).astype(np.uint8))
                except Exception:
                    log.exception("star dots")
                M, n, how = match_views(ga, gb, da, db)
                if M is None:
                    raise RuntimeError(how)
                res = pointing_error(M, pose_a, pose_b, a.W, a.H)
                self._note(f"pass {k + 1}: {b.name} off by AZ {res['d_az']:+.2f} EL {res['d_el']:+.2f} deg, "
                           f"roll {res['roll_deg']:+.2f} deg, field of view x{1 / res['scale']:.3f} "
                           f"({n} {how} matched)")
                if abs(res["d_az"]) * math.cos(math.radians(el)) < 0.03 and abs(res["d_el"]) < 0.03:
                    break
                p = b.cam["ptz"]
                p["north_offset_deg"] = round((float(p["north_offset_deg"]) + res["d_az"]) % 360.0, 3)
                p["level_offset_deg"] = round(float(p.get("level_offset_deg", 0.0)) + res["d_el"], 3)
                if hasattr(self.m, "alignment_changed"):
                    self.m.alignment_changed(b)
                if abs(res["scale"] - 1.0) > 0.005 and abs(pose_b["zoom"] - 1.0) < 0.05:
                    # B shows the scene scale x larger than A: its view is that much narrower than A's
                    p["hfov_wide_deg"] = round(float(pose_a["hfov"]) / res["scale"], 3)
            b.cam["ptz"]["matched_to"] = {"cam": a.id, "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                          "roll_deg": round(res["roll_deg"], 2)}
            self.pc["matched"] = True
            self._save()
            done = (f"{b.name} now points with {a.name} to within "
                    f"{max(abs(res['d_az']) * math.cos(math.radians(el)), abs(res['d_el'])):.2f} deg")
            if abs(res["roll_deg"]) > 0.3:
                done += f" (it sits rolled {res['roll_deg']:+.1f} deg against {a.name}; level its mount to remove it)"
            self._note(done)
            self.job.update(state="done", result=res)
        except Exception as e:
            self.job.update(state="failed", error=str(e))
            self._note(f"failed: {e}", ok=False)
        finally:
            for d in (a, b):
                d.no_autolock_until = time.time() + 2.0

    def state(self):
        j = self.job
        return {"mode": self.mode, "cams": [d.id for d in self.cams], "slaved": dict(self.slaved),
                "matched": bool(self.pc.get("matched")),
                "co_located": len(self.cams) >= 2 and self.co_located(*self.cams[:2]),
                "match": None if not j else {"state": j["state"], "progress": j["progress"][-8:],
                                             "error": j.get("error")}}
