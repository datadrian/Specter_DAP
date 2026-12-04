"""Multi-target tracking (candidates) and the single target lock that drives the PTZ."""
import math
from collections import deque

from . import geo


class Track:
    _next = 1

    def __init__(self, det, t):
        self.id = Track._next
        Track._next += 1
        self.x, self.y = det.cx, det.cy
        self.vx = self.vy = 0.0
        self.w, self.h = det.w, det.h
        self.hits, self.misses, self.age = 1, 0, 1
        self.t = t
        self.start = (det.cx, det.cy)
        self.max_travel = 0.0
        self.confirmed = False
        self.contrast = det.contrast
        self.polarity = det.polarity
        self.path = deque([(det.cx, det.cy)], maxlen=60)
        self.azel = deque(maxlen=900)  # (t, az, el)
        self.label = ""

    def predict(self, t):
        dt = t - self.t
        return self.x + self.vx * dt, self.y + self.vy * dt

    def update(self, det, t, a=0.6, b=0.25):
        dt = max(1e-3, t - self.t)
        px, py = self.predict(t)
        rx, ry = det.cx - px, det.cy - py
        self.x, self.y = px + a * rx, py + a * ry
        self.vx += b * rx / dt
        self.vy += b * ry / dt
        self.w, self.h = 0.7 * self.w + 0.3 * det.w, 0.7 * self.h + 0.3 * det.h
        self.contrast = 0.8 * self.contrast + 0.2 * det.contrast
        self.polarity = det.polarity
        self.t = t
        self.hits += 1
        self.misses = 0
        self.age += 1
        self.max_travel = max(self.max_travel, math.hypot(self.x - self.start[0], self.y - self.start[1]))
        self.path.append((self.x, self.y))

    def miss(self, t):
        self.x, self.y = self.predict(t)
        self.t = t
        self.misses += 1
        self.age += 1


class MultiTracker:
    def __init__(self, cfg):
        self.c = cfg["track"]
        self.tracks = []

    def clear(self):
        self.tracks = []

    def update(self, dets, t):
        c = self.c
        pairs = []
        for ti, tr in enumerate(self.tracks):
            px, py = tr.predict(t)
            gate = c["gate_px"] + min(60.0, math.hypot(tr.vx, tr.vy) * 0.1)
            for di, d in enumerate(dets):
                dist = math.hypot(d.cx - px, d.cy - py)
                if dist <= gate:
                    pairs.append((dist, ti, di))
        pairs.sort()
        used_t, used_d = set(), set()
        for dist, ti, di in pairs:
            if ti in used_t or di in used_d:
                continue
            used_t.add(ti)
            used_d.add(di)
            self.tracks[ti].update(dets[di], t)
        for ti, tr in enumerate(self.tracks):
            if ti not in used_t:
                tr.miss(t)
        for di, d in enumerate(dets):
            if di not in used_d and len(self.tracks) < 80:
                self.tracks.append(Track(d, t))
        keep = []
        for tr in self.tracks:
            limit = c["max_misses"] if tr.confirmed else 3
            if tr.misses > limit:
                continue
            if not tr.confirmed and tr.hits >= c["confirm_hits"] \
                    and tr.hits / tr.age >= c["confirm_ratio"] and tr.max_travel >= c["min_travel_px"]:
                tr.confirmed = True
            keep.append(tr)
        self.tracks = keep
        return self.tracks

    def best_confirmed(self, exclude_ids=()):
        cands = [t for t in self.tracks if t.confirmed and t.misses == 0 and t.id not in exclude_ids]
        if not cands:
            return None
        return max(cands, key=lambda t: t.hits * t.contrast)


class TargetLock:
    """The one target a camera is locked on. Holds pixel state and the az/el track."""

    _next = 1

    def __init__(self, x, y, t, w=8, h=8, vx=0.0, vy=0.0, source="auto", track=None):
        self.id = TargetLock._next
        TargetLock._next += 1
        self.x, self.y, self.vx, self.vy = x, y, vx, vy
        self.w, self.h = max(4, w), max(4, h)
        self.t = self.t0 = t
        self.misses = 0
        self.hits = 1
        self.source = source
        self.polarity = track.polarity if track else 0
        self.azel = deque(track.azel if track else [], maxlen=6000)
        self.path_px = deque(maxlen=120)
        self.az = self.el = 0.0
        self.rate = (0.0, 0.0, 0.0)
        self.turns = []
        self.classification = "UNIDENTIFIED"
        self.match = None
        self.identified_since = None
        self.peak_contrast = 0.0

    def predict(self, t):
        dt = t - self.t
        return self.x + self.vx * dt, self.y + self.vy * dt

    def update(self, dets, t, base_gate, pred=None):
        # pred: pixel position predicted from the az/el track and the current head
        # pose, which removes the camera's own motion from the prediction.
        px, py = pred if pred is not None else self.predict(t)
        gate = base_gate * (1 + 0.5 * min(self.misses, 6))
        best, best_score = None, 1e9
        for d in dets:
            if self.polarity and d.polarity != self.polarity and self.hits > 10:
                continue
            dist = math.hypot(d.cx - px, d.cy - py)
            if dist > gate:
                continue
            size_pen = abs(math.log((d.w * d.h + 1) / (self.w * self.h + 1)))
            score = dist + 6.0 * size_pen - 2.0 * min(d.contrast, 5)
            if score < best_score:
                best, best_score = d, score
        dt = max(1e-3, t - self.t)
        if best is None:
            self.x, self.y = px, py
            self.vx *= 0.9
            self.vy *= 0.9
            self.misses += 1
        else:
            rx, ry = best.cx - px, best.cy - py
            self.x, self.y = px + 0.7 * rx, py + 0.7 * ry
            self.vx += 0.3 * rx / dt
            self.vy += 0.3 * ry / dt
            self.w, self.h = 0.7 * self.w + 0.3 * best.w, 0.7 * self.h + 0.3 * best.h
            if not self.polarity or self.hits < 10:
                self.polarity = best.polarity
            self.peak_contrast = max(self.peak_contrast, best.contrast)
            self.misses = 0
            self.hits += 1
        self.t = t
        self.path_px.append((self.x, self.y))
        return best is not None

    def add_azel(self, t, az, el):
        self.az, self.el = az, el
        self.azel.append((t, az, el))
        self.rate = geo.angular_rate(self.azel)

    @property
    def duration(self):
        return self.t - self.t0
