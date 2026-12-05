"""The operator's picture when it is not the plain 1280x720 one: night view and/or full resolution.

Runs in its own thread, and only while a page is watching, so detection never waits for it. It takes the
camera's full frame, hides the camera's burned-in text, optionally applies the night view, lays the overlay on
top, and encodes the JPEG. Recordings and the event clips keep using the normal picture.
"""
import threading
import time

import cv2
import numpy as np

from . import osdclean
from .nightview import NightView


class ViewRenderer(threading.Thread):
    HQ_MAX_W = 3840          # full resolution, up to 4K
    STD_W = 1280
    IDLE_S = 3.0             # stop rendering a variant nobody has asked for in this long

    def __init__(self, dau, quality=85):
        super().__init__(daemon=True, name=f"view-{dau.id}")
        self.dau = dau
        self.q = quality
        self.cond = threading.Condition()
        self.frame = None            # (seq, full or proc frame, overlay, mask)
        self.frame_seq = 0
        self.wanted = {}             # (night, hq, clean) -> last time a page asked for it
        self.out = {}                # (night, hq, clean) -> (seq, jpeg)
        self.out_cond = threading.Condition()
        self.night = {}              # one NightView per variant: each keeps its own running levels
        self.ms = 0.0
        self.running = True

    # -------------------------------------------------------------- DAU side
    def active(self):
        now = time.time()
        return any(now - t < self.IDLE_S for t in self.wanted.values())

    def submit(self, picture, overlay, mask):
        """Called by the DAU for each processed frame while active(): the picture, and the overlay drawn at
        processing size on black with the mask of where it drew."""
        with self.cond:
            self.frame_seq += 1
            self.frame = (self.frame_seq, picture, overlay, mask)
            self.cond.notify()

    # -------------------------------------------------------------- page side
    def wait(self, night, hq, after, timeout=2.0, clean=False):
        key = (bool(night), bool(hq), bool(clean))
        self.wanted[key] = time.time()
        with self.out_cond:
            self.out_cond.wait_for(lambda: self.out.get(key, (0, None))[0] > after, timeout)
            return self.out.get(key, (0, None))

    # -------------------------------------------------------------- render
    def run(self):
        last = 0
        while self.running:
            with self.cond:
                self.cond.wait_for(lambda: self.frame_seq > last or not self.running, 1.0)
                if self.frame is None or self.frame_seq == last:
                    continue
                seq, picture, overlay, mask = self.frame
                last = seq
            now = time.time()
            keys = [k for k, t in list(self.wanted.items()) if now - t < self.IDLE_S]
            t0 = time.perf_counter()
            for key in keys:
                jpg = self.render(picture, overlay, mask, *key)
                with self.out_cond:
                    self.out[key] = (seq, jpg)
                    self.out_cond.notify_all()
            if keys:
                self.ms = 0.9 * self.ms + 0.1 * (time.perf_counter() - t0) * 1000

    def render(self, picture, overlay, mask, night, hq, clean=False):
        h0, w0 = picture.shape[:2]
        w = min(w0, self.HQ_MAX_W) if hq else min(w0, self.STD_W)
        h = round(h0 * w / w0)
        img = picture if w == w0 else cv2.resize(picture, (w, h), interpolation=cv2.INTER_AREA)
        if img is picture:
            img = picture.copy()                                  # never paint on the frame the DAU handed over
        hide = self.dau.cam.get("hide_text")
        if hide:
            img = osdclean.clean(img, hide, inplace=True)
        if night:
            nv = self.night.get((night, hq, clean))
            if nv is None:
                # levels and hot pixels measured by the star check, if it has been run
                p = self.dau.cam.get("night_view") or {}
                nv = NightView(black_sigma=float(p.get("black_sigma_hq" if w > self.STD_W else "black_sigma_std", 2.5)),
                               hot=p.get("hot_pixels"))
                self.night[(night, hq, clean)] = nv
            img = nv.apply(img)
        if clean:                                                 # the sky and nothing else
            ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.q])
            return jpg.tobytes() if ok else None
        # the overlay's dark top and bottom bars, then the overlay itself, scaled up from processing size
        bh = round(30 * h / overlay.shape[0])
        for y0, y1 in ((0, bh), (h - bh, h)):
            img[y0:y1] = (img[y0:y1] * 0.45).astype(np.uint8)
        if (w, h) != (overlay.shape[1], overlay.shape[0]):
            overlay = cv2.resize(overlay, (w, h), interpolation=cv2.INTER_LINEAR)
            mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_LINEAR)
        cv2.copyTo(overlay, mask, img)
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.q])
        return jpg.tobytes() if ok else None
