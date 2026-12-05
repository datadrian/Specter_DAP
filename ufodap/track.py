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
        self.raw = deque([(t, det.cx, det.cy)], maxlen=150)  # the detections themselves (~5 s), for the motion test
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
        self.raw.append((t, det.cx, det.cy))

    def motion(self):
        """Fit of the recent detections to a straight path at constant speed:
        (distance moved along the fit, rms scatter about it, straightness)."""
        raw = list(self.raw)
        if len(raw) < 6:
            return 0.0, 99.0, 0.0
        ts = [r[0] for r in raw]
        t0 = sum(ts) / len(ts)
        tt = [t - t0 for t in ts]
        den = sum(x * x for x in tt) or 1e-9
        res, sl = 0.0, []
        for k in (1, 2):
            v = [r[k] for r in raw]
            m = sum(v) / len(v)
            slope = sum(a * (b - m) for a, b in zip(tt, v)) / den
            sl.append(slope)
            res += sum((b - m - slope * a) ** 2 for a, b in zip(tt, v))
        rms = math.sqrt(res / len(raw))
        moved = math.hypot(*sl) * (ts[-1] - ts[0])
        # Straightness on points about 0.2 s apart, so a slow object's centroid jitter between frames does not
        # count as wandering - while a 'track' hopping between twinkling stars or noise still does.
        pts, last = [], None
        for r in raw:
            if last is None or r[0] - last >= 0.2:
                pts.append(r)
                last = r[0]
        if pts[-1] is not raw[-1]:
            pts.append(raw[-1])
        walked = sum(math.hypot(b[1] - a[1], b[2] - a[2]) for a, b in zip(pts, pts[1:]))
        net = math.hypot(pts[-1][1] - pts[0][1], pts[-1][2] - pts[0][2])
        return moved, rms, (net / walked if walked > 0 else 0.0)

    def coherent(self, max_rms_px=1.6, min_straight=0.7, min_travel_px=8.0, min_snr=4.0):
        """True when the detections lie along a steady path, as anything real crossing the sky does.

        Camera grain, compression noise and twinkling stars can be strung into a 'track' by joining the
        nearest speck in each frame, but they stay put or hop every which way. Require that the fitted path
        itself (not the jitter) covers min_travel_px, clearly more than the scatter about it, and that the
        distance covered is most of the distance walked. A slow object simply takes longer to confirm."""
        moved, rms, straight = self.motion()
        return (moved >= min_travel_px and rms <= max_rms_px and moved >= min_snr * rms
                and straight >= min_straight)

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
                    and tr.hits / tr.age >= c["confirm_ratio"] and tr.max_travel >= c["min_travel_px"] \
                    and (not c.get("require_steady_motion", True)
                         or tr.coherent(c.get("max_path_rms_px", 1.6), c.get("min_straightness", 0.7),
                                        c["min_travel_px"])):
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
        self.ref_contrast = 0.0    # running level of the contrast this target has been found at
        self.sky_hist = deque(maxlen=90)   # (t, [(az, el), ...]) of everything seen near the lock

    def min_contrast(self):
        """Weakest detection still taken as this target. Once the lock has a history, a speck of grain
        that only just clears the noise threshold is not mistaken for a target that was well above it."""
        if self.hits < 10:
            return 0.0
        return max(1.2, 0.45 * self.ref_contrast)

    def predict(self, t):
        dt = t - self.t
        return self.x + self.vx * dt, self.y + self.vy * dt

    def update(self, dets, t, base_gate, pred=None):
        # pred: pixel position predicted from the az/el track and the current head
        # pose, which removes the camera's own motion from the prediction.
        px, py = pred if pred is not None else self.predict(t)
        # The gate widens a little while the target is missing, but not so far that it takes in a
        # field of grain: a lock that has lost its target should coast and be lost, not wander.
        gate = base_gate * (1 + 0.25 * min(self.misses, 4))
        floor = self.min_contrast()
        best, best_score = None, 1e9
        for d in dets:
            if self.polarity and d.polarity != self.polarity and self.hits > 10:
                continue
            if d.contrast < floor:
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
            c = min(best.contrast, 20.0)
            self.ref_contrast = c if self.hits < 3 else 0.9 * self.ref_contrast + 0.1 * c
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
