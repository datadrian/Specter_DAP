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


class NightView:
    def __init__(self, black_sigma=2.5, gamma=0.65, smooth=True):
        self.black_sigma = black_sigma        # black point, in noise deviations above the local sky
        self.gamma = gamma
        self.smooth = smooth
        self.noise = None
        self.white = None
        self.lut = None
        self.n = 0

    def _update(self, d):
        """Re-measure the noise and the brightest stars every few frames and rebuild the lookup table."""
        s = d[::6, ::6].astype(np.float32)
        # d is the noise about the sky with everything below it clipped to 0, so half of it is 0: its 75th
        # percentile is 0.674 deviations of the noise
        noise = float(np.percentile(s, 75)) / 0.674 + 0.6
        white = float(np.percentile(s, 99.97))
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
        if self.smooth:
            g = cv2.GaussianBlur(g, (3, 3), 0)            # takes the edge off single-pixel grain; stars are wider
        h, w = g.shape
        k = max(1, w // 160)
        small = cv2.resize(g, (w // k, h // k), interpolation=cv2.INTER_AREA)
        # local sky level: a median ignores the stars themselves, then a blur smooths it out
        sky = cv2.blur(cv2.medianBlur(small, 5), (9, 9))
        sky = cv2.resize(sky, (w, h), interpolation=cv2.INTER_LINEAR)
        d = cv2.subtract(g, sky)                           # saturates at 0: everything darker than the sky is black
        if self.lut is None or self.n % 10 == 0:
            self._update(d)
        self.n += 1
        return cv2.cvtColor(cv2.LUT(d, self.lut), cv2.COLOR_GRAY2BGR)
