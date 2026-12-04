"""ADS-B air traffic, placed in the local frame so each aircraft's az/el from every
site can be compared with tracked targets.

Sources (config adsb.source):
  sim       aircraft from the simulator
  receiver  a second RTL-SDR dongle on 1090 MHz, decoded by dump1090/readsb. UFO DAP
            starts the decoder itself when it can find it, and reads either the
            BaseStation (SBS) feed on port 30003 or the decoder's aircraft.json.
  online    a free community feed (adsb.lol / airplanes.live); no API key. Sends the
            site position rounded to ~1 km. A few seconds behind real time.
  hybrid    receiver first, online fills in whatever the dongle did not hear
  off
"""
import json
import logging
import math
import socket
import subprocess
import threading
import time
import urllib.request
from collections import deque

import numpy as np

from . import geo, sdr

log = logging.getLogger("ufodap.adsb")
KT = 0.514444
FT = 0.3048
NM = 1852.0

ONLINE = {
    "adsb.lol": "https://api.adsb.lol/v2/point/{lat}/{lon}/{nm}",
    "airplanes.live": "https://api.airplanes.live/v2/point/{lat}/{lon}/{nm}",
}


class SBSFeed(threading.Thread):
    """Reads BaseStation 'MSG' lines (TCP 30003) that every dump1090/readsb variant offers."""

    def __init__(self, host, port):
        super().__init__(daemon=True, name="adsb-sbs")
        self.addr = (host, port)
        self.ac = {}
        self.lock = threading.Lock()
        self.running = True
        self.connected = False
        self.msgs = 0
        self.rate = 0.0

    def run(self):
        while self.running:
            try:
                with socket.create_connection(self.addr, timeout=3) as s:
                    s.settimeout(5)
                    self.connected = True
                    buf = b""
                    t0, n0 = time.time(), self.msgs
                    while self.running:
                        try:
                            chunk = s.recv(4096)
                        except socket.timeout:
                            chunk = None  # quiet sky: stay connected
                        if chunk == b"":
                            break
                        if chunk:
                            buf += chunk
                            *lines, buf = buf.split(b"\n")
                            for ln in lines:
                                self.parse(ln.decode("ascii", "replace").strip())
                        now = time.time()
                        if now - t0 >= 2:
                            self.rate = (self.msgs - n0) / (now - t0)
                            t0, n0 = now, self.msgs
            except OSError:
                pass
            self.connected = False
            self.rate = 0.0
            time.sleep(2)

    def parse(self, line):
        f = line.split(",")
        if len(f) < 22 or f[0] != "MSG" or not f[4]:
            return
        self.msgs += 1
        now = time.time()
        num = lambda s: float(s) if s not in ("", None) else None
        with self.lock:
            a = self.ac.setdefault(f[4].upper(), {"hex": f[4].upper()})
            a["seen_t"] = now
            try:
                if f[10].strip():
                    a["flight"] = f[10].strip()
                if num(f[11]) is not None:
                    a["alt_baro"] = num(f[11])
                if num(f[12]) is not None:
                    a["gs"] = num(f[12])
                if num(f[13]) is not None:
                    a["track"] = num(f[13])
                if num(f[14]) is not None and num(f[15]) is not None:
                    a["lat"], a["lon"], a["pos_t"] = num(f[14]), num(f[15]), now
                if num(f[16]) is not None:
                    a["baro_rate"] = num(f[16])
                if f[17].strip():
                    a["squawk"] = f[17].strip()
            except ValueError:
                pass

    def reports(self, max_age=20.0):
        now = time.time()
        out = []
        with self.lock:
            for hx in [h for h, a in self.ac.items() if now - a["seen_t"] > 60]:
                del self.ac[hx]
            for a in self.ac.values():
                if "pos_t" in a and now - a["pos_t"] <= max_age:
                    out.append({**a, "seen_pos": now - a["pos_t"]})
        return out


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
        self.detail = {}
        self.msg_count = 0
        self.last_update = 0.0
        self.sbs = None
        self.proc = None
        self.decoder = ""
        self._online = ([], 0.0, "")
        self._online_fail = 0

    # ------------------------------------------------------------ local receiver
    def _open_local(self):
        """Pick how to hear aircraft on the dongle.

        1. A decoder already serving port 30003 (the operator runs their own): use it.
        2. The built-in decoder, when the RTL-SDR driver library is present (adsb.decoder "auto" or "builtin").
        3. dump1090 / readsb from the tools folder (adsb.decoder "dump1090", or no driver library).
        """
        host, port = self.c.get("sbs_host", "127.0.0.1"), int(self.c.get("sbs_port", 30003))
        want = str(self.c.get("decoder", "auto")).lower()
        external = False
        try:
            socket.create_connection((host, port), timeout=0.5).close()
            external = True
        except OSError:
            pass
        if not external and want in ("auto", "builtin") and sdr.load_library() is not None:
            from .modes import NativeADSB
            feed = NativeADSB(int(self.c.get("device_index", 1)), self.c.get("gain"))
            feed.native = True
            return feed
        self._start_decoder()
        return SBSFeed(host, port)

    def _start_decoder(self):
        """Start dump1090/readsb on the ADS-B dongle unless something already serves port 30003."""
        host, port = self.c.get("sbs_host", "127.0.0.1"), int(self.c.get("sbs_port", 30003))
        try:
            socket.create_connection((host, port), timeout=0.5).close()
            self.decoder = "external decoder"
            return
        except OSError:
            pass
        if not self.c.get("manage_decoder", True) or host not in ("127.0.0.1", "localhost"):
            return
        exe = sdr.find_tool("dump1090", "readsb", "dump1090-fa", "dump1090-mutability",
                            explicit=self.c.get("decoder_exe", ""))
        if not exe:
            self.decoder = "decoder not found (put dump1090.exe in the tools folder)"
            return
        base = exe.replace("\\", "/").rsplit("/", 1)[-1].lower()
        idx = str(int(self.c.get("device_index", 1)))
        if base.startswith("readsb"):
            cmd = [exe, "--device-type", "rtlsdr", "--device", idx, "--net", "--quiet"]
        else:
            cmd = [exe, "--device-index", idx, "--net", "--quiet"]
        if str(self.c.get("gain", "")).strip():
            cmd += ["--gain", str(self.c["gain"])]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         cwd=exe.replace("\\", "/").rsplit("/", 1)[0], creationflags=sdr.NO_WINDOW)
            self.decoder = f"{base} on dongle {idx}"
            log.info("ADS-B decoder started: %s", " ".join(cmd))
        except OSError as e:
            self.decoder = f"decoder failed to start: {e}"

    def _local(self):
        """(reports, ok, note) from the dongle."""
        if self.sbs is None:
            self.sbs = self._open_local()
            self.sbs.start()
        if getattr(self.sbs, "native", False):
            idx = int(self.c.get("device_index", 1))
            self.decoder = f"built-in decoder on dongle {idx}" if self.sbs.connected else self.sbs.error
            if self.sbs.connected:
                pk = self.sbs.dec.peak_db
                hear = "" if pk is None else (f", pulses {pk:.0f} dB over noise" if pk >= 18 else
                                              f", only noise ({pk:.0f} dB) - check the 1090 MHz antenna")
                return self.sbs.reports(), True, f"dongle {idx}, {self.sbs.rate:.1f} msg/s{hear}"
            return [], False, self.sbs.error or "starting the dongle"
        if self.proc and self.proc.poll() is not None:
            note = f"decoder exited (code {self.proc.returncode}) - is dongle {self.c.get('device_index', 1)} plugged in and free?"
            self.proc = None
            self.decoder = note
        if self.sbs.connected:
            return self.sbs.reports(), True, f"{self.sbs.rate:.0f} msg/s"
        url = self.c.get("url")
        if url:  # an existing readsb/tar1090 install that only serves JSON
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    return json.load(r).get("aircraft", []), True, "aircraft.json"
            except Exception:
                pass
        return [], False, self.decoder or "no decoder on port 30003"

    # ------------------------------------------------------------ online
    def _fetch_online(self):
        reports, t_last, note = self._online
        now = time.time()
        wait = float(self.c.get("online_poll_s", 5)) * (1 + min(self._online_fail, 5) * 2)
        if now - t_last < wait:
            return reports, bool(note.startswith("ok")), note
        lat0, lon0, _ = self.ref
        nm = int(min(250, max(5, self.c["radius_km"] * 1000 / NM)))
        order = [self.c.get("online_provider", "adsb.lol")] + [p for p in ONLINE if p != self.c.get("online_provider")]
        err = ""
        for name in order:
            if name not in ONLINE:
                continue
            url = ONLINE[name].format(lat=f"{lat0:.2f}", lon=f"{lon0:.2f}", nm=nm)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "skywatch-client/1.0", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=6) as r:
                    acs = json.load(r).get("ac") or []
                self._online = (acs, now, f"ok {name}")
                self._online_fail = 0
                return acs, True, f"ok {name}"
            except Exception as e:
                err = f"{name}: {str(e)[:50]}"
        self._online_fail += 1
        stale = reports if now - t_last < 30 else []
        self._online = (stale, now, err)
        return stale, False, err

    # ------------------------------------------------------------ loop
    def run(self):
        src = {"dump1090": "receiver"}.get(self.c["source"], self.c["source"])
        if src == "off":
            self.status = "off"
            return
        while self.running:
            try:
                if src == "sim":
                    reports = [{**a, "src": "SIM"} for a in (self.world.aircraft_reports(*self.ref) if self.world else [])]
                    self.status = "SIM FEED"
                else:
                    reports, parts = [], []
                    lok = ook = None
                    if src in ("receiver", "hybrid"):
                        loc, lok, lnote = self._local()
                        reports += [{**a, "src": "SDR"} for a in loc]
                        parts.append(f"1090 MHz {lnote}" if lok else f"SDR: {lnote}")
                    if src in ("online", "hybrid"):
                        onl, ook, onote = self._fetch_online()
                        have = {(a.get("hex") or "").upper().lstrip("~") for a in reports}
                        reports += [{**a, "src": "NET"} for a in onl if (a.get("hex") or "").upper().lstrip("~") not in have]
                        parts.append(f"online {onote[3:]}" if ook else f"online: {onote}")
                    self.detail = {"local_ok": lok, "online_ok": ook, "decoder": self.decoder,
                                   "msg_rate": round(self.sbs.rate, 1) if self.sbs else None}
                    if lok or ook:
                        self.status = "LIVE · " + " + ".join(p for p in parts)
                    else:
                        self.status = "no feed (" + "; ".join(parts) + ")"
                self._ingest(reports)
            except Exception as e:
                self.status = f"no feed ({str(e)[:60]})"
            time.sleep(self.c["poll_s"])
        self.close()

    def close(self):
        if self.sbs:
            self.sbs.running = False
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc = None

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
            hx = (a.get("hex") or "?").upper()
            rec = {
                "hex": hx, "flight": (a.get("flight") or "").strip() or hx, "lat": a["lat"], "lon": a["lon"],
                "alt_ft": alt, "gs_kt": a.get("gs") or 0, "track": trk, "squawk": a.get("squawk", ""),
                "rssi": a.get("rssi"), "enu": enu, "vel": vel, "t": now - (a.get("seen_pos") or a.get("seen") or 0),
                "src": a.get("src", ""), "type": a.get("t") or a.get("type_code") or "", "sites": {},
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
            # Online positions can be several seconds old: extrapolate further, and allow a wider match.
            lim, tol = (20.0, max_deg * 1.6) if a.get("src") == "NET" else (5.0, max_deg)
            p = a["enu"] + a["vel"] * max(0.0, min(lim, t - a["t"]))
            aaz, ael, rng = geo.azel_range(spos, p)
            sep = geo.ang_sep(az, el, aaz, ael)
            if sep <= tol and (best is None or sep < best[1]):
                best = (a, sep, rng)
        return best

    def nearest_3d(self, enu, max_m=1500.0):
        best = None
        with self.lock:
            acs = list(self.aircraft.values())
        for a in acs:
            p = a["enu"] + a["vel"] * max(0.0, min(20.0 if a.get("src") == "NET" else 5.0, time.time() - a["t"]))
            d = float(np.linalg.norm(p - enu))
            if d <= max_m and (best is None or d < best[1]):
                best = (a, d)
        return best
