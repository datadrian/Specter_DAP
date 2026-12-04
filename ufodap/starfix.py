"""Automatic alignment from the stars.

The camera looks at several patches of sky. In each picture the brightest points are found and turned into
directions using the camera's own pan/tilt readout. Those directions are then compared with where the bright
stars and planets really are (from the site position and the clock). One rotation about the vertical lines
them all up: that rotation is the north error, the leftover height difference is the level error.

Only the ~60 brightest stars and the naked-eye planets are used, so it works with a wide lens and needs no
star atlas. Clutter (faint stars, aircraft, lamps) does not line up with anything and is voted out.
"""
import math

import cv2
import numpy as np

from . import astro, geo

MIN_MATCHES = 5          # fewer stars than this agreeing is not proof
VOTE_EL_TOL = 5.0        # deg: a star's height is nearly right even when north is unknown
MATCH_TOL = 1.0          # deg: first pass after the vote
FINAL_TOL = 0.4          # deg: stars kept for the answer


def detect_stars(gray, max_n=12, edge=6):
    """Bright point sources in a grey picture: [(x, y, flux)], brightest first. Sub-pixel centres."""
    g = np.asarray(gray, np.float32)
    k = max(15, (min(g.shape) // 24) | 1)
    hp = cv2.GaussianBlur(g, (0, 0), 1.0) - cv2.medianBlur(np.clip(g, 0, 255).astype(np.uint8), k).astype(np.float32)
    sigma = 1.4826 * float(np.median(np.abs(hp - np.median(hp)))) + 0.3
    mask = (hp > max(6.0 * sigma, 6.0)).astype(np.uint8)
    n, lab, stats, cent = cv2.connectedComponentsWithStats(mask, connectivity=8)
    h, w = g.shape
    out = []
    for i in range(1, n):
        x0, y0, bw, bh, area = stats[i]
        if area > 150 or bw > 16 or bh > 16 or max(bw, bh) > 4 * min(bw, bh) + 3:
            continue                                   # too big or a streak: Moon, cloud edge, aircraft trail
        if x0 < edge or y0 < edge or x0 + bw > w - edge or y0 + bh > h - edge:
            continue
        patch = np.clip(hp[y0:y0 + bh, x0:x0 + bw], 0, None) * (lab[y0:y0 + bh, x0:x0 + bw] == i)
        flux = float(patch.sum())
        if flux <= 0:
            continue
        ys, xs = np.mgrid[y0:y0 + bh, x0:x0 + bw]
        out.append((float((patch * xs).sum() / flux), float((patch * ys).sum() / flux), flux))
    out.sort(key=lambda s: -s[2])
    return out[:max_n]


def catalogue(t, lat, lon, min_el=8.0):
    """Bright stars and planets above min_el at time t: [(name, az, el)]."""
    return [(o["name"], o["az"], o["el"]) for o in astro.bright_objects(t, lat, lon, min_el=min_el)]


def _merge(dets, tol=0.5):
    """The same star seen in two overlapping pictures counts once (the brighter sighting wins)."""
    kept = []
    for d in sorted(dets, key=lambda d: -d[2]):
        if all(geo.ang_sep(d[0], d[1], k[0], k[1]) > tol for k in kept):
            kept.append(d)
    return kept


def solve(dets, lat, lon, max_dets=60):
    """dets: [(az, el, flux, t)] as the camera currently believes. Returns a dict:

    ok, error, d_az (add to north offset), d_el (add to tilt offset), n, rms_deg, stars [names],
    level_deg / level_toward (how far the mount leans, and to which bearing; None when it cannot tell).
    """
    dets = _merge(dets)[:max_dets]
    if len(dets) < MIN_MATCHES:
        return {"ok": False, "error": f"only {len(dets)} bright stars seen - sky too cloudy, too bright, or out of focus"}
    t_mid = sorted(d[3] for d in dets)[len(dets) // 2]
    cat = catalogue(t_mid, lat, lon)
    if len(cat) < MIN_MATCHES:
        return {"ok": False, "error": "too few bright stars above the horizon right now"}
    # 1. vote for the rotation about the vertical
    votes = np.zeros(720)
    for az, el, _, _ in dets:
        for _, caz, cel in cat:
            if abs(cel - el) <= VOTE_EL_TOL:
                votes[int(round(((caz - az) % 360.0) * 2)) % 720] += 1
    sm = sum(np.roll(votes, s) for s in (-2, -1, 0, 1, 2))
    peak = int(np.argmax(sm))
    rest = sm.copy()
    rest[np.arange(peak - 8, peak + 9) % 720] = 0
    d_az, d_el = geo.wrap180(peak / 2.0), 0.0
    if sm[peak] < MIN_MATCHES or sm[peak] < 1.6 * rest.max():
        return {"ok": False, "error": "the stars seen do not match the sky for this place and time - check the "
                                      "site position, the PC clock, and that the lens calibration has been run"}
    # 2. pair up, refine, tighten
    pairs = []
    for tol in (2.5, MATCH_TOL, FINAL_TOL, FINAL_TOL):
        pairs = []
        for az, el, _, t in dets:
            best = None
            for name, caz, cel in (cat if abs(t - t_mid) < 20 else catalogue(t, lat, lon)):
                sep = geo.ang_sep(az + d_az, el + d_el, caz, cel)
                if sep <= tol and (best is None or sep < best[0]):
                    best = (sep, name, d_az + geo.wrap180(caz - az - d_az), cel - el, caz)
            if best:
                pairs.append(best)
        if len(pairs) < MIN_MATCHES:
            return {"ok": False, "error": f"only {len(pairs)} stars could be identified - need {MIN_MATCHES}"}
        d_az = float(np.median([p[2] for p in pairs]))
        d_el = float(np.median([p[3] for p in pairs]))
    res_el = np.array([p[3] - d_el for p in pairs])
    out = {"ok": True, "d_az": round(geo.wrap180(d_az), 3), "d_el": round(d_el, 3), "n": len(pairs),
           "rms_deg": round(float(np.sqrt(np.mean([p[0] ** 2 for p in pairs]))), 3),
           "stars": sorted({p[1] for p in pairs}), "level_deg": None, "level_toward": None}
    # 3. a leaning mount shows as a height error that swings once around the compass
    caz = np.radians([p[4] for p in pairs])
    if len(pairs) >= 7 and np.ptp(np.degrees(caz)) > 150:
        A = np.stack([np.cos(caz), np.sin(caz)], 1)
        (a, b), *_ = np.linalg.lstsq(A, res_el, rcond=None)
        out["level_deg"] = round(float(math.hypot(a, b)), 2)
        # stars read too low where the mount leans up, i.e. the head tips towards the opposite bearing
        out["level_toward"] = round((math.degrees(math.atan2(b, a)) + 180.0) % 360.0)
    return out
