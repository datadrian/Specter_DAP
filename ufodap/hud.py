"""On-video text and graphics overlay (burned into annotated recordings and the live view)."""
import math

import cv2
import numpy as np

from . import astro, geo
from .skyid import apply_fix
from .recorder import utc_iso

FONT = cv2.FONT_HERSHEY_SIMPLEX
MONO = cv2.FONT_HERSHEY_PLAIN
CYAN = (230, 220, 90)
WHITE = (235, 235, 235)
DIM = (150, 150, 140)
AMBER = (40, 190, 255)
RED = (70, 70, 255)
GREEN = (110, 230, 110)
YELLOW = (60, 230, 240)
MAGENTA = (230, 110, 240)


def text(img, s, org, scale=0.45, color=WHITE, thick=1, font=FONT):
    x, y = int(org[0]), int(org[1])
    cv2.putText(img, s, (x + 1, y + 1), font, scale, (0, 0, 0), thick + 1, cv2.LINE_AA)
    cv2.putText(img, s, (x, y), font, scale, color, thick, cv2.LINE_AA)


def bar(img, y0, y1, alpha=0.55):
    roi = img[y0:y1]
    cv2.addWeighted(roi, 1 - alpha, np.zeros_like(roi), alpha, 0, roi)


def brackets(img, cx, cy, half, color, thick=2, frac=0.38):
    x0, y0, x1, y1 = int(cx - half), int(cy - half), int(cx + half), int(cy + half)
    L = max(4, int(half * 2 * frac))
    for (x, y, dx, dy) in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
        cv2.line(img, (x, y), (x + dx * L, y), color, thick, cv2.LINE_AA)
        cv2.line(img, (x, y), (x, y + dy * L), color, thick, cv2.LINE_AA)


def scales(img, pose):
    """Azimuth ticks along the top edge and elevation ticks along the left edge."""
    h, w = img.shape[:2]
    hfov = pose["hfov"]
    step = next(s for s in (0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30) if w / (hfov / s) > 55)
    fp = geo.focal_px(w, hfov)
    f, r, u = geo.camera_basis(pose["az"], pose["el"])
    xs = np.linspace(0, w - 1, 97)
    dx = f[None, :] + ((xs - w / 2) / fp)[:, None] * r[None, :]
    azs = np.degrees(np.arctan2(dx[:, 0], dx[:, 1])) % 360
    ys = np.linspace(40, h - 40, 61)
    dy = f[None, :] - ((ys - h / 2) / fp)[:, None] * u[None, :]
    els = np.degrees(np.arcsin(dy[:, 2] / np.linalg.norm(dy, axis=1)))
    for i in range(len(xs) - 1):
        a0, a1 = azs[i], azs[i] + geo.wrap180(azs[i + 1] - azs[i])
        k0, k1 = math.floor(a0 / step), math.floor(a1 / step)
        if k1 != k0 and abs(a1 - a0) < 90:
            v = max(k0, k1) * step
            x = int(xs[i] + (xs[i + 1] - xs[i]) * (v - a0) / ((a1 - a0) or 1))
            cv2.line(img, (x, 34), (x, 44), CYAN, 1, cv2.LINE_AA)
            text(img, f"{v % 360:g}", (x - 10, 56), 0.36, CYAN)
    for i in range(len(ys) - 1):
        e0, e1 = els[i], els[i + 1]
        k0, k1 = math.floor(e0 / step), math.floor(e1 / step)
        if k1 != k0:
            v = max(k0, k1) * step
            y = int(ys[i] + (ys[i + 1] - ys[i]) * (v - e0) / ((e1 - e0) or 1))
            cv2.line(img, (0, y), (10, y), CYAN, 1, cv2.LINE_AA)
            text(img, f"{v:g}", (13, y + 4), 0.36, CYAN)


def reticle(img, color=CYAN):
    h, w = img.shape[:2]
    cx, cy = w // 2, h // 2
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        cv2.line(img, (cx + dx * 10, cy + dy * 10), (cx + dx * 26, cy + dy * 26), color, 1, cv2.LINE_AA)
    cv2.circle(img, (cx, cy), 2, color, -1, cv2.LINE_AA)


SKYBLUE = (255, 205, 150)
PLANET = (120, 215, 255)
SAT = (255, 160, 200)
CONST = (190, 140, 90)


def sky(img, pose, objects, stars=None, fix=None, label_all=False, figures=None):
    """Label the catalogued sky in the picture: catalogue stars, planets, Moon, Sun and satellites.
    `stars` is SkyID.project's result for this picture; `fix` the star-matched pointing offset, applied to the
    other objects too; `label_all` names every star shown; `figures` are SkyID.figures' constellation lines. Markers sit around the object, never on it, so the object itself stays visible."""
    h, w = img.shape[:2]
    hfov = pose["hfov"]
    fp = geo.focal_px(w, hfov)
    if figures:
        segs, names = figures
        for x1, y1, x2, y2 in segs:
            L = math.hypot(x2 - x1, y2 - y1)
            if L < 24:
                continue                                    # too short to draw with a gap at each star
            gx, gy = (x2 - x1) / L * 10, (y2 - y1) / L * 10  # stop 10 px short of each star
            ok, p1, p2 = cv2.clipLine((0, 0, w, h), (int(x1 + gx), int(y1 + gy)), (int(x2 - gx), int(y2 - gy)))
            if ok:
                cv2.line(img, p1, p2, CONST, 1, cv2.LINE_AA)
        for name, x, y in names:
            if 36 <= y < h - 36:
                (tw, _), _ = cv2.getTextSize(name.upper(), cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
                text(img, name.upper(), (int(x - tw / 2), int(y)), 0.5, CONST)
    if stars is not None and len(stars[0]):
        idx, px, py, mag = stars[0], stars[1], stars[2], stars[3]
        cat = astro.StarCatalog.get()
        order = np.argsort(mag)
        labelled = 0
        for i in order:
            x, y = int(px[i]), int(py[i])
            if not (36 <= y < h - 36):
                continue
            r = int(max(5, 11 - 1.4 * max(0.0, mag[i])))           # brighter stars get a wider gap
            col = SKYBLUE if mag[i] < 4.5 else DIM
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                cv2.line(img, (x + dx * r, y + dy * r), (x + dx * (r + 4), y + dy * (r + 4)), col, 1, cv2.LINE_AA)
            k = int(idx[i])
            named = bool(cat.rows[k]["name"])
            if named or label_all or labelled < 25:
                text(img, cat.label(k), (x + r + 3, y - r), 0.36 if named else 0.32, col)
                labelled += 1
    for o in objects:
        if o["kind"] == "star" and stars is not None:
            continue
        if o["kind"] == "sat" and not o.get("sunlit", True):
            continue                                        # in Earth's shadow: nothing to see (identify still names it)
        p = geo.azel_to_pixel(o["az"], o["el"], w, h, pose["az"], pose["el"], hfov)
        if p is None:
            continue
        if fix:
            p = apply_fix(fix, pose, w, h, p[0], p[1])
        if not (0 <= p[0] < w and 36 <= p[1] < h - 36):
            continue
        x, y = int(p[0]), int(p[1])
        k = o["kind"]
        if k in ("moon", "sun"):
            r = max(12, int(fp * math.radians(0.27)) + 6)      # the disc is ~0.53 deg across
            cv2.circle(img, (x, y), r, PLANET, 1, cv2.LINE_AA)
            text(img, o["name"].upper(), (x + int(r * 0.75) + 4, y - int(r * 0.75)), 0.42, PLANET)
        elif k == "planet":
            cv2.circle(img, (x, y), 11, PLANET, 1, cv2.LINE_AA)
            text(img, o["name"].upper(), (x + 13, y - 9), 0.42, PLANET)
        elif k == "star":
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                cv2.line(img, (x + dx * 7, y + dy * 7), (x + dx * 12, y + dy * 12), SKYBLUE, 1, cv2.LINE_AA)
            text(img, o["name"], (x + 11, y - 9), 0.36, SKYBLUE)
        elif k == "sat":
            col = SAT if o.get("sunlit", True) else DIM
            pts = np.array([[x, y - 10], [x + 10, y], [x, y + 10], [x - 10, y]])
            cv2.polylines(img, [pts], True, col, 1, cv2.LINE_AA)
            text(img, o["name"] + ("" if o.get("sunlit", True) else " (shadow)"), (x + 12, y - 8), 0.34, col)
    if fix:
        text(img, f"SKY FIT {fix['n']} stars  off {fix['offset_deg']:.2f} deg  roll {fix.get('rot_deg', 0):+.2f}  "
                  f"FOV {fix.get('hfov_true', hfov):.1f}", (10, h - 44), 0.38, SKYBLUE)


def highlight(img, pose, hl, fix=None):
    """Ring the object the operator just identified."""
    h, w = img.shape[:2]
    p = geo.azel_to_pixel(hl["az"], hl["el"], w, h, pose["az"], pose["el"], pose["hfov"])
    if p is None:
        return
    if fix:
        p = apply_fix(fix, pose, w, h, p[0], p[1])
    if not (0 <= p[0] < w and 0 <= p[1] < h):
        return
    x, y = int(p[0]), int(p[1])
    cv2.circle(img, (x, y), 18, YELLOW, 2, cv2.LINE_AA)
    text(img, hl["name"], (x + 22, y - 14), 0.5, YELLOW)


def draw(img, dau, pose, ts, tracks, lock, aircraft, recording, mission_state):
    h, w = img.shape[:2]
    hfov = pose["hfov"]
    vfov = math.degrees(2 * math.atan(math.tan(math.radians(hfov) / 2) * h / w))
    fix = getattr(dau, "sky_fix", None)
    show_all, show_const = getattr(dau, "sky_all", False), getattr(dau, "sky_const", False)
    if getattr(dau, "sky_overlay", False) or show_all or show_const:
        try:
            sid = getattr(dau.mission, "skyid", None)
            stars = sid.project(dau, ts, pose, w, h) if sid and (dau.sky_overlay or show_all) else None
            figs = sid.figures(dau, ts, pose, w, h) if sid and show_const else None
            objs = dau.mission.overlay_objects(dau, ts) if dau.sky_overlay else []
            sky(img, pose, objs, stars, fix if (dau.sky_overlay or show_all) else None, show_all, figs)
        except Exception:
            pass   # a catalogue problem must never stop the video
    hl = getattr(dau, "highlight", None)
    if hl and ts < getattr(dau, "highlight_until", 0):
        try:
            highlight(img, pose, hl, fix)
        except Exception:
            pass
    # Candidate tracks
    for tr in tracks:
        if lock and lock.source == "auto" and tr.misses == 0 and math.hypot(tr.x - lock.x, tr.y - lock.y) < 6:
            continue
        half = max(7, max(tr.w, tr.h) * 0.8)
        if tr.confirmed:
            brackets(img, tr.x, tr.y, half + 3, AMBER, 1)
            text(img, f"C{tr.id}", (tr.x + half + 5, tr.y - half), 0.38, AMBER)
        elif tr.hits >= 6 and tr.coherent(2.5, 0.5):     # only candidates already moving like something real
            cv2.rectangle(img, (int(tr.x - half), int(tr.y - half)), (int(tr.x + half), int(tr.y + half)),
                          YELLOW, 1, cv2.LINE_AA)
    # ADS-B augmentation: aircraft inside the field of view
    for a in aircraft:
        s = a["sites"].get(dau.site_id)
        if not s or s["el"] < -1:
            continue
        # Extrapolate the last report to frame time so the marker sits on the aircraft.
        pos = a["enu"] + a["vel"] * max(0.0, min(5.0, ts - a["t"]))
        aaz, ael, _ = geo.azel_range(dau.site_enu, pos)
        p = geo.azel_to_pixel(aaz, ael, w, h, pose["az"], pose["el"], hfov)
        if p is None or not (0 <= p[0] < w and 40 <= p[1] < h - 40):
            continue
        x, y = int(p[0]), int(p[1])
        pts = np.array([[x, y - 9], [x + 9, y], [x, y + 9], [x - 9, y]])
        cv2.polylines(img, [pts], True, GREEN, 1, cv2.LINE_AA)
        text(img, f"{a['flight']} {int(a['alt_ft']):,}ft {int(a['gs_kt'])}kt", (x + 12, y - 4), 0.38, GREEN)
        text(img, f"ADS-B {a['hex']}  {s['range_m'] / 1000:.1f}km", (x + 12, y + 10), 0.34, GREEN)
    # Lock
    if lock:
        ident = lock.classification
        col = GREEN if ident.startswith("AIRCRAFT") else (RED if lock.misses == 0 else DIM)
        if len(lock.azel) > 2:
            pts = []
            for t_, a_, e_ in list(lock.azel)[-240::2]:
                p = geo.azel_to_pixel(a_, e_, w, h, pose["az"], pose["el"], hfov)
                if p:
                    pts.append(p)
            if len(pts) > 1:
                cv2.polylines(img, [np.array(pts, np.int32).reshape(-1, 1, 2)], False, MAGENTA, 1, cv2.LINE_AA)
        for tt, ta, te, ang in lock.turns[-8:]:
            p = geo.azel_to_pixel(ta, te, w, h, pose["az"], pose["el"], hfov)
            if p:
                cv2.circle(img, (int(p[0]), int(p[1])), 14, RED, 1, cv2.LINE_AA)
                text(img, f"{ang:.0f}d", (p[0] + 15, p[1] - 6), 0.36, RED)
        half = max(14, max(lock.w, lock.h) * 1.4)
        brackets(img, lock.x, lock.y, half, col, 2)
        cv2.line(img, (int(lock.x - half - 8), int(lock.y)), (int(lock.x - half + 3), int(lock.y)), col, 1)
        cv2.line(img, (int(lock.x + half - 3), int(lock.y)), (int(lock.x + half + 8), int(lock.y)), col, 1)
        tx = lock.x + half + 8
        if tx > w - 230:
            tx = lock.x - half - 230
        ty = max(70, lock.y - half)
        text(img, f"TGT-{lock.id:03d}  {ident}", (tx, ty), 0.45, col)
        text(img, f"AZ {lock.az:7.3f}  EL {lock.el:6.3f}", (tx, ty + 16), 0.40, WHITE)
        text(img, f"RATE {lock.rate[2]:5.2f} d/s  T+{lock.duration:5.1f}s", (tx, ty + 31), 0.40, WHITE)
        tri = mission_state.get("tri")
        if tri and tri.get("fresh"):
            text(img, f"RNG {tri['range_m'][dau.site_id] / 1000:5.2f}km  ALT {tri['alt_agl_m']:5.0f}m AGL  "
                      f"{tri['speed_mps']:5.0f}m/s", (tx, ty + 46), 0.40, MAGENTA)
    # Bars
    bar(img, 0, 30)
    bar(img, h - 30, h)
    mode = dau.mode_label()
    text(img, f"UFO DAP  {dau.name}  {dau.site_name}", (10, 20), 0.5, CYAN)
    text(img, f"{utc_iso(ts)}   FR {dau.frame_no:04d}   {dau.proc_fps:4.1f} FPS", (330, 20), 0.45, WHITE)
    src = "SIMULATED SKY" if dau.simulated else f"{dau.model}  {dau.native_res[0]}x{dau.native_res[1]}"
    text(img, src, (w - 10 - 8 * len(src), 20), 0.42, AMBER if dau.simulated else DIM)
    ptz = "ACTIVE" if pose.get("cmd_active") or pose.get("moving") else "IDLE"
    text(img, f"AZ {pose['az']:07.3f}  EL {pose['el']:06.3f}  Z {pose['zoom']:4.1f}x  "
              f"FOV {hfov:5.2f}x{vfov:5.2f}  PTZ {ptz}", (10, h - 10), 0.45, WHITE)
    mcol = RED if mode in ("TRACK", "FOLLOW", "ACQUIRE") else (AMBER if mode == "COAST" else GREEN)
    text(img, mode, (w - 250, h - 10), 0.5, mcol, 1)
    if recording:
        if int(ts * 2) % 2 == 0:
            cv2.circle(img, (w - 90, h - 15), 6, (40, 40, 240), -1, cv2.LINE_AA)
        text(img, "REC", (w - 78, h - 10), 0.5, (90, 90, 255))
    scales(img, pose)
    reticle(img)
    return img
