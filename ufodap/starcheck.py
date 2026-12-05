"""Star check: are the dots in the night view stars, or the sensor?

Watch the sky for a few seconds, nudge the camera a little, let it settle, and watch again.
* A star moves with the sky: after the nudge it is found again where the camera's move puts it.
* A hot pixel stays on the same pixel of the sensor whichever way the camera points.
* Grain comes and goes from frame to frame and is in neither place twice.
From the dots that turn out to be stars and the ones that turn out to be grain, the night view's black point is
set as low as it can go while the grain stays dark, and the hot pixels are masked out. It runs at full resolution
and at the normal 1280 view, since shrinking the picture changes how far stars stand out of the grain.
"""
import logging
import os
import threading
import time

import cv2
import numpy as np

from . import geo
from .nightview import NightView, measure_noise, residual

log = logging.getLogger("ufodap.starcheck")

FRAMES = 8              # frames watched at each position
STEADY = 0.7            # a dot seen in this share of the frames at one place is steady
TRANSIENT = 0.3         # ... in less than this share, it is grain
STEADY_SIGMA = 3.0      # a steady dot must stand this far out of the grain (noise lines up by chance below it)
NUDGE_FRAC = 0.08       # the nudge, as a share of the view's width (~4.6 deg at the widest)
SETTLE_S = 1.5
SIGMAS = np.arange(2.0, 8.01, 0.25)


def sky_residual(gray):
    """What the night view stretches, and its grain level: exactly the night view's own steps, so a black
    point chosen here in noise deviations means the same thing on screen."""
    d, g, sky = residual(gray)
    return d, measure_noise(g, sky)


def find_dots(d, noise, valid, min_sigma=2.0):
    """Local peaks of the residual above min_sigma noise deviations: (N, 3) array of x, y, peak/noise."""
    thr = max(1, int(min_sigma * noise))
    peak = cv2.dilate(d, np.ones((5, 5), np.uint8))
    m = (d >= peak) & (d > thr) & valid
    ys, xs = np.nonzero(m)
    if len(xs) > 20000:                       # a frame of pure grain at a very low threshold: keep the brightest
        keep = np.argsort(d[ys, xs])[-20000:]
        ys, xs = ys[keep], xs[keep]
    return np.stack([xs, ys, d[ys, xs] / noise], axis=1).astype(np.float32) if len(xs) else np.zeros((0, 3), np.float32)


def steady_and_grain(frames, valid):
    """Dots seen at the same place in most frames (stars and hot pixels), and per-frame dots that are not."""
    h, w = frames[0].shape
    count = np.zeros((h, w), np.uint8)        # strong dots: for finding steady ones
    seen = np.zeros((h, w), np.uint8)         # every dot: a faint star that keeps coming back is not grain
    per, noises = [], []
    k3 = np.ones((3, 3), np.uint8)
    for g in frames:
        d, noise = sky_residual(g)
        dots = find_dots(d, noise, valid)
        per.append(dots)
        noises.append(noise)
        hit = np.zeros((h, w), np.uint8)
        hit[dots[:, 1].astype(int), dots[:, 0].astype(int)] = 1
        seen += cv2.dilate(hit, k3)
        strong = dots[dots[:, 2] >= STEADY_SIGMA]
        hit[:] = 0
        hit[strong[:, 1].astype(int), strong[:, 0].astype(int)] = 1
        count += cv2.dilate(hit, k3)          # within 1 px counts as the same place
    n = len(frames)
    cm = seen
    steady = []
    ref = per[len(per) // 2]
    for x, y, p in ref:
        if p >= STEADY_SIGMA and count[int(y), int(x)] >= STEADY * n:
            pk = []
            for f in per:
                q = f[(np.abs(f[:, 0] - x) <= 2) & (np.abs(f[:, 1] - y) <= 2)]
                if len(q):
                    pk.append(float(q[:, 2].max()))
            steady.append((x, y, float(np.median(pk)) if pk else p))
    grain = [f[cm[f[:, 1].astype(int), f[:, 0].astype(int)] < TRANSIENT * n] for f in per]
    return np.array(steady, np.float32).reshape(-1, 3), grain, float(np.median(noises)), seen, n


def classify(sa, sb, pose_a, pose_b, w, h, seen_b=None, n_b=FRAMES):
    """Match steady dots before and after the nudge. Returns (stars, hot, unsure, shift error px).
    seen_b: how many frames after the nudge had a dot at each pixel (within 1 px). A faint star need not be
    steady there too: being found where the move puts it in half the frames is enough."""
    hfov = pose_a["hfov"]
    pred = []
    for x, y, _ in sa:
        a = geo.pixel_to_azel(x, y, w, h, pose_a["az"], pose_a["el"], hfov)
        p = geo.azel_to_pixel(a[0], a[1], w, h, pose_b["az"], pose_b["el"], pose_b["hfov"]) if a else None
        pred.append(p if p else (np.nan, np.nan))
    pred = np.array(pred, np.float32).reshape(-1, 2)
    if not len(sa) or not len(sb):
        return [], [], list(range(len(sa))), None
    # The head reports its angles to ~0.1 deg: find the common correction by voting over the brightest pairs.
    ia = np.argsort(-sa[:, 2])[:300]
    ib = np.argsort(-sb[:, 2])[:300]
    win = max(20.0, 0.012 * w)
    dx = (sb[ib, 0][None, :] - pred[ia, 0][:, None]).ravel()
    dy = (sb[ib, 1][None, :] - pred[ia, 1][:, None]).ravel()
    ok = (np.abs(dx) < win) & (np.abs(dy) < win)
    corr = np.zeros(2, np.float32)
    if ok.sum() >= 3:
        hist, xe, ye = np.histogram2d(dx[ok], dy[ok], bins=int(win), range=[[-win, win], [-win, win]])
        i, j = np.unravel_index(np.argmax(hist), hist.shape)
        cx, cy = (xe[i] + xe[i + 1]) / 2, (ye[j] + ye[j + 1]) / 2
        near = ok & (np.abs(dx - cx) < 3) & (np.abs(dy - cy) < 3)
        if near.sum() >= 3:
            corr = np.array([np.median(dx[near]), np.median(dy[near])], np.float32)
    pred = pred + corr
    stars, hot, unsure = [], [], []
    tol = max(2.5, w / 1280 * 1.5)
    for k, (x, y, _) in enumerate(sa):
        px, py = pred[k]
        if not (np.isfinite(px) and 10 < px < w - 10 and 10 < py < h - 10):
            continue                                          # moved out of the picture: can't tell
        if seen_b is not None:
            r = int(np.ceil(tol))
            ix, iy = int(round(px)), int(round(py))
            moved = int(seen_b[iy - r:iy + r + 1, ix - r:ix + r + 1].max()) >= 0.5 * n_b
            same = int(seen_b[int(y), int(x)]) >= STEADY * n_b
        else:
            moved = np.hypot(sb[:, 0] - px, sb[:, 1] - py).min() <= tol
            same = np.hypot(sb[:, 0] - x, sb[:, 1] - y).min() <= 1.5
        if same and not moved:
            hot.append(k)
        elif moved:
            stars.append(k)
        else:
            unsure.append(k)
    return stars, hot, unsure, float(np.hypot(*corr))


def choose_sigma(star_peaks, grain_frames, cur, frozen_peaks=None, share=0.2):
    """The lowest black point (in noise deviations) at which no more than `share` of the dots shown are grain.
    Some grain always gets through: setting the black point high enough to remove all of it hides most of the
    real stars too.
    frozen_peaks: dots that held still while the camera did but were not where the sky went after the nudge -
    grain the video encoder kept from frame to frame on a still picture. They show every frame."""
    rows = []
    fz = np.zeros(0) if frozen_peaks is None else np.asarray(frozen_peaks)
    for s in SIGMAS:
        g = float(np.mean([np.sum(f[:, 2] > s) for f in grain_frames])) if grain_frames else 0.0
        g += float(np.sum(fz > s))
        st = int(np.sum(star_peaks > s))
        rows.append((float(s), g, st))
    pick = next((r for r in rows if r[1] <= max(2.0, share * (r[1] + r[2]))), rows[-1])
    at_cur = min(rows, key=lambda r: abs(r[0] - cur))
    return pick, at_cur, rows


class StarCheck(threading.Thread):
    def __init__(self, dau, mission):
        super().__init__(daemon=True, name=f"starcheck-{dau.id}")
        self.d, self.m = dau, mission
        self.state = "running"
        self.result = None
        self.frames = []
        self.want = 0
        self.ev = threading.Event()

    def note(self, msg, level="info"):
        self.m.say(self.d.name, f"star check: {msg}", level)

    # Called from the DAU thread for every frame while the check is collecting.
    def tap(self, ts, frame, pose):
        if len(self.frames) >= self.want or pose.get("moving") or pose.get("cmd_active"):
            return
        self.frames.append((cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), dict(pose)))
        if len(self.frames) >= self.want:
            self.ev.set()

    def grab(self, n):
        self.frames, self.want = [], n
        self.ev.clear()
        self.d.tap = self.tap
        try:
            if not self.ev.wait(20):
                raise RuntimeError("no steady video from the camera")
        finally:
            self.d.tap = None
        return self.frames

    def settle(self):
        t_end = time.time() + 15
        time.sleep(0.6)
        while time.time() < t_end and (self.d.pose.get("moving") or self.d.pose.get("cmd_active")):
            time.sleep(0.1)
        time.sleep(SETTLE_S)

    def run(self):
        d = self.d
        d.calibrating = True
        home = (d.pose["az"], d.pose["el"], d.pose["zoom"])
        try:
            self.note("watching the sky, then nudging the camera a little - auto-detect is paused")
            a = self.grab(FRAMES)
            pose_a = a[len(a) // 2][1]
            step = NUDGE_FRAC * pose_a["hfov"]
            d.ptz.goto(pose_a["az"] + step / max(0.3, np.cos(np.radians(pose_a["el"]))),
                       pose_a["el"] + step * 0.5, pose_a["zoom"])
            self.settle()
            b = self.grab(FRAMES)
            pose_b = b[len(b) // 2][1]
            d.ptz.goto(*home)
            self.result = self.analyse([f for f, _ in a], [f for f, _ in b], pose_a, pose_b)
            self.apply(self.result)
            self.state = "done"
        except Exception as e:
            log.exception("star check")
            self.state = "failed"
            self.note(f"stopped: {e}", "warn")
            try:
                d.ptz.goto(*home)
            except Exception:
                pass
        finally:
            d.tap = None
            d.calibrating = False
            d.no_autolock_until = time.time() + 3.0

    def analyse(self, fa, fb, pose_a, pose_b):
        hide = self.d.cam.get("hide_text") or []
        out = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "nudge_deg": None}
        nv = self.d.cam.get("night_view", {})
        # full resolution is shown from a night view worked at NightView.WORK_W, so judge it at that size
        for name, width in (("hq", min(NightView.WORK_W, fa[0].shape[1])), ("std", 1280)):
            if width == fa[0].shape[1]:
                A, B = fa, fb
            else:
                h = round(fa[0].shape[0] * width / fa[0].shape[1])
                A = [cv2.resize(g, (width, h), interpolation=cv2.INTER_AREA) for g in fa]
                B = [cv2.resize(g, (width, h), interpolation=cv2.INTER_AREA) for g in fb]
            h, w = A[0].shape
            valid = np.ones((h, w), bool)
            m = int(0.02 * w)
            valid[:m], valid[-m:], valid[:, :m], valid[:, -m:] = False, False, False, False
            for x0, y0, x1, y1 in hide:
                valid[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)] = False
            valid[:int(h * 32 / 720)] = False                     # the overlay's bars
            valid[h - int(h * 32 / 720):] = False
            sa, grain_a, noise, _, _ = steady_and_grain(A, valid)
            sb, grain_b, _, seen_b, n_b = steady_and_grain(B, valid)
            stars, hot, unsure, corr = classify(sa, sb, pose_a, pose_b, w, h, seen_b, n_b)
            cur = float(nv.get(f"black_sigma_{name}", 2.5))
            pick, at_cur, rows = choose_sigma(sa[stars, 2] if stars else np.zeros(0), grain_a + grain_b, cur,
                                              sa[unsure, 2] if unsure else None)
            out[name] = {
                "width": w, "noise": round(noise, 2), "steady": int(len(sa)), "stars": len(stars), "hot": len(hot),
                "unsure": len(unsure), "pointing_correction_px": round(corr, 1) if corr is not None else None,
                "grain_per_frame_at_current": round(at_cur[1], 1), "stars_at_current": at_cur[2],
                "black_sigma_before": cur, "black_sigma": pick[0], "grain_per_frame": round(pick[1], 1),
                "stars_kept": pick[2],
                "hot_pixels": [[round(float(sa[k, 0]) / w, 6), round(float(sa[k, 1]) / h, 6)] for k in hot][:500],
                "curve": [(r[0], round(r[1], 1), r[2]) for r in rows],
            }
            if name == "std":
                self._picture(A[len(A) // 2], sa, stars, hot, unsure, grain_a[len(grain_a) // 2], pick[0])
        out["nudge_deg"] = round(geo.ang_sep(pose_a["az"], pose_a["el"], pose_b["az"], pose_b["el"]), 2)
        return out

    def _picture(self, g, sa, stars, hot, unsure, grain, sigma):
        """A picture of what was found, saved with the calibration results."""
        img = cv2.cvtColor(cv2.normalize(g, None, 0, 255, cv2.NORM_MINMAX), cv2.COLOR_GRAY2BGR)
        for x, y, p in grain:
            col = (0, 200, 255) if p > sigma else (0, 90, 120)
            cv2.drawMarker(img, (int(x), int(y)), col, cv2.MARKER_TILTED_CROSS, 5, 1)
        for k in stars:
            cv2.circle(img, (int(sa[k, 0]), int(sa[k, 1])), 7, (80, 230, 80), 1, cv2.LINE_AA)
        for k in hot:
            x, y = int(sa[k, 0]), int(sa[k, 1])
            cv2.rectangle(img, (x - 6, y - 6), (x + 6, y + 6), (60, 60, 255), 1)
        for k in unsure:
            cv2.circle(img, (int(sa[k, 0]), int(sa[k, 1])), 7, (200, 200, 200), 1, cv2.LINE_AA)
        cv2.putText(img, "green: star (moved with the sky)  red: hot pixel  grey: unsure  "
                         "x: grain (bright x: would show)", (10, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                    (230, 230, 230), 1, cv2.LINE_AA)
        folder = os.path.join(self.m.data_dir, "calibration")
        os.makedirs(folder, exist_ok=True)
        self.picture = os.path.join(folder, f"starcheck-{self.d.id}-{time.strftime('%Y%m%d-%H%M%S')}.jpg")
        cv2.imwrite(self.picture, img)

    def apply(self, r):
        nv = self.d.cam.setdefault("night_view", {})
        for name in ("hq", "std"):
            nv[f"black_sigma_{name}"] = r[name]["black_sigma"]
        nv["hot_pixels"] = r["hq"]["hot_pixels"]
        nv["checked_utc"] = r["utc"]
        self.d.viewer.night = {}                       # rebuild the night views with the new levels
        if getattr(self.m, "save_config", None):
            self.m.save_config()
        h, s = r["hq"], r["std"]
        self.note(f"nudged {r['nudge_deg']} deg. Full res: {h['stars']} stars moved with the sky, {h['hot']} hot "
                  f"pixels stayed put (now masked), {h['unsure']} unsure; grain showing as "
                  f"{h['grain_per_frame_at_current']} dots a frame at the old black point "
                  f"({h['black_sigma_before']} sigma) -> {h['grain_per_frame']} at {h['black_sigma']} sigma, "
                  f"{h['stars_kept']} stars still shown. 1280 view: {s['stars']} stars, black point "
                  f"{s['black_sigma_before']} -> {s['black_sigma']} sigma ({s['grain_per_frame_at_current']} -> "
                  f"{s['grain_per_frame']} grain dots a frame).")
