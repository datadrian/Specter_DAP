"""Daytime alignment from the Sun.

The Sun's direction is known to about 0.01 deg from the site position and the clock. The camera looks
for it at wide angle, centres it, and compares where its own pan/tilt readout says it is pointing with
where the Sun really is. The difference is the north error (and the level error in that direction).

The camera is only pointed at the Sun for a few seconds, always at the widest zoom. Do not leave a
camera staring at the Sun: a long look, especially zoomed in, can burn the sensor.
"""
import math

import cv2
import numpy as np

from . import astro

MIN_EL = 3.0      # deg: lower and refraction, haze, trees and buildings get in the way
MAX_EL = 75.0     # deg: near the zenith a small pointing error is a large azimuth error


def sun_position(t, lat, lon):
    """Apparent (az, el) of the Sun's centre in degrees, refraction included."""
    ra, dec = astro.sun_radec(t)
    az, el = astro.radec_to_azel(ra, dec, t, lat, lon)
    return az, el + astro.refraction_deg(el)


def find_sun(gray, min_peak=225.0, max_frac=0.2):
    """The Sun in a grey picture: {x, y, r, partial} or None.

    The Sun is the largest fully saturated round patch. Glare, lens flare and smear hang off its edge, so
    the centre is taken from the inner part of the patch only (the pixels well inside it). Returns None
    for a picture with no saturated patch (Sun not in view, or behind cloud) and for one that is blown out.
    """
    g = np.asarray(gray, np.float32)
    h, w = g.shape
    peak = float(g.max())
    if peak < min_peak:
        return None
    mask = (g >= peak - 12.0).astype(np.uint8)
    if mask.mean() > max_frac:
        return None                                   # whole picture blown out: no telling where the Sun is
    dist = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    y, x = np.unravel_index(int(np.argmax(dist)), dist.shape)
    r = float(dist[y, x])
    if r < 2.0:
        return None                                   # a glint or a hot pixel, not a disc
    n, lab = cv2.connectedComponents(mask, connectivity=8)
    blob = lab == lab[y, x]
    core = blob & (dist >= 0.5 * r)
    ys, xs = np.nonzero(core)
    cx, cy = float(xs.mean()), float(ys.mean())
    bys, bxs = np.nonzero(blob)
    partial = bool(bxs.min() <= 1 or bys.min() <= 1 or bxs.max() >= w - 2 or bys.max() >= h - 2)
    return {"x": cx, "y": cy, "r": r, "partial": partial, "area": int(blob.sum())}


def correction(meas_az, meas_el, true_az, true_el):
    """(d_az, d_el) to add to the north offset and the tilt offset."""
    return (true_az - meas_az + 180.0) % 360.0 - 180.0, true_el - meas_el


def az_uncertainty(err_deg, el):
    """How a pointing error of err_deg turns into an azimuth error at this height."""
    return err_deg / max(0.05, math.cos(math.radians(el)))
