"""Sky simulator: a shared 3D world rendered by virtual PTZ cameras.

Everything a real deployment sees can be produced here: airliners with nav lights
(and matching ADS-B), birds, satellites, stars, and an "anomaly" that moves with
abrupt, non-ballistic turns. Two cameras at different sites view the same world,
so triangulation works end to end. Frames are tagged as simulated everywhere.
"""
import math
import random
import threading
import time

import cv2
import numpy as np

from . import astro, geo

AIRLINES = ["AAL", "UAL", "DAL", "SWA", "ASA", "JBU", "FFT", "NKS", "SKW", "FDX", "UPS", "N"]


class SimObject:
    def __init__(self, oid, kind, pos, vel, size_m):
        self.id = oid
        self.kind = kind
        self.pos = np.asarray(pos, float)
        self.vel = np.asarray(vel, float)
        self.size_m = size_m
        self.born = time.time()
        self.alive = True
        self.phase = random.random() * 10
        self.callsign = ""
        self.hex = ""
        self.next_turn = 0.0
        self.depart_at = 0.0
        self.departing = False


class SimWorld:
    """Origin of the world frame is site A (ENU metres)."""

    def __init__(self, cfg, site_positions):
        self.cfg = cfg
        self.sim = cfg["sim"]
        self.sites = site_positions  # {"A": enu, "B": enu}
        self.rng = random.Random(self.sim.get("seed", 7))
        self.lock = threading.Lock()
        self.objects = []
        self.next_id = 1
        self.t_last = time.time()
        self.last_anomaly = time.time() - self.sim.get("auto_anomaly_s", 75) * 0.6
        self.mode = self.sim.get("mode", "night")
        # A point both cameras look toward; spawns are biased around it.
        self.focus = np.array([2200.0, 3200.0, 1600.0])
        self._make_stars()
        for _ in range(self.sim.get("aircraft", 4)):
            self.spawn("aircraft", initial=True)

    # ------------------------------------------------------------------ stars
    def _make_stars(self):
        rs = np.random.default_rng(self.sim.get("seed", 7))
        n = 6000
        z = rs.uniform(0.0, 1.0, n)  # upper hemisphere, uniform in solid angle
        phi = rs.uniform(0, 2 * math.pi, n)
        rxy = np.sqrt(1 - z * z)
        self.star_dirs = np.stack([rxy * np.sin(phi), rxy * np.cos(phi), z], axis=1)
        mag = np.clip(6.5 - rs.exponential(1.3, n), -1.0, 6.5)  # many faint, few bright
        # Low-light camera response: compresses the magnitude range so faint stars show.
        self.star_bright = np.clip(255 * 10 ** (-0.22 * (mag - 1.0)), 0, 255).astype(np.float32)
        keep = self.star_bright > 14
        self.star_dirs, self.star_bright = self.star_dirs[keep], self.star_bright[keep]

    def sky_points(self):
        """Background stars plus the real bright stars and planets for the site and the clock."""
        now = time.time()
        if now - getattr(self, "_real_t", 0) > 20:
            site = next(iter(self.cfg["sites"].values()))
            objs = astro.bright_objects(now, site["lat"], site["lon"], min_el=0.5)
            dirs = [geo.dir_from_azel(o["az"], o["el"]) for o in objs]
            bright = [min(255.0, 255 * 10 ** (-0.22 * (o["mag"] - 1.0))) for o in objs]
            self._real = (np.vstack([self.star_dirs] + dirs) if dirs else self.star_dirs,
                          np.concatenate([self.star_bright, np.array(bright, np.float32)]))
            self._real_t = now
            self._n_bg = len(self.star_bright)
        return self._real

    def sun_azel(self, t):
        """Where the real Sun is for the first site and the clock (drawn in day mode)."""
        from . import sunfix
        site = next(iter(self.cfg["sites"].values()))
        return sunfix.sun_position(t, site["lat"], site["lon"])

    # ----------------------------------------------------------------- spawns
    def _id(self):
        i = self.next_id
        self.next_id += 1
        return i

    def spawn(self, kind, initial=False):
        r = self.rng
        with self.lock:
            if kind == "aircraft":
                # A straight line passing within ~15 km of the focus point.
                hdg = r.uniform(0, 360)
                d = geo.dir_from_azel(hdg, 0)
                side = np.array([d[1], -d[0], 0.0])
                offset = side * r.uniform(-15000, 15000)
                along = r.uniform(-30000, 30000) if initial else -38000
                alt = r.choice([3000, 4500, 6000, 9000, 10500, 11300]) + r.uniform(-200, 200)
                pos = np.array([self.focus[0], self.focus[1], 0.0]) + offset + d * along
                pos[2] = alt
                speed = r.uniform(130, 250) if alt > 4000 else r.uniform(80, 140)
                o = SimObject(self._id(), "aircraft", pos, d * speed, r.uniform(28, 65))
                pre = r.choice(AIRLINES)
                o.callsign = (pre + str(r.randint(100, 9899))) if pre != "N" else "N%d%s" % (
                    r.randint(10, 999), r.choice("ABCDEFGHJK"))
                o.hex = "%06X" % r.randint(0xA00000, 0xAFFFFF)
                o.squawk = "%04d" % r.randint(1000, 7677)
            elif kind == "anomaly":
                pos = self.focus + np.array([r.uniform(-1500, 1500), r.uniform(-1500, 1500), r.uniform(-700, 900)])
                o = SimObject(self._id(), "anomaly", pos, np.zeros(3), r.uniform(5, 12))
                o.next_turn = time.time() + r.uniform(1.5, 4)
                o.depart_at = time.time() + r.uniform(45, 90)
                self.last_anomaly = time.time()
            elif kind == "bird":
                site = self.sites[r.choice(list(self.sites))]
                pos = site + np.array([r.uniform(-150, 150), r.uniform(50, 250), r.uniform(40, 160)])
                o = SimObject(self._id(), "bird", pos, np.array([r.uniform(-12, 12), r.uniform(-12, 12), 0]), 0.4)
            elif kind == "satellite":
                az = r.uniform(0, 360)
                o = SimObject(self._id(), "satellite", geo.dir_from_azel(az, 8) * 8e5, np.zeros(3), 10.0)
                o.sat_az0, o.sat_t0 = az, time.time()
                o.sat_rate = r.uniform(0.45, 0.8)  # deg/s across the sky
                o.sat_tilt = r.uniform(-50, 50)
            else:
                raise ValueError(kind)
            self.objects.append(o)
            return o.id

    def set_mode(self, mode):
        self.mode = mode if mode in ("night", "day") else "night"

    # ----------------------------------------------------------------- update
    def update(self, now=None):
        now = now or time.time()
        with self.lock:
            dt = min(0.2, max(0.0, now - self.t_last))
            if dt <= 0:
                return
            self.t_last = now
            r = self.rng
            for o in self.objects:
                if o.kind == "anomaly":
                    self._anomaly_step(o, now, r)
                elif o.kind == "bird":
                    o.vel[:2] += np.array([r.gauss(0, 3), r.gauss(0, 3)]) * dt
                    sp = np.linalg.norm(o.vel[:2])
                    if sp > 14:
                        o.vel[:2] *= 14 / sp
                    o.vel[2] = 2.0 * math.sin(now * 0.7 + o.phase)
                    if now - o.born > 40:
                        o.alive = False
                elif o.kind == "satellite":
                    # Great-circle pass: rotate around a tilted axis.
                    ang = o.sat_rate * (now - o.sat_t0)
                    el = 8 + ang
                    if el > 172:
                        o.alive = False
                    az = o.sat_az0 + o.sat_tilt * math.sin(math.radians(el))
                    real_el = el if el <= 90 else 180 - el
                    real_az = az if el <= 90 else az + 180
                    o.pos = geo.dir_from_azel(real_az, real_el) * 8e5
                    continue
                o.pos = o.pos + o.vel * dt
                if o.kind == "aircraft" and np.linalg.norm(o.pos[:2] - self.focus[:2]) > 45000:
                    o.alive = False
            dead_air = sum(1 for o in self.objects if not o.alive and o.kind == "aircraft")
            self.objects = [o for o in self.objects if o.alive]
        for _ in range(dead_air):
            self.spawn("aircraft")
        auto = self.sim.get("auto_anomaly_s", 0)
        if auto and now - self.last_anomaly > auto and not any(o.kind == "anomaly" for o in self.objects):
            self.spawn("anomaly")
        if self.sim.get("birds") and r.random() < dt / 50.0:
            self.spawn("bird")
        if self.sim.get("satellites") and self.mode == "night" and r.random() < dt / 120.0:
            self.spawn("satellite")

    def _anomaly_step(self, o, now, r):
        if not o.departing and now >= o.depart_at:
            o.departing = True
            o.vel = geo.dir_from_azel(r.uniform(0, 360), r.uniform(55, 85)) * 900.0
        if o.departing:
            if np.linalg.norm(o.pos - self.focus) > 30000:
                o.alive = False
            return
        if now >= o.next_turn:
            # Abrupt change: hover, cruise or dart, steered back toward the focus region.
            mode = r.choices(["hover", "cruise", "dart"], [0.25, 0.5, 0.25])[0]
            speed = {"hover": r.uniform(0, 4), "cruise": r.uniform(25, 90), "dart": r.uniform(180, 420)}[mode]
            to_focus = self.focus - o.pos
            dist = np.linalg.norm(to_focus)
            rnd = np.array([r.gauss(0, 1), r.gauss(0, 1), r.gauss(0, 0.4)])
            rnd /= np.linalg.norm(rnd) or 1
            pull = to_focus / dist if dist > 1 else np.zeros(3)
            w = min(1.0, dist / 2500.0)
            d = rnd * (1 - w) + pull * w
            d /= np.linalg.norm(d) or 1
            o.vel = d * speed
            o.next_turn = now + (r.uniform(0.6, 1.6) if mode == "dart" else r.uniform(2.0, 6.0))
        # Keep it above the ground.
        if o.pos[2] < 300 and o.vel[2] < 0:
            o.vel[2] = abs(o.vel[2])

    def snapshot(self):
        with self.lock:
            return [(o.id, o.kind, o.pos.copy(), o.vel.copy(), o.size_m, o.phase, o.callsign, o.hex,
                     getattr(o, "squawk", "")) for o in self.objects]

    def aircraft_reports(self, lat0, lon0, alt0):
        """ADS-B-like reports (as readsb would publish) for simulated aircraft."""
        out = []
        for oid, kind, pos, vel, size, phase, cs, hx, sq in self.snapshot():
            if kind != "aircraft":
                continue
            p = pos + np.array([self.rng.gauss(0, 8), self.rng.gauss(0, 8), 0])
            lat, lon, alt = geo.ll_from_enu(p, lat0, lon0, alt0)
            gs = float(np.linalg.norm(vel[:2]))
            out.append({
                "hex": hx.lower(), "flight": cs, "lat": lat, "lon": lon,
                "alt_baro": int(round(alt * 3.28084 / 25) * 25), "gs": round(gs * 1.94384, 1),
                "track": round(geo.azel_from_dir(vel)[0], 1), "baro_rate": 0, "squawk": sq,
                "seen": 0.3, "rssi": round(-8 - 25 * self.rng.random(), 1),
            })
        return out


class SimPTZ:
    """Virtual pan/tilt/zoom head with rate and acceleration limits."""

    def __init__(self, cam_cfg):
        p = cam_cfg["ptz"]
        self.p = p
        self.max_zoom = p["max_zoom"]
        self.hfov_wide = p["hfov_wide_deg"]
        self.max_pan = p["max_pan_dps"]
        self.max_tilt = p["max_tilt_dps"]
        h = p["home"]
        self.home = (h["az"], h["el"], h["zoom"])
        self.az, self.el, self.zoom = self.home
        self.vaz = self.vel = 0.0
        self.cmd = (0.0, 0.0, 0.0)
        self.cmd_until = 0.0
        self.goto_target = None
        self.lock = threading.Lock()
        self.t = time.time()
        self.last_cmd_t = 0.0
        self.ok = True
        self.kind = "SIM"
        # Rehearsal of a mis-aligned camera: the picture points sim_pointing_error away from what the head
        # reports, less whatever north / level corrections have been applied since (as on a real head).
        self._n0, self._t0 = float(p.get("north_offset_deg", 0.0)), float(p.get("level_offset_deg", 0.0))

    def _integrate(self, now):
        dt = min(0.2, max(0.0, now - self.t))
        self.t = now
        if dt == 0:
            return
        if self.goto_target is not None:
            taz, tel, tz = self.goto_target
            daz, de = geo.wrap180(taz - self.az), tel - self.el
            want_az = max(-self.max_pan, min(self.max_pan, daz * 3.0))
            want_el = max(-self.max_tilt, min(self.max_tilt, de * 3.0))
            self.zoom += (tz - self.zoom) * min(1.0, dt * 2.0)
            if abs(daz) < 0.05 and abs(de) < 0.05 and abs(tz - self.zoom) < 0.05:
                self.goto_target = None
                want_az = want_el = 0.0
        elif now < self.cmd_until:
            want_az, want_el, zr = self.cmd
            self.zoom *= math.exp(zr * dt)
        else:
            want_az = want_el = 0.0
        acc = 240.0 * dt
        self.vaz += max(-acc, min(acc, want_az - self.vaz))
        self.vel += max(-acc, min(acc, want_el - self.vel))
        self.az = (self.az + self.vaz * dt) % 360.0
        self.el = max(-5.0, min(90.0, self.el + self.vel * dt))
        self.zoom = max(1.0, min(self.max_zoom, self.zoom))

    def pose(self, now=None):
        with self.lock:
            self._integrate(now or time.time())
            moving = abs(self.vaz) > 0.02 or abs(self.vel) > 0.02 or self.goto_target is not None \
                or (time.time() < self.cmd_until and abs(self.cmd[2]) > 0)
            return {"az": self.az, "el": self.el, "zoom": self.zoom,
                    "hfov": geo.hfov_from_cfg(self.p, self.zoom), "moving": moving,
                    "cmd_active": time.time() - self.last_cmd_t < 0.6, "ok": True,
                    "raw": None, "t": self.t}

    status = pose

    def view_pose(self, pose):
        """Where the simulated picture really points, given the pose the head reports."""
        e = self.p.get("sim_pointing_error")
        if not e:
            return pose
        v = dict(pose)
        v["az"] = (pose["az"] + float(e.get("az", 0.0)) - (float(self.p.get("north_offset_deg", 0.0)) - self._n0)) % 360
        v["el"] = pose["el"] + float(e.get("el", 0.0)) - (float(self.p.get("level_offset_deg", 0.0)) - self._t0)
        return v

    def set_rates(self, pan_dps, tilt_dps, zoom_rate=0.0, hold=0.5):
        with self.lock:
            self._integrate(time.time())
            self.goto_target = None
            self.cmd = (max(-self.max_pan, min(self.max_pan, pan_dps)),
                        max(-self.max_tilt, min(self.max_tilt, tilt_dps)), zoom_rate)
            self.cmd_until = time.time() + hold
            if pan_dps or tilt_dps or zoom_rate:
                self.last_cmd_t = time.time()

    def stop(self):
        self.set_rates(0, 0, 0, 0)

    def goto(self, az, el, zoom=None):
        with self.lock:
            self.goto_target = (az % 360.0, max(-5, min(90, el)), zoom if zoom else self.zoom)
            self.last_cmd_t = time.time()

    def go_home(self):
        self.goto(*self.home)

    def set_home(self):
        with self.lock:
            self.home = (self.az, self.el, self.zoom)
        return self.home

    def close(self):
        pass


class SimCameraSource(threading.Thread):
    """Renders the simulated sky from one site through one SimPTZ."""

    simulated = True

    def __init__(self, world, site_enu, ptz, width, height, fps, name):
        super().__init__(daemon=True, name=f"sim-{name}")
        self.world, self.site, self.ptz = world, np.asarray(site_enu, float), ptz
        self.w, self.h, self.fps = width, height, fps
        self.cond = threading.Condition()
        self.frame, self.meta, self.seq = None, None, 0
        self.running = True
        self.connected = True
        self.fps_meas = 0.0
        self.native_res = (width, height)
        self.label = "SIMULATED SKY"
        rs = np.random.default_rng(hash(name) & 0xFFFF)
        self.noise = [(rs.normal(0, 3.2, (height, width, 3)).clip(0, 40).astype(np.uint8),
                       rs.normal(0, 3.2, (height, width, 3)).clip(0, 40).astype(np.uint8)) for _ in range(6)]
        self.n = 0

    def run(self):
        period = 1.0 / self.fps
        nxt = time.time()
        t_fps, n_fps = time.time(), 0
        while self.running:
            now = time.time()
            if now < nxt:
                time.sleep(nxt - now)
            nxt = max(nxt + period, time.time() - period)
            t = time.time()
            self.world.update(t)
            pose = self.ptz.pose(t)
            frame = self.render(t, self.ptz.view_pose(pose) if hasattr(self.ptz, "view_pose") else pose)
            with self.cond:
                self.frame, self.meta = frame, {"pose": pose, "simulated": True}
                self.seq += 1
                self.ts = t
                self.cond.notify_all()
            n_fps += 1
            if t - t_fps >= 1.0:
                self.fps_meas = n_fps / (t - t_fps)
                t_fps, n_fps = t, 0

    def read(self, after_seq, timeout=1.0):
        with self.cond:
            self.cond.wait_for(lambda: self.seq > after_seq or not self.running, timeout)
            if self.seq <= after_seq:
                return None
            return self.seq, self.ts, self.frame, None, self.meta

    def stop(self):
        self.running = False

    # -------------------------------------------------------------- rendering
    def _background(self, pose):
        w, h = self.w, self.h
        fp = geo.focal_px(w, pose["hfov"])
        f, r, u = geo.camera_basis(pose["az"], pose["el"])
        ys = -(np.arange(h) - h / 2.0) / fp
        dirs = f[None, :] + ys[:, None] * u[None, :]
        el = np.degrees(np.arcsin(dirs[:, 2] / np.linalg.norm(dirs, axis=1)))
        night = self.world.mode == "night"
        if night:
            hor, zen, ground = np.array([34, 40, 58.0]), np.array([10, 7, 6.0]), np.array([6, 8, 9.0])
        else:
            hor, zen, ground = np.array([238, 222, 205.0]), np.array([196, 132, 62.0]), np.array([52, 70, 62.0])
        k = np.clip(el / 50.0, 0, 1) ** 0.55
        col = hor[None] * (1 - k[:, None]) + zen[None] * k[:, None]
        col[el < 0] = ground
        # Soft horizon line
        edge = np.clip(1 - np.abs(el) / 0.4, 0, 1)[:, None]
        col = col * (1 - edge * 0.3)
        row = np.ascontiguousarray(col.astype(np.uint8)[:, None, :])
        return cv2.resize(row, (w, h), interpolation=cv2.INTER_NEAREST)

    def render(self, t, pose):
        w, h = self.w, self.h
        img = self._background(pose)
        night = self.world.mode == "night"
        hfov = pose["hfov"]
        fp = geo.focal_px(w, hfov)
        if night:
            star_dirs, star_bright = self.world.sky_points()
            px, py, vis = geo.dirs_to_pixels(star_dirs, w, h, pose["az"], pose["el"], hfov)
            if vis.any():
                xi, yi = px[vis].astype(int), py[vis].astype(int)
                b = star_bright[vis] * (0.93 + 0.07 * np.random.random(vis.sum()))
                # The real bright stars and planets are drawn fatter than the invented background, as a
                # camera shows them, so they stand out by total light and not only by peak.
                for k in np.nonzero(np.nonzero(vis)[0] >= self.world._n_bg)[0]:
                    v = float(b[k])
                    cv2.circle(img, (int(xi[k]), int(yi[k])), 2, (v * 0.95, v * 0.97, v), -1, cv2.LINE_AA)
                b = b.astype(np.float32)
                col = np.stack([b * 0.95, b * 0.97, b], 1)
                cur = img[yi, xi].astype(np.float32)
                img[yi, xi] = np.maximum(cur, col).astype(np.uint8)
                # Bright stars bloom into neighbouring pixels.
                big = b > 90
                if big.any():
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        xx = np.clip(xi[big] + dx, 0, w - 1)
                        yy = np.clip(yi[big] + dy, 0, h - 1)
                        img[yy, xx] = np.maximum(img[yy, xx].astype(np.float32), col[big] * 0.45).astype(np.uint8)
        else:
            s_az, s_el = self.world.sun_azel(t)
            p = geo.dir_to_pixel(geo.dir_from_azel(s_az, s_el), w, h, pose["az"], pose["el"], hfov) if s_el > -1 else None
            if p is not None and -w < p[0] < 2 * w and -h < p[1] < 2 * h:
                # A saturated disc 0.53 deg across, with glare round it and a flare streak off to one side.
                r = max(2.5, math.radians(0.265) * fp)
                yy, xx = np.mgrid[0:h, 0:w]
                d2 = ((xx - p[0]) ** 2 + (yy - p[1]) ** 2).astype(np.float32)
                glow = 150.0 * np.exp(-d2 / (2 * (5 * r) ** 2))
                img = np.clip(img.astype(np.float32) + glow[..., None], 0, 255)
                cv2.line(img, (int(p[0]), int(p[1])), (int(p[0] + 9 * r), int(p[1] + 5 * r)), (255, 255, 255),
                         max(1, int(r / 3)), cv2.LINE_AA)
                cv2.circle(img, (int(round(p[0] * 16)), int(round(p[1] * 16))), int(round(r * 16)), (255, 255, 255),
                           -1, cv2.LINE_AA, shift=4)
                img = img.astype(np.uint8)
        for oid, kind, pos, vel, size, phase, *_ in self.world.snapshot():
            rel = pos - self.site
            rng = float(np.linalg.norm(rel))
            if rng < 1:
                continue
            d = rel / rng
            p = geo.dir_to_pixel(d, w, h, pose["az"], pose["el"], hfov)
            if p is None:
                continue
            x, y = p
            if x < -60 or y < -60 or x > w + 60 or y > h + 60:
                continue
            if geo.azel_from_dir(d)[1] < 0:
                continue
            spx = size / rng * fp
            self._draw_object(img, kind, x, y, spx, t, phase, pos, vel, pose, night, rng)
        a, b = self.noise[self.n % len(self.noise)]
        self.n += 1
        img = cv2.subtract(cv2.add(img, a), b)
        return img

    def _project(self, pos, pose):
        rel = pos - self.site
        n = np.linalg.norm(rel)
        return geo.dir_to_pixel(rel / n, self.w, self.h, pose["az"], pose["el"], pose["hfov"])

    def _draw_object(self, img, kind, x, y, spx, t, phase, pos, vel, pose, night, rng):
        if kind == "aircraft":
            if night:
                vn = vel / (np.linalg.norm(vel) or 1)
                wing = np.array([vn[1], -vn[0], 0.0]) * 18.0
                pr = self._project(pos + wing, pose)
                pl = self._project(pos - wing, pose)
                if pr and pl:
                    splat(img, pr[0], pr[1], 0.9, (60, 255, 80), 0.75)   # green, right
                    splat(img, pl[0], pl[1], 0.9, (60, 60, 255), 0.75)   # red, left
                if (t + phase) % 1.25 < 0.09:
                    splat(img, x, y, 1.6, (255, 255, 255), 1.0)       # white strobe
                if (t + phase * 0.7) % 1.0 < 0.5:
                    splat(img, x, y + 0.6, 1.0, (40, 40, 255), 0.9)   # red beacon
                splat(img, x, y, 0.8, (200, 220, 230), 0.35)
            else:
                vdir = self._project(pos + vel * 0.2, pose)
                ang = math.degrees(math.atan2(vdir[1] - y, vdir[0] - x)) if vdir else 0
                L = max(2.0, spx)
                cv2.ellipse(img, (int(x * 16), int(y * 16)), (int(L * 8), int(max(1.0, L * 0.18) * 8)),
                            ang, 0, 360, (88, 86, 92), -1, cv2.LINE_AA, 4)
                cv2.ellipse(img, (int(x * 16), int(y * 16)), (int(L * 0.1 * 8), int(L * 0.55 * 8)),
                            ang, 0, 360, (88, 86, 92), -1, cv2.LINE_AA, 4)
        elif kind == "anomaly":
            pulse = 0.75 + 0.25 * math.sin(t * 4.4 + phase)
            core = max(1.0, spx * 0.5)
            if night:
                splat(img, x, y, core * 3.0 + 1.5, (90, 170, 255), 0.45 * pulse)
                splat(img, x, y, core + 0.6, (215, 240, 255), 1.0 * pulse)
            else:
                splat(img, x, y, core * 2.0 + 1.0, (180, 180, 180), 0.35 * pulse, dark=True)
                splat(img, x, y, core + 0.5, (250, 252, 255), 0.95)
        elif kind == "bird":
            flap = 0.6 + 0.4 * abs(math.sin(t * 9 + phase))
            sz = max(0.8, spx * flap)
            if night:
                splat(img, x, y, sz, (70, 72, 74), 0.5, dark=False)
            else:
                splat(img, x, y, sz, (30, 30, 34), 0.9, dark=True)
        elif kind == "satellite" and night:
            splat(img, x, y, 0.8, (230, 235, 240), 0.55)


def splat(img, x, y, sigma, color, gain, dark=False):
    """Draw a soft Gaussian point. dark=True blends toward color instead of adding light."""
    h, w = img.shape[:2]
    rad = int(math.ceil(sigma * 3)) + 1
    x0, x1 = max(0, int(x) - rad), min(w, int(x) + rad + 2)
    y0, y1 = max(0, int(y) - rad), min(h, int(y) + rad + 2)
    if x0 >= x1 or y0 >= y1:
        return
    yy, xx = np.mgrid[y0:y1, x0:x1]
    g = np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma * sigma)) * gain
    roi = img[y0:y1, x0:x1].astype(np.float32)
    c = np.array(color, np.float32)[None, None, :]
    if dark:
        roi = roi * (1 - g[..., None]) + c * g[..., None]
    else:
        roi = roi + c * g[..., None]
    img[y0:y1, x0:x1] = np.clip(roi, 0, 255).astype(np.uint8)
