"""Closed-loop model of the follow, for tests: the engine's real lock update, follow and auto zoom against a
pan/tilt/zoom head that answers late and accelerates at a finite rate, video that arrives a fixed delay after
the moment it shows (which the engine may have set wrong), and a target the detector finds whenever it is in
the picture and inside the search window."""
import copy
import math
import random
from collections import deque

from ufodap import config, geo
from ufodap.dau import DAU
from ufodap.detect import Det
from ufodap.track import TargetLock


class _Mission:
    def __init__(self):
        self.said, self.ended = [], []

    def say(self, who, msg):
        self.said.append(msg)

    def identify(self, *a):
        pass

    def on_lock_end(self, d, lk, why):
        self.ended.append(why)


class _Det:
    """Finds the target if it lies inside the search window."""

    def __init__(self):
        self.target = None          # (x, y, size) in pixels, or None when out of the picture

    def detect_local(self, gray, cx, cy, roi, obj_size=8):
        if self.target is None:
            return []
        x, y, s = self.target
        if abs(x - cx) > roi or abs(y - cy) > roi:
            return []
        return [Det(x, y, int(x - s / 2), int(y - s / 2), int(s), int(s), int(s * s), 6.0, 1)]


class _PTZ:
    def __init__(self):
        self.cmds = deque()
        self.now = 0.0
        self.lag = 0.6

    def set_rates(self, a, e, z, hold=0.4):
        self.cmds.append((self.now + self.lag, a, e, z))

    def stop(self):
        self.cmds.append((self.now + self.lag, 0.0, 0.0, 0.0))

    def go_home(self):
        pass


def run(target, start=(225.5, 31.2), T=40.0, head_lag=0.6, vlat_true=0.55, vlat_assumed=0.55, fps=15.0,
        accel=60.0, hfov1=56.1, size1=5.0, auto_zoom=True, fc_over=None, t_lock=1.0, seed=1):
    """target(t) -> (az, el). Returns a summary dict and the per-frame log."""
    rnd = random.Random(seed)
    cfg = config.load(None)
    class _Dau:              # the engine's own methods on a stand-in (DAU itself is a thread with a camera)
        _update_lock, _follow, _auto_zoom, zoom_limit, _implausible = (
            DAU._update_lock, DAU._follow, DAU._auto_zoom, DAU.zoom_limit, DAU._implausible)
    d = _Dau()
    d.fc = copy.deepcopy(cfg["follow"])
    d.fc.update(fc_over or {})
    d.tc = cfg["track"]
    d.cam = {"ptz": {"lag_s": head_lag}}
    d.video_latency = vlat_assumed
    d.auto_zoom = auto_zoom
    d.W, d.H = 1280, 720
    d.ptz = _PTZ()
    d.ptz.lag = head_lag
    d.mission = _Mission()
    d.name = "SIM"
    d.det = _Det()
    d._drop_fixed_sky = lambda lk, dets, ts, pose: dets
    d.follow, d.calibrating, d.manual = True, False, False
    d.last_turns = d.last_identify = 0.0
    d.head_rate = 0.0
    d.lock = None
    d.skip_hex = {}
    d._drop_lock = lambda ts: setattr(d, "lock", None)
    d.went_home = False
    d.no_autolock_until = 0.0

    az, el, z = start[0], start[1], 1.0
    va = ve = 0.0
    cmd = (0.0, 0.0, 0.0)
    hist = deque()                     # (t, az, el, zoom)
    zoom_hist = deque()                # zoom command arrives late too
    dt = 1.0 / 240
    t, next_frame = 0.0, 0.0
    log = []
    lost_at = None
    while t < T:
        d.ptz.now = t
        while d.ptz.cmds and d.ptz.cmds[0][0] <= t:
            _, ca, ce, cz = d.ptz.cmds.popleft()
            cmd = (ca, ce, cz)
        # head: accelerate toward the commanded rate
        for i, c in enumerate(cmd[:2]):
            v = va if i == 0 else ve
            v += max(-accel * dt, min(accel * dt, c - v))
            if i == 0:
                va = v
            else:
                ve = v
        az = (az + va * dt) % 360.0
        el = max(-30.0, min(90.0, el + ve * dt))
        if abs(cmd[2]) > 0.01:
            z = max(1.0, min(25.0, z * math.exp(math.copysign(0.27, cmd[2]) * dt)))
        hist.append((t, az, el, z))
        while hist and t - hist[0][0] > 5:
            hist.popleft()
        if t >= next_frame:
            next_frame += 1.0 / fps
            ta = t                                     # frame arrives now
            tf, te = ta - vlat_true, ta - vlat_assumed

            def pose_at(tq):
                h = min(hist, key=lambda r: abs(r[0] - tq))
                return {"az": h[1], "el": h[2], "zoom": h[3], "hfov": hfov1 / h[3], "moving": True}
            if tf > 0 and te > 0:
                ptrue, peng = pose_at(tf), pose_at(te)
                taz, tel = target(tf)
                p = geo.azel_to_pixel(taz, tel, d.W, d.H, ptrue["az"], ptrue["el"], ptrue["hfov"])
                size = size1 * ptrue["zoom"] ** 0.8
                if p and 0 <= p[0] < d.W and 0 <= p[1] < d.H:
                    d.det.target = (p[0] + rnd.gauss(0, 0.3), p[1] + rnd.gauss(0, 0.3), size)
                else:
                    d.det.target = None
                if d.lock is None and lost_at is None and tf >= t_lock and d.det.target:
                    x, y, _ = d.det.target
                    lk = TargetLock(x, y, te, size, size)
                    # an auto lock arrives with the candidate track's history: ~1 s of positions
                    for k in range(15, 0, -1):
                        a_, e_ = target(tf - k / fps)
                        lk.azel.append((te - k / fps, a_, e_))
                    lk.add_azel(te, *geo.pixel_to_azel(x, y, d.W, d.H, peng["az"], peng["el"], peng["hfov"]))
                    d.lock = lk
                if d.lock is not None:
                    d._update_lock(d.lock, te, None, peng)
                    if d.lock is None:
                        lost_at = ta
                lk = d.lock
                err = geo.ang_sep(az, el, *target(t))
                log.append((round(t, 3), round(az, 3), round(el, 3), round(z, 2), round(err, 3),
                            lk.misses if lk else -1, getattr(lk, "phase", "") if lk else "LOST",
                            round(d.head_rate, 2)))
        t += dt
    track_t = next((r[0] for r in log if r[6] == "TRACK"), None)
    after = [r for r in log if track_t is not None and r[0] > track_t]
    hf_at = lambda r: hfov1 / r[3]
    return {
        "lost_at": lost_at,
        "track_t": track_t,
        "max_zoom": max(r[3] for r in log),
        "end_zoom": log[-1][3],
        # once centred, worst pointing error as a fraction of the view at the time
        "worst_frac": max((r[4] / hf_at(r) for r in after), default=None),
        "misses": sum(1 for r in log if r[5] > 0),
        "said": d.mission.said, "ended": d.mission.ended,
    }, log


def overshoot(log, target_fn, start):
    """How far the head passed the target on its first approach, in degrees (0 if it never passed it)."""
    worst, prev = 0.0, None
    for t, az, el, *_ in log:
        taz, tel = target_fn(t)
        # component of the head's offset from the target along the original approach direction
        ux, uy = geo.wrap180(taz - start[0]) * math.cos(math.radians(tel)), tel - start[1]
        n = math.hypot(ux, uy) or 1.0
        ox, oy = geo.wrap180(az - taz) * math.cos(math.radians(tel)), el - tel
        worst = max(worst, (ox * ux + oy * uy) / n)
    return worst
