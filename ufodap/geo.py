"""Geometry: local ENU frame, camera projection, angular math and triangulation.

Conventions: ENU = (East, North, Up) metres. Azimuth is degrees clockwise from
true north, elevation degrees above the horizon. Image y grows downward.
"""
import math

import numpy as np

R_EARTH = 6371008.8


def wrap360(a):
    return a % 360.0


def wrap180(a):
    return (a + 180.0) % 360.0 - 180.0


def enu_from_ll(lat, lon, alt, lat0, lon0, alt0):
    """Flat-earth ENU; accurate to a few metres over tens of km, plenty for this use."""
    e = math.radians(lon - lon0) * math.cos(math.radians(lat0)) * R_EARTH
    n = math.radians(lat - lat0) * R_EARTH
    return np.array([e, n, alt - alt0], dtype=float)


def ll_from_enu(enu, lat0, lon0, alt0):
    e, n, u = enu
    lat = lat0 + math.degrees(n / R_EARTH)
    lon = lon0 + math.degrees(e / (R_EARTH * math.cos(math.radians(lat0))))
    return lat, lon, alt0 + u


def dir_from_azel(az, el):
    a, e = math.radians(az), math.radians(el)
    return np.array([math.sin(a) * math.cos(e), math.cos(a) * math.cos(e), math.sin(e)])


def azel_from_dir(v):
    x, y, z = v
    n = math.sqrt(x * x + y * y + z * z) or 1.0
    az = math.degrees(math.atan2(x, y)) % 360.0
    el = math.degrees(math.asin(max(-1.0, min(1.0, z / n))))
    return az, el


def azel_range(from_enu, to_enu):
    d = np.asarray(to_enu, float) - np.asarray(from_enu, float)
    az, el = azel_from_dir(d)
    return az, el, float(np.linalg.norm(d))


def camera_basis(az, el):
    """forward, right, up unit vectors for a camera pointing at az/el (no roll)."""
    a, e = math.radians(az), math.radians(el)
    f = np.array([math.sin(a) * math.cos(e), math.cos(a) * math.cos(e), math.sin(e)])
    r = np.array([math.cos(a), -math.sin(a), 0.0])
    # u = r x f, written out (np.cross is slow for 3-vectors)
    u = np.array([r[1] * f[2] - r[2] * f[1], r[2] * f[0] - r[0] * f[2], r[0] * f[1] - r[1] * f[0]])
    return f, r, u


def hfov_for_zoom(hfov_wide, zoom):
    return math.degrees(2 * math.atan(math.tan(math.radians(hfov_wide) / 2) / max(zoom, 1e-6)))


def focal_px(width, hfov):
    return (width / 2.0) / math.tan(math.radians(hfov) / 2.0)


def pixel_to_azel(px, py, w, h, cam_az, cam_el, hfov):
    fp = focal_px(w, hfov)
    f, r, u = camera_basis(cam_az, cam_el)
    x = (px - w / 2.0) / fp
    y = -(py - h / 2.0) / fp
    return azel_from_dir(f + x * r + y * u)


def azel_to_pixel(az, el, w, h, cam_az, cam_el, hfov):
    d = dir_from_azel(az, el)
    return dir_to_pixel(d, w, h, cam_az, cam_el, hfov)


def dir_to_pixel(d, w, h, cam_az, cam_el, hfov):
    f, r, u = camera_basis(cam_az, cam_el)
    cf = float(np.dot(d, f))
    if cf <= 1e-6:
        return None
    fp = focal_px(w, hfov)
    return (w / 2.0 + fp * float(np.dot(d, r)) / cf, h / 2.0 - fp * float(np.dot(d, u)) / cf)


def dirs_to_pixels(dirs, w, h, cam_az, cam_el, hfov):
    """Vectorised projection of (N,3) unit vectors. Returns (px, py, visible_mask)."""
    f, r, u = camera_basis(cam_az, cam_el)
    cf = dirs @ f
    vis = cf > 1e-3
    cf = np.where(vis, cf, 1.0)
    fp = focal_px(w, hfov)
    px = w / 2.0 + fp * (dirs @ r) / cf
    py = h / 2.0 - fp * (dirs @ u) / cf
    vis &= (px >= 0) & (px < w) & (py >= 0) & (py < h)
    return px, py, vis


def ang_sep(az1, el1, az2, el2):
    a = dir_from_azel(az1, el1)
    b = dir_from_azel(az2, el2)
    return math.degrees(math.acos(max(-1.0, min(1.0, float(np.dot(a, b))))))


def triangulate(p1, d1, p2, d2):
    """Closest approach of two rays p + t*d. Returns None for parallel/behind rays."""
    p1, d1, p2, d2 = (np.asarray(v, float) for v in (p1, d1, p2, d2))
    w0 = p1 - p2
    a, b, c = d1 @ d1, d1 @ d2, d2 @ d2
    d, e = d1 @ w0, d2 @ w0
    den = a * c - b * b
    if den < 1e-9:
        return None
    t1 = (b * e - c * d) / den
    t2 = (a * e - b * d) / den
    if t1 <= 0 or t2 <= 0:
        return None
    q1, q2 = p1 + t1 * d1, p2 + t2 * d2
    cosang = abs(b) / math.sqrt(a * c)
    return {
        "point": (q1 + q2) / 2.0,
        "miss_m": float(np.linalg.norm(q1 - q2)),
        "range1_m": float(t1 * math.sqrt(a)),
        "range2_m": float(t2 * math.sqrt(c)),
        "convergence_deg": math.degrees(math.acos(min(1.0, cosang))),
    }


def angular_rate(history, span_s=0.6):
    """Least-squares angular velocity (deg/s in az*cos(el), el) over the last span_s.

    history: sequence of (t, az, el). Returns (rate_az_dps, rate_el_dps, total_dps).
    rate_az is the true rate of azimuth change (not cos-scaled) so it can feed the PTZ.
    """
    if len(history) < 3:
        return 0.0, 0.0, 0.0
    t_end = history[-1][0]
    pts = [h for h in history if t_end - h[0] <= span_s]
    if len(pts) < 3:
        pts = list(history)[-3:]
    t = np.array([p[0] for p in pts]) - t_end
    az0 = pts[-1][1]
    az = np.array([wrap180(p[1] - az0) for p in pts])
    el = np.array([p[2] for p in pts])
    if np.ptp(t) < 1e-3:
        return 0.0, 0.0, 0.0
    raz = float(np.polyfit(t, az, 1)[0])
    rel = float(np.polyfit(t, el, 1)[0])
    tot = math.hypot(raz * math.cos(math.radians(pts[-1][2])), rel)
    return raz, rel, tot


def find_sharp_turns(history, min_deg=50.0, window_s=0.6, min_move_deg=0.05):
    """Find abrupt heading changes in an az/el track.

    The track is resampled every window_s; a turn is reported where the heading of
    consecutive segments differs by more than min_deg. Returns [(t, az, el, angle)].
    """
    if len(history) < 6:
        return []
    out, samples = [], []
    next_t = history[0][0]
    for h in history:
        if h[0] >= next_t:
            samples.append(h)
            next_t = h[0] + window_s
    if len(samples) < 3:
        return []
    ref_az, ref_el = samples[0][1], samples[0][2]
    cos_el = math.cos(math.radians(ref_el))
    pts = [(s[0], wrap180(s[1] - ref_az) * cos_el, s[2] - ref_el, s[1], s[2]) for s in samples]
    heads = []
    for a, b in zip(pts, pts[1:]):
        dx, dy = b[1] - a[1], b[2] - a[2]
        if math.hypot(dx, dy) < min_move_deg:
            heads.append(None)
        else:
            heads.append(math.degrees(math.atan2(dy, dx)))
    for i in range(1, len(heads)):
        if heads[i] is None or heads[i - 1] is None:
            continue
        turn = abs(wrap180(heads[i] - heads[i - 1]))
        if turn >= min_deg:
            p = pts[i]
            out.append((p[0], p[3], p[4], turn))
    return out


def hfov_from_cfg(ptz_cfg, zoom):
    """Horizontal FOV for a nominal zoom factor: from the camera's calibrated zoom table
    ([[zoom, hfov_deg], ...]) when it has one, else the ideal-lens model."""
    tab = ptz_cfg.get("zoom_table")
    if tab and len(tab) >= 2:
        zs = [r[0] for r in tab]
        # interpolate in log space: FOV falls roughly as 1/zoom
        return float(math.exp(np.interp(math.log(max(zoom, 1e-3)), np.log(zs), np.log([r[1] for r in tab]))))
    return hfov_for_zoom(ptz_cfg["hfov_wide_deg"], zoom)
