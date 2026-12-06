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

    Each window's position is the mean of the measurements in it, so one jittery fix cannot fake a turn, and a
    leg only counts when it moved clearly more than that window's own scatter. Windows are consecutive in
    time: across a gap in the measurements (the tracker coasting) nothing is compared, because the position
    after a gap carries the head's and the video's timing error, not the target's heading.
    """
    if len(history) < 6:
        return []
    ref_az, ref_el = history[0][1], history[0][2]
    cos_el = math.cos(math.radians(ref_el))
    wins, cur, t_win = [], [], history[0][0]
    for h in history:
        while h[0] >= t_win + window_s:
            wins.append((t_win, cur))
            cur, t_win = [], t_win + window_s
        cur.append(h)
    wins.append((t_win, cur))
    pts, scat = [], []   # per window: [t, x, y, n, per-fix scatter or None, az, el], or None when it has no fixes
    for t0, w in wins:
        if not w:
            pts.append(None)
            continue
        x = np.array([wrap180(h[1] - ref_az) * cos_el for h in w])
        y = np.array([h[2] - ref_el for h in w])
        tt = np.array([h[0] for h in w])
        sp = None
        if len(w) >= 4 and np.ptp(tt) > 0:   # scatter of the fixes about straight-line motion within the window
            rx = x - np.polyval(np.polyfit(tt, x, 1), tt)
            ry = y - np.polyval(np.polyfit(tt, y, 1), tt)
            sp = math.sqrt(float(np.sum(rx ** 2 + ry ** 2)) / (len(w) - 2))
            scat.append(sp)
        mid = len(w) // 2
        pts.append([float(np.mean(tt)), float(np.mean(x)), float(np.mean(y)), len(w), sp, w[mid][1], w[mid][2]])
    typical = float(np.median(scat)) if scat else min_move_deg
    for p in pts:   # uncertainty of the window's mean position
        if p is not None:
            p[4] = max(p[4] if p[4] is not None else typical, typical) / math.sqrt(p[3])

    def heading(a, b):
        if a is None or b is None:
            return None
        dx, dy = b[1] - a[1], b[2] - a[2]
        need = max(min_move_deg, 4.0 * math.hypot(a[4], b[4]))
        return math.degrees(math.atan2(dy, dx)) if math.hypot(dx, dy) >= need else None

    out = []
    for i in range(1, len(pts) - 1):
        # The legs into and out of window i; when the corner falls inside a window, averaging rounds it off,
        # so the legs on either side of that window are compared as well.
        best = None
        h0, h1 = heading(pts[i - 1], pts[i]), heading(pts[i], pts[i + 1])
        if h0 is not None and h1 is not None:
            best = abs(wrap180(h1 - h0))
        if i + 2 < len(pts):
            h0, h1 = heading(pts[i - 1], pts[i]), heading(pts[i + 1], pts[i + 2])
            if h0 is not None and h1 is not None:
                t2 = abs(wrap180(h1 - h0))
                best = t2 if best is None else max(best, t2)
        if best is not None and best >= min_deg:
            p = pts[i]
            if out and p[0] - out[-1][0] < 1.5 * window_s:   # one corner, found twice
                if best > out[-1][3]:
                    out[-1] = (p[0], p[5], p[6], best)
                continue
            out.append((p[0], p[5], p[6], best))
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
