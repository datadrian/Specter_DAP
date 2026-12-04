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


MAX_LEVEL_ERR = 8.0   # deg: a bright patch further than this above or below the Sun's height is not the Sun


def find_sun(gray, min_peak=225.0, max_frac=0.35, min_halo=40.0):
    """The Sun in a grey picture: {x, y, r, halo, partial} or None.

    A real camera shows the Sun as a large saturated mess: the disc, diffraction spikes, a ring, and lens
    ghosts that are saturated too and often merge with the disc. What does sit evenly round the Sun is its
    glare, so the Sun is taken as the brightest point of the picture blurred over ~2% of its width. A glint
    or a hot pixel is too small to raise that blurred picture much (min_halo over the median sky).
    Returns None for a picture with no saturated patch (Sun not in view, or behind cloud), for one that is
    blown out, and for a glint.
    """
    g = np.asarray(gray, np.float32)
    h, w = g.shape
    peak = float(g.max())
    if peak < min_peak:
        return None
    sat = (g >= peak - 12.0).astype(np.uint8)
    if sat.mean() > max_frac:
        return None                                   # whole picture blown out: no telling where the Sun is
    sig = max(4.0, w / 50.0)
    s = cv2.GaussianBlur(g, (0, 0), sig)
    y, x = np.unravel_index(int(np.argmax(s)), s.shape)
    halo = float(s[y, x]) - float(np.median(g))
    if halo < min_halo:
        return None
    # sub-pixel: fit a parabola through the blurred peak on each axis
    def vertex(a, b, c):
        den = a - 2 * b + c
        return 0.5 * (a - c) / den if den < 0 else 0.0
    fx = x + (vertex(s[y, x - 1], s[y, x], s[y, x + 1]) if 0 < x < w - 1 else 0.0)
    fy = y + (vertex(s[y - 1, x], s[y, x], s[y + 1, x]) if 0 < y < h - 1 else 0.0)
    near = sat[max(0, y - int(2 * sig)):y + int(2 * sig) + 1, max(0, x - int(2 * sig)):x + int(2 * sig) + 1]
    if not near.any():
        return None                                   # bright haze, but nothing saturated: not the Sun itself
    r = float(cv2.distanceTransform(near, cv2.DIST_L2, 5).max())
    partial = bool(fx < 1.5 * sig or fy < 1.5 * sig or fx > w - 1.5 * sig or fy > h - 1.5 * sig)
    return {"x": float(fx), "y": float(fy), "r": r, "halo": round(halo, 1), "partial": partial}


def correction(meas_az, meas_el, true_az, true_el):
    """(d_az, d_el) to add to the north offset and the tilt offset."""
    return (true_az - meas_az + 180.0) % 360.0 - 180.0, true_el - meas_el


def az_uncertainty(err_deg, el):
    """How a pointing error of err_deg turns into an azimuth error at this height."""
    return err_deg / max(0.05, math.cos(math.radians(el)))
