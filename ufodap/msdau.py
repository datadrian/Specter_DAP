"""Reader for the UFODAP MultiSensor unit (MSDAU): the Raspberry Pi mounted with a camera.

The unit carries a GPS receiver, a Sense HAT (magnetometer, accelerometer, gyro, temperature, humidity,
pressure) and usually an RTL-SDR. Its own program answers on TCP port 1500: one ZeroMQ request, one reply,
both packed with msgpack. No login. Only one program may poll a unit at a time, so one link per unit is
shared by the sensor panel, the RF scanner and the GPS read-out. Close Mission Control while UFO DAP uses it.

Request : (command, trig1, trig2, trig3, trig4, f_min_mhz, f_max_mhz, gain, sea_level_hpa, station_alt_m)
Reply   : (count, sensor_json, sweep_no, power_db[], freq_hz[], sdr_present)
"""
import concurrent.futures as cf
import ipaddress
import json
import logging
import math
import socket
import threading
import time

import numpy as np

log = logging.getLogger("ufodap.msdau")
PORT = 1500

FIELDS = [
    ("mag_total_ut", "MAG |B|", "µT"), ("mag_x", "MAG X", "µT"), ("mag_y", "MAG Y", "µT"), ("mag_z", "MAG Z", "µT"),
    ("accel_g", "ACCEL |g|", "g"), ("gyro_dps", "ROTATION", "°/s"), ("tilt_deg", "TILT", "°"),
    ("temp_c", "TEMP (IN BOX)", "°C"), ("humidity_pct", "HUMIDITY", "%"), ("pressure_hpa", "PRESSURE", "hPa"),
]


def parse(reply):
    """Turn one reply into {sensors, gps, time_text, triggered, sweep, freqs_mhz, power_db, sdr}."""
    count, sensor_json, sweep, power, freqs, *rest = reply
    d = json.loads(sensor_json) if isinstance(sensor_json, (str, bytes)) else dict(sensor_json or {})
    xyz = lambda k: tuple(float((d.get(k) or {}).get(a, 0.0)) for a in "xyz")
    s = {}
    mx, my, mz = xyz("compass")
    if mx or my or mz:
        s.update(mag_x=mx, mag_y=my, mag_z=mz, mag_total_ut=math.sqrt(mx * mx + my * my + mz * mz))
    ax, ay, az = xyz("accelraw")
    if ax or ay or az:
        g = math.sqrt(ax * ax + ay * ay + az * az)
        s["accel_g"] = g
        # how far the box's "down" has moved from where gravity pulls hardest on its axes
        s["tilt_deg"] = math.degrees(math.acos(max(-1.0, min(1.0, max(abs(ax), abs(ay), abs(az)) / g)))) if g else 0.0
    gx, gy, gz = xyz("gyro")
    s["gyro_dps"] = math.degrees(math.sqrt(gx * gx + gy * gy + gz * gz))      # the Sense HAT reports rad/s
    for key, src in (("temp_c", "temperature"), ("humidity_pct", "humidity"), ("pressure_hpa", "pressure")):
        v = d.get(src)
        if isinstance(v, (int, float)) and v:
            s[key] = float(v)
    if 20.0 < s.get("pressure_hpa", 0.0) < 40.0:          # the unit reports inches of mercury
        s["pressure_hpa"] *= 33.8639
    lat, lon, alt = (float(d.get(k) or 0.0) for k in ("latitude", "longitude", "altitude"))
    text = str(d.get("time", ""))
    fix = bool(lat or lon) and "no gps" not in text.lower()
    f = np.asarray(freqs, float) / 1e6
    p = np.asarray(power, float)
    if f.size != p.size:
        f, p = f[:0], p[:0]
    return {"sensors": s, "gps": {"fix": fix, "lat": lat, "lon": lon, "alt_m": alt}, "time_text": text,
            "triggered": bool(d.get("triggered")), "orientation": d.get("orientation") or {},
            "sweep": int(sweep or 0), "freqs_mhz": f, "power_db": p, "sdr": bool(rest[0]) if rest else bool(f.size)}


class MsdauLink(threading.Thread):
    def __init__(self, host, port=PORT, poll_s=1.0):
        super().__init__(daemon=True, name=f"msdau-{host}")
        self.host, self.port, self.poll_s = host, int(port), poll_s
        self.lock = threading.Lock()
        self.running = True
        self.connected = False
        self.status = "connecting"
        self.rf = (400.0, 500.0, 40.0)
        self.latest = None            # last parse() result
        self.t_ok = 0.0
        self.replies = 0
        self.t_sweep, self.sweep_s = 0.0, None

    def set_rf(self, f0, f1, gain):
        self.rf = (float(f0), float(f1), float(gain))

    def run(self):
        try:
            import msgpack
            import msgpack_numpy as m
            import zmq
        except ImportError as e:
            self.status = f"needs Python packages pyzmq, msgpack, msgpack-numpy ({e.name} missing)"
            return
        ctx, sock = zmq.Context.instance(), None
        while self.running:
            try:
                if sock is None:
                    sock = ctx.socket(zmq.REQ)
                    sock.setsockopt(zmq.LINGER, 0)
                    sock.RCVTIMEO, sock.SNDTIMEO = 6000, 3000
                    sock.connect(f"tcp://{self.host}:{self.port}")
                f0, f1, gain = self.rf
                sock.send(msgpack.packb(("Data Request", 5.0, 5.0, 7.0, 5.0, f0, f1, gain, 1013.25, 0.0),
                                        default=m.encode, use_bin_type=True))
                r = parse(msgpack.unpackb(sock.recv(), object_hook=m.decode, use_list=False,
                                          max_bin_len=50000000, raw=False))
                now = time.time()
                with self.lock:
                    if self.latest is not None and r["sweep"] != self.latest["sweep"]:
                        if self.t_sweep:
                            self.sweep_s = now - self.t_sweep
                        self.t_sweep = now
                    self.latest, self.t_ok, self.connected = r, now, True
                    self.replies += 1
                    self.status = "ONLINE" + ("" if r["gps"]["fix"] else " (no GPS fix)")
                time.sleep(self.poll_s)
            except Exception as e:            # a request/reply socket cannot be reused after a miss
                self.connected = False
                self.status = f"no answer from {self.host}:{self.port} ({type(e).__name__})"
                if sock is not None:
                    sock.close()
                    sock = None
                for _ in range(20):
                    if not self.running:
                        break
                    time.sleep(0.1)
        if sock is not None:
            sock.close()

    def snapshot(self):
        with self.lock:
            r = self.latest
            out = {"host": self.host, "connected": self.connected, "status": self.status, "replies": self.replies,
                   "age_s": round(time.time() - self.t_ok, 1) if self.t_ok else None}
            if r:
                out.update(gps=r["gps"], time_text=r["time_text"], sdr=r["sdr"], unit_triggered=r["triggered"],
                           orientation={k: round(float(v), 1) for k, v in r["orientation"].items()
                                        if isinstance(v, (int, float))},
                           sweep_s=round(self.sweep_s, 1) if self.sweep_s else None)
            return out


_links = {}
_links_lock = threading.Lock()


def link_for(cfg):
    """The one shared link to the configured unit (started on first use); None when no address is set."""
    c = cfg.get("msdau") or {}
    host = str(c.get("host") or "").strip()
    if not host:
        return None
    key = (host, int(c.get("port", PORT)))
    with _links_lock:
        for k, ln in list(_links.items()):
            if k != key:                       # the address changed: let the old one go
                ln.running = False
                del _links[k]
        if key not in _links or not _links[key].is_alive():
            _links[key] = MsdauLink(*key)
            _links[key].start()
        return _links[key]


def snapshot_for(cfg):
    host = str((cfg.get("msdau") or {}).get("host") or "").strip()
    ln = _links.get((host, int((cfg.get("msdau") or {}).get("port", PORT)))) if host else None
    return ln.snapshot() if ln else {"host": host, "connected": False, "status": "not in use" if host else "not set"}


def scan(local_ips, timeout=0.5):
    """Addresses on this PC's local networks that accept a connection on the unit's port."""
    hosts = []
    for ip in local_ips:
        net = ipaddress.ip_network(ip + "/24", strict=False)
        hosts += [(str(h), ip) for h in net.hosts() if str(h) != ip]

    def open_(h):
        with socket.socket() as s:
            s.settimeout(timeout)
            try:
                s.bind((h[1], 0))
            except OSError:
                pass
            return s.connect_ex((h[0], PORT)) == 0
    with cf.ThreadPoolExecutor(128) as ex:
        return [h[0] for h, ok in zip(hosts, ex.map(open_, hosts)) if ok]
