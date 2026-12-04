"""Core checks: geometry, triangulation, track analysis, detection, RF triggering.

Run:  python -m unittest discover -s tests -v
"""
import math
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ufodap import config, geo  # noqa: E402
from ufodap.detect import SkyDetector  # noqa: E402
from ufodap.onvif import OnvifPTZ  # noqa: E402
from ufodap.rf import RFScanner  # noqa: E402
from ufodap.sensors import moon_azel, sun_azel  # noqa: E402
from ufodap.track import MultiTracker  # noqa: E402

CFG = config.deep_merge(config.DEFAULT, {})


class Geometry(unittest.TestCase):
    def test_pixel_azel_roundtrip(self):
        for az0, el0, hfov in [(0, 10, 58), (123.4, 45, 12), (359, 80, 2.5)]:
            for px, py in [(640, 360), (10, 20), (1200, 700)]:
                az, el = geo.pixel_to_azel(px, py, 1280, 720, az0, el0, hfov)
                back = geo.azel_to_pixel(az, el, 1280, 720, az0, el0, hfov)
                self.assertAlmostEqual(back[0], px, places=6)
                self.assertAlmostEqual(back[1], py, places=6)

    def test_center_pixel_is_pointing(self):
        az, el = geo.pixel_to_azel(640, 360, 1280, 720, 211.0, 33.0, 40)
        self.assertAlmostEqual(az, 211.0, places=6)
        self.assertAlmostEqual(el, 33.0, places=6)

    def test_triangulation_recovers_point(self):
        a, b = np.array([0.0, 0, 0]), np.array([3600.0, 900, 12])
        target = np.array([2100.0, 3400, 1650])
        r = geo.triangulate(a, geo.dir_from_azel(*geo.azel_range(a, target)[:2]),
                            b, geo.dir_from_azel(*geo.azel_range(b, target)[:2]))
        self.assertLess(np.linalg.norm(r["point"] - target), 0.01)
        self.assertLess(r["miss_m"], 0.01)

    def test_triangulation_rejects_diverging_rays(self):
        self.assertIsNone(geo.triangulate([0, 0, 0], [0, 1, 0], [1000, 0, 0], [0, -1, 0]))

    def test_sharp_turn_found(self):
        hist = [(i * 0.04, 30 + i * 0.02, 20.0) for i in range(100)]
        t0 = hist[-1][0]
        hist += [(t0 + i * 0.04, hist[-1][1], 20 + i * 0.02) for i in range(1, 100)]  # 90 deg turn
        turns = geo.find_sharp_turns(hist, 50, 0.4)
        self.assertTrue(turns)
        self.assertAlmostEqual(turns[0][3], 90, delta=15)

    def test_straight_track_has_no_turns(self):
        hist = [(i * 0.04, 30 + i * 0.02, 20 + i * 0.01) for i in range(200)]
        self.assertEqual(geo.find_sharp_turns(hist, 50, 0.4), [])

    def test_sun_moon_sane(self):
        # 2024-06-20 19:00 UTC at Greenwich, ~80 min before sunset: low in the west-north-west
        # (published almanac values: elevation ~9.7 deg, azimuth ~296 deg).
        az, el = sun_azel(1718910000, 51.48, 0.0)
        self.assertAlmostEqual(el, 9.7, delta=1.0)
        self.assertAlmostEqual(az, 296.0, delta=1.5)
        maz, mel, ill = moon_azel(1718910000, 51.48, 0.0)
        self.assertTrue(0 <= ill <= 1)


class OnvifMapping(unittest.TestCase):
    def test_raw_degree_roundtrip(self):
        ptz = OnvifPTZ.__new__(OnvifPTZ)  # mapping only; no network thread
        ptz.p = CFG["cameras"][0]["ptz"]
        ptz.max_zoom = ptz.p["max_zoom"]
        az, el, z = ptz.raw_to_deg(0.891, -0.471, 0.04)
        self.assertAlmostEqual(az, 19.6, delta=0.05)   # matches the camera's own OSD
        self.assertAlmostEqual(el, 62.2, delta=0.05)
        self.assertAlmostEqual(z, 1.0, delta=0.01)
        x, y, zz = ptz.deg_to_raw(az, el, z)
        self.assertAlmostEqual(x, 0.891, places=4)
        self.assertAlmostEqual(y, -0.471, places=4)


class Detection(unittest.TestCase):
    def test_moving_dot_is_confirmed_static_star_is_not(self):
        rng = np.random.default_rng(1)
        det, mt = SkyDetector(CFG, 640, 360), MultiTracker(CFG)
        confirmed = set()
        for k in range(60):
            img = np.full((360, 640, 3), 20, np.uint8)
            img = np.clip(img + rng.normal(0, 3, img.shape), 0, 255).astype(np.uint8)
            img[100:102, 500:502] = 200                      # static star
            x = 100 + k * 3
            img[200:203, x:x + 3] = 180                      # moving object
            tracks = mt.update(det.detect_motion(SkyDetector.preprocess(img)), k * 0.04)
            confirmed |= {(round(t.x / 50), round(t.y / 50)) for t in tracks if t.confirmed}
        ys = {c[1] for c in confirmed}
        self.assertIn(4, ys)          # moving object row ~200
        self.assertNotIn(2, ys)       # static star row ~100 never confirmed


class RF(unittest.TestCase):
    def test_new_carrier_triggers_recurring_does_not(self):
        cfg = config.deep_merge(CFG, {"rf": {"bins": 200}})
        rf = RFScanner(cfg)
        quiet = np.full(200, -100.0)
        for k in range(60):
            row = quiet + np.random.normal(0, 1, 200)
            if k % 2 == 0:
                row[50] = -65          # recurring burst (like airband)
            rf._ingest(row)
        self.assertIsNone(rf.active_trigger)
        for _ in range(2):
            row = quiet + np.random.normal(0, 1, 200)
            row[150] = -55             # brand-new carrier
            rf._ingest(row)
        self.assertIsNotNone(rf.active_trigger)
        self.assertAlmostEqual(rf.active_trigger["f_mhz"], float(rf.freqs[150]), places=1)


if __name__ == "__main__":
    unittest.main()
