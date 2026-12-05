"""Night view: a display-only rendering of the sky that makes the background black and stars distinct.

High-gain night video is a grey, grainy sky with faint stars in it. For the operator's screen only (never for
detection or recordings):
* the sky's own level is measured locally (a heavily smoothed copy), so a brighter band near the horizon or
  vignetting in the corners goes black too, not just the middle of the picture;
* the black point sits a little above the grain, so the noise floor disappears while anything standing out of
  it remains;
* what is left is stretched with a gamma curve so faint stars become clearly visible;
* the picture is shown in monochrome: at this gain the colour is almost entirely noise.
Everything is 8-bit OpenCV work plus a lookup table, so a 4K frame takes a few milliseconds.
"""
import cv2
import numpy as np


def residual(gray, smooth=True):
    """The picture minus its local sky level: (residual, the picture as used, the sky level), all 8-bit."""
    g = cv2.GaussianBlur(gray, (3, 3), 0) if smooth else gray   # takes the edge off single-pixel grain
    h, w = g.shape
    k = max(1, w // 160)
    small = cv2.resize(g, (w // k, h // k), interpolation=cv2.INTER_AREA)
    # local sky level: a median ignores the stars themselves, then a blur smooths it out
    sky = cv2.blur(cv2.medianBlur(small, 5), (9, 9))
    sky = cv2.resize(sky, (w, h), interpolation=cv2.INTER_LINEAR)
    return cv2.subtract(g, sky), g, sky                         # saturates at 0: darker than the sky is black


def measure_noise(g, sky):
    """Grain, in grey levels: the robust spread of the picture about its sky level. Measured on the signed
    difference, since the clipped residual is mostly 0 when the grain is only a level or two."""
    s = (g[::4, ::4].astype(np.float32) - sky[::4, ::4].astype(np.float32)).ravel()
    # A median of whole grey levels jumps in steps of a whole level; the spread of the middle 98% does not.
    # (The middle 98% of a normal spread has 0.919 of its full standard deviation; stars are in the 2% cut.)
    lo, hi = np.percentile(s, (1, 99))
    core = s[(s >= lo) & (s <= hi)]
    return float(core.std()) / 0.919 + 0.2


class NightView:
    # Wider pictures are worked at this width and scaled back up. The camera's grain is blotchy (its noise
    # reduction and the video compression smear it), so at 4K most single-pixel dots are grain: the star check
    # found ~2,000 grain dots a frame at 4K against ~100 at 1920, with the same stars showing.
    WORK_W = 1920
    def __init__(self, black_sigma=2.5, gamma=0.65, smooth=True, hot=None):
        self.black_sigma = black_sigma        # black point, in noise deviations above the local sky
        self.gamma = gamma
        self.smooth = smooth
        self.hot = hot or []                  # hot pixels found by the star check, as fractions of width/height
        self.hot_mask = None
        self.noise = None
        self.white = None
        self.lut = None
        self.n = 0

    def _update(self, d, noise):
        """Re-measure the brightest stars every few frames and rebuild the lookup table."""
        white = float(np.percentile(d[::6, ::6], 99.97))
        if self.noise is None:
            self.noise, self.white = noise, white
        else:
            # The black point follows rising grain at once (the camera gaining up while it moves or zooms),
            # so the extra noise stays black.
            a = 0.6 if noise > self.noise else 0.2
            self.noise = (1 - a) * self.noise + a * noise
            # The white point falls only slowly: while the camera slews the stars smear and dim, and
            # chasing that would stretch the picture until the grain itself looked like stars.
            a = 0.3 if white > self.white else 0.03
            self.white = (1 - a) * self.white + a * white
        lo = self.black_sigma * self.noise
        # Never stretch so far that a few deviations of grain reach full white.
        hi = max(lo + 12.0, lo + 6.0 * self.noise, self.white)
        x = np.arange(256, dtype=np.float32)
        t = np.clip((x - lo) / (hi - lo), 0, 1)
        self.lut = (t ** self.gamma * 255).astype(np.uint8)

    def apply(self, bgr):
        g = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        full = g.shape
        if g.shape[1] > self.WORK_W:
            g = cv2.resize(g, (self.WORK_W, round(g.shape[0] * self.WORK_W / g.shape[1])), interpolation=cv2.INTER_AREA)
        h, w = g.shape
        d, g, sky = residual(g, self.smooth)
        if self.hot:
            if self.hot_mask is None or self.hot_mask.shape != d.shape:
                m = np.zeros_like(d)
                for fx, fy in self.hot:
                    m[min(h - 1, int(fy * h)), min(w - 1, int(fx * w))] = 255
                self.hot_mask = cv2.dilate(m, np.ones((3, 3), np.uint8))
            d = cv2.subtract(d, self.hot_mask)             # a pixel stuck bright on the sensor is not a star
        if self.lut is None or self.n % 10 == 0:
            self._update(d, measure_noise(g, sky))
        self.n += 1
        out = cv2.LUT(d, self.lut)
        if out.shape != full:
            out = cv2.resize(out, (full[1], full[0]), interpolation=cv2.INTER_LINEAR)
        return cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)
