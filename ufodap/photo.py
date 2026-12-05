"""Star photography: long exposures by stacking, whole-sky surveys, and all-night programs.

The camera's own shutter stops at a fraction of a second, so a long exposure here is many frames added up.
Frames are summed for a short "sub" (about as long as the sky takes to drift half a pixel), each sub is
matched to the stars and warped onto the first one (the sky turns, and the head is never perfectly still), and
the subs are averaged. Averaging also beats down the camera's noise and compression grain, which one long
exposure would not.

  exposure  one section of sky for a set time (or until stopped)
  survey    the whole sky above min_el in overlapping tiles, joined into one all-sky picture
  program   all night on one section, stopping every so often for a survey and going back; at the end
            it compiles the deep stack, a star-trail picture, and timelapses of the section and the surveys

Everything goes to data/photos/<date>/<time>_<mode>/. A target the detector locks onto wins: photography
pauses while the event plays out and resumes afterwards (unless events_priority is off, when detection is
paused for the session instead).
"""
import glob
import json
import logging
import math
import os
import queue
import threading
import time

import cv2
import numpy as np

from . import astro, geo, osdclean
from .skyid import apply_fix, unapply_fix

log = logging.getLogger("ufodap.photo")

SIDEREAL_DPS = 360.98564736629 / 86400.0
WORK_W = 1920                     # pictures are matched to the stars at this width
SECTION_CELLS = (96, 54)          # background grid for section stacks: fine enough to take out sensor bands


class Paused(Exception):
    """A target was locked: photography stands aside."""


class Stopped(Exception):
    pass


# ---------------------------------------------------------------- geometry
def sky_rotation(lat, dt):
    """3x3 rotation that carries the az/el (ENU) direction of a fixed star forward by dt seconds."""
    la = math.radians(lat)
    n = np.array([0.0, math.cos(la), math.sin(la)])         # the celestial pole
    a = -math.radians(SIDEREAL_DPS * dt)                     # the sky turns westward about it
    K = np.array([[0, -n[2], n[1]], [n[2], 0, -n[0]], [-n[1], n[0], 0]])
    return np.eye(3) + math.sin(a) * K + (1 - math.cos(a)) * (K @ K)


def pixels_to_dirs(pose, w, h, xs, ys, fix=None):
    """Real picture pixels -> ENU unit vectors (the star fit undone first)."""
    xs, ys = np.asarray(xs, float), np.asarray(ys, float)
    if fix:
        M = _fix_inv(fix, pose, w, h)
        xs, ys = M[0, 0] * xs + M[0, 1] * ys + M[0, 2], M[1, 0] * xs + M[1, 1] * ys + M[1, 2]
    f, r, u = geo.camera_basis(pose["az"], pose["el"])
    fp = geo.focal_px(w, pose["hfov"])
    v = f[None] + ((xs - w / 2.0) / fp)[:, None] * r[None] - ((ys - h / 2.0) / fp)[:, None] * u[None]
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def _fix_inv(fix, pose, w, h):
    from .skyid import fix_matrix
    M = fix_matrix(fix, pose, w, h)
    A = np.linalg.inv(M[:, :2])
    return np.hstack([A, (-A @ M[:, 2])[:, None]])


def dirs_to_real_pixels(dirs, pose, w, h, fix=None):
    px, py, _ = geo.dirs_to_pixels(dirs, w, h, pose["az"], pose["el"], pose["hfov"])
    f, _, _ = geo.camera_basis(pose["az"], pose["el"])
    front = dirs @ f > 1e-3
    if fix:
        px, py = apply_fix(fix, pose, w, h, px, py)
    return px, py, front


def warp_to_ref(ref, cur, w, h, lat, sky=True):
    """Homography taking pixels of the reference picture to the same stars in the current one. Both are dicts
    with pose, t and fix. sky=False leaves out the sky's turning (for star trails)."""
    gx, gy = np.meshgrid(np.linspace(0, w - 1, 7), np.linspace(0, h - 1, 7))
    gx, gy = gx.ravel(), gy.ravel()
    d = pixels_to_dirs(ref["pose"], w, h, gx, gy, ref.get("fix"))
    if sky:
        d = d @ sky_rotation(lat, cur["t"] - ref["t"]).T
    px, py, front = dirs_to_real_pixels(d, cur["pose"], w, h, cur.get("fix"))
    if front.sum() < 8:
        return None
    H, _ = cv2.findHomography(np.stack([gx[front], gy[front]], 1).astype(np.float32),
                              np.stack([px[front], py[front]], 1).astype(np.float32))
    return H


def plan_tiles(hfov, aspect=16 / 9, min_el=15.0, overlap=0.25):
    """(az, el) centres covering the sky from min_el to the zenith at this field of view."""
    vfov = math.degrees(2 * math.atan(math.tan(math.radians(hfov) / 2) / aspect))
    tiles = []
    el = min_el + vfov / 2 * (1 - overlap)
    row = 0
    while True:
        lo = el - vfov / 2
        top_row = el + vfov / 2 >= 90                    # this row reaches the zenith: a ring around it
        el_c = min(el, 90 - vfov * 0.35) if top_row else el
        width = hfov * (1 - overlap) / max(0.08, math.cos(math.radians(max(0.0, lo))))
        n = max(3 if top_row else 1, math.ceil(360.0 / min(360.0, width)))
        off = (row % 2) * 180.0 / n
        tiles += [((off + k * 360.0 / n) % 360.0, el_c) for k in range(n)]
        if top_row:
            break
        el += vfov * (1 - overlap)
        row += 1
    return tiles


def sky_dome_dirs(size):
    """Unit vectors for every pixel of an all-sky picture: zenith in the middle, horizon at the rim, north up,
    east to the left (as the sky looks from below)."""
    c = (size - 1) / 2.0
    y, x = np.mgrid[0:size, 0:size].astype(np.float32)
    dx, dy = (x - c) / (c * 0.98), (y - c) / (c * 0.98)
    rr = np.sqrt(dx * dx + dy * dy)
    zen = np.radians(90.0 * rr)
    az = np.arctan2(-dx, -dy)
    v = np.stack([np.sin(zen) * np.sin(az), np.sin(zen) * np.cos(az), np.cos(zen)], -1)
    return v.reshape(-1, 3), rr.reshape(-1) <= 1.0


def sample(img, x, y):
    """Bilinear samples of a picture at many points (remap wants a 2-D map no taller than 32k rows)."""
    n = len(x)
    k = 1024
    m = -(-n // k) * k
    mx = np.full(m, -1.0, np.float32)
    my = np.full(m, -1.0, np.float32)
    mx[:n], my[:n] = x, y
    out = cv2.remap(img, mx.reshape(-1, k), my.reshape(-1, k), cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    return out.reshape(m, -1)[:n]


def sensor_pattern(samples, sigma=30.0):
    """The camera's fixed pattern (hot and cold pixels, dark columns, burned-in marks) from pictures of
    different sky: their per-pixel median, less its smooth background. Stars differ between the samples, so the
    median drops them; the pattern sits on the same pixels in all of them, so it stays."""
    h = samples[0].shape[0]
    med = np.empty(samples[0].shape, np.float32)
    step = 128
    for y in range(0, h, step):                        # in strips, so the stack of samples stays small
        med[y:y + step] = np.median(np.stack([s[y:y + step] for s in samples]).astype(np.float32), axis=0)
    return med - cv2.GaussianBlur(med, (0, 0), sigma)


# ---------------------------------------------------------------- pictures
def fill_gaps(img, valid):
    """Paint areas with no data with their surroundings (blurred), so background estimates ignore them."""
    if valid is None or valid.all():
        return img
    h, w = img.shape[:2]
    v = valid.astype(np.float32)
    sw, sh = max(16, w // 8), max(9, h // 8)               # at an eighth of the size: it is only a fill
    num = cv2.resize(img * (v[..., None] if img.ndim == 3 else v), (sw, sh), interpolation=cv2.INTER_AREA)
    den = cv2.resize(v, (sw, sh), interpolation=cv2.INTER_AREA)
    k = max(2.0, sw / 60)
    num, den = cv2.GaussianBlur(num, (0, 0), k), cv2.GaussianBlur(den, (0, 0), k)
    small = num / np.maximum(den, 1e-3)[..., None] if img.ndim == 3 else num / np.maximum(den, 1e-3)
    fill = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    out = img.copy()
    out[~valid] = fill[~valid]
    return out


def flatten(img, cells=(48, 27), valid=None):
    """Sky gradients removed and each colour scaled to its own noise: the result is in units of the sky's
    noise, 0 at the sky. Pictures flattened like this join without seams of brightness or colour. `cells` is
    the background grid: finer takes out broader sensor bands and glow (and anything else that wide)."""
    im = fill_gaps(img.astype(np.float32), valid)
    h, w = im.shape[:2]
    cw, ch = cells
    k = 8                                                  # each cell's median of an 8 x 8 sample: stars drop out
    small = cv2.resize(im, (cw * k, ch * k), interpolation=cv2.INTER_AREA)
    nc = small.shape[2] if small.ndim == 3 else 1
    bg = np.median(small.reshape(ch, k, cw, k, nc), axis=(1, 3)).astype(np.float32)
    bg = cv2.GaussianBlur(bg if nc > 1 else bg[..., 0], (0, 0), 1.0)
    d = im - cv2.resize(bg, (w, h), interpolation=cv2.INTER_CUBIC)
    flat = (d[valid] if valid is not None else d.reshape(-1, d.shape[2] if d.ndim == 3 else 1))[::97]
    lo, med = np.percentile(flat, [16, 50], axis=0)
    return (d - med) / np.maximum(med - lo, 1e-3)


def tone(x, black_sigma=0.5, chroma_blur=3.0, valid=None):
    """Noise-unit picture -> 8 bits: faint stars lifted (asinh), bright ones kept, the codec's colour blotches
    smoothed (colour only, so stars stay sharp)."""
    h, w = x.shape[:2]
    y = (x + black_sigma) / 3.0
    v = y[valid] if valid is not None else y.reshape(-1, y.shape[2] if y.ndim == 3 else 1)
    top = np.maximum(np.percentile(v[::97], 99.97, axis=0), 2.0)
    out8 = np.clip(np.arcsinh(np.maximum(y, 0)) / np.arcsinh(top) * 255.0, 0, 255).astype(np.uint8)
    if out8.ndim == 3 and chroma_blur:
        ycc = cv2.cvtColor(out8, cv2.COLOR_BGR2YCrCb)
        k = max(1.0, chroma_blur * w / 3840)
        ycc[..., 1] = cv2.GaussianBlur(ycc[..., 1], (0, 0), k)
        ycc[..., 2] = cv2.GaussianBlur(ycc[..., 2], (0, 0), k)
        out8 = cv2.cvtColor(ycc, cv2.COLOR_YCrCb2BGR)
    if valid is not None:
        out8[~valid] = 0
    return out8


def stretch(img, black_sigma=0.5, chroma_blur=3.0, valid=None, cells=(48, 27)):
    """A float stack -> an 8-bit picture (areas without data, if given, left black)."""
    return tone(flatten(img, cells, valid), black_sigma, chroma_blur, valid)


def save_png16(path, img):
    m = float(max(1.0, np.percentile(img[::4, ::4], 99.999)))
    scale = min(256.0, 65000.0 / m)
    cv2.imwrite(path, np.clip(img * scale, 0, 65535).astype(np.uint16))


def save_jpg(path, img8, q=92):
    tmp = path + ".tmp.jpg"
    cv2.imwrite(tmp, img8, [cv2.IMWRITE_JPEG_QUALITY, q])
    os.replace(tmp, path)


def timelapse(frames, out, fps=6, width=1920):
    """Join JPEGs into an mp4. Returns the path or None."""
    frames = [f for f in frames if os.path.exists(f)]
    if len(frames) < 2:
        return None
    first = cv2.imread(frames[0])
    h = int(round(first.shape[0] * width / first.shape[1] / 2)) * 2
    vw = cv2.VideoWriter(out, cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, h))
    for f in frames:
        im = cv2.imread(f)
        if im is not None:
            vw.write(cv2.resize(im, (width, h), interpolation=cv2.INTER_AREA))
    vw.release()
    return out


# ---------------------------------------------------------------- frames
class Collector:
    """Steady full-resolution frames from a DAU, at most fps_max a second, with their pose."""

    def __init__(self, d, fps_max=8.0):
        self.d, self.dt = d, 1.0 / fps_max
        self.q = queue.Queue(maxsize=6)
        self.last = 0.0
        self.moved = False

    def __call__(self, ts, frame, pose):
        if pose.get("moving") or pose.get("cmd_active"):
            self.moved = True
            return
        if ts - self.last < self.dt:
            return
        self.last = ts
        try:
            self.q.put_nowait((ts, frame, dict(pose)))
        except queue.Full:
            pass

    def __enter__(self):
        self.d.taps.append(self)
        return self

    def __exit__(self, *a):
        if self in self.d.taps:
            self.d.taps.remove(self)

    def flush(self):
        self.moved = False
        while not self.q.empty():
            self.q.get_nowait()


# ---------------------------------------------------------------- session
class PhotoSession(threading.Thread):
    def __init__(self, dau, mission, mode="exposure", duration_s=300.0, survey_every_s=900.0, trails=True,
                 events_priority=True, min_el=15.0, until_dawn=True):
        super().__init__(daemon=True, name=f"photo-{dau.id}")
        self.d, self.m = dau, mission
        self.pc = dict(mission.cfg.get("photo") or {})
        self.mode, self.duration_s = mode, duration_s
        self.survey_every_s, self.trails = survey_every_s, trails
        self.events_priority, self.min_el, self.until_dawn = events_priority, min_el, until_dawn
        self.site = mission.cfg["sites"][dau.site_id]
        self.running = True
        self.state, self.msg = "starting", ""
        self.t0 = time.time()
        self.stats = {"subs": 0, "frames": 0, "exposure_s": 0.0, "skipped": 0, "surveys": 0, "minutes": 0,
                      "stars": None}
        self.latest = {}                 # kind -> {"url", "t"}: the newest pictures, for the page
        self._noted = set()
        self.pattern = None              # the sensor's fixed pattern at full size, from the dither at the start
        self.pattern_tried = False
        self.force_aim = False           # re-aim exactly (after an event moved the camera)
        self.raw_blocks = []             # recent one-minute means of unshifted subs (sensor frame), for the pattern
        self.raw_block = None
        stamp = time.strftime("%Y-%m-%d", time.localtime())
        name = time.strftime("%H%M%S", time.localtime()) + f"_{mode}" + ("_SIM" if dau.simulated else "")
        self.dir = os.path.join(mission.data_dir, "photos", stamp, name)
        os.makedirs(self.dir, exist_ok=True)
        self.rel = os.path.relpath(self.dir, mission.data_dir).replace("\\", "/")

    # ------------------------------------------------------------ helpers
    def note(self, msg, level="info"):
        self.msg = msg
        self.m.say(self.d.name, f"photo: {msg}", level)

    def url(self, path):
        return "/data/" + os.path.relpath(path, self.m.data_dir).replace("\\", "/")

    def publish(self, kind, path):
        self.latest[kind] = {"url": self.url(path), "t": time.time()}

    def check(self):
        if not self.running:
            raise Stopped()
        if self.events_priority and self.d.lock is not None:
            raise Paused()

    def sub_seconds(self, pose, dec_deg=0.0):
        """Long enough to gather frames, short enough that the sky drifts under max_blur_px."""
        px_per_deg = getattr(self.d, "native_res", (self.d.W, self.d.H))[0] / pose["hfov"]
        drift = SIDEREAL_DPS * max(0.05, math.cos(math.radians(dec_deg))) * px_per_deg
        return float(np.clip(self.pc.get("max_blur_px", 0.6) / drift, 0.4, 8.0))

    def wait_still(self, timeout=20.0):
        t_end = time.time() + timeout
        time.sleep(0.6)
        while time.time() < t_end and (self.d.pose.get("moving") or self.d.pose.get("cmd_active")):
            self.check()
            time.sleep(0.1)
        time.sleep(float(self.pc.get("settle_s", 1.5)))

    def goto(self, az, el, zoom):
        self.d.calibrating = True                 # no auto-locks on the picture sliding past
        try:
            self.d.ptz.goto(az, el, zoom)
            self.wait_still()
        finally:
            self.d.calibrating = not self.events_priority

    def gather(self, col, seconds):
        """Sum steady frames for `seconds`. Returns a sub dict or None if the camera moved."""
        col.flush()
        acc, n, ts0, pose, t_end = None, 0, None, None, time.time() + seconds
        while time.time() < t_end or n == 0:
            self.check()
            try:
                ts, frame, p = col.q.get(timeout=1.0)
            except queue.Empty:
                if time.time() > t_end + 5:
                    raise RuntimeError("no steady video from the camera")
                continue
            if col.moved:
                return None
            hide = self.d.cam.get("hide_text")
            f = (osdclean.clean(frame, hide) if hide else frame).astype(np.float32)
            acc = f if acc is None else cv2.add(acc, f)
            ts0, pose, n = ts0 or ts, p, n + 1
        return {"img": acc / n, "n": n, "t": (ts0 + ts) / 2.0, "pose": pose, "seconds": ts - ts0 + 1.0 / 8}

    def fit(self, sub):
        """Match the sub to the stars (the fit, or None in cloud or with too few stars)."""
        im = sub["img"]
        h, w = im.shape[:2]
        g = cv2.cvtColor(np.clip(im, 0, 255).astype(np.uint8), cv2.COLOR_BGR2GRAY)
        g = cv2.resize(g, (WORK_W, int(round(WORK_W * h / w))), interpolation=cv2.INTER_AREA)
        return self.m.skyid.fit(self.d, g, sub["pose"], sub["t"], store=False)

    def dawn(self):
        if not self.until_dawn:
            return False
        ra, dec = astro.sun_radec(time.time())
        _, el = astro.radec_j2000_to_azel(np.array([ra]), np.array([dec]), time.time(), self.site["lat"],
                                          self.site["lon"])
        return float(el[0]) > -10.0

    # ------------------------------------------------------------ section stacking
    def new_stack(self, sub, fix):
        h, w = sub["img"].shape[:2]
        self.w, self.h = w, h
        self.ref = {"pose": sub["pose"], "t": sub["t"], "fix": fix}
        self.ref_n = fix["n"] if fix else 0
        self.acc = np.zeros_like(sub["img"])
        self.wsum = np.zeros((h, w), np.float32)
        self.trail = None
        self.minute = None
        self.minute_t = time.time()

    def add(self, sub, fix):
        lat = self.site["lat"]
        cur = {"pose": sub["pose"], "t": sub["t"], "fix": fix or self.last_fix}
        if fix is None and self.ref_n >= 8:
            self.stats["skipped"] += 1                 # cloud, a plane's glare, or the camera was nudged
            self.note_once("a sub did not match the stars (cloud?) and was left out")
            return False
        if fix and self.ref_n >= 8 and fix["n"] < 0.4 * self.ref_n:
            self.stats["skipped"] += 1
            self.note_once(f"only {fix['n']} of {self.ref_n} stars visible - sub left out (cloud?)")
            return False
        H = warp_to_ref(self.ref, cur, self.w, self.h, lat)
        if H is None:
            return False
        self.collect_raw(sub)
        img = sub["img"]
        if self.pattern is not None and self.pattern.shape == img.shape:
            img = img - self.pattern
        flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
        warped = cv2.warpPerspective(img, H, (self.w, self.h), flags=flags, borderValue=0)
        cover = cv2.warpPerspective(self.valid_mask(), H, (self.w, self.h), flags=flags, borderValue=0)
        warped *= cover[..., None] if warped.ndim == 3 else cover        # no data under the camera's own text
        self.acc += warped
        self.wsum += cover
        if self.minute is None:
            self.minute = [np.zeros_like(warped), np.zeros_like(cover)]
        self.minute[0] += warped
        self.minute[1] += cover
        if self.trails:
            Ht = warp_to_ref(self.ref, cur, self.w, self.h, lat, sky=False)
            if Ht is not None:
                tw = cv2.warpPerspective(img, Ht, (self.w, self.h), flags=flags, borderValue=0)
                self.trail = tw if self.trail is None else np.maximum(self.trail, tw)
        if fix:
            self.last_fix = fix
            self.stats["stars"] = fix["n"]
        self.stats["subs"] += 1
        self.stats["frames"] += sub["n"]
        self.stats["exposure_s"] += sub["seconds"]
        return True

    def valid_mask(self):
        """1 where the sensor shows sky, 0 under the text the camera burns in (painted out, so no data there)."""
        m = getattr(self, "_valid", None)
        if m is None or m.shape != (self.h, self.w):
            m = np.ones((self.h, self.w), np.float32)
            e = int(0.004 * self.w)                         # the text's glow reaches a little beyond its box
            for x0, y0, x1, y1 in self.d.cam.get("hide_text") or []:
                m[max(0, int(y0 * self.h) - e):int(y1 * self.h) + e, max(0, int(x0 * self.w) - e):int(x1 * self.w) + e] = 0.0
            self._valid = m
        return m

    def collect_raw(self, sub):
        """Keep refining the sensor pattern from the subs themselves: one-minute means in the sensor's frame.
        The sky drifts between them (15 px a minute at the widest view, more zoomed in); the sensor doesn't."""
        rb = self.raw_block
        if rb is None:
            rb = self.raw_block = {"sum": np.zeros_like(sub["img"]), "n": 0, "t": time.time(), "pose": sub["pose"]}
        rb["sum"] += sub["img"]
        rb["n"] += 1
        if time.time() - rb["t"] < float(self.pc.get("pattern_block_s", 60.0)):
            return
        self.raw_blocks.append((rb["sum"] / rb["n"]).astype(np.float16))
        self.raw_block = None
        keep = int(self.pc.get("pattern_blocks", 7))
        self.raw_blocks = self.raw_blocks[-keep:]
        if len(self.raw_blocks) >= 5:
            self.pattern = sensor_pattern(self.raw_blocks)

    def note_once(self, msg):
        if msg not in self._noted:
            self._noted.add(msg)
            self.note(msg, "warn")

    def mean(self, acc, wsum):
        """The stack, and where it has enough data: edges only some subs reached (field rotation, re-aims) and
        the camera's text are left out."""
        out = acc / np.maximum(wsum, 1e-3)[..., None]
        good = wsum >= 0.8 * float(np.percentile(wsum, 99))
        return out, (good if good.any() else None)

    def picture(self, acc, wsum, **kw):
        img, good = self.mean(acc, wsum)
        return stretch(img, valid=good, cells=SECTION_CELLS, **kw)

    def save_minute(self, force=False):
        every = float(self.pc.get("save_every_s", 60.0))
        if self.minute is None or (not force and time.time() - self.minute_t < every):
            return
        os.makedirs(os.path.join(self.dir, "section"), exist_ok=True)
        img = self.picture(*self.minute)
        p = os.path.join(self.dir, "section", time.strftime("%H%M%S", time.localtime()) + ".jpg")
        save_jpg(p, img, 90)
        deep = os.path.join(self.dir, "deep_latest.jpg")
        save_jpg(deep, self.picture(self.acc, self.wsum), 92)
        self.publish("section", deep)
        self.minute, self.minute_t = None, time.time()
        self.stats["minutes"] += 1

    def finish_section(self):
        if getattr(self, "acc", None) is None or self.stats["subs"] == 0:
            return
        self.save_minute(force=True)
        mean, good = self.mean(self.acc, self.wsum)
        save_png16(os.path.join(self.dir, "deep.png"), mean)
        save_jpg(os.path.join(self.dir, "deep.jpg"), stretch(mean, valid=good, cells=SECTION_CELLS), 95)
        self.publish("section", os.path.join(self.dir, "deep.jpg"))
        if self.trails and self.trail is not None:
            save_jpg(os.path.join(self.dir, "trails.jpg"), stretch(self.trail, black_sigma=0.5), 95)
        tl = timelapse(sorted(glob.glob(os.path.join(self.dir, "section", "*.jpg"))),
                       os.path.join(self.dir, "section_timelapse.mp4"))
        if tl:
            self.publish("section_timelapse", tl)

    def aim_section(self, col):
        """Point at the section where it is now (it moves 15 deg an hour), wait, and return the pose."""
        now = time.time()
        d = self.section_dir @ sky_rotation(self.site["lat"], now - self.section_t).T
        az, el = geo.azel_from_dir(d)[:2]
        if el < self.min_el:
            raise Stopped(f"the section has set below {self.min_el:.0f} deg")
        p = self.d.pose
        if self.force_aim or geo.ang_sep(az, el, p["az"], p["el"]) > 0.08 * p["hfov"] or                 abs(p["zoom"] - self.section_zoom) > 0.02 * self.section_zoom:
            self.force_aim = False
            self.goto(az, el, self.section_zoom)
        col.flush()

    def measure_pattern(self, col):
        """Dither: short subs at five small offsets around the section, so the stars land on different pixels
        and the sensor's own pattern can be measured and taken out of every sub."""
        self.pattern_tried = True
        self.state = "dither"
        self.note("measuring the sensor's fixed pattern (seven small nudges, ~1 min)")
        p = dict(self.d.pose)
        step = float(self.pc.get("dither_px", 40)) * p["hfov"] / getattr(self.d, "native_res", (self.d.W,))[0]
        c = 1.0 / max(0.2, math.cos(math.radians(p["el"])))
        samples = []
        offsets = [(0, 0)] + [(math.cos(a), math.sin(a)) for a in np.radians(np.arange(6) * 60 + 15)]
        for dx, dy in offsets:
            self.goto(p["az"] + dx * step * c, p["el"] + dy * step, p["zoom"])
            col.flush()
            sub = None
            while sub is None:
                sub = self.gather(col, float(self.pc.get("dither_s", 5.0)))
            samples.append(sub["img"].astype(np.float16))
        self.pattern = sensor_pattern(samples)
        self.goto(p["az"], p["el"], p["zoom"])
        col.flush()
        self.note(f"sensor pattern measured (spread {float(np.std(self.pattern)):.2f} levels); stacking")

    def dwell(self, col, until):
        """Stack the section until time `until` (or stop)."""
        if self.pattern is None and not self.pattern_tried and self.pc.get("dither", True):
            self.measure_pattern(col)
        while time.time() < until:
            self.check()
            if self.dawn():
                raise Stopped("dawn")
            self.aim_section(col)
            sub = self.gather(col, self.sub_s)
            if sub is None:
                continue
            fix = self.fit(sub)
            if getattr(self, "acc", None) is None:
                if fix is None:
                    self.note_once("no stars matched yet - stacking on the reported pointing")
                self.last_fix = fix
                self.new_stack(sub, fix)
            self.add(sub, fix)
            self.state = "stacking"
            self.save_minute()

    # ------------------------------------------------------------ survey
    def survey(self, col):
        self.state = "survey"
        t_s = time.time()
        zoom = 1.0
        hfov = geo.hfov_from_cfg(self.d.cam["ptz"], zoom)
        tiles = plan_tiles(hfov, self.d.W / self.d.H, self.min_el)
        sdir = os.path.join(self.dir, "survey", time.strftime("%H%M%S", time.localtime()))
        os.makedirs(sdir, exist_ok=True)
        size = int(self.pc.get("survey_px", 2400))
        dirs, inside = sky_dome_dirs(size)
        acc = np.zeros((size * size, 3), np.float32)
        wsum = np.zeros(size * size, np.float32)
        tile_s = float(self.pc.get("survey_tile_s", 4.0))
        self.note(f"surveying the sky: {len(tiles)} tiles")
        shots = []                                # (picture at WORK_W, pose, t, fix)
        for k, (az, el) in enumerate(tiles):
            self.check()
            self.msg = f"survey tile {k + 1}/{len(tiles)}"
            self.goto(az, el, zoom)
            col.flush()
            subs = []
            t_end = time.time() + tile_s
            while time.time() < t_end or not subs:
                sub = self.gather(col, min(tile_s, self.sub_seconds(self.d.pose)))
                if sub is not None:
                    subs.append(sub)
            ref = subs[len(subs) // 2]
            fix = self.fit(ref)
            img = np.zeros_like(ref["img"])
            h, w = img.shape[:2]
            for sub in subs:                      # short tile stack, sky turning allowed for
                H = warp_to_ref({**ref, "fix": fix}, {**sub, "fix": fix}, w, h, self.site["lat"])
                img += cv2.warpPerspective(sub["img"], H, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
            img /= len(subs)
            ww, hh = WORK_W, int(round(WORK_W * h / w))
            shots.append((cv2.resize(img, (ww, hh), interpolation=cv2.INTER_AREA).astype(np.float16),
                          ref["pose"], ref["t"], fix))
            self.stats["frames"] += sum(x["n"] for x in subs)
        # every tile looks at different sky through the same sensor: their median is the sensor's own pattern
        pattern = sensor_pattern([x[0] for x in shots], sigma=15.0) if len(shots) >= 5 else None
        self.msg = "joining the tiles"
        for k, (small, pose, t_tile, fix) in enumerate(shots):
            small = small.astype(np.float32)
            if pattern is not None:
                small -= pattern
            small = flatten(small)                # every tile to the same sky level and colour balance
            save_jpg(os.path.join(sdir, f"tile{k:02d}.jpg"), tone(small), 88)
            hh, ww = small.shape[:2]
            dd = dirs[inside] @ sky_rotation(self.site["lat"], t_tile - t_s).T
            px, py, front = dirs_to_real_pixels(dd, pose, ww, hh, fix)
            ok = front & (px >= 0) & (px < ww - 1) & (py >= 0) & (py < hh - 1)
            if not ok.any():
                continue
            mx, my = px[ok].astype(np.float32), py[ok].astype(np.float32)
            vals = sample(small, mx, my)
            edge = np.minimum.reduce([mx, ww - 1 - mx, my, hh - 1 - my]) / (0.12 * ww)
            wt = np.clip(edge, 0.0, 1.0) ** 2
            idx = np.nonzero(inside)[0][ok]
            acc[idx] += vals * wt[:, None]
            wsum[idx] += wt
        dome = (acc / np.maximum(wsum, 1e-3)[:, None]).reshape(size, size, 3)
        cover = (wsum > 0).reshape(size, size)
        pic = tone(dome, valid=cover)
        self._label_dome(pic, size)
        out = os.path.join(sdir, "allsky.jpg")
        save_jpg(out, pic, 92)
        self.publish("survey", out)
        self.stats["surveys"] += 1
        self.note(f"survey done in {time.time() - t_s:.0f} s")
        return out

    def _label_dome(self, pic, size):
        c = (size - 1) / 2.0
        R = c * 0.98
        col = (90, 90, 90)
        for el in (30, 60):
            cv2.circle(pic, (int(c), int(c)), int(R * (90 - el) / 90), col, 1, cv2.LINE_AA)
        cv2.circle(pic, (int(c), int(c)), int(R), col, 1, cv2.LINE_AA)
        for lab, az in (("N", 0), ("E", 90), ("S", 180), ("W", 270)):
            a = math.radians(az)
            x, y = c - R * 1.0 * math.sin(a), c - R * 1.0 * math.cos(a)
            cv2.putText(pic, lab, (int(x) - 8, int(y) + 8), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (200, 200, 200), 2,
                        cv2.LINE_AA)
        cv2.putText(pic, time.strftime("%Y-%m-%d %H:%M", time.localtime()) + ("  SIM" if self.d.simulated else ""),
                    (12, size - 16), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (200, 200, 200), 1, cv2.LINE_AA)

    # ------------------------------------------------------------ main
    def run(self):
        d = self.d
        d.photo = self
        home = (d.pose["az"], d.pose["el"], d.pose["zoom"])
        p = dict(d.pose)
        self.section_dir = geo.dir_from_azel(p["az"], p["el"])
        self.section_t = time.time()
        self.section_zoom = p["zoom"]
        self.sub_s = self.sub_seconds(p, self._dec_of(p))
        self.acc = None
        d.calibrating = not self.events_priority
        end = None if self.duration_s in (None, 0) else self.t0 + float(self.duration_s)
        next_survey = time.time() if self.mode == "survey" else (
            time.time() + self.survey_every_s if self.mode == "program" and self.survey_every_s else None)
        self.note({"exposure": f"stacking this section for {self._dur()} ({self.sub_s:.1f} s subs)",
                   "survey": "surveying the whole sky",
                   "program": f"all-night program: this section, a sky survey every "
                              f"{self.survey_every_s / 60:.0f} min, until {'dawn' if end is None else self._dur()}"
                   }[self.mode])
        why = "stopped"
        try:
            with Collector(d) as col:
                while True:
                    try:
                        if self.mode == "survey":
                            self.survey(col)
                            why = "survey complete"
                            break
                        stop_at = end or float("inf")
                        until = min(stop_at, next_survey or float("inf"))
                        if time.time() >= stop_at:
                            why = "exposure complete"
                            break
                        self.dwell(col, until)
                        if next_survey and time.time() >= next_survey:
                            self.survey(col)
                            next_survey = time.time() + self.survey_every_s
                            self.state = "stacking"
                    except Paused:
                        self.state = "paused"
                        self.note("target locked - photography paused while the event plays out")
                        quiet = time.time()
                        while self.running:
                            if d.lock is not None:
                                quiet = time.time()
                            elif time.time() - quiet > float(self.pc.get("resume_after_s", 8.0)):
                                break
                            time.sleep(0.3)
                        if not self.running:
                            break
                        self.force_aim = True
                        self.note("resuming")
        except Stopped as e:
            why = str(e) or "stopped"
        except Exception as e:
            log.exception("photo session")
            why = f"failed: {e}"
        finally:
            self.state = "compiling"
            try:
                self.finish_section()
                surveys = sorted(glob.glob(os.path.join(self.dir, "survey", "*", "allsky.jpg")))
                if len(surveys) >= 2:
                    tl = timelapse(surveys, os.path.join(self.dir, "survey_timelapse.mp4"), fps=4, width=1600)
                    if tl:
                        self.publish("survey_timelapse", tl)
            except Exception:
                log.exception("photo compile")
            self.write_summary(why)
            d.photo = None
            d.calibrating = False
            d.no_autolock_until = time.time() + 3.0
            if self.mode == "survey" or self.pc.get("return_home", True):
                try:
                    d.ptz.goto(*home)
                except Exception:
                    pass
            self.state = "done"
            self.note(f"{why}: {self._summary_line()} -> {self.rel}")

    def _dec_of(self, p):
        v = geo.dir_from_azel(p["az"], p["el"])
        la = math.radians(self.site["lat"])
        return math.degrees(math.asin(max(-1.0, min(1.0, v[1] * math.cos(la) + v[2] * math.sin(la)))))

    def _dur(self):
        s = float(self.duration_s or 0)
        return f"{s / 60:.0f} min" if s >= 120 else f"{s:.0f} s"

    def _summary_line(self):
        st = self.stats
        parts = []
        if st["subs"]:
            parts.append(f"{st['exposure_s'] / 60:.1f} min of exposure in {st['subs']} subs ({st['frames']} frames)")
        if st["skipped"]:
            parts.append(f"{st['skipped']} left out")
        if st["surveys"]:
            parts.append(f"{st['surveys']} sky survey(s)")
        return ", ".join(parts) or "nothing captured"

    def write_summary(self, why):
        out = {"mode": self.mode, "result": why, "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.t0)),
               "ended": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()), "camera": self.d.name,
               "simulated": bool(self.d.simulated), "site": {k: self.site.get(k) for k in ("lat", "lon")},
               "section": {"az": round(geo.azel_from_dir(self.section_dir)[0], 3),
                           "el": round(geo.azel_from_dir(self.section_dir)[1], 3), "zoom": self.section_zoom,
                           "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.section_t))},
               "sub_s": round(self.sub_s, 2), "stats": self.stats,
               "files": sorted(os.path.relpath(f, self.dir).replace("\\", "/")
                               for f in glob.glob(os.path.join(self.dir, "**", "*"), recursive=True) if os.path.isfile(f))[:2000]}
        with open(os.path.join(self.dir, "photo.json"), "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1)

    def summary(self):
        return {"cam": self.d.id, "mode": self.mode, "state": self.state, "msg": self.msg,
                "elapsed_s": round(time.time() - self.t0), "stats": self.stats, "latest": self.latest,
                "dir": self.rel, "sub_s": round(getattr(self, "sub_s", 0), 2)}
