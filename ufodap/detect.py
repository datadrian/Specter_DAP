"""Sky object detection.

Two detectors share the same blob extraction:
* motion: difference against a running background, used while the head is still.
  Static stars, buildings and trees are absorbed into the background.
* local contrast: difference against a median-filtered neighbourhood inside a
  region of interest, used to hold a lock while the head is moving.
Thresholds adapt to the measured noise so the same settings work day and night.
"""
from dataclasses import dataclass

import cv2
import numpy as np


@dataclass
class Det:
    cx: float
    cy: float
    x: int
    y: int
    w: int
    h: int
    area: int
    contrast: float
    polarity: int  # +1 brighter than sky, -1 darker


class SkyDetector:
    def __init__(self, cfg, width, height):
        self.c = cfg["detect"]
        self.w, self.h = width, height
        self.mask = np.full((height, width), 255, np.uint8)
        for x0, y0, x1, y1 in self.c.get("mask_rects", []):
            self.mask[int(y0 * height):int(y1 * height), int(x0 * width):int(x1 * width)] = 0
        self.bg = None
        self.frames = 0
        self.last_sigma = 0.0
        self.last_threshold = 0.0
        self.global_change = False
        self.kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        self.diff_vis = None

    def reset(self):
        self.bg = None
        self.frames = 0

    @staticmethod
    def preprocess(frame):
        g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return cv2.GaussianBlur(g, (3, 3), 0).astype(np.float32)

    def detect_motion(self, gray):
        if self.bg is None or self.bg.shape != gray.shape:
            self.bg = gray.copy()
            self.frames = 0
            return []
        d = gray - self.bg
        cv2.accumulateWeighted(gray, self.bg, self.c["bg_alpha"])
        self.frames += 1
        if self.frames < self.c["warmup_frames"]:
            return []
        samp = d[::8, ::8].ravel()
        med = float(np.median(samp))
        d -= med  # remove global exposure drift
        sigma = float(np.median(np.abs(samp - med))) * 1.4826 + 0.3
        thr = max(self.c["k_sigma"] * sigma, self.c["min_threshold"])
        self.last_sigma, self.last_threshold = sigma, thr
        ad = np.abs(d)
        self.diff_vis = ad
        dets = self._blobs(ad, d, thr, 0, 0, self.mask)
        self.global_change = len(dets) > self.c["max_blobs"]
        if self.global_change:
            self.reset()  # lighting jump or cloud bank: relearn
            return []
        return dets

    def detect_local(self, gray, cx, cy, radius, obj_size=8):
        x0, y0 = int(max(0, cx - radius)), int(max(0, cy - radius))
        x1, y1 = int(min(self.w, cx + radius)), int(min(self.h, cy + radius))
        if x1 - x0 < 8 or y1 - y0 < 8:
            return []
        roi = gray[y0:y1, x0:x1]
        k = int(max(9, min(61, obj_size * 3))) | 1
        bg = cv2.medianBlur(np.clip(roi, 0, 255).astype(np.uint8), k).astype(np.float32)
        d = roi - bg
        sigma = float(np.median(np.abs(d))) * 1.4826 + 0.3
        thr = max(self.c["local_k_sigma"] * sigma, self.c["local_min_threshold"])
        return self._blobs(np.abs(d), d, thr, x0, y0, self.mask[y0:y1, x0:x1])

    def _blobs(self, ad, signed, thr, ox, oy, mask):
        bw = ((ad > thr).astype(np.uint8) * 255) & mask
        bw = cv2.dilate(bw, self.kernel)
        n, labels, stats, cents = cv2.connectedComponentsWithStats(bw, connectivity=8)
        out = []
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            if area < self.c["min_area"] or area > self.c["max_area"]:
                continue
            patch = ad[y:y + h, x:x + w]
            peak = float(patch.max())
            sp = signed[y:y + h, x:x + w]
            pol = 1 if float(sp.max()) >= -float(sp.min()) else -1
            # Intensity-weighted centroid for sub-pixel accuracy.
            wsum = float(patch.sum()) or 1.0
            yy, xx = np.mgrid[y:y + h, x:x + w]
            cx = float((xx * patch).sum() / wsum)
            cy = float((yy * patch).sum() / wsum)
            out.append(Det(cx + ox, cy + oy, int(x + ox), int(y + oy), int(w), int(h), int(area), peak / thr, pol))
        out.sort(key=lambda d: -d.contrast * d.area)
        return out[: self.c["max_blobs"] + 1]
