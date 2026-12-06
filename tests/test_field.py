"""Checks for the field-readiness code: sky catalogue, ADS-B parsing, calibration fit, alerts, reports.

Run:  python -m unittest discover -s tests -v
"""
import calendar
import json
import math
import os
import sys
import tempfile
import time
import unittest

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ufodap import astro, config, geo, notify, report  # noqa: E402
from ufodap.adsb import SBSFeed  # noqa: E402
from ufodap.calibrate import Calibrator  # noqa: E402
from ufodap.recorder import _redact  # noqa: E402
from ufodap.sim import SimCameraSource, SimPTZ, SimWorld  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import followsim  # noqa: E402

CFG = config.deep_merge(config.DEFAULT, {})
utc = lambda *a: calendar.timegm(a + (0,) * (9 - len(a)))


class Sky(unittest.TestCase):
    def test_great_conjunction_2020(self):
        """Jupiter and Saturn were 0.1 degrees apart on 21 Dec 2020."""
        t = utc(2020, 12, 21, 18, 20, 0)
        ra1, dec1, _ = astro.planet_radec("Jupiter", t)
        ra2, dec2, _ = astro.planet_radec("Saturn", t)
        self.assertLess(astro.ang_sep(ra1, dec1, ra2, dec2), 0.2)

    def test_total_eclipse_2024(self):
        """At totality in Dallas the Moon must sit on the Sun (tests parallax)."""
        t = utc(2024, 4, 8, 18, 42, 0)
        lat, lon = 32.78, -96.80
        maz, mel, _ = astro.moon_azel(t, lat, lon, 130)
        ra, dec = astro.sun_radec(t)[:2]
        saz, sel = astro.radec_to_azel(ra, dec, t, lat, lon)
        self.assertLess(astro.ang_sep(maz, mel, saz, sel), 0.4)

    def test_bright_objects_named_and_sorted(self):
        objs = astro.bright_objects(utc(2026, 1, 15, 6, 0, 0), 36.2, -115.4, min_el=5)
        names = [o["name"] for o in objs]
        self.assertIn("SIRIUS", names)  # winter night in Nevada
        mags = [o["mag"] for o in objs]
        self.assertEqual(mags, sorted(mags))
        self.assertTrue(all(o["el"] >= 5 for o in objs))

    def test_match_bright_finds_the_star_pointed_at(self):
        t = utc(2026, 1, 15, 6, 0, 0)
        sirius = next(o for o in astro.bright_objects(t, 36.2, -115.4) if o["name"] == "SIRIUS")
        hit = astro.match_bright(sirius["az"] + 0.1, sirius["el"] - 0.1, t, 36.2, -115.4)
        self.assertIsNotNone(hit)
        self.assertIsNone(astro.match_bright((sirius["az"] + 9) % 360, sirius["el"], t, 36.2, -115.4, max_deg=0.5))


class Adsb(unittest.TestCase):
    def test_sbs_lines_build_an_aircraft(self):
        f = SBSFeed("127.0.0.1", 1)
        f.parse("MSG,1,1,1,A1B2C3,1,2026/01/01,00:00:00.000,2026/01/01,00:00:00.000,UAL123  ,,,,,,,,,,,0")
        f.parse("MSG,3,1,1,A1B2C3,1,2026/01/01,00:00:00.000,2026/01/01,00:00:00.000,,35000,,,36.1234,-115.5678,,,0,0,0,0")
        f.parse("MSG,4,1,1,A1B2C3,1,2026/01/01,00:00:00.000,2026/01/01,00:00:00.000,,,450,270,,,-64,,,,,0")
        f.parse("garbage line")
        r = f.reports()
        self.assertEqual(len(r), 1)
        a = r[0]
        self.assertEqual((a["hex"], a["flight"], a["alt_baro"], a["gs"], a["track"]), ("A1B2C3", "UAL123", 35000, 450, 270))
        self.assertAlmostEqual(a["lat"], 36.1234)

    def test_aircraft_without_position_is_not_reported(self):
        f = SBSFeed("127.0.0.1", 1)
        f.parse("MSG,1,1,1,ABCDEF,1,2026/01/01,00:00:00.000,2026/01/01,00:00:00.000,TEST1   ,,,,,,,,,,,0")
        self.assertEqual(f.reports(), [])


class Optics(unittest.TestCase):
    def test_zoom_table_is_used_when_calibrated(self):
        p = {"hfov_wide_deg": 60.0, "zoom_table": [[1.0, 60.0], [4.0, 16.0], [16.0, 4.2]]}
        self.assertAlmostEqual(geo.hfov_from_cfg(p, 4.0), 16.0, places=6)
        self.assertTrue(16.0 > geo.hfov_from_cfg(p, 8.0) > 4.2)
        self.assertAlmostEqual(geo.hfov_from_cfg({"hfov_wide_deg": 60.0}, 1.0), 60.0, places=6)


class Calibration(unittest.TestCase):
    """The picture-fit must recover a known field of view from two simulated frames."""

    @classmethod
    def setUpClass(cls):
        cfg = config.deep_merge(config.DEFAULT, {"sim": {"aircraft": 0}})
        world = SimWorld(cfg, {"A": np.zeros(3), "B": np.array([1000.0, 0, 0])})
        world.objects = []
        cls.src = SimCameraSource(world, np.zeros(3), SimPTZ(cfg["cameras"][0]), 1280, 720, 15, "t")
        cls.cal = Calibrator.__new__(Calibrator)

    def frame(self, az, el, hfov):
        acc = None
        for _ in range(4):
            g = cv2.cvtColor(self.src.render(time.time(), {"az": az, "el": el, "hfov": hfov, "zoom": 1, "moving": False}),
                             cv2.COLOR_BGR2GRAY)
            g = cv2.resize(g, (640, 360), interpolation=cv2.INTER_AREA).astype(np.float32)
            acc = g if acc is None else acc + g
        return acc / 4

    def fit(self, az, el, d_az, d_el, true_hfov, guess, sign=1):
        a, b = self.frame(az, el, true_hfov), self.frame(az + d_az, el + d_el, true_hfov)
        return self.cal._fit(a, b, lambda A, B, x: self.cal._score(A, B, (az, el), (az + sign * d_az, el + sign * d_el), x),
                             guess * 0.5, guess * 1.9)

    def test_recovers_wide_fov_from_a_wrong_guess(self):
        hf, q = self.fit(40, 35, 7.0, 0, 58.0, guess=46.0)
        self.assertAlmostEqual(hf, 58.0, delta=0.6)
        self.assertGreater(q, Calibrator.QUALITY)

    def test_recovers_zoomed_fov(self):
        hf, q = self.fit(40, 35, 3.5, 0, 29.0, guess=24.0)
        self.assertAlmostEqual(hf, 29.0, delta=0.4)
        self.assertGreater(q, Calibrator.QUALITY)

    def test_wrong_pan_direction_scores_worse(self):
        _, q_ok = self.fit(40, 35, 7.0, 0, 58.0, guess=58.0)
        _, q_rev = self.fit(40, 35, 7.0, 0, 58.0, guess=58.0, sign=-1)
        self.assertGreater(q_ok, q_rev + 3)


def modulate(messages, n_samples=120000, amp=40.0, noise=4.0, seed=3):
    """Turn Mode S messages into the raw I/Q bytes a dongle would deliver (2 MS/s), at random offsets."""
    rng = np.random.default_rng(seed)
    mag = np.zeros(n_samples, np.float32)
    slots = np.linspace(2000, n_samples - 2000, len(messages) + 1)[:-1].astype(int)
    for at, msg in zip(slots, messages):
        at += int(rng.integers(0, 900))
        mag[[at, at + 2, at + 7, at + 9]] = 1.0                      # preamble
        bits = np.unpackbits(np.frombuffer(msg, np.uint8))
        mag[at + 16 + 2 * np.arange(112) + (1 - bits)] = 1.0         # 1 = pulse first, 0 = pulse second
    ph = rng.uniform(0, 2 * np.pi)
    i = amp * mag * np.cos(ph) + rng.normal(0, noise, n_samples)
    q = amp * mag * np.sin(ph) + rng.normal(0, noise, n_samples)
    raw = np.empty(2 * n_samples, np.uint8)
    raw[0::2] = np.clip(i + 127.5, 0, 255)
    raw[1::2] = np.clip(q + 127.5, 0, 255)
    return raw.tobytes()


class BuiltInAdsb(unittest.TestCase):
    """Reference messages are the worked examples from "The 1090 MHz Riddle" (J. Sun)."""
    CALL = bytes.fromhex("8D4840D6202CC371C32CE0576098")
    EVEN = bytes.fromhex("8D40621D58C382D690C8AC2863A7")
    ODD = bytes.fromhex("8D40621D58C386435CC412692AD6")
    VEL = bytes.fromhex("8D485020994409940838175B284F")

    def test_checksum_accepts_real_messages_and_rejects_damage(self):
        from ufodap import modes
        for m in (self.CALL, self.EVEN, self.ODD, self.VEL):
            self.assertEqual(modes.syndrome(m), 0)
        bad = bytearray(self.CALL)
        bad[6] ^= 0x10
        self.assertNotEqual(modes.syndrome(bad), 0)
        self.assertEqual(modes.FIX[modes.syndrome(bad)], 6 * 8 + 3)   # and it knows which bit

    def test_fields_match_the_published_values(self):
        from ufodap import modes
        d = modes.ModeSDecoder()
        d._update(self.CALL, 100.0)
        d._update(self.EVEN, 100.0)
        d._update(self.ODD, 101.0)
        d._update(self.VEL, 101.0)
        self.assertEqual(d.ac["4840D6"]["flight"], "KLM1023")
        a = d.ac["40621D"]
        self.assertEqual(a["alt_baro"], 38000)
        self.assertAlmostEqual(a["lat"], 52.26578, places=4)
        self.assertAlmostEqual(a["lon"], 3.93891, places=4)
        v = d.ac["485020"]
        self.assertAlmostEqual(v["gs"], 159.2, delta=0.05)
        self.assertAlmostEqual(v["track"], 182.9, delta=0.05)
        self.assertEqual(v["baro_rate"], -832)

    def test_position_follows_from_single_messages_after_the_first_fix(self):
        from ufodap import modes
        d = modes.ModeSDecoder()
        d._update(self.EVEN, 100.0)
        self.assertNotIn("lat", d.ac["40621D"])                       # one message alone cannot place it
        d._update(self.ODD, 101.0)
        d._update(self.EVEN, 102.0)                                   # placed relative to the last fix
        self.assertAlmostEqual(d.ac["40621D"]["lat"], 52.2572, places=3)
        self.assertAlmostEqual(d.ac["40621D"]["lon"], 3.9194, places=3)

    def test_decodes_from_radio_samples(self):
        from ufodap import modes
        d = modes.ModeSDecoder()
        raw = modulate([self.CALL, self.EVEN, self.ODD, self.VEL, self.EVEN, self.CALL])
        got = []
        for k in range(0, len(raw), 50000):                           # blocks cut messages; none may be lost
            got += d.feed(raw[k:k + 50000], now=500.0)
        self.assertEqual(sorted(got), sorted([self.CALL, self.EVEN, self.ODD, self.VEL, self.EVEN, self.CALL]))
        rep = d.reports(now=501.0)
        self.assertEqual([a["hex"] for a in rep], ["40621D"])         # the only one with a position
        self.assertEqual(rep[0]["alt_baro"], 38000)

    def test_repairs_one_flipped_bit_only_for_known_aircraft(self):
        from ufodap import modes
        hit = bytearray(self.EVEN)
        hit[9] ^= 0x04
        d = modes.ModeSDecoder()
        self.assertEqual(d.feed(modulate([bytes(hit)]), now=1.0), [])           # never heard before: not trusted
        self.assertEqual(d.feed(modulate([self.ODD, bytes(hit)]), now=2.0), [self.ODD, self.EVEN])
        self.assertEqual(d.fixed, 1)

    def test_noise_alone_produces_no_aircraft(self):
        from ufodap import modes
        d = modes.ModeSDecoder()
        rng = np.random.default_rng(9)
        for _ in range(8):                                             # half a second of pure noise
            d.feed(np.clip(rng.normal(127.5, 12, 262144), 0, 255).astype(np.uint8).tobytes(), now=1.0)
        self.assertEqual(d.msgs, 0)
        self.assertEqual(d.reports(now=1.0), [])


class CameraClock(unittest.TestCase):
    def test_login_is_stamped_with_the_cameras_clock(self):
        import datetime
        from ufodap.onvif import OnvifClient
        c = OnvifClient("192.0.2.1", 80, "u", "p")
        c.camera_time = lambda: datetime.datetime(2000, 1, 19, 0, 54, 46, tzinfo=datetime.timezone.utc)
        self.assertIn("<Created", c._security())
        self.assertIn(">2000-01-19T00:5", c._security())
        c = OnvifClient("192.0.2.1", 80, "u", "p")
        c.camera_time = lambda: None                                   # camera silent: fall back to our clock
        self.assertIn(">%d-" % datetime.datetime.now(datetime.timezone.utc).year, c._security())


class StarAlignment(unittest.TestCase):
    LAT, LON, T = 36.2, -115.4, 1796371200.0          # a December night in Nevada

    def sightings(self, d_az, d_el, lean=0.0, lean_az=0.0, clutter=30, seed=1):
        """What a camera with a north error d_az and level error d_el would report, plus junk."""
        from ufodap import starfix
        rng = np.random.default_rng(seed)
        out = []
        for _, az, el in starfix.catalogue(self.T, self.LAT, self.LON, min_el=12):
            el_read = el - d_el - lean * np.cos(np.radians(az - lean_az))
            out.append(((az - d_az) % 360, el_read + rng.normal(0, 0.03), 500.0, self.T + rng.uniform(-30, 30)))
        for _ in range(clutter):                        # faint stars, aircraft, lamps
            out.append((rng.uniform(0, 360), rng.uniform(10, 75), 80.0, self.T))
        return out

    def test_recovers_an_unknown_north_and_level_error(self):
        from ufodap import starfix
        for d_az, d_el in ((137.4, -2.1), (-171.0, 1.3), (0.2, 0.0)):
            r = starfix.solve(self.sightings(d_az, d_el), self.LAT, self.LON)
            self.assertTrue(r["ok"], r)
            self.assertAlmostEqual(r["d_az"], d_az, delta=0.15)
            self.assertAlmostEqual(r["d_el"], d_el, delta=0.1)
            self.assertGreaterEqual(r["n"], 8)

    def test_reports_a_leaning_mount(self):
        from ufodap import starfix
        r = starfix.solve(self.sightings(20.0, 0.0, lean=0.35, lean_az=60.0, clutter=10), self.LAT, self.LON)
        self.assertTrue(r["ok"], r)
        self.assertAlmostEqual(r["level_deg"], 0.35, delta=0.12)
        self.assertLess(abs((r["level_toward"] - 240 + 180) % 360 - 180), 25)

    def test_refuses_a_sky_that_does_not_match(self):
        from ufodap import starfix
        junk = [s for s in self.sightings(0, 0, clutter=60) if s[2] < 100]
        self.assertFalse(starfix.solve(junk, self.LAT, self.LON)["ok"])
        self.assertFalse(starfix.solve(self.sightings(40.0, 0.0), -self.LAT, self.LON + 90)["ok"])   # wrong place
        self.assertFalse(starfix.solve(junk[:3], self.LAT, self.LON)["ok"])

    def test_finds_stars_in_a_picture(self):
        from ufodap import starfix
        rng = np.random.default_rng(4)
        img = rng.normal(22, 3, (1080, 1920)).astype(np.float32)
        img += np.linspace(0, 25, 1920)[None, :]                       # sky glow gradient
        spots = [(300.3, 200.6, 200), (1500.0, 900.5, 120), (960.5, 540.5, 60)]
        yy, xx = np.mgrid[0:1080, 0:1920]
        for x, y, amp in spots:
            img += amp * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.3 ** 2))
        img[600:700, 100:260] += 150                                   # the Moon / a lit cloud: not a star
        got = starfix.detect_stars(img)
        self.assertEqual(len(got), 3)
        for (x, y, _), (gx, gy, _) in zip(spots, got):
            self.assertAlmostEqual(gx, x, delta=0.3)
            self.assertAlmostEqual(gy, y, delta=0.3)


class SunAlignment(unittest.TestCase):
    def test_sun_height_at_the_solstice(self):
        """At 40 N on the June solstice the Sun peaks at 90 - 40 + 23.44 deg."""
        from ufodap import sunfix
        t0 = utc(2024, 6, 20, 12, 0, 0)
        top = max(sunfix.sun_position(t0 + 60 * k, 40.0, -97.0)[1] for k in range(24 * 60))
        self.assertAlmostEqual(top, 73.44, delta=0.1)

    def test_finds_the_centre_of_the_sun_despite_glare(self):
        from ufodap import sunfix
        rng = np.random.default_rng(5)
        img = np.clip(rng.normal(150, 4, (720, 1280)), 0, 255).astype(np.float32)
        yy, xx = np.mgrid[0:720, 0:1280]
        x0, y0, r = 812.4, 301.7, 6.0
        img += 90 * np.exp(-((xx - x0) ** 2 + (yy - y0) ** 2) / (2 * (4 * r) ** 2))
        img[(xx - x0) ** 2 + (yy - y0) ** 2 <= r * r] = 255
        img[int(y0) - 1:int(y0) + 2, int(x0):int(x0) + 70] = 255          # flare streak off one side
        s = sunfix.find_sun(np.clip(img, 0, 255))
        self.assertIsNotNone(s)
        self.assertAlmostEqual(s["x"], x0, delta=1.5)
        self.assertAlmostEqual(s["y"], y0, delta=1.5)
        self.assertFalse(s["partial"])

    def test_finds_the_sun_in_a_real_dahua_picture(self):
        """The 5A825 at wide angle, 4 Dec 2026: the disc, six spikes, a ring, and a saturated lens ghost
        merged into the disc from above. The Sun's core (where the spikes cross) is at about (659, 380)."""
        from ufodap import sunfix
        g = cv2.imread(os.path.join(os.path.dirname(__file__), "data", "sun_dahua_wide.jpg"), cv2.IMREAD_GRAYSCALE)
        g = g.astype(np.float32)
        g[:32] = g[32]; g[-32:] = g[-33]                   # the UFO DAP overlay bars
        s = sunfix.find_sun(g)
        self.assertIsNotNone(s)
        self.assertAlmostEqual(s["x"], 659, delta=6)
        self.assertAlmostEqual(s["y"], 380, delta=6)

    def test_no_sun_or_a_blown_out_picture_is_refused(self):
        from ufodap import sunfix
        self.assertIsNone(sunfix.find_sun(np.full((360, 640), 180.0)))                 # plain sky
        self.assertIsNone(sunfix.find_sun(np.full((360, 640), 255.0)))                 # all white
        speck = np.full((360, 640), 120.0); speck[100, 200] = 255
        self.assertIsNone(sunfix.find_sun(speck))                                      # a glint
        yy, xx = np.mgrid[0:360, 0:640]
        edge = 120.0 + 120 * np.exp(-((xx + 5.0) ** 2 + (yy - 160.0) ** 2) / (2 * 30.0 ** 2))
        edge[(xx + 5.0) ** 2 + (yy - 160.0) ** 2 < 15 ** 2] = 255                      # Sun half off the edge
        self.assertTrue(sunfix.find_sun(np.clip(edge, 0, 255))["partial"])

    def test_finds_north_from_the_sun_in_the_simulator(self):
        """A head whose north is 47 deg out and tilt 0.8 deg out, looking at the simulated Sun."""
        from unittest import mock
        from ufodap import sunfix
        cfg = config.deep_merge(config.DEFAULT, {"sim": {"aircraft": 0, "mode": "day"},
                                                 "system": {"data_dir": tempfile.mkdtemp()}})
        world = SimWorld(cfg, {"A": np.zeros(3)})
        world.objects = []
        src = SimCameraSource(world, np.zeros(3), SimPTZ(cfg["cameras"][0]), 1280, 720, 15, "t")
        p = cfg["cameras"][0]["ptz"]
        hfov = geo.hfov_from_cfg(p, 1.0)
        ERR_AZ, ERR_EL = 47.0, 0.8

        class Head:
            az, el = 300.0, 20.0
            def goto(self, az, el, zoom=None): self.az, self.el = az % 360, el
            def status(self): return {"az": self.az, "el": self.el, "zoom": 1.0, "moving": False}
            def stop(self): pass

        class Dau:
            simulated, site_id, running, n, id = False, next(iter(cfg["sites"])), True, 0, "cam1"
            @property
            def frame_no(self):
                self.n += 1
                return self.n
            @property
            def last_gray(self):
                pose = {"az": (head.az + ERR_AZ) % 360, "el": head.el + ERR_EL, "hfov": hfov, "zoom": 1, "moving": False}
                g = cv2.cvtColor(src.render(time.time(), pose), cv2.COLOR_BGR2GRAY)
                # a sunlit white roof 10 deg below the Sun's height and 60 deg to its right: must be ignored
                p = geo.dir_to_pixel(geo.dir_from_azel(200.0, 25.0), 1280, 720, pose["az"], pose["el"], hfov)
                if p is not None and 0 < p[0] < 1280 and 0 < p[1] < 720:
                    cv2.circle(g, (int(p[0]), int(p[1])), 45, 255, -1)
                return g

        head = Head()
        cal = Calibrator.__new__(Calibrator)
        cal.d, cal.ptz, cal.p = Dau(), head, p
        cal.m = type("M", (), {"cfg": cfg, "world": world})()
        cal.progress, cal.result, cal.cancel, cal.t0 = [], {}, False, time.time()
        cal.home = (300.0, 20.0, 1.0)
        cal.settle = lambda **k: None
        with mock.patch.object(sunfix, "sun_position", lambda t, lat, lon: (140.0, 35.0)):
            cal.step_sun()
        r = cal.result["sun"]
        self.assertAlmostEqual(r["d_az"], ERR_AZ, delta=0.08)
        self.assertAlmostEqual(r["d_el"], ERR_EL, delta=0.08)
        self.assertEqual((head.az, head.el), (300.0, 20.0))          # looked away from the Sun afterwards
        self.assertTrue(any("ignored" in p["msg"] for p in cal.progress), cal.progress)   # the roof was seen


class CameraText(unittest.TestCase):
    def test_burnt_in_text_is_painted_out_and_nothing_else_changes(self):
        from ufodap import osdclean
        rng = np.random.default_rng(6)
        for w, h in ((1280, 720), (2560, 1440)):
            sky = np.clip(rng.normal(120, 3, (h, w, 3)), 0, 255).astype(np.uint8)
            img = sky.copy()
            cv2.putText(img, "PTZ initializing...", (int(0.76 * w), int(0.87 * h)), cv2.FONT_HERSHEY_SIMPLEX,
                        w / 1000, (255, 255, 255), max(1, w // 600), cv2.LINE_AA)
            cv2.circle(img, (w // 3, h // 3), 4, (255, 255, 255), -1)            # a light elsewhere: kept
            out = osdclean.clean(img, [[0.75, 0.81, 0.99, 0.90]])
            area = (slice(int(0.81 * h), int(0.90 * h)), slice(int(0.75 * w), int(0.99 * w)))
            self.assertGreater(int(img[area].max()), 240)
            self.assertLess(int(out[area].max()), 150)                           # text gone
            self.assertLess(float(np.abs(out[area].astype(float) - sky[area]).mean()), 3.0)
            self.assertEqual(int(out[h // 3, w // 3].min()), 255)                # outside the area: untouched
            self.assertGreater(int(img[area].max()), 240)                        # the camera's frame not modified
        self.assertIs(osdclean.clean(sky, []), sky)


class SensorUnit(unittest.TestCase):
    """Reply layout as sent by a real unit (values shortened)."""
    SENSORS = {"available": True, "time": "11-19-26 11:36:56 UTC  Satellites: 04", "triggered": False,
               "latitude": 33.26001, "longitude": -116.39558, "altitude": 232.3, "humidity": 45.3,
               "temperature": 27.2, "pressure": 29.106, "orientation": {"roll": 91.9, "pitch": 358.7, "yaw": 66.9},
               "compass": {"x": 3.0, "y": 4.0, "z": 12.0}, "gyro": {"x": 0.0, "y": 0.0, "z": 0.0},
               "accelraw": {"x": 0.0, "y": 1.0, "z": 0.0}, "electromagnetic": 0.0}

    def test_reads_gps_sensors_and_spectrum_from_a_reply(self):
        import json
        from ufodap import msdau
        f = tuple(88e6 + 5000.0 * k for k in range(4000))
        r = msdau.parse((7, json.dumps(self.SENSORS), 41, tuple(-30.0 for _ in f), f, True))
        self.assertTrue(r["gps"]["fix"])
        self.assertAlmostEqual(r["gps"]["lat"], 33.26001)
        self.assertAlmostEqual(r["sensors"]["mag_total_ut"], 13.0)
        self.assertAlmostEqual(r["sensors"]["accel_g"], 1.0)
        self.assertAlmostEqual(r["sensors"]["pressure_hpa"], 985.6, delta=0.2)      # inHg converted
        self.assertEqual((r["sweep"], r["sdr"], len(r["freqs_mhz"])), (41, True, 4000))
        self.assertAlmostEqual(r["freqs_mhz"][0], 88.0)

    def test_no_fix_is_not_a_position(self):
        import json
        from ufodap import msdau
        d = dict(self.SENSORS, latitude=0, longitude=0, altitude=0, time="11-18-26 23:17:33 From CPU -- No GPS fix")
        r = msdau.parse((1, json.dumps(d), 0, (), (), False))
        self.assertFalse(r["gps"]["fix"])
        self.assertFalse(r["sdr"])

    def test_spectrum_is_binned_by_peak_and_stale_bands_are_refused(self):
        from ufodap.rf import bin_spectrum
        grid = np.linspace(88.0, 108.0, 400)
        f = np.linspace(88.0, 108.0, 3943)
        p = np.full(f.size, -30.0)
        p[np.argmin(abs(f - 97.1))] = 5.0                                         # one narrow station
        row = bin_spectrum(f, p, grid)
        self.assertAlmostEqual(grid[int(np.argmax(row))], 97.1, delta=0.06)
        self.assertEqual(float(row.max()), 5.0)
        self.assertIsNone(bin_spectrum(np.linspace(400, 500, 3000), np.zeros(3000), grid))   # the previous band
        self.assertIsNone(bin_spectrum(np.linspace(88, 94, 3000), np.zeros(3000), grid))     # only part of it

    def test_no_address_means_no_link(self):
        from ufodap import msdau
        self.assertIsNone(msdau.link_for({"msdau": {"host": ""}}))
        self.assertEqual(msdau.snapshot_for({"msdau": {"host": ""}})["status"], "not set")


class FalseAlarms(unittest.TestCase):
    def test_grain_hops_are_not_confirmed_but_a_steady_mover_is(self):
        from ufodap.detect import Det
        from ufodap.track import MultiTracker
        cfg = config.deep_merge(config.DEFAULT, {})
        rng = np.random.default_rng(2)
        mt = MultiTracker(cfg)
        confirmed_noise = set()
        for i in range(300):                      # 10 s of 16 random specks a frame
            dets = [Det(float(x), float(y), int(x), int(y), 3, 3, 4, 1.2, 1)
                    for x, y in rng.uniform([0, 0], [1280, 720], (16, 2))]
            dets.append(Det(100.0 + 2.5 * i, 600.0 - 1.2 * i, 0, 0, 3, 3, 4, 1.5, 1))   # one real mover
            for tr in mt.update(dets, i / 30.0):
                if tr.confirmed:
                    confirmed_noise.add((tr.id, abs(tr.y - (600.0 - 1.2 * i)) < 6 and abs(tr.x - (100 + 2.5 * i)) < 6))
        movers = {k for k, on_path in confirmed_noise if on_path}
        self.assertTrue(movers)
        self.assertEqual(len(confirmed_noise) - len(movers), 0)

    def test_twinkling_stars_are_not_confirmed_but_a_slow_mover_is(self):
        """Seen on the real camera at night: stars that twinkle in and out of the motion detector, and a
        small cluster whose 'track' hops between its members, were confirmed and locked onto."""
        from ufodap.detect import Det
        from ufodap.track import MultiTracker
        cfg = config.deep_merge(config.DEFAULT, {"track": {"confirm_hits": 30}})
        rng = np.random.default_rng(5)
        mt = MultiTracker(cfg)
        stars = [(740.0, 540.0), (1020.0, 440.0)]
        cluster = [(225.0, 434.0), (219.0, 447.0), (231.0, 421.0), (244.0, 404.0), (226.0, 410.0)]
        bad, slow = set(), set()
        for i in range(30 * 60):                  # a minute at 30 fps
            t = i / 30.0
            dets = []
            for x, y in stars + cluster:
                if rng.random() < 0.6:            # twinkles above the threshold in most frames
                    dets.append(Det(x + 0.0026 * i + rng.normal(0, 0.8), y + rng.normal(0, 0.8),
                                    int(x), int(y), 4, 4, 9, 1.8, 1 if rng.random() < 0.7 else -1))
            if rng.random() < 0.9:                # a dim satellite crossing slowly: 3 px/s
                dets.append(Det(400.0 + 0.1 * i + rng.normal(0, 0.4), 200.0 + 0.03 * i + rng.normal(0, 0.4),
                                0, 0, 3, 3, 6, 1.4, 1))
            for tr in mt.update(dets, t):
                if tr.confirmed:
                    (slow if abs(tr.x - (400 + 0.1 * i)) < 6 and abs(tr.y - (200 + 0.03 * i)) < 6 else bad).add(tr.id)
        self.assertEqual(bad, set())
        self.assertTrue(slow)

    def test_a_noisy_magnetometer_does_not_cry_wolf(self):
        from ufodap.sensors import EnvSensors
        cfg = config.deep_merge(config.DEFAULT, {"sensors": {"source": "off"}})
        s = EnvSensors(cfg)
        rng = np.random.default_rng(3)
        for _ in range(200):                      # 0.85 uT of jitter around 113 uT, like the real unit
            s._ingest({"mag_total_ut": 113.0 + rng.normal(0, 0.85)})
        self.assertEqual(len(s.triggers), 0)
        for _ in range(6):                        # a real 12 uT jump, held for several readings
            s._ingest({"mag_total_ut": 125.0 + rng.normal(0, 0.85)})
        self.assertEqual(len(s.triggers), 1)      # one alert for one disturbance

    def test_no_sensor_alerts_while_the_camera_moves(self):
        import time
        from ufodap.sensors import EnvSensors
        cfg = config.deep_merge(config.DEFAULT, {"sensors": {"source": "off"}})
        s = EnvSensors(cfg)
        rng = np.random.default_rng(4)
        for _ in range(60):
            s._ingest({"mag_total_ut": 113.0 + rng.normal(0, 0.1)})
        s.hold(time.time() + 60)
        for _ in range(6):
            s._ingest({"mag_total_ut": 140.0})
        self.assertEqual(len(s.triggers), 0)


class DirectSweep(unittest.TestCase):
    """The RF sweep through the driver library, with a stand-in dongle that hears one carrier at 433.9 MHz."""

    def test_sweep_finds_a_carrier_in_the_right_bin(self):
        from ufodap import sdr
        from ufodap.rf import RFScanner
        tone_hz, rate = 433.9e6, RFScanner.RATE

        class FakeDongle:
            gain_db = 40.0

            def __init__(self, index=0):
                self.fc, self.rng = 0.0, np.random.default_rng(1)

            def setup(self, sample_rate, gain_db=None):
                pass

            def tune(self, hz):
                self.fc = hz
                return True

            def read(self, n_bytes):
                n = n_bytes // 2
                z = (self.rng.normal(0, 0.02, n) + 1j * self.rng.normal(0, 0.02, n))
                if abs(tone_hz - self.fc) < rate / 2:
                    z += 0.5 * np.exp(2j * np.pi * (tone_hz - self.fc) / rate * np.arange(n))
                out = np.empty(n_bytes, np.uint8)
                out[0::2] = np.clip(z.real * 127.5 + 127.5, 0, 255)
                out[1::2] = np.clip(z.imag * 127.5 + 127.5, 0, 255)
                return out.tobytes()

            def close(self):
                pass

        real = (sdr.RtlSdr, sdr.load_library)
        sdr.RtlSdr, sdr.load_library = FakeDongle, lambda: object()
        try:
            cfg = config.deep_merge(config.DEFAULT, {"rf": {"source": "rtl_power", "f_start_mhz": 400.0, "f_stop_mhz": 480.0, "bins": 80}})
            sc = RFScanner(cfg)
            ingest = sc._ingest
            sc._ingest = lambda row: (ingest(row), setattr(sc, "running", False))
            self.assertTrue(sc._native())
        finally:
            sdr.RtlSdr, sdr.load_library = real
        self.assertEqual(sc.sweeps, 1)
        peak = float(sc.freqs[int(np.argmax(sc.row))])
        self.assertAlmostEqual(peak, 433.9, delta=1.1)            # bins are 1 MHz wide
        self.assertGreater(sc.row.max() - np.median(sc.row), 25)  # carrier stands well clear of the noise
        self.assertTrue(np.isfinite(sc.row).all())


class AngleFit(unittest.TestCase):
    """Readings from the real Dahua on 2026-12-04: the old fit unwrapped them in the order taken, got
    -3.04 deg/unit (170 deg worst error) and the camera could no longer pan to anything."""
    ROWS = [(-0.6, 0.084, 288.00, 33.08), (-0.2, 0.084, 216.00, 33.08), (0.2, 0.084, 144.00, 33.08),
            (0.6, 0.084, 72.00, 33.08), (-0.831, -0.066, 329.54, 40.95), (-0.831, 0.234, 329.54, 25.20),
            (-0.831, 0.084, 329.58, 33.08)]

    def test_wrapping_pan_readout_fits(self):
        from ufodap.calibrate import fit_angles
        ps, po, ts, to, err = fit_angles(self.ROWS, 0.084, -52.5, 37.5)
        self.assertAlmostEqual(ps, -180.0, delta=0.2)
        self.assertAlmostEqual(po % 360, 180.0, delta=0.2)
        self.assertAlmostEqual(ts, -52.5, delta=0.1)
        self.assertLess(err, 0.2)

    def test_a_failed_run_leaves_the_angle_mapping_alone(self):
        from ufodap import calibrate
        p = {"pan_offset": 180.0, "pan_scale": -180.0, "tilt_offset": 35.675, "tilt_scale": -52.5}
        before = dict(p)
        cal = calibrate.Calibrator.__new__(calibrate.Calibrator)
        cal.p = p
        cal._saved_angles = dict(p)                     # a trial mapping was put live mid-run ...
        p.update({"pan_offset": 137.4, "pan_scale": -3.04, "tilt_offset": 37.5})
        cal.revert_trial()                              # ... and the run's failure path puts it back
        self.assertEqual(p, before)


class NightViewPicture(unittest.TestCase):
    def _sky(self, w=3840, h=2160, seed=7):
        rng = np.random.default_rng(seed)
        y = np.linspace(0, 1, h, dtype=np.float32)[:, None]
        sky = 40 + 30 * y + rng.normal(0, 4, (h, w)).astype(np.float32)     # grain, brighter towards the horizon
        stars = [(int(rng.uniform(50, w - 50)), int(rng.uniform(50, h - 50))) for _ in range(40)]
        img = np.repeat(np.clip(sky, 0, 255).astype(np.uint8)[..., None], 3, axis=2)
        for x, yy in stars:
            cv2.circle(img, (x, yy), 3, (200, 200, 200), -1)
        return img, stars

    def test_black_sky_and_bright_stars(self):
        from ufodap.nightview import NightView
        img, stars = self._sky()
        nv = NightView()
        nv.apply(img)
        out = nv.apply(img)
        g = out[..., 0]
        top, bottom = g[100:400, 100:-100], g[-400:-100, 100:-100]
        self.assertLess(float(np.mean(top > 10)), 0.02)         # sky black at the top ...
        self.assertLess(float(np.mean(bottom > 10)), 0.02)      # ... and towards the brighter horizon
        self.assertTrue(all(g[y, x] > 200 for x, y in stars))    # every star clearly visible
        t = time.perf_counter()
        for _ in range(5):
            nv.apply(img)
        self.assertLess((time.perf_counter() - t) / 5, 0.08)    # a 4K frame in well under a frame time

    def test_overlay_on_a_full_size_frame(self):
        from ufodap.viewer import ViewRenderer

        class D:
            id, cam = "cam1", {}
        vr = ViewRenderer(D())
        pic = np.full((2160, 3840, 3), 50, np.uint8)
        before = pic.copy()
        overlay = np.ones((720, 1280, 3), np.uint8)
        cv2.rectangle(overlay, (600, 340), (680, 380), (0, 0, 255), 2)       # a target box at processing size
        mask = ((overlay != 1).any(axis=2)).astype(np.uint8) * 255
        for night, hq, width in ((False, True, 3840), (True, True, 3840), (True, False, 1280)):
            out = cv2.imdecode(np.frombuffer(vr.render(pic, overlay, mask, night, hq), np.uint8), 1)
            self.assertEqual(out.shape[1], width)
            k = width / 1280
            self.assertGreater(int(out[int(340 * k), int(640 * k), 2]), 150)  # the box, scaled to the picture
        self.assertTrue(np.array_equal(pic, before))            # the DAU's frame is never painted on


class DashboardFocus(unittest.TestCase):
    def test_a_held_focus_move_stops_by_itself(self):
        from ufodap import dahua
        from ufodap.mission import Mission
        calls = []

        class FakeCam:
            def focus_move(self, direction, speed=3):
                calls.append(("move", direction))
                return "FocusNear" if direction < 0 else "FocusFar"

            def focus_stop(self, code):
                calls.append(("stop", code))

        real = dahua.Dahua.for_camera
        dahua.Dahua.for_camera = classmethod(lambda cls, cam: FakeCam())
        try:
            m = Mission.__new__(Mission)
            m.focus_moves = {}

            class D:
                id, name, simulated, cam = "cam1", "DAU-1", False, {}
            d = D()
            for _ in range(3):                    # the button held: the page repeats the request
                self.assertTrue(m.focus(d, {"action": "far", "hold": 0.3})["ok"])
                time.sleep(0.1)
            self.assertEqual(calls, [("move", 1)])          # one move, kept alive, not restarted
            time.sleep(0.6)                                  # released (or the page closed): no more requests
            self.assertEqual(calls, [("move", 1), ("stop", "FocusFar")])
            m.focus(d, {"action": "near", "hold": 0.3})
            m.focus(d, {"action": "stop"})                   # released: stops straight away
            self.assertEqual(calls[-2:], [("move", -1), ("stop", "FocusNear")])
            time.sleep(0.5)
            self.assertEqual(len(calls), 4)                  # and is not stopped twice
        finally:
            dahua.Dahua.for_camera = real


class LockHolding(unittest.TestCase):
    """While following, the lock keeps its own target: not grain, and not a star sweeping past."""

    def test_grain_does_not_keep_a_lock_alive(self):
        from ufodap.detect import Det
        from ufodap.track import TargetLock
        lk = TargetLock(640, 360, 0.0, 6, 6)
        t = 0.0
        for i in range(20):                                  # a clear target, well above the noise
            t += 1 / 30
            self.assertTrue(lk.update([Det(640 + i * 0.5, 360, 637, 357, 6, 6, 30, 5.0, 1)], t, 25.0))
        found = 0
        for i in range(50):                                  # the target fades; only grain specks are left
            t += 1 / 30
            px, py = lk.predict(t)
            found += lk.update([Det(px + 6, py - 4, int(px), int(py), 3, 3, 9, 1.05, 1)], t, 25.0)
        self.assertEqual(found, 0)
        self.assertGreater(lk.misses, 45)                    # so the lock is lost instead of wandering
        lk2 = TargetLock(640, 360, 0.0, 6, 6)
        for i in range(40):                                  # a target that dims but stays real is kept
            c = 5.0 if i < 20 else 3.0
            self.assertTrue(lk2.update([Det(640, 360, 637, 357, 6, 6, 30, c, 1)], i / 30, 25.0))

    def test_a_star_sweeping_past_does_not_steal_the_lock(self):
        from ufodap.dau import DAU
        from ufodap.detect import Det
        from ufodap.track import TargetLock

        class S:
            W, H = 1280, 720
        pose = {"az": 180.0, "el": 30.0, "hfov": 10.0}
        star = (180.6, 30.0)                                 # the target flies straight through it
        lk = TargetLock(640, 360, 0.0, 6, 6)
        stolen = 0
        for i in range(60):
            ts = i / 30
            taz = 180.0 + 0.6 * ts                           # 0.6 deg/s, reaching the star at t = 1 s
            pose["az"] = taz                                 # the head keeps the target centred
            tx, ty = geo.azel_to_pixel(taz, 30.0, 1280, 720, pose["az"], 30.0, 10.0)
            sx, sy = geo.azel_to_pixel(*star, 1280, 720, pose["az"], 30.0, 10.0)
            target = Det(tx, ty, int(tx), int(ty), 6, 6, 30, 5.0, 1)
            st = Det(sx, sy, int(sx), int(sy), 6, 6, 30, 9.0, 1)   # brighter than the target
            dets = DAU._drop_fixed_sky(S(), lk, [target, st], ts, pose)
            if ts >= 0.5:
                if abs(taz - star[0]) > 0.03:                # right on top of the star the two can't be told
                    self.assertIn(target, dets)              # apart, and the lock coasts for a frame or two
                stolen += st in dets and math.hypot(sx - tx, sy - ty) < 40
            lk.update(dets, ts, 25.0, (tx, ty))
            lk.add_azel(ts, *geo.pixel_to_azel(lk.x, lk.y, 1280, 720, pose["az"], 30.0, 10.0))
        self.assertEqual(stolen, 0)
        self.assertAlmostEqual(lk.az, 180.0 + 0.6 * 59 / 30, delta=0.05)   # still on the target, past the star


class FollowSanity(unittest.TestCase):
    """The follow can't drag the camera round the sky or into the ground."""

    # Last night's settings: full gain from the first frame, no slew limits, a short feed-forward window.
    OLD = {"kp": 2.2, "max_loop_gain": 99, "acquire_loop_gain": 99, "acquire_slew_frac": 99,
           "track_slew_frac": 99, "max_slew_factor": 99, "ff_rate_span_s": 0.6, "min_el": -99}
    PLANE = staticmethod(lambda t: (198.0 + 0.45 * t, 18.0 - 0.05 * t))    # 27 deg off the home view
    SAT = staticmethod(lambda t: (200.0 + 2.0 * t, 20.0 + 0.6 * t))

    def test_old_settings_overshoot_and_lose_the_plane(self):
        # The model reproduces what the real camera did: swing past, lose it, never zoom.
        r, log = followsim.run(self.PLANE, T=20, fc_over=self.OLD)
        self.assertIsNotNone(r["lost_at"])
        self.assertGreater(followsim.overshoot(log, self.PLANE, (225.5, 31.2)), 20)
        self.assertLess(r["max_zoom"], 1.05)

    def test_a_far_off_plane_is_acquired_gently_then_zoomed_in_steps(self):
        r, log = followsim.run(self.PLANE, T=40)
        self.assertIsNone(r["lost_at"])
        self.assertLess(followsim.overshoot(log, self.PLANE, (225.5, 31.2)), 1.0)
        self.assertLess(r["track_t"], 12)
        self.assertEqual(r["misses"], 0)
        self.assertGreater(r["end_zoom"], 6)
        # no zoom before the target is centred, then the zoom rises in steps with pauses between
        self.assertTrue(all(row[3] < 1.01 for row in log if row[0] < r["track_t"]))
        zooming = [row[3] for row in log]
        self.assertTrue(all(b >= a - 1e-6 for a, b in zip(zooming, zooming[1:])))
        flat = sum(1 for a, b in zip(zooming, zooming[1:]) if r["track_t"] < 30 and abs(b - a) < 1e-6)
        self.assertGreater(flat, len(zooming) // 3)
        self.assertLess(r["worst_frac"], 0.15)                 # stays well inside the view as it closes in

    def test_zoom_is_limited_by_the_target_speed(self):
        r, _ = followsim.run(self.SAT, T=40)
        self.assertIsNone(r["lost_at"])
        self.assertLess(r["max_zoom"], 5.0)                    # 2 deg/s: the view stays ~16 deg or wider
        r, _ = followsim.run(lambda t: (215.0 + 5.0 * t, 25.0), T=30)
        self.assertIsNone(r["lost_at"])
        self.assertLess(r["max_zoom"], 2.0)

    def test_a_wrong_video_delay_does_not_lose_the_target(self):
        for true, assumed in ((0.55, 0.3), (0.3, 0.55)):
            for tg in (self.PLANE, self.SAT):
                r, _ = followsim.run(tg, T=30, vlat_true=true, vlat_assumed=assumed)
                self.assertIsNone(r["lost_at"])
                self.assertLess(r["worst_frac"], 0.2)

    def test_a_slow_head_does_not_make_the_follow_run_away(self):
        for lag in (0.2, 0.4, 0.8):
            r, log = followsim.run(self.SAT, T=30, head_lag=lag)
            self.assertIsNone(r["lost_at"])
            self.assertGreater(min(row[2] for row in log), 10)   # never down toward the ground

    def test_calibration_measures_the_video_delay_from_the_picture(self):
        rng = np.random.default_rng(3)
        scene = cv2.GaussianBlur(rng.random((900, 2400)).astype(np.float32) * 255, (0, 0), 2)
        hfov, delay = 56.0, 0.55
        head = lambda t: (10.0 * min(max(t - 1.0, 0), 1.5) - 10.0 * min(max(t - 4.0, 0), 1.5),
                          6.0 * min(max(t - 7.0, 0), 1.2))

        def view(t):
            a, e = head(t)
            x, y = int(round(900 + a * 480 / hfov)), int(round(300 - e * 480 / hfov))
            return scene[y:y + 270, x:x + 480].copy()
        frames = [(t, view(t - delay)) for t in np.arange(0.6, 10.0, 1 / 15)]
        poses = {t: (t, *head(t), 1.0) for t in np.arange(0.0, 10.0, 0.1)}
        runs = [(1.0, 3.6), (4.0, 6.6), (7.0, 9.4)]
        d, contrast = Calibrator.video_delay(frames, poses, runs, hfov)
        self.assertAlmostEqual(d, delay, delta=0.05)
        self.assertGreater(contrast, 3)
        blank = [(t, np.full((270, 480), 80, np.float32)) for t, _ in frames]
        d, contrast = Calibrator.video_delay(blank, poses, runs, hfov)
        self.assertTrue(d is None or contrast < 3)          # an empty sky: no measurement

    def test_impossible_locks_are_rejected(self):
        from collections import deque
        from ufodap.dau import DAU

        class S:
            tc = config.load(None)["track"]

        class L:
            pass

        def lock(points, rate=1.0):
            lk = L()
            lk.azel, lk.hits, lk.misses = deque(points), len(points), 0
            lk.az, lk.el = points[-1][1], points[-1][2]
            lk.rate = (0, 0, rate)
            return lk
        pose = {"az": 200.0, "el": 20.0, "hfov": 58.0}
        sat = [(i / 10, 200 + 0.2 * i, 20 + 0.02 * i) for i in range(60)]          # 2 deg/s, straight
        self.assertIsNone(DAU._implausible(S(), lock(sat, 2.0), 5.9, pose))
        low = [(i / 10, 200 + 0.1 * i, 2 - 0.1 * i) for i in range(30)]
        self.assertIn("horizon", DAU._implausible(S(), lock(low), 2.9, pose))
        fast = lock(sat, 25.0)
        self.assertIsNone(DAU._implausible(S(), fast, 5.0, pose))                  # a moment of it is allowed
        self.assertIn("fast", DAU._implausible(S(), fast, 5.6, pose))
        zig = [(i / 10, 200 + (8 if (i // 2) % 2 else -8), 30 + (6 if (i // 3) % 2 else -6)) for i in range(60)]
        self.assertIn("erratic", DAU._implausible(S(), lock(zig, 5.0), 5.9, pose))
        drag = lock(sat, 2.0)
        for k in range(40):                                                        # the head spun round
            self.assertIsNone(DAU._implausible(S(), drag, 6.0, {"az": k * 4.0, "el": 0.0, "hfov": 58.0}))
        for k in range(40, 90):
            why = DAU._implausible(S(), drag, 6.0, {"az": k * 4.0, "el": 0.0, "hfov": 58.0})
            if why:
                break
        self.assertIn("dragged the camera", why)


class StarCheckSorting(unittest.TestCase):
    def test_stars_hot_pixels_and_grain_are_told_apart(self):
        from ufodap import starcheck
        rng = np.random.default_rng(5)
        W, H = 1920, 1080
        pose_a = {"az": 200.0, "el": 30.0, "hfov": 58.0}
        pose_b = {"az": 204.0, "el": 32.0, "hfov": 58.0}
        sky = [(rng.uniform(190, 225), rng.uniform(16, 46), rng.uniform(40, 120)) for _ in range(150)]
        hot = [(int(rng.uniform(100, W - 100)), int(rng.uniform(100, H - 100))) for _ in range(12)]

        def frames(pose, err=(0.0, 0.0)):
            out = []
            for _ in range(8):
                g = np.clip(rng.normal(30, 3, (H, W)), 0, 255).astype(np.float32)
                for x, y in ((rng.integers(50, W - 50), rng.integers(50, H - 50)) for _ in range(400)):
                    g[y, x] += rng.uniform(15, 30)                     # grain: a different place every frame
                for az, el, b in sky:
                    p = geo.azel_to_pixel(az, el, W, H, pose["az"] + err[0], pose["el"] + err[1], 58.0)
                    if p and 5 < p[0] < W - 5 and 5 < p[1] < H - 5:
                        cv2.circle(g, (int(p[0]), int(p[1])), 1, float(30 + b), -1)
                for x, y in hot:
                    g[y, x] = 200
                out.append(np.clip(g, 0, 255).astype(np.uint8))
            return out
        valid = np.ones((H, W), bool)
        sa, grain_a, noise, _, _ = starcheck.steady_and_grain(frames(pose_a), valid)
        # the head reports its angles a little off (0.15 deg): the check must find that itself
        sb, grain_b, _, seen_b, n_b = starcheck.steady_and_grain(frames(pose_b, (0.15, -0.1)), valid)
        stars, hotk, unsure, corr = starcheck.classify(sa, sb, pose_a, pose_b, W, H, seen_b, n_b)
        self.assertGreater(len(stars), 60)
        self.assertGreaterEqual(len(hotk), 10)
        self.assertLess(len(unsure), 0.15 * len(stars))
        hot_found = {(int(sa[k, 0]), int(sa[k, 1])) for k in hotk}
        self.assertTrue(all(any(abs(x - hx) <= 2 and abs(y - hy) <= 2 for hx, hy in hot) for x, y in hot_found))
        self.assertGreater(np.mean([len(f) for f in grain_a]), 50)       # plenty of grain was there to see
        pick, at_cur, _ = starcheck.choose_sigma(sa[stars, 2], grain_a + grain_b, 2.5)
        self.assertLessEqual(pick[1], max(2.0, 0.2 * (pick[1] + pick[2])))  # at least 4 in 5 dots shown are stars ...
        self.assertGreater(pick[2], 0.5 * len(stars))                   # ... and most stars are still shown
        self.assertGreater(at_cur[1], pick[1])                          # the old black point showed more grain


class NightViewSteady(unittest.TestCase):
    def test_smeared_stars_do_not_turn_the_grain_up(self):
        from ufodap.nightview import NightView
        rng = np.random.default_rng(1)
        still = np.full((720, 1280, 3), 40, np.uint8)
        for _ in range(30):
            x, y = int(rng.uniform(20, 1260)), int(rng.uniform(20, 700))
            cv2.circle(still, (x, y), 2, (230, 230, 230), -1)
        grain = lambda: np.clip(40 + rng.normal(0, 3, (720, 1280, 1)), 0, 255).astype(np.uint8).repeat(3, 2)
        nv = NightView()
        for _ in range(30):
            nv.apply(np.maximum(still, grain()))
        hi0 = nv.white
        for _ in range(60):                                  # slewing: the stars are gone, only grain
            out = nv.apply(grain())
        self.assertGreater(nv.white, 0.5 * hi0)              # the white point has hardly fallen
        self.assertLess(float(np.mean(out[..., 0] > 40)), 0.01)   # and the grain is still black


class SkyOverlay(unittest.TestCase):
    def test_planets_moon_and_satellites_come_from_the_overlay_list(self):
        from ufodap.mission import Mission
        m = Mission.__new__(Mission)
        m.cfg = config.load(None)
        m.overlay_cache = {}

        class Cat:
            def snapshot(self, n):
                return [{"name": "ISS (ZARYA)", "az": 100.0, "el": 40.0, "t": 1000.0, "daz": 1.0, "del": 0.5,
                         "sunlit": True}]
        m.satcat = Cat()

        class D:
            site_id = "A"
        objs = m.overlay_objects(D(), 1001.0)
        self.assertNotIn("star", {o["kind"] for o in objs})      # stars come from the full catalogue now
        sat = next(o for o in objs if o["kind"] == "sat")
        self.assertAlmostEqual(sat["az"], 101.0)                 # moved on to frame time
        self.assertAlmostEqual(sat["el"], 40.5)


class StarIdentify(unittest.TestCase):
    """Catalogue stars on the picture, matched to the dots really there, and click-to-identify."""
    T = 1796428800.0                                             # 2026-12-05 00:00 UTC

    def setUp(self):
        from ufodap.skyid import SkyID

        class M:
            running = True
            daus = []
        self.m = M()
        self.m.cfg = config.load(None)
        self.sid = SkyID(self.m)
        cat = self.sid.cat
        s = self.m.cfg["sites"]["A"]
        k = cat.hr_index[2061]                                   # Betelgeuse
        best = None
        for hour in range(24):                                   # the hour that night it stands highest at site A
            t = 1796428800.0 + hour * 3600.0
            _, az, el = cat.azel(t, s["lat"], s["lon"], max_mag=99.0)
            if best is None or el[k] > best[2][k]:
                best = (t, az, el)
        self.T, az, el = best
        self.k, self.az, self.el = k, float(az[k]), float(el[k])

        class D:
            site_id = "A"
            cam = {}
            W, H = 1280, 720
            sky_fix = None
            last_gray = None
        self.d = D()
        self.d.pose = {"az": self.az + 2.0, "el": self.el + 1.0, "hfov": 20.0, "zoom": 3.0}

    def picture(self, err_az=0.0, err_el=0.0):
        """Draw the catalogue stars where a camera whose reported pointing is off by (err_az, err_el) sees them."""
        d = self.d
        true = dict(d.pose, az=d.pose["az"] + err_az, el=d.pose["el"] + err_el)
        idx, x, y, mag, _, _ = self.sid.project(d, self.T, true, d.W, d.H, max_mag=5.5, fix=False)
        rng = np.random.default_rng(1)
        img = rng.normal(30, 2.0, (d.H, d.W)).astype(np.float32)
        for xx, yy, mm in zip(x, y, mag):
            cv2.circle(img, (int(round(xx)), int(round(yy))), 1, float(min(255, 30 + 200 * 10 ** (-0.25 * mm))), -1)
        return np.clip(img, 0, 255).astype(np.uint8)

    def test_fit_recovers_the_pointing_error(self):
        self.assertGreater(self.el, 5, "Betelgeuse should be up for this test")
        g = self.picture(err_az=0.3, err_el=-0.2)
        f = self.sid.fit(self.d, g, self.d.pose, self.T)
        self.assertIsNotNone(f)
        self.assertGreaterEqual(f["n"], 6)
        px = 20.0 / 1280
        # the sky appears shifted against the pointing error: a camera aimed low sees the stars higher (smaller y)
        self.assertAlmostEqual(f["dx_deg"], -0.3 * math.cos(math.radians(self.d.pose["el"])), delta=3 * px + 0.02)
        self.assertAlmostEqual(f["dy_deg"], -0.2, delta=3 * px + 0.02)

    def test_click_names_the_star_after_the_fit(self):
        g = self.picture(err_az=0.3, err_el=-0.2)
        self.sid.fit(self.d, g, self.d.pose, self.T)
        self.d.last_gray = g.astype(np.float32)
        idx, x, y, *_ = self.sid.project(self.d, self.T, self.d.pose, 1280, 720, max_mag=1.0)
        j = list(idx).index(self.k)
        r = self.sid.identify(self.d, float(x[j]) + 4, float(y[j]) - 3, self.T)   # a slightly sloppy click
        self.assertEqual(r["matches"][0]["name"], "Betelgeuse")
        self.assertIn("Orion", r["matches"][0]["constellation"])
        self.assertLess(r["matches"][0]["sep_arcmin"], 3.0)
        self.assertLess(abs(r["point"]["az"] - self.az), 0.1)    # the answer is in true sky angles

    def test_constellation_figures(self):
        cat = self.sid.cat
        self.assertGreater(len(cat.segments), 600)
        self.assertEqual(len(set(cat.seg_con)), 88)
        self.d.pose = {"az": self.az, "el": self.el, "hfov": 40.0, "zoom": 1.0}
        segs, names = self.sid.figures(self.d, self.T, self.d.pose, 1280, 720)
        self.assertGreater(len(segs), 5)
        self.assertIn("Orion", [n for n, _, _ in names])

    def test_hud_draws_stars_lines_and_labels(self):
        from ufodap import hud
        self.d.pose = {"az": self.az, "el": self.el, "hfov": 40.0, "zoom": 1.0}
        stars = self.sid.project(self.d, self.T, self.d.pose, 1280, 720)
        figs = self.sid.figures(self.d, self.T, self.d.pose, 1280, 720)
        few = np.zeros((720, 1280, 3), np.uint8)
        hud.sky(few, self.d.pose, [], stars)
        every = np.zeros((720, 1280, 3), np.uint8)
        hud.sky(every, self.d.pose, [], stars, label_all=True, figures=figs)
        self.assertGreater(int((every > 0).sum()), int((few > 0).sum()) * 1.3)
        self.assertEqual(int(every[356:365, 636:645].max()), 0)  # Betelgeuse itself is left clear


class StarPhotography(unittest.TestCase):
    """Stacking geometry: the sky's turning, the warp between subs, the survey tiles and the sensor pattern."""

    def setUp(self):
        self.site = config.load(None)["sites"]["A"]

    def test_sky_turns_like_the_catalogue(self):
        from ufodap.photo import sky_rotation
        cat = astro.StarCatalog.get()
        t = 1796457900.0
        _, a1, e1 = cat.azel(t, self.site["lat"], self.site["lon"], 3.0)
        _, a2, e2 = cat.azel(t + 1800, self.site["lat"], self.site["lon"], 3.0)
        up = (e1 > 20) & (e2 > 20)

        def dirs(a, e):
            a, e = np.radians(a), np.radians(e)
            return np.stack([np.sin(a) * np.cos(e), np.cos(a) * np.cos(e), np.sin(e)], 1)
        p = dirs(a1[up], e1[up]) @ sky_rotation(self.site["lat"], 1800).T
        err = np.degrees(np.arccos(np.clip((p * dirs(a2[up], e2[up])).sum(1), -1, 1)))
        self.assertLess(err.max(), 0.03)                       # refraction is all that differs

    def test_warp_follows_a_star_across_a_re_aim(self):
        from ufodap.photo import warp_to_ref, sky_rotation, pixels_to_dirs, dirs_to_real_pixels
        w, h, lat = 1920, 1080, self.site["lat"]
        fix = {"dx_deg": 0.3, "dy_deg": -0.2, "scale": 1.03, "rot_deg": -0.4}
        ref = {"pose": {"az": 200.0, "el": 40.0, "hfov": 56.0}, "t": 0.0, "fix": fix}
        cur = {"pose": {"az": 204.0, "el": 41.0, "hfov": 56.0}, "t": 900.0, "fix": fix}
        H = warp_to_ref(ref, cur, w, h, lat)
        for x, y in ((300, 200), (960, 540), (1700, 900)):
            d = pixels_to_dirs(ref["pose"], w, h, [x], [y], fix) @ sky_rotation(lat, 900.0).T
            px, py, _ = dirs_to_real_pixels(d, cur["pose"], w, h, fix)
            q = H @ np.array([x, y, 1.0])
            self.assertAlmostEqual(q[0] / q[2], px[0], delta=0.3)
            self.assertAlmostEqual(q[1] / q[2], py[0], delta=0.3)

    def test_survey_tiles_cover_the_sky(self):
        from ufodap.photo import plan_tiles, sky_dome_dirs
        for hfov in (56.1, 40.0):
            tiles = plan_tiles(hfov, 16 / 9, 15.0)
            dirs, inside = sky_dome_dirs(300)
            d = dirs[inside]
            d = d[np.degrees(np.arcsin(d[:, 2])) > 15]
            cov = np.zeros(len(d), bool)
            for az, el in tiles:
                cov |= geo.dirs_to_pixels(d, 1280, 720, az, el, hfov)[2]
            self.assertGreater(cov.mean(), 0.999, f"hfov {hfov}: {len(tiles)} tiles")
            self.assertLess(len(tiles), 45)

    def test_sensor_pattern_keeps_the_sensor_and_drops_the_stars(self):
        from ufodap.photo import sensor_pattern
        rng = np.random.default_rng(2)
        fixed = np.zeros((200, 300, 3), np.float32)
        fixed[50, 60] = 40.0                                   # a hot pixel
        fixed[:, 150] = -6.0                                   # a dark column
        samples = []
        for k in range(5):
            im = 30 + fixed + rng.normal(0, 1.0, fixed.shape).astype(np.float32)
            cv2.circle(im, (100 + 20 * k, 120), 2, (90, 90, 90), -1)   # a star, somewhere else each time
            samples.append(im.astype(np.float16))
        p = sensor_pattern(samples)
        self.assertGreater(p[50, 60].min(), 30)
        self.assertLess(p[100, 150].max(), -3)
        self.assertLess(np.abs(p[115:126, 95:145]).max(), 6)  # no stars in it
        self.assertLess(np.abs(p[115:126, 155:185]).max(), 6)

    def test_flatten_evens_out_tiles_shot_with_different_gain_and_colour(self):
        from ufodap.photo import flatten
        rng = np.random.default_rng(5)
        base = rng.normal(0, 1, (270, 480, 3)).astype(np.float32)
        a = 20 + 3 * base
        b = np.array([40, 25, 60], np.float32) + np.array([6, 2, 9], np.float32) * base   # other gain and balance
        b += np.linspace(0, 15, 480, dtype=np.float32)[None, :, None]                      # and a glow on one side
        fa, fb = flatten(a), flatten(b)
        for f in (fa, fb):
            self.assertLess(np.abs(np.median(f[40:-40, 40:-40], axis=(0, 1))).max(), 0.15)
            self.assertLess(np.abs(np.percentile(f[40:-40, 40:-40], 84, axis=(0, 1)) - 1).max(), 0.2)

    def test_stack_of_drifting_sky_keeps_stars_sharp(self):
        """Subs of a turning sky, warped onto the first: the star stays one sharp dot, the noise falls."""
        from ufodap.photo import warp_to_ref, sky_rotation, pixels_to_dirs, dirs_to_real_pixels
        w, h, lat = 640, 360, self.site["lat"]
        pose = {"az": 180.0, "el": 45.0, "hfov": 10.0}
        star = pixels_to_dirs(pose, w, h, [320], [180])
        rng = np.random.default_rng(4)
        ref = {"pose": pose, "t": 0.0, "fix": None}
        acc = np.zeros((h, w), np.float32)
        for k in range(16):
            t = k * 20.0
            px, py, _ = dirs_to_real_pixels(star @ sky_rotation(lat, t).T, pose, w, h)
            im = rng.normal(20, 4, (h, w)).astype(np.float32)
            cv2.circle(im, (int(round(px[0])), int(round(py[0]))), 1, 80, -1)
            H = warp_to_ref(ref, {"pose": pose, "t": t, "fix": None}, w, h, lat)
            acc += cv2.warpPerspective(im, H, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
        acc /= 16
        self.assertGreater(abs(px[0] - 320) + abs(py[0] - 180), 10)   # the sky really moved
        y, x = np.unravel_index(np.argmax(acc[20:-20, 20:-20]), acc[20:-20, 20:-20].shape)
        self.assertLess(abs(x + 20 - 320) + abs(y + 20 - 180), 2.5)
        self.assertLess(float(np.std(acc[40:120, 40:200])), 1.6)       # 4 -> ~1 after 16 subs


class RfWaterfall(unittest.TestCase):
    """The engine keeps the waterfall whether or not a page is open, and a real receiver's survives a restart."""

    def test_rows_are_kept_served_and_reloaded(self):
        import base64
        from ufodap.rf import RFScanner
        with tempfile.TemporaryDirectory() as d:
            cfg = config.deep_merge(config.DEFAULT, {"rf": {"source": "rtl_power", "f_start_mhz": 24.0, "f_stop_mhz": 1766.0, "bins": 1742}})
            sc = RFScanner(cfg, d)
            row = np.full(1742, -60.0)
            row[1000] = -20.4                                   # one carrier, one bin wide
            for _ in range(3):
                sc._ingest(row)
            w = sc.waterfall(0)
            self.assertEqual((w["seq"], len(w["rows"]), w["cols"]), (3, 3, 800))
            cells = np.frombuffer(base64.b64decode(w["rows"][-1][2]), np.int8)
            self.assertEqual(cells.size, 800)
            self.assertEqual(int(cells.max()), -20)            # the peak survives narrowing to 800 cells
            self.assertAlmostEqual(int(np.argmax(cells)) / 800, 1000 / 1742, delta=0.003)
            self.assertEqual(len(sc.waterfall(2)["rows"]), 1)  # only what the page has not drawn
            sc.close()
            again = RFScanner(cfg, d)
            self.assertEqual(len(again.waterfall(0)["rows"]), 3)
            other = RFScanner(config.deep_merge(cfg, {"rf": {"f_stop_mhz": 900.0}}), d)
            self.assertEqual(other.waterfall(0)["rows"], [])   # another band starts afresh

    def test_simulated_sweeps_are_not_saved(self):
        from ufodap.rf import RFScanner
        with tempfile.TemporaryDirectory() as d:
            sc = RFScanner(config.deep_merge(config.DEFAULT, {"rf": {"source": "sim"}}), d)
            sc._ingest(sc._sim_sweep())
            sc.close()
            self.assertEqual(os.listdir(d), [])
            self.assertEqual(len(sc.waterfall(0)["rows"]), 1)


class AlertsAndReports(unittest.TestCase):
    def test_push_is_off_without_a_topic(self):
        n = notify.Notifier({"notify": {"ntfy_topic": ""}})
        self.assertFalse(n.enabled)
        self.assertFalse(n.send("unidentified", "t", "b"))
        self.assertTrue(notify.new_topic().startswith("ufodap-"))
        self.assertNotEqual(notify.new_topic(), notify.new_topic())

    def test_secrets_are_masked_in_saved_config(self):
        cfg = config.deep_merge(config.DEFAULT, {"remote": {"pin": "4321"}, "notify": {"ntfy_topic": "ufodap-secret"}})
        cfg["cameras"][0]["rtsp"]["password"] = "hunter2"
        red = _redact(cfg)
        text = str(red)
        for secret in ("hunter2", "4321", "ufodap-secret"):
            self.assertNotIn(secret, text)
        self.assertEqual(_redact(cfg, deep=False)["remote"]["pin"], "4321")  # operator's own settings screen
        self.assertEqual(cfg["cameras"][0]["rtsp"]["password"], "hunter2")   # original untouched

    def test_session_report_is_written(self):
        with tempfile.TemporaryDirectory() as d:
            ev = {"id": "EVT-1", "dir": "projects/p/2026-01-01/EVT-1", "start_utc": "2026-01-01T00:00:10.000Z", "duration_s": 12.0,
                  "tags": ["UNID", "SIM"], "reason": "DAU-1 track <b>", "thumb": True, "video": "cam1_annotated.mp4",
                  "targets": [{"classification": "UNIDENTIFIED"}], "triangulation": None}
            ses = {"id": "SES-20260101-000000Z", "start": utc(2026, 1, 1, 0, 0, 0), "end": utc(2026, 1, 1, 0, 5, 0)}
            log = [{"utc": "2026-01-01T00:01:00.000Z", "src": "OPERATOR", "msg": "saw a light", "t": 0}]
            rel = report.build(d, "p", {"name": "Test <Project>"}, ses, [ev], CFG, "single", log, True)
            with open(os.path.join(d, rel), encoding="utf-8") as f:
                html_ = f.read()
            self.assertIn("EVT-1", html_)
            self.assertIn("saw a light", html_)
            self.assertIn("SIMULATED DATA", html_)
            self.assertNotIn("<Project>", html_)  # user text is escaped
            self.assertNotIn("track <b>", html_)


if __name__ == "__main__":
    unittest.main()


class CameraPair(unittest.TestCase):
    """Two cameras matched to each other, moved together, or splitting the sky."""

    def _scene(self):
        rng = np.random.default_rng(5)
        big = cv2.GaussianBlur(rng.random((1100, 1700)).astype(np.float32) * 255, (0, 0), 3)
        return cv2.normalize(big, None, 0, 255, cv2.NORM_MINMAX)

    def test_pictures_are_matched_by_features(self):
        from ufodap.pair import match_views
        big = self._scene()
        a = big[190:910, 210:1490].copy()
        M0 = cv2.getRotationMatrix2D((640, 360), 0.6, 1.01)
        M0[:, 2] += (23.0, -11.0)
        b = cv2.warpAffine(a, M0, (1280, 720), borderMode=cv2.BORDER_REFLECT)
        M, n, how = match_views(a, b)
        self.assertEqual(how, "features")
        q = M @ np.array([640, 360, 1.0])
        self.assertAlmostEqual(q[0], 663.0, delta=0.5)
        self.assertAlmostEqual(q[1], 349.0, delta=0.5)
        # OpenCV's positive angle turns the picture anticlockwise, which in image coordinates (y down) is -0.6
        self.assertAlmostEqual(math.degrees(math.atan2(M[1, 0], M[0, 0])), -0.6, delta=0.05)

    def test_star_fields_are_matched_by_their_pattern(self):
        from ufodap.pair import match_views
        rng = np.random.default_rng(9)
        stars = np.c_[rng.uniform(60, 1220, 35), rng.uniform(60, 660, 35), np.linspace(40, 6, 35)]
        moved = stars.copy()
        moved[:, 0] += 31.5
        moved[:, 1] -= 18.25
        blank = np.full((720, 1280), 20, np.float32)
        M, n, how = match_views(blank, blank, stars, moved)
        self.assertEqual(how, "stars")
        self.assertGreaterEqual(n, 25)
        self.assertAlmostEqual(M[0, 2], 31.5, delta=0.2)
        self.assertAlmostEqual(M[1, 2], -18.25, delta=0.2)
        M, n, why = match_views(blank, blank)
        self.assertIsNone(M)

    def test_the_correction_has_the_right_sign(self):
        # B's picture really points 1.5 deg right and 0.8 deg low of what B reports: the scene at A's centre
        # appears left of and above centre in B, and B's north / level must go up by 1.5 / down by 0.8.
        from ufodap.pair import pointing_error
        pa = {"az": 225.0, "el": 30.0, "hfov": 58.0}
        pb = dict(pa)
        x, y = geo.azel_to_pixel(225.0, 30.0, 1280, 720, 226.5, 29.2, 58.0)
        M = np.array([[1.0, 0, x - 640], [0, 1.0, y - 360]])
        e = pointing_error(M, pa, pb, 1280, 720)
        self.assertAlmostEqual(e["d_az"], 1.5, delta=0.1)
        self.assertAlmostEqual(e["d_el"], -0.8, delta=0.1)


class RemoteAccess(unittest.TestCase):
    """Remote devices: PIN sign-in, view only unless full control is on (with a PIN of 6+ digits)."""

    def _serve(self, remote_cfg):
        import http.client
        import threading as th
        from http.server import ThreadingHTTPServer
        from ufodap import server

        class M:
            cmds = []
            said = []

            def command(self, c):
                self.cmds.append(c)
                return {"ok": True}

            def state(self):
                return {"daus": []}

            def say(self, *a, **k):
                self.said.append(a)

        class App:
            cfg = {"remote": dict(remote_cfg)}
            mission = M()
            rehearsal = True

        server.LOGIN_TRIES.clear()
        server.WRONG_PINS.clear()
        H = server.make_handler(App)

        class Remote(H):                               # every client counts as another device
            def _remote(self):
                return True
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Remote)
        th.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]

        def req(method, path, body=None, cookie=None, ua="Mozilla/5.0 (Windows NT 10.0)"):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            h = {"User-Agent": ua}
            if cookie:
                h["Cookie"] = cookie
            if body is not None:
                h["Content-Type"] = "application/json"
            c.request(method, path, json.dumps(body) if body is not None else None, h)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, data, r.getheader("Set-Cookie")
        return App, req

    def _login(self, req, pin):
        st, _, ck = req("POST", "/api/remote/login", {"pin": pin})
        return st, (ck or "").split(";")[0]

    def test_view_only_by_default(self):
        App, req = self._serve({"enabled": True, "pin": "123456"})
        self.assertEqual(req("GET", "/api/state")[0], 401)
        st, ck = self._login(req, "123456")
        self.assertEqual(st, 200)
        st, data, _ = req("GET", "/api/state", cookie=ck)
        self.assertFalse(json.loads(data)["client"]["control"])
        self.assertEqual(req("POST", "/api/cmd", {"cmd": "jog", "cam": "cam1"}, cookie=ck)[0], 403)
        self.assertEqual(req("GET", "/api/config", cookie=ck)[0], 403)
        self.assertEqual(req("POST", "/api/cmd", {"cmd": "mark", "text": "hi"}, cookie=ck)[0], 200)

    def test_full_control_with_the_pin(self):
        App, req = self._serve({"enabled": True, "pin": "123456", "control": True})
        self.assertEqual(req("POST", "/api/cmd", {"cmd": "jog", "cam": "cam1"})[0], 403)     # not signed in
        st, ck = self._login(req, "123456")
        st, data, _ = req("GET", "/api/state", cookie=ck)
        self.assertTrue(json.loads(data)["client"]["control"])
        self.assertEqual(req("POST", "/api/cmd", {"cmd": "jog", "cam": "cam1", "pan": 1}, cookie=ck)[0], 200)
        self.assertEqual(App.mission.cmds[-1]["cmd"], "jog")
        st, data, _ = req("GET", "/", cookie=ck)
        self.assertIn(b"<html", data.lower())
        self.assertNotIn(b"UFO DAP \xc2\xb7 Remote", data)                  # the dashboard, not the phone page
        st, data, _ = req("GET", "/", cookie=ck, ua="Mozilla/5.0 (Linux; Android 14) Mobile")
        self.assertIn(b"UFO DAP \xc2\xb7 Remote", data)                     # phones get the phone page
        self.assertEqual(req("GET", "/api/state", cookie="ufodap=forged")[0], 401)

    def test_control_needs_a_six_digit_pin(self):
        App, req = self._serve({"enabled": True, "pin": "2468", "control": True})
        st, ck = self._login(req, "2468")
        self.assertEqual(st, 200)
        self.assertEqual(req("POST", "/api/cmd", {"cmd": "jog", "cam": "cam1"}, cookie=ck)[0], 403)

    def test_wrong_pins_lock_out(self):
        from ufodap import server
        App, req = self._serve({"enabled": True, "pin": "123456", "control": True})
        for i in range(5):
            self.assertEqual(self._login(req, "000000")[0], 401)
        self.assertEqual(self._login(req, "123456")[0], 429)                 # this device: wait a minute
        server.LOGIN_TRIES.clear()
        server.WRONG_PINS[:] = [time.time()] * 15                             # many devices guessing
        self.assertEqual(self._login(req, "123456")[0], 429)


class LevelKeptApart(unittest.TestCase):
    """Calibration's angle step refits the raw mapping to the camera's own degree readout. It used to overwrite
    the level correction that star alignment had put in tilt_offset; level now has its own setting."""

    def _ptz(self, **p):
        from ufodap.onvif import OnvifPTZ
        o = OnvifPTZ.__new__(OnvifPTZ)
        o.p = {"pan_offset": 180.0, "pan_scale": -180.0, "tilt_offset": 37.5, "tilt_scale": -52.5,
               "north_offset_deg": 91.9, "level_offset_deg": -2.569, "zoom_min_raw": 0.0, **p}
        o.max_zoom = 25.0
        return o

    def test_level_moves_the_elevation_and_round_trips(self):
        o = self._ptz()
        az, el, _ = o.raw_to_deg(0.1, 0.06, 0.0)
        self.assertAlmostEqual(el, 37.5 - 52.5 * 0.06 - 2.569, places=6)
        x, y, _ = o.deg_to_raw(az, el, 1.0)
        self.assertAlmostEqual(x, 0.1, places=6)
        self.assertAlmostEqual(y, 0.06, places=6)

    def test_star_result_goes_to_level_not_the_readout_mapping(self):
        from ufodap import calibrate
        p = {"pan_offset": 180.0, "pan_scale": -180.0, "tilt_offset": 37.5, "tilt_scale": -52.5,
             "north_offset_deg": 91.4, "level_offset_deg": 0.0}
        cal = calibrate.Calibrator.__new__(calibrate.Calibrator)
        cal.p, cal.result = p, {"stars": {"d_az": 0.5, "d_el": -2.5}}
        cal.d = type("D", (), {"simulated": False})()
        cal.true_pose = lambda: (0, 0, 30.0, 1.0)
        cal.apply()
        self.assertEqual(p["tilt_offset"], 37.5)
        self.assertAlmostEqual(p["level_offset_deg"], -2.5)
        self.assertAlmostEqual(p["north_offset_deg"], 91.9)


class AircraftByMotion(unittest.TestCase):
    SITE = np.zeros(3)

    def _plane(self, t0=1000.0, hx="A12403", e=-9000.0, n=-21000.0):
        enu = np.array([e, n, 10668.0])
        vel = geo.dir_from_azel(121.7, 0) * 249.0
        return {"hex": hx, "flight": hx, "enu": enu, "vel": vel, "t": t0, "src": "SDR", "sites": {"A": {}},
                "alt_ft": 35000}

    def _seen(self, a, d_az=0.0, d_el=0.0, t0=1000.0, secs=8.0, fps=10, jitter=0.1, seed=3):
        from ufodap import airfusion
        rng = np.random.default_rng(seed)
        ts = t0 + np.arange(0, secs, 1.0 / fps)
        p = airfusion.predicted(a, self.SITE, ts)
        return [(float(t), float(az + d_az + rng.normal(0, jitter)), float(el + d_el + rng.normal(0, jitter)))
                for t, (az, el) in zip(ts, p)]

    def test_a_plane_seen_4_deg_off_is_still_that_plane(self):
        from ufodap import airfusion
        a = self._plane()
        track = self._seen(a, d_az=1.0, d_el=4.0)                   # like tonight: the camera read ~4 deg high
        got, cmp = airfusion.best_match(track, [a], "A", self.SITE, 6.0, 3.0)
        self.assertIs(got, a)
        self.assertAlmostEqual(cmp["d_el"], 4.0, delta=0.15)
        self.assertAlmostEqual(cmp["d_az"], 1.0, delta=0.2)

    def test_something_moving_differently_near_a_plane_is_not_it(self):
        from ufodap import airfusion
        a = self._plane()
        ts = 1000.0 + np.arange(0, 8, 0.1)
        az0, el0 = airfusion.predicted(a, self.SITE, [1000.0])[0]
        track = [(float(t), az0 + 2.0, el0 + 1.0 + 0.4 * (t - 1000.0)) for t in ts]   # climbing, not crossing
        got, why = airfusion.best_match(track, [a], "A", self.SITE, 6.0, 3.0)
        self.assertIsNone(got)
        still = [(float(t), az0 + 3.0, el0) for t in ts]                                # a star, standing still
        self.assertIsNone(airfusion.best_match(still, [a], "A", self.SITE, 6.0, 3.0)[0])

    def test_a_short_track_waits(self):
        from ufodap import airfusion
        a = self._plane()
        got, why = airfusion.best_match(self._seen(a, d_el=3.0, secs=1.5), [a], "A", self.SITE, 6.0, 3.0)
        self.assertIsNone(got)

    def test_two_planes_flying_together_is_ambiguous(self):
        from ufodap import airfusion
        a, b = self._plane(), self._plane(hx="B00001", e=-9100.0, n=-21050.0)
        got, why = airfusion.best_match(self._seen(a, d_el=3.0), [a, b], "A", self.SITE, 6.0, 3.0)
        self.assertIsNone(got)
        self.assertIn("both fit", why)

    def test_planes_measure_the_alignment(self):
        from ufodap import mission as mmod
        m = mmod.Mission.__new__(mmod.Mission)
        m.cfg = config.load(None)
        m.sites_enu = {"A": self.SITE}
        m.air_align, m.air_aligned_at = {}, {}
        dau = type("D", (), {"id": "cam1", "site_id": "A"})()
        for k, (hx, e) in enumerate((("P1", -9000.0), ("P2", 6000.0))):
            a = self._plane(hx=hx, e=e)
            lk = type("L", (), {"id": k, "azel": self._seen(a, d_az=-0.4, d_el=2.6, secs=12, jitter=0.03)})()
            m._learn_alignment(dau, lk, a, lk.azel[-1][0])
        est = m.air_alignment("cam1", 1012.0)
        self.assertEqual(est["planes"], 2)
        self.assertAlmostEqual(est["d_el"], 2.6, delta=0.1)
        self.assertAlmostEqual(est["d_az"], -0.4, delta=0.15)


class PoseBetweenPolls(unittest.TestCase):
    """Past the newest position reading the head is carried on at the speed it was last seen moving. It used
    to be carried on at the commanded speed, but the head starts ~0.5 s after a command, so the pose ran ahead
    and snapped back at the next poll."""

    def _ptz(self):
        from collections import deque
        import threading
        from ufodap.onvif import OnvifPTZ
        o = OnvifPTZ.__new__(OnvifPTZ)
        o.p = {"hfov_wide_deg": 54.0, "max_pan_dps": 100.0, "max_tilt_dps": 40.0}
        o.max_zoom, o.hfov_wide = 25.0, 54.0
        o.lock, o.hist, o.ok, o.raw, o.moving = threading.Lock(), deque(maxlen=120), True, (0, 0, 0), False
        o.last_cmd_t, o.want, o.want_until = 0.0, (0.0, 0.0, 0.0), 0.0
        return o

    def test_a_fresh_command_does_not_move_a_head_that_has_not_started(self):
        o = self._ptz()
        now = time.time()
        o.hist.extend([(now - 0.3, 200.0, 30.0, 1.0), (now - 0.1, 200.0, 30.0, 1.0)])
        o.az, o.el, o.zoom, o.t_status = 200.0, 30.0, 1.0, now - 0.1
        o.want, o.want_until, o.last_cmd_t = (0.5, 0.0, 0.0), now + 0.5, now   # just told to pan at 50 deg/s
        self.assertAlmostEqual(o.status(now)["az"], 200.0, places=6)

    def test_a_moving_head_is_carried_on_at_its_measured_speed(self):
        o = self._ptz()
        now = time.time()
        o.hist.extend([(now - 0.3, 200.0, 30.0, 1.0), (now - 0.1, 200.4, 30.0, 1.0)])   # 2 deg/s
        o.az, o.el, o.zoom, o.t_status = 200.4, 30.0, 1.0, now - 0.1
        self.assertAlmostEqual(o.status(now)["az"], 200.6, places=6)
        self.assertAlmostEqual(o.status(now - 0.2)["az"], 200.2, places=6)              # between polls


class SharpTurnsNeedMoreThanJitter(unittest.TestCase):
    """A plane crawling 0.3 deg/s with jittery, gappy fixes (a faint target the tracker keeps losing) used to
    show many 'sharp turns'. Windows are averaged, legs must beat the scatter, and gaps are not bridged."""

    def _track(self, rate, turn, noise, keep, seed, legs=2, leg_s=4.0, fps=12.5):
        import random
        R = random.Random(seed)
        h, t, az, el, hd = [], 0.0, 200.0, 30.0, 20.0
        for _ in range(legs):
            for _ in range(int(leg_s * fps)):
                t += 1 / fps
                az += rate / fps * math.cos(math.radians(hd)) / math.cos(math.radians(el))
                el += rate / fps * math.sin(math.radians(hd))
                if R.random() < keep:
                    h.append((t, az + R.gauss(0, noise), el + R.gauss(0, noise)))
            hd += turn
        return h

    def test_jittery_straight_tracks_have_no_turns(self):
        from ufodap import geo
        for seed in range(20):
            self.assertEqual(geo.find_sharp_turns(self._track(0.15, 0, 0.02, 0.9, seed, 1, 8), 50, 0.6), [])
            self.assertEqual(geo.find_sharp_turns(self._track(0.3, 0, 0.04, 0.4, seed, 1, 8), 50, 0.6), [])

    def test_a_gap_is_not_a_turn(self):
        from ufodap import geo
        h = [(i * 0.08, 200 + i * 0.008, 30.0) for i in range(60)]
        h += [(6.0 + i * 0.08, 200.7 + i * 0.008, 30.25) for i in range(60)]   # lost for 1.2 s, back 0.25 deg up
        self.assertEqual(geo.find_sharp_turns(h, 50, 0.6), [])

    def test_real_turns_are_still_found(self):
        from ufodap import geo
        for rate, turn, noise, keep in [(0.3, 90, 0.02, 0.9), (1.0, 60, 0.04, 0.5), (3.0, 90, 0.05, 0.5)]:
            found = sum(bool(geo.find_sharp_turns(self._track(rate, turn, noise, keep, s), 50, 0.6))
                        for s in range(20))
            self.assertGreaterEqual(found, 18, (rate, turn))


class SessionSurvivesRestart(unittest.TestCase):
    """A restart (an update, a crash) used to end the live session; it now carries on."""

    def _mission(self, ddir, sim=False):
        from ufodap.mission import Mission
        m = Mission.__new__(Mission)
        m.data_dir, m.rehearsal, m.live, m.session, m.project = ddir, False, False, None, {"name": "t"}
        m.daus = [type("D", (), {"id": "cam1", "simulated": sim, "armed": False, "follow": False, "lock": None})()]
        m.said = []
        m.say = lambda *a, **k: m.said.append(a)
        m.notifier = type("N", (), {"send": lambda *a, **k: None})()
        return m

    def test_resume_keeps_the_session_and_ending_it_clears_it(self):
        with tempfile.TemporaryDirectory() as d:
            a = self._mission(d)
            a.go_live()
            a.session["events"] += 1
            a.session["event_ids"].append("EVT-1")
            a._save_session()
            b = self._mission(d)                       # the program restarts
            b._resume_session()
            self.assertTrue(b.live)
            self.assertEqual(b.session["id"], a.session["id"])
            self.assertEqual(b.session["event_ids"], ["EVT-1"])
            b._write_report = lambda s: None
            b.standby()
            c = self._mission(d)
            c._resume_session()
            self.assertFalse(c.live)

    def test_a_stale_or_different_setup_does_not_resume(self):
        with tempfile.TemporaryDirectory() as d:
            a = self._mission(d)
            a.go_live()
            sim = self._mission(d, sim=True)           # a simulated engine on the same data folder
            sim._resume_session()
            self.assertFalse(sim.live)
            p = os.path.join(d, "live_session.json")
            with open(p) as f:
                s = json.load(f)
            s["saved"] -= 3600
            with open(p, "w") as f:
                json.dump(s, f)
            late = self._mission(d)
            late._resume_session()
            self.assertFalse(late.live)
