"""ADS-B air traffic: from an SDR decoder (readsb / dump1090 / tar1090 aircraft.json)
or from the simulator. Each aircraft is placed in the local frame so its az/el from
every site can be compared to tracked targets for identification.
"""
import json
import logging
import math
import threading
import time
import urllib.request
from collections import deque

import numpy as np

from . import geo

log = logging.getLogger("ufodap.adsb")
KT = 0.514444
FT = 0.3048


class ADSBReceiver(threading.Thread):
    def __init__(self, cfg, ref_ll, sites_enu, world=None):
        super().__init__(daemon=True, name="adsb")
        self.c = cfg["adsb"]
        self.ref = ref_ll  # (lat0, lon0, alt0) of the world origin (site A)
        self.sites = sites_enu
        self.world = world
        self.lock = threading.Lock()
        self.aircraft = {}
        self.trails = {}
        self.running = True
        self.status = "starting"
        self.msg_count = 0
        self.last_update = 0.0

    def run(self):
        src = self.c["source"]
        if src == "off":
            self.status = "off"
            return
        while self.running:
            try:
                if src == "sim":
                    reports = self.world.aircraft_reports(*self.ref) if self.world else []
                else:
                    with urllib.request.urlopen(self.c["url"], timeout=3) as r:
                        reports = json.load(r).get("aircraft", [])
                self._ingest(reports)
                self.status = "SIM FEED" if src == "sim" else "LIVE 1090 MHz"
            except Exception as e:
                self.status = f"no feed ({str(e)[:60]})"
            time.sleep(self.c["poll_s"])

    def _ingest(self, reports):
        now = time.time()
        lat0, lon0, alt0 = self.ref
        seen = {}
        for a in reports:
            if a.get("lat") is None or a.get("lon") is None:
                continue
            alt = a.get("alt_geom") or a.get("alt_baro")
            if not isinstance(alt, (int, float)):
                alt = 0 if a.get("alt_baro") == "ground" else 10000
            enu = geo.enu_from_ll(a["lat"], a["lon"], alt * FT, lat0, lon0, alt0)
            if math.hypot(enu[0], enu[1]) > self.c["radius_km"] * 1000:
                continue
            gs = (a.get("gs") or 0) * KT
            trk = a.get("track") or 0.0
            vel = geo.dir_from_azel(trk, 0) * gs
            vel[2] = (a.get("baro_rate") or a.get("geom_rate") or 0) * FT / 60.0
            hx = a.get("hex", "?").upper()
            rec = {
                "hex": hx, "flight": (a.get("flight") or "").strip() or hx, "lat": a["lat"], "lon": a["lon"],
                "alt_ft": alt, "gs_kt": a.get("gs") or 0, "track": trk, "squawk": a.get("squawk", ""),
                "rssi": a.get("rssi"), "enu": enu, "vel": vel, "t": now - (a.get("seen_pos") or a.get("seen") or 0),
                "sites": {},
            }
            for sid, spos in self.sites.items():
                az, el, rng = geo.azel_range(spos, enu)
                rec["sites"][sid] = {"az": az, "el": el, "range_m": rng}
            seen[hx] = rec
        with self.lock:
            self.aircraft = seen
            for hx, rec in seen.items():
                self.trails.setdefault(hx, deque(maxlen=90)).append(rec["enu"][:2].tolist())
            for hx in list(self.trails):
                if hx not in seen:
                    del self.trails[hx]
            self.msg_count += len(seen)
            self.last_update = now

    def snapshot(self):
        with self.lock:
            return list(self.aircraft.values()), {k: list(v) for k, v in self.trails.items()}

    def match(self, site_id, az, el, t=None, max_deg=None):
        """Nearest aircraft to a sight line from site_id, extrapolated to time t."""
        t = t or time.time()
        max_deg = max_deg if max_deg is not None else self.c["match_deg"]
        spos = self.sites[site_id]
        best = None
        with self.lock:
            acs = list(self.aircraft.values())
        for a in acs:
            p = a["enu"] + a["vel"] * max(0.0, min(5.0, t - a["t"]))
            aaz, ael, rng = geo.azel_range(spos, p)
            sep = geo.ang_sep(az, el, aaz, ael)
            if sep <= max_deg and (best is None or sep < best[1]):
                best = (a, sep, rng)
        return best

    def nearest_3d(self, enu, max_m=1500.0):
        best = None
        with self.lock:
            acs = list(self.aircraft.values())
        for a in acs:
            p = a["enu"] + a["vel"] * max(0.0, min(5.0, time.time() - a["t"]))
            d = float(np.linalg.norm(p - enu))
            if d <= max_m and (best is None or d < best[1]):
                best = (a, d)
        return best
