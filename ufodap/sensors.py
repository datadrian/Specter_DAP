"""Environmental sensor package (magnetometer, EMF, radiation, met), weather, and sun/moon.

Sensor source "serial" reads one JSON object per line from a microcontroller, e.g.
{"mag_x":21.3,"mag_y":4.9,"mag_z":-41.8,"emf_mg":0.4,"rad_cpm":17,"temp_c":11.2,...}
"""
import json
import logging
import math
import random
import threading
import time
import urllib.request
from collections import deque

log = logging.getLogger("ufodap.sensors")

FIELDS = [
    ("mag_total_ut", "MAG |B|", "µT"), ("mag_x", "MAG X", "µT"), ("mag_y", "MAG Y", "µT"), ("mag_z", "MAG Z", "µT"),
    ("emf_mg", "EMF", "mG"), ("rad_cpm", "RADIATION", "CPM"), ("temp_c", "AIR TEMP", "°C"),
    ("humidity_pct", "HUMIDITY", "%"), ("pressure_hpa", "PRESSURE", "hPa"), ("ir_sky_c", "IR SKY", "°C"),
    ("sound_db", "ACOUSTIC", "dBA"),
]


class EnvSensors(threading.Thread):
    def __init__(self, cfg):
        super().__init__(daemon=True, name="sensors")
        self.c = cfg["sensors"]
        self.lock = threading.Lock()
        self.history = deque(maxlen=900)
        self.latest = {}
        self.triggers = deque(maxlen=50)
        self.active_trigger = None
        self.running = True
        self.status = "starting"
        self.rng = random.Random(5)
        self.sim_state = {"temp": 11.0, "hum": 38.0, "pres": 1016.0, "dist": 0.0, "dist_v": 0.0}
        self.sim_disturb = 0

    def run(self):
        src = self.c["source"]
        if src == "off":
            self.status = "off"
            return
        if src == "serial" and self.c.get("serial_port"):
            try:
                self._serial_loop()
                return
            except Exception as e:
                log.warning("serial sensors unavailable (%s); using simulator", e)
        self.status = "SIM SENSOR PKG"
        while self.running:
            self._ingest(self._sim())
            time.sleep(self.c["interval_s"])

    def _serial_loop(self):
        import serial  # pyserial, optional
        with serial.Serial(self.c["serial_port"], self.c["baud"], timeout=2) as s:
            self.status = f"SERIAL {self.c['serial_port']}"
            while self.running:
                line = s.readline().decode("utf-8", "replace").strip()
                if line.startswith("{"):
                    try:
                        self._ingest(json.loads(line))
                    except ValueError:
                        pass

    def disturb(self, strength=1.0):
        self.sim_disturb = int(8 * strength)

    def _sim(self):
        r, s = self.rng, self.sim_state
        s["temp"] += r.gauss(0, 0.02) - (s["temp"] - 10.5) * 0.001
        s["hum"] = min(99, max(5, s["hum"] + r.gauss(0, 0.05)))
        s["pres"] += r.gauss(0, 0.01)
        spike = 0.0
        if self.sim_disturb > 0:
            spike = 2.5 * math.sin(self.sim_disturb / 8 * math.pi)
            self.sim_disturb -= 1
        elif r.random() < 1 / 900:
            self.sim_disturb = 8
        bx = 22.1 + r.gauss(0, 0.04) + spike * 0.6
        by = 4.8 + r.gauss(0, 0.04) + spike * 0.3
        bz = -41.6 + r.gauss(0, 0.04) - spike * 0.7
        return {
            "mag_x": bx, "mag_y": by, "mag_z": bz, "emf_mg": abs(0.35 + r.gauss(0, 0.05) + abs(spike) * 0.8),
            "rad_cpm": float(sum(1 for _ in range(60) if r.random() < 0.3)), "temp_c": s["temp"],
            "humidity_pct": s["hum"], "pressure_hpa": s["pres"], "ir_sky_c": -24.0 + r.gauss(0, 0.3),
            "sound_db": 31 + abs(r.gauss(0, 2.5)),
        }

    def _ingest(self, d):
        now = time.time()
        if "mag_total_ut" not in d and all(k in d for k in ("mag_x", "mag_y", "mag_z")):
            d["mag_total_ut"] = math.sqrt(d["mag_x"] ** 2 + d["mag_y"] ** 2 + d["mag_z"] ** 2)
        d = {k: round(float(v), 3) for k, v in d.items() if isinstance(v, (int, float))}
        with self.lock:
            trig = None
            if len(self.history) > 20:
                for key, thr in self.c["triggers"].items():
                    if key not in d:
                        continue
                    recent = sorted(h[1].get(key, d[key]) for h in list(self.history)[-60:])
                    base = recent[len(recent) // 2]
                    dev = d[key] - base if key != "rad_cpm" else d[key]
                    if abs(dev) > thr if key != "rad_cpm" else dev > thr:
                        trig = {"t": now, "sensor": key, "value": d[key], "baseline": round(base, 3),
                                "deviation": round(dev, 3)}
                        break
            self.active_trigger = trig
            if trig and (not self.triggers or now - self.triggers[-1]["t"] > 10):
                self.triggers.append(trig)
            self.latest = d
            self.history.append((now, d))

    def snapshot(self, n=180):
        with self.lock:
            hist = list(self.history)[-n:]
            return {
                "status": self.status, "latest": self.latest, "active": self.active_trigger,
                "triggers": list(self.triggers)[-6:], "fields": FIELDS, "thresholds": self.c["triggers"],
                "series": {k: [round(h[1].get(k, 0), 3) for h in hist] for k, _, _ in FIELDS},
            }

    def rows_since(self, t0):
        with self.lock:
            return [(t, d) for t, d in self.history if t >= t0]


class Weather(threading.Thread):
    def __init__(self, cfg, lat, lon):
        super().__init__(daemon=True, name="weather")
        self.c = cfg["weather"]
        self.lat, self.lon = lat, lon
        self.current = {}
        self.status = "starting"
        self.running = True
        self.rng = random.Random(3)
        self.history = deque(maxlen=500)

    def run(self):
        while self.running:
            try:
                if self.c["source"] == "open-meteo":
                    self.current = self._fetch()
                    self.status = "OPEN-METEO"
                    wait = self.c["poll_s"]
                else:
                    self.current = self._sim()
                    self.status = "SIM WX"
                    wait = 15
                self.history.append((time.time(), dict(self.current)))
            except Exception as e:
                self.status = f"wx error {str(e)[:50]}"
                wait = 120
            for _ in range(int(wait)):
                if not self.running:
                    return
                time.sleep(1)

    def _fetch(self):
        q = ("temperature_2m,relative_humidity_2m,wind_speed_10m,wind_direction_10m,wind_gusts_10m,"
             "cloud_cover,visibility,pressure_msl,weather_code")
        url = (f"https://api.open-meteo.com/v1/forecast?latitude={self.lat:.3f}&longitude={self.lon:.3f}"
               f"&current={q}&wind_speed_unit=kn")
        with urllib.request.urlopen(url, timeout=8) as r:
            c = json.load(r)["current"]
        return {"temp_c": c["temperature_2m"], "humidity_pct": c["relative_humidity_2m"],
                "wind_kt": c["wind_speed_10m"], "wind_dir": c["wind_direction_10m"], "gust_kt": c["wind_gusts_10m"],
                "cloud_pct": c["cloud_cover"], "visibility_km": round(c["visibility"] / 1000, 1),
                "pressure_hpa": c["pressure_msl"], "code": c["weather_code"]}

    def _sim(self):
        r = self.rng
        prev = self.current or {"wind_kt": 7.0, "wind_dir": 230.0, "cloud_pct": 12.0}
        wind = max(0, prev["wind_kt"] + r.gauss(0, 0.6))
        return {"temp_c": round(10.8 + r.gauss(0, 0.2), 1), "humidity_pct": round(37 + r.gauss(0, 1), 0),
                "wind_kt": round(wind, 1), "wind_dir": round((prev["wind_dir"] + r.gauss(0, 4)) % 360, 0),
                "gust_kt": round(wind * 1.4 + abs(r.gauss(0, 1)), 1),
                "cloud_pct": round(min(100, max(0, prev["cloud_pct"] + r.gauss(0, 2))), 0),
                "visibility_km": 16.0, "pressure_hpa": round(1016 + r.gauss(0, 0.3), 1), "code": 0}


# ---------------------------------------------------------------- sun & moon
def _days(t):
    return t / 86400.0 + 2440587.5 - 2451545.0


def _radec_to_azel(ra, dec, t, lat, lon):
    d = _days(t)
    gmst = (280.46061837 + 360.98564736629 * d) % 360
    ha = math.radians((gmst + lon - math.degrees(ra)) % 360)
    la = math.radians(lat)
    el = math.asin(math.sin(la) * math.sin(dec) + math.cos(la) * math.cos(dec) * math.cos(ha))
    az = math.atan2(-math.sin(ha), math.tan(dec) * math.cos(la) - math.sin(la) * math.cos(ha))
    return math.degrees(az) % 360, math.degrees(el)


def sun_azel(t, lat, lon):
    d = _days(t)
    g = math.radians((357.529 + 0.98560028 * d) % 360)
    q = (280.459 + 0.98564736 * d) % 360
    L = math.radians(q + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    e = math.radians(23.439 - 0.00000036 * d)
    ra = math.atan2(math.cos(e) * math.sin(L), math.cos(L))
    dec = math.asin(math.sin(e) * math.sin(L))
    return _radec_to_azel(ra, dec, t, lat, lon)


def moon_azel(t, lat, lon):
    """Low-precision lunar position (~1 deg) and illuminated fraction."""
    d = _days(t)
    L = math.radians((218.316 + 13.176396 * d) % 360)
    M = math.radians((134.963 + 13.064993 * d) % 360)
    F = math.radians((93.272 + 13.229350 * d) % 360)
    lam = L + math.radians(6.289) * math.sin(M)
    beta = math.radians(5.128) * math.sin(F)
    e = math.radians(23.439)
    ra = math.atan2(math.sin(lam) * math.cos(e) - math.tan(beta) * math.sin(e), math.cos(lam))
    dec = math.asin(math.sin(beta) * math.cos(e) + math.cos(beta) * math.sin(e) * math.sin(lam))
    az, el = _radec_to_azel(ra, dec, t, lat, lon)
    g = math.radians((357.529 + 0.98560028 * d) % 360)
    sun_lon = math.radians((280.459 + 0.98564736 * d) % 360 + 1.915 * math.sin(g))
    elong = math.acos(max(-1, min(1, math.cos(beta) * math.cos(lam - sun_lon))))
    illum = (1 - math.cos(elong)) / 2
    return az, el, illum
