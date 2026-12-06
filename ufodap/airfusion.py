"""Is a tracked target an ADS-B aircraft? Compare how they move, not only where they are.

A plane seen through a camera that is a few degrees out of alignment, or reported by a feed a few seconds
late, sits a steady distance from where ADS-B puts it, but it moves across the sky exactly as ADS-B says:
same direction, same speed. So over the last several seconds of the track, each aircraft's predicted path is
compared with the target's: the steady offset between them is taken out, and what remains must be small, and
the two must move at the same rate in the same direction.

The steady offset left over from a confident match is itself a measurement of the camera's alignment (an
aircraft is a point at a known place in the sky), and Mission collects them for ALIGN TO AIRCRAFT.
"""
import math

import numpy as np

from . import geo


def predicted(a, site_enu, ts):
    """Az/el of aircraft record a from site_enu at each time in ts, dead-reckoned from its last fix."""
    lim = 20.0 if a.get("src") == "NET" else 5.0
    out = []
    for t in ts:
        dt = max(-30.0, min(lim, t - a["t"]))
        az, el, _ = geo.azel_range(site_enu, a["enu"] + a["vel"] * dt)
        out.append((az, el))
    return np.array(out)


def _vel(ts, x):
    """Least-squares rate of x over ts."""
    if np.ptp(ts) < 1e-3:
        return 0.0
    return float(np.polyfit(ts - ts[0], x, 1)[0])


def compare(track, a, site_enu, window_s=12.0):
    """How well the target's recent track (list of (t, az, el)) follows aircraft record a.

    Returns None when there is too little track, else a dict: offset (d_az, d_el: target minus aircraft, deg;
    d_az is in azimuth degrees), sep (the offset as an angle), scatter (deg, after the offset is taken out),
    the two angular velocities (deg/s, across and up the sky), span_s and n."""
    if len(track) < 6:
        return None
    t_end = track[-1][0]
    pts = [p for p in track if t_end - p[0] <= window_s]
    if len(pts) < 6:
        return None
    ts = np.array([p[0] for p in pts], float)
    taz = np.array([p[1] for p in pts], float)
    tel = np.array([p[2] for p in pts], float)
    pa = predicted(a, site_enu, ts)
    c = np.cos(np.radians(np.clip((tel + pa[:, 1]) / 2.0, -89.0, 89.0)))
    dx = np.array([geo.wrap180(v) for v in taz - pa[:, 0]]) * c        # across the sky, deg
    dy = tel - pa[:, 1]
    ox, oy = float(np.median(dx)), float(np.median(dy))
    r = np.hypot(dx - ox, dy - oy)
    # a lock that briefly jumped to something else (a star, noise) should not decide the comparison
    keep = r <= max(0.3, 3.0 * float(np.median(r)) * 1.4826)
    if keep.sum() < 5:
        return None
    ts, taz, tel, pa, c, dx, dy = ts[keep], taz[keep], tel[keep], pa[keep], c[keep], dx[keep], dy[keep]
    ox, oy = float(np.median(dx)), float(np.median(dy))
    scatter = float(np.sqrt(np.mean((dx - ox) ** 2 + (dy - oy) ** 2)))
    # sky-plane velocities, unwrapped around the first sample
    ux = np.array([geo.wrap180(v - taz[0]) for v in taz]) * c
    ax = np.array([geo.wrap180(v - pa[0, 0]) for v in pa[:, 0]]) * c
    vt = (_vel(ts, ux), _vel(ts, tel))
    va = (_vel(ts, ax), _vel(ts, pa[:, 1]))
    cm = float(np.median(c)) or 1.0
    return {"d_az": ox / cm, "d_el": oy, "sep": math.hypot(ox, oy), "scatter": scatter,
            "v_target": vt, "v_air": va, "span_s": float(ts[-1] - ts[0]), "n": int(len(ts)),
            "az": float(np.median(pa[:, 0])), "el": float(np.median(pa[:, 1]))}


def moves_with(cmp, gate_deg, min_span_s):
    """Does the comparison say the target is this aircraft?  Returns (yes, reason)."""
    if cmp is None or cmp["span_s"] < min_span_s:
        return False, "too little track"
    if cmp["sep"] > gate_deg:
        return False, f"{cmp['sep']:.1f} deg away"
    va, vt = np.array(cmp["v_air"]), np.array(cmp["v_target"])
    sa, st = float(np.linalg.norm(va)), float(np.linalg.norm(vt))
    moved = sa * cmp["span_s"]
    # The track must follow the aircraft's path: allow the lock's own wobble (the head's position readout lags
    # while it moves, which kinks the track), more for a longer path.
    if cmp["scatter"] > max(0.5, 0.2 * moved):
        return False, f"path differs by {cmp['scatter']:.2f} deg"
    if np.linalg.norm(vt - va) > max(0.08, 0.35 * sa):
        return False, f"moves at {st:.2f} deg/s, aircraft {sa:.2f} deg/s"
    if moved < 0.4 and cmp["sep"] > 1.0:
        # an aircraft that barely moves (head-on, far away) cannot be told apart from a star by its motion
        return False, "the aircraft barely moves across the sky"
    return True, "moves with it"


def best_match(track, aircraft, site_id, site_enu, gate_deg, min_span_s):
    """The aircraft the track follows, if exactly one fits. Returns (record, comparison) or (None, why)."""
    if not track:
        return None, "no track"
    t, az, el = track[-1]
    fits, why = [], "no aircraft near"
    for a in aircraft:
        if site_id not in a.get("sites", {}):
            continue
        paz, pel = predicted(a, site_enu, [t])[0]
        if geo.ang_sep(az, el, paz, pel) > gate_deg + 2.0:
            continue
        cmp = compare(track, a, site_enu)
        ok, why = moves_with(cmp, gate_deg, min_span_s)
        if ok:
            fits.append((cmp["sep"] + 2.0 * cmp["scatter"], a, cmp))
    if not fits:
        return None, why
    fits.sort(key=lambda f: f[0])
    if len(fits) > 1 and fits[1][0] < 1.5 * fits[0][0] + 0.3:
        return None, f"{fits[0][1]['flight']} and {fits[1][1]['flight']} both fit"
    return fits[0][1], fits[0][2]
