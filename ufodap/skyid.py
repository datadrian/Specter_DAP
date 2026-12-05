"""Naming what the camera sees: catalogue stars on the video, matched to the dots actually in the picture.

The head reports where it points to ~0.1 deg, which at the widest view is several pixels and at full zoom far
more, so labels computed from the reported angles alone sit beside their stars. Every few seconds, while the
camera is still and a page shows the sky labels, the detected dots are matched against the catalogue (the same
voting the star check uses) and the offset between them is kept. Labels, and the click-to-identify answer, use
the corrected positions. The fit also says how well the camera's alignment holds: a few matched stars with a
small spread mean north and level are right.
"""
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
        sx, sy = (f_["dx_deg"] * w / pose["hfov"], f_["dy_deg"] * w / pose["hfov"]) if f_ else (0.0, 0.0)

        def proj(az, el):
            a, e = np.radians(az), np.radians(el)
            v = np.stack([np.sin(a) * np.cos(e), np.cos(a) * np.cos(e), np.sin(e)], axis=-1)
            cf = v @ f
            ok = (cf > 0.25) & (el > -1.0)                  # in front (within ~75 deg of the axis) and above the horizon
            cf = np.where(ok, cf, 1.0)
            return w / 2.0 + fp * (v @ r) / cf + sx, h / 2.0 - fp * (v @ u) / cf + sy, ok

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
            k = w / pose["hfov"]
            px, py = px + f["dx_deg"] * k, py + f["dy_deg"] * k
            vis = (px >= 0) & (px < w) & (py >= 0) & (py < h) & vis
        j = np.nonzero(vis)[0]
        return idx[sel][j], px[j], py[j], mag[sel][j], az[sel][j], el[sel][j]

    # ---------------------------------------------------------------- matching
    def fit(self, d, gray_u8, pose, t):
        """Match the detected dots to the catalogue and keep the offset. Returns the fit or None."""
        h, w = gray_u8.shape
        dres, g, sky = residual(gray_u8, smooth=False)
        noise = measure_noise(g, sky)
        valid = np.ones((h, w), bool)
        valid[:32], valid[-32:], valid[:, :8], valid[:, -8:] = False, False, False, False
        for x0, y0, x1, y1 in d.cam.get("hide_text") or []:
            valid[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)] = False
        dots = find_dots(dres, noise, valid, min_sigma=4.0)
        if len(dots) < 3:
            return None
        dots = dots[np.argsort(-dots[:, 2])][:200]
        k, px, py, mag, _, _ = self.project(d, t, pose, w, h, max_mag=min(MAX_MAG, mag_limit(pose["hfov"]) + 0.7),
                                            fix=False)
        if len(k) < 3:
            return None
        o = np.argsort(mag)[:200]
        px, py = px[o], py[o]
        win = max(12.0, 0.8 * w / pose["hfov"])           # up to 0.8 deg of pointing error
        dx = (dots[:, 0][None, :] - px[:, None]).ravel()
        dy = (dots[:, 1][None, :] - py[:, None]).ravel()
        ok = (np.abs(dx) < win) & (np.abs(dy) < win)
        if ok.sum() < 3:
            return None
        nb = int(max(8, win))
        hist, xe, ye = np.histogram2d(dx[ok], dy[ok], bins=nb, range=[[-win, win], [-win, win]])
        i, j = np.unravel_index(np.argmax(hist), hist.shape)
        cx, cy = (xe[i] + xe[i + 1]) / 2, (ye[j] + ye[j + 1]) / 2
        near = ok & (np.abs(dx - cx) < 2.5) & (np.abs(dy - cy) < 2.5)
        n = int(near.sum())
        if n < 4:
            return None                                   # too few to be sure it isn't chance
        mx, my = float(np.median(dx[near])), float(np.median(dy[near]))
        rms = float(np.sqrt(np.mean((dx[near] - mx) ** 2 + (dy[near] - my) ** 2)))
        deg = pose["hfov"] / w
        fix = {"dx_deg": mx * deg, "dy_deg": my * deg, "n": n, "rms_px": round(rms, 2),
               "offset_deg": round(math.hypot(mx, my) * deg, 3), "t": t, "zoom": pose["zoom"]}
        d.sky_fix = fix
        return fix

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
                p = (p[0] + f["dx_deg"] * w / pose["hfov"], p[1] + f["dy_deg"] * w / pose["hfov"])
            if p:
                s = math.hypot(p[0] - qx, p[1] - qy) * arcmin
                if s <= radius * 1.5:
                    out.append({"kind": o["kind"], "name": o["name"], "sep_arcmin": round(s, 1),
                                "az": round(o["az"], 3), "el": round(o["el"], 3), "mag": o.get("mag")})
        out.sort(key=lambda o: o["sep_arcmin"] - (5.0 if o["kind"] in ("planet", "moon", "sat") else 0.0))
        f = getattr(d, "sky_fix", None)
        sx, sy = (f["dx_deg"] * w / pose["hfov"], f["dy_deg"] * w / pose["hfov"]) if f else (0.0, 0.0)
        az_c, el_c = geo.pixel_to_azel(qx - sx, qy - sy, w, h, pose["az"], pose["el"], pose["hfov"])
        return {"ok": True, "point": {"x": round(qx, 1), "y": round(qy, 1), "az": round(az_c, 3), "el": round(el_c, 3)},
                "dot": {"sigma": snapped[2]} if snapped else None, "matches": out[:4],
                "fix": {"n": f["n"], "offset_deg": f["offset_deg"], "rms_px": f["rms_px"]} if f else None,
                "faintest": MAX_MAG}
