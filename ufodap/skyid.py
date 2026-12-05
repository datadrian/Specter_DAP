"""Naming what the camera sees: catalogue stars on the video, matched to the dots actually in the picture.

The head reports where it points to ~0.1 deg, which at the widest view is several pixels and at full zoom far
more, so labels computed from the reported angles alone sit beside their stars. Every few seconds, while the
camera is still and a page shows the sky labels, the detected dots are matched against the catalogue (the same
voting the star check uses) and the offset between them is kept. Labels, and the click-to-identify answer, use
the corrected positions. The fit also says how well the camera's alignment holds: a few matched stars with a
small spread mean north and level are right.
"""
import itertools
import math
import threading
import time

import cv2
import numpy as np

from . import astro, geo
from .nightview import measure_noise, residual
from .starcheck import find_dots

MAX_MAG = 6.5


def mag_limit(hfov):
    """Faintest stars worth marking at this field of view (more show as the camera zooms in)."""
    return float(min(MAX_MAG, 3.8 + 2.5 * math.log10(max(1.0, 58.0 / max(0.5, hfov)))))


def dedupe(dots, r, limit):
    """One entry per star: drop dots within r px of a stronger one."""
    if not len(dots):
        return dots
    dots = dots[np.argsort(-dots[:, 2])]
    keep = []
    for p in dots:
        if all((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 > r * r for q in keep):
            keep.append(p)
            if len(keep) >= limit:
                break
    return np.array(keep)


def _triangles(p):
    """Shape (b/c, a/c of the sorted sides) and vertex order of every triangle with a side over 20 px."""
    n = len(p)
    i, j, k = np.array([c for c in itertools.combinations(range(n), 3)]).T
    s = np.stack([np.hypot(*(p[j] - p[k]).T), np.hypot(*(p[i] - p[k]).T), np.hypot(*(p[i] - p[j]).T)], 1)
    o = np.argsort(s, 1)
    verts = np.stack([i, j, k], 1)
    v = np.take_along_axis(verts, o, 1)               # vertex opposite the shortest, middle, longest side
    ss = np.take_along_axis(s, o, 1)
    keep = ss[:, 2] > 20
    return ss[keep, 0] / ss[keep, 2], ss[keep, 1] / ss[keep, 2], v[keep], ss[keep, 2]


def solve_triangles(dots, cat, tol=3.0, max_rot=15.0, scale=(0.8, 1.25)):
    """Similarity transform (2x3) taking catalogue pixels onto dot pixels, found from matching triangle shapes
    and kept if it lines up the most stars. Both lists brightest first. None if nothing lines up 6."""
    if len(dots) < 4 or len(cat) < 4:
        return None
    da, db, dv, dl = _triangles(dots)
    ca, cb, cv, cl = _triangles(cat)
    if not len(da) or not len(ca):
        return None
    best, best_n = None, 5
    o = np.argsort(da)
    da_s = da[o]
    for a in range(len(ca)):
        lo, hi = np.searchsorted(da_s, [ca[a] - 0.008, ca[a] + 0.008])
        for b in o[lo:hi]:
            if abs(db[b] - cb[a]) > 0.008 or not scale[0] < dl[b] / cl[a] < scale[1]:
                continue
            M, _ = cv2.estimateAffinePartial2D(cat[cv[a]].astype(np.float32), dots[dv[b]].astype(np.float32))
            if M is None or abs(math.degrees(math.atan2(M[1, 0], M[0, 0]))) > max_rot:
                continue
            q = cat @ M[:, :2].T + M[:, 2]
            n = int((np.sqrt(((q[:, None] - dots[None]) ** 2).sum(-1)).min(1) < tol).sum())
            if n > best_n:
                best, best_n = M, n
    return best


def fix_matrix(fix, pose, w, h):
    """The fit as a 2x3 pixel transform for a picture w x h (reported-pointing pixels -> real pixels)."""
    s, r = fix.get("scale", 1.0), math.radians(fix.get("rot_deg", 0.0))
    A = s * np.array([[math.cos(r), -math.sin(r)], [math.sin(r), math.cos(r)]])
    c = np.array([w / 2.0, h / 2.0])
    k = w / pose["hfov"]
    tvec = c - A @ c + np.array([fix["dx_deg"] * k, fix["dy_deg"] * k])
    return np.hstack([A, tvec[:, None]])


def apply_fix(fix, pose, w, h, px, py):
    M = fix_matrix(fix, pose, w, h)
    return M[0, 0] * px + M[0, 1] * py + M[0, 2], M[1, 0] * px + M[1, 1] * py + M[1, 2]


def unapply_fix(fix, pose, w, h, x, y):
    M = fix_matrix(fix, pose, w, h)
    A = np.linalg.inv(M[:, :2])
    v = A @ (np.array([x, y]) - M[:, 2])
    return float(v[0]), float(v[1])


class SkyID(threading.Thread):
    def __init__(self, mission):
        super().__init__(daemon=True, name="skyid")
        self.m = mission
        self.cat = astro.StarCatalog.get()
        self.cache = {}            # site -> (t, idx, dirs (N,3), mag)
        self.running = True

    # ---------------------------------------------------------------- positions
    def sky(self, site_id, t):
        c = self.cache.get(site_id)
        if c is None or t - c[0] > 1.0:
            s = self.m.cfg["sites"][site_id]
            idx, az, el = self.cat.azel(t, s["lat"], s["lon"])
            up = el > -1.0
            a, e = np.radians(az[up]), np.radians(el[up])
            dirs = np.stack([np.sin(a) * np.cos(e), np.cos(a) * np.cos(e), np.sin(e)], axis=1)
            c = (t, idx[up], dirs, self.cat.mag[idx[up]], az[up], el[up])
            self.cache[site_id] = c
        return c

    def full(self, site_id, t):
        """Every catalogue star's az/el by catalogue index, plus constellation label positions (for the figures)."""
        key = ("full", site_id)
        c = self.cache.get(key)
        if c is None or t - c[0] > 1.0:
            s = self.m.cfg["sites"][site_id]
            idx, az, el = self.cat.azel(t, s["lat"], s["lon"], max_mag=99.0)
            AZ, EL = np.full(len(self.cat.mag), np.nan), np.full(len(self.cat.mag), np.nan)
            AZ[idx], EL[idx] = az, el
            c = (t, AZ, EL, self.cat.names_azel(t, s["lat"], s["lon"]))
            self.cache[key] = c
        return c

    def figures(self, d, t, pose, w, h):
        """Constellation stick figures in the picture: ([(x1, y1, x2, y2)], [(name, x, y)]), the fix applied."""
        _, AZ, EL, names = self.full(d.site_id, t)
        f, r, u = geo.camera_basis(pose["az"], pose["el"])
        fp = geo.focal_px(w, pose["hfov"])
        f_ = getattr(d, "sky_fix", None)

        def proj(az, el):
            a, e = np.radians(az), np.radians(el)
            v = np.stack([np.sin(a) * np.cos(e), np.cos(a) * np.cos(e), np.sin(e)], axis=-1)
            cf = v @ f
            ok = (cf > 0.25) & (el > -1.0)                  # in front (within ~75 deg of the axis) and above the horizon
            cf = np.where(ok, cf, 1.0)
            x, y = w / 2.0 + fp * (v @ r) / cf, h / 2.0 - fp * (v @ u) / cf
            if f_:
                x, y = apply_fix(f_, pose, w, h, x, y)
            return x, y, ok

        segs = []
        sg = self.cat.segments
        if len(sg):
            x, y, ok = proj(AZ, EL)
            a, b = sg[:, 0], sg[:, 1]
            keep = ok[a] & ok[b]
            lim = 4 * max(w, h)
            for i in np.nonzero(keep)[0]:
                x1, y1, x2, y2 = x[a[i]], y[a[i]], x[b[i]], y[b[i]]
                if max(abs(x1), abs(x2), abs(y1), abs(y2)) > lim:
                    continue
                segs.append((x1, y1, x2, y2))
        labels = []
        if names:
            x, y, ok = proj(np.array([n[2] for n in names]), np.array([n[3] for n in names]))
            for n, xx, yy, o in zip(names, x, y, ok):
                if o and 0 <= xx < w and 0 <= yy < h:
                    labels.append((n[1], float(xx), float(yy)))
        return segs, labels

    def project(self, d, t, pose, w, h, max_mag=None, fix=True):
        """Catalogue stars in the picture: (catalogue index, x, y, mag, az, el), the alignment fix applied."""
        _, idx, dirs, mag, az, el = self.sky(d.site_id, t)
        lim = mag_limit(pose["hfov"]) if max_mag is None else max_mag
        sel = mag <= lim
        px, py, vis = geo.dirs_to_pixels(dirs[sel], w, h, pose["az"], pose["el"], pose["hfov"])
        f = getattr(d, "sky_fix", None) if fix else None
        if f:
            px, py = apply_fix(f, pose, w, h, px, py)
            vis = (px >= 0) & (px < w) & (py >= 0) & (py < h) & vis
        j = np.nonzero(vis)[0]
        return idx[sel][j], px[j], py[j], mag[sel][j], az[sel][j], el[sel][j]

    # ---------------------------------------------------------------- matching
    def dots(self, d, gray_u8, min_sigma=5.0, limit=200):
        """Stars in a picture: (N,3) x, y, sigma, strongest first, one per star, hot pixels and text left out."""
        h, w = gray_u8.shape
        dres, g, sky = residual(gray_u8, smooth=False)
        noise = measure_noise(g, sky)
        valid = np.ones((h, w), bool)
        valid[:int(0.045 * h)], valid[-int(0.045 * h):], valid[:, :8], valid[:, -8:] = False, False, False, False
        for x0, y0, x1, y1 in d.cam.get("hide_text") or []:
            valid[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)] = False
        r = max(1, int(round(3 * w / 1920)))
        for fx, fy in (d.cam.get("night_view") or {}).get("hot_pixels") or []:
            x, y = int(fx * w), int(fy * h)
            valid[max(0, y - r):y + r + 1, max(0, x - r):x + r + 1] = False
        return dedupe(find_dots(dres, noise, valid, min_sigma=min_sigma), 5.0 * w / 1920, limit)

    def fit(self, d, gray_u8, pose, t, store=True):
        """Match the stars in the picture to the catalogue: a similarity transform (shift, rotation and scale)
        from where the reported pointing puts the stars to where they are. Returns the fit or None."""
        h, w = gray_u8.shape
        dots = self.dots(d, gray_u8)
        if len(dots) < 5:
            return None
        fix = None
        prev = getattr(d, "sky_fix", None)
        if prev:                                          # cheap path: last fit, refined
            fix = self._refine(d, dots, pose, t, w, h, prev)
        if fix is None:
            fix = self._solve(d, dots, pose, t, w, h)
        if fix is None:
            return None
        fix.update({"t": t, "zoom": pose["zoom"], "hfov_true": round(pose["hfov"] / fix["scale"], 3)})
        if store:
            d.sky_fix = fix
        return fix

    def _catalogue_px(self, d, t, pose, w, h, max_mag, margin=0.0):
        """Catalogue stars where the reported pointing puts them, on a canvas widened by `margin` of the width."""
        m = int(margin * w)
        hf = pose["hfov"] if not m else 2 * math.degrees(math.atan(math.tan(math.radians(pose["hfov"] / 2)) * (w + 2 * m) / w))
        _, idx, dirs, mag, _, _ = self.sky(d.site_id, t)
        sel = np.nonzero(mag <= max_mag)[0]
        px, py, vis = geo.dirs_to_pixels(dirs[sel], w + 2 * m, h + 2 * m, pose["az"], pose["el"], hf)
        j = np.nonzero(vis)[0]
        o = j[np.argsort(mag[sel][j])]
        return np.stack([px[o] - m, py[o] - m], 1), mag[sel][o]

    def _score(self, M, cat, dots, tol):
        q = cat @ M[:, :2].T + M[:, 2]
        dd = np.sqrt(((q[:, None, :] - dots[None, :, :2]) ** 2).sum(-1))
        j = dd.argmin(1)
        ok = dd[np.arange(len(q)), j] < tol
        return ok, j

    def _finish(self, M, cat, dots, pose, w, h, tol):
        """Refit on every star the transform lines up, and express it in angles so it holds at any picture size."""
        for _ in range(2):
            ok, j = self._score(M, cat, dots, tol)
            if ok.sum() < 6:
                return None
            M2, _ = cv2.estimateAffinePartial2D(cat[ok].astype(np.float32), dots[j[ok], :2].astype(np.float32))
            if M2 is None:
                return None
            M = M2
        ok, j = self._score(M, cat, dots, tol)
        n = int(ok.sum())
        if n < 6:
            return None
        res = cat[ok] @ M[:, :2].T + M[:, 2] - dots[j[ok], :2]
        sc = float(math.hypot(M[0, 0], M[1, 0]))
        rot = float(math.degrees(math.atan2(M[1, 0], M[0, 0])))
        c = np.array([w / 2.0, h / 2.0])
        sh = c @ M[:, :2].T + M[:, 2] - c                  # where the picture centre lands
        deg = pose["hfov"] / w
        return {"dx_deg": float(sh[0] * deg), "dy_deg": float(sh[1] * deg), "scale": sc, "rot_deg": rot, "n": n,
                "rms_px": round(float(np.sqrt((res ** 2).sum(1).mean())), 2),
                "offset_deg": round(float(math.hypot(*sh) * deg), 3), "width": w}

    def _refine(self, d, dots, pose, t, w, h, prev):
        cat, _ = self._catalogue_px(d, t, pose, w, h, min(MAX_MAG, mag_limit(pose["hfov"]) + 0.5))
        if len(cat) < 6:
            return None
        return self._finish(fix_matrix(prev, pose, w, h), cat, dots, pose, w, h, tol=4.0 * w / 1920)

    def _solve(self, d, dots, pose, t, w, h):
        """Blind match by star triangles: tolerant of a few degrees of pointing error, a few per cent of
        field-of-view error and some roll."""
        cat, mag = self._catalogue_px(d, t, pose, w, h, MAX_MAG, margin=0.2)
        if len(cat) < 5:
            return None
        k = 1920.0 / w                                     # solve at a fixed scale so the tolerances mean the same
        M = solve_triangles(dots[:22, :2] * k, cat[:32] * k)
        if M is None:
            return None
        M = M.copy()
        M[:, 2] /= k
        cat_all, _ = self._catalogue_px(d, t, pose, w, h, min(MAX_MAG, mag_limit(pose["hfov"]) + 0.5), margin=0.2)
        return self._finish(M, cat_all, dots, pose, w, h, tol=4.0 * w / 1920)

    def run(self):
        while self.running and self.m.running:
            time.sleep(1.0)
            now = time.time()
            for d in list(self.m.daus):
                f = getattr(d, "sky_fix", None)
                if f and abs(d.pose.get("zoom", 1) - f["zoom"]) > 0.05 * f["zoom"]:
                    d.sky_fix = None                      # zoom changed: the offset no longer applies
                wants = (d.sky_overlay or getattr(d, "sky_all", False) or getattr(d, "sky_const", False)
                         or now < getattr(d, "highlight_until", 0))
                still = not (d.pose.get("moving") or d.pose.get("cmd_active"))
                if not wants or not still or d.last_gray is None or d.calibrating:
                    continue
                if f and now - f["t"] < 3.0:
                    continue
                try:
                    g = np.clip(d.last_gray, 0, 255).astype(np.uint8)
                    self.fit(d, g, dict(d.pose), now)
                except Exception:
                    pass

    # ---------------------------------------------------------------- identify
    def identify(self, d, x, y, t, others=()):
        """What is at picture point (x, y) of the processing frame: snapped to the nearest dot, then the
        nearest catalogue stars, planets, Moon or satellites. Distances in arcminutes."""
        pose = dict(d.pose)
        w, h = d.W, d.H
        snapped = None
        if d.last_gray is not None:
            g = np.clip(d.last_gray, 0, 255).astype(np.uint8)
            dres, gg, sky = residual(g, smooth=False)
            noise = measure_noise(gg, sky)
            r = 14
            x0, y0 = int(max(0, x - r)), int(max(0, y - r))
            patch = dres[y0:int(min(h, y + r + 1)), x0:int(min(w, x + r + 1))]
            if patch.size:
                j = int(np.argmax(patch))
                py_, px_ = divmod(j, patch.shape[1])
                if patch.flat[j] > 3.0 * noise:
                    snapped = (x0 + px_, y0 + py_, round(float(patch.flat[j]) / noise, 1))
        qx, qy = (snapped[0], snapped[1]) if snapped else (x, y)
        k, px, py, mag, az, el = self.project(d, t, pose, w, h, max_mag=MAX_MAG)
        arcmin = pose["hfov"] / w * 60.0
        dist = np.hypot(px - qx, py - qy) * arcmin
        radius = max(20.0, 18 * arcmin)                   # 18 px or 20', whichever is wider
        out = []
        for i in np.argsort(dist)[:6]:
            if dist[i] > radius:
                break
            info = self.cat.describe(int(k[i]))
            info.update({"kind": "star", "label": self.cat.label(int(k[i])), "sep_arcmin": round(float(dist[i]), 1), "az": round(float(az[i]), 3),
                         "el": round(float(el[i]), 3)})
            out.append(info)
        for o in others:                                  # planets, Moon, satellites from the overlay list
            if o.get("kind") == "star":
                continue
            p = geo.azel_to_pixel(o["az"], o["el"], w, h, pose["az"], pose["el"], pose["hfov"])
            f = getattr(d, "sky_fix", None)
            if p and f:
                p = apply_fix(f, pose, w, h, p[0], p[1])
            if p:
                s = math.hypot(p[0] - qx, p[1] - qy) * arcmin
                if s <= radius * 1.5:
                    out.append({"kind": o["kind"], "name": o["name"], "sep_arcmin": round(s, 1),
                                "az": round(o["az"], 3), "el": round(o["el"], 3), "mag": o.get("mag")})
        out.sort(key=lambda o: o["sep_arcmin"] - (5.0 if o["kind"] in ("planet", "moon", "sat") else 0.0))
        f = getattr(d, "sky_fix", None)
        ux, uy = unapply_fix(f, pose, w, h, qx, qy) if f else (qx, qy)
        az_c, el_c = geo.pixel_to_azel(ux, uy, w, h, pose["az"], pose["el"], pose["hfov"])
        return {"ok": True, "point": {"x": round(qx, 1), "y": round(qy, 1), "az": round(az_c, 3), "el": round(el_c, 3)},
                "dot": {"sigma": snapped[2]} if snapped else None, "matches": out[:4],
                "fix": {"n": f["n"], "offset_deg": f["offset_deg"], "rms_px": f["rms_px"], "hfov_true": f.get("hfov_true"),
                        "rot_deg": round(f.get("rot_deg", 0.0), 2)} if f else None,
                "faintest": MAX_MAG}
