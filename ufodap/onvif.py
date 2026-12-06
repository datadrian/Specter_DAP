"""Minimal ONVIF client (raw SOAP + WS-UsernameToken) and a PTZ head built on it.

Only the calls a tracker needs: device info, profiles, PTZ status, continuous move,
absolute move and stop. Needs nothing beyond the standard library.
"""
import base64
import datetime
import hashlib
import logging
import os
import re
import threading
from collections import deque
import time
import urllib.error
import urllib.request

from . import geo

log = logging.getLogger("ufodap.onvif")

NS_PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
NS_TT = "http://www.onvif.org/ver10/schema"


class OnvifError(Exception):
    pass


class OnvifClient:
    def __init__(self, host, port, user, password, timeout=3.0):
        self.base = f"http://{host}:{port}/onvif"
        self.user, self.password, self.timeout = user, password, timeout
        self.clock_offset = None        # camera clock minus ours; a login is time-stamped and must use the camera's

    def camera_time(self):
        """The camera's own UTC clock. Needs no login. None if it will not say."""
        env = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
               '<GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/></s:Body></s:Envelope>')
        req = urllib.request.Request(f"{self.base}/device_service", env.encode(),
                                     {"Content-Type": "application/soap+xml; charset=utf-8"})
        try:
            x = urllib.request.urlopen(req, timeout=self.timeout).read().decode("utf-8", "replace")
            u = x[x.index("UTCDateTime"):]
            v = [int(re.search(rf"<[^>]*{t}>(\d+)<", u)[1]) for t in ("Year", "Month", "Day", "Hour", "Minute", "Second")]
            return datetime.datetime(*v, tzinfo=datetime.timezone.utc)
        except (OSError, ValueError, TypeError):
            return None

    def _now(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        if self.clock_offset is None:
            t = self.camera_time()
            if t is None:
                return now              # ask again next call
            self.clock_offset = t - now
            if abs(self.clock_offset.total_seconds()) < 5:
                self.clock_offset = datetime.timedelta(0)
        return now + self.clock_offset

    def _security(self):
        nonce = os.urandom(16)
        created = self._now().strftime("%Y-%m-%dT%H:%M:%S.000Z")
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()).decode()
        return (
            '<s:Header><Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/'
            'oasis-200401-wss-wssecurity-secext-1.0.xsd"><UsernameToken>'
            f"<Username>{self.user}</Username>"
            '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0'
            f'#PasswordDigest">{digest}</Password>'
            '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0'
            f'#Base64Binary">{base64.b64encode(nonce).decode()}</Nonce>'
            '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
            f"{created}</Created></UsernameToken></Security></s:Header>"
        )

    def call(self, service, body):
        env = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
               f"{self._security()}<s:Body>{body}</s:Body></s:Envelope>")
        req = urllib.request.Request(f"{self.base}/{service}", env.encode(),
                                     {"Content-Type": "application/soap+xml; charset=utf-8"})
        try:
            return urllib.request.urlopen(req, timeout=self.timeout).read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise OnvifError(f"HTTP {e.code}: {e.read()[:300]!r}") from e
        except OSError as e:
            raise OnvifError(str(e)) from e

    def device_info(self):
        x = self.call("device_service", '<GetDeviceInformation xmlns="http://www.onvif.org/ver10/device/wsdl"/>')
        get = lambda tag: (re.search(rf"<[^>]*{tag}>([^<]*)<", x) or [None, ""])[1]
        return {k: get(k) for k in ("Manufacturer", "Model", "FirmwareVersion", "SerialNumber", "HardwareId")}

    def profiles(self):
        x = self.call("media_service", '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>')
        return re.findall(r'Profiles[^>]*token="([^"]+)"', x)

    def ptz_status(self, profile):
        x = self.call("ptz_service", f'<GetStatus xmlns="{NS_PTZ}"><ProfileToken>{profile}</ProfileToken></GetStatus>')
        pt = re.search(r'PanTilt[^>]*x="([-\d.eE]+)"[^>]*y="([-\d.eE]+)"', x)
        zm = re.search(r'Zoom[^>]*x="([-\d.eE]+)"', x)
        mv = re.findall(r"<tt:(PanTilt|Zoom)>(\w+)</tt:", x)
        if not pt:
            raise OnvifError("no PTZ position in status")
        moving = any(state.upper() == "MOVING" for _, state in mv)
        return float(pt[1]), float(pt[2]), float(zm[1]) if zm else 0.0, moving

    def continuous_move(self, profile, vx, vy, vz=0.0, timeout_s=1.0):
        body = (f'<ContinuousMove xmlns="{NS_PTZ}"><ProfileToken>{profile}</ProfileToken><Velocity>'
                f'<PanTilt xmlns="{NS_TT}" x="{vx:.4f}" y="{vy:.4f}"/><Zoom xmlns="{NS_TT}" x="{vz:.4f}"/>'
                f"</Velocity><Timeout>PT{timeout_s:.1f}S</Timeout></ContinuousMove>")
        self.call("ptz_service", body)

    def absolute_move(self, profile, x, y, z):
        body = (f'<AbsoluteMove xmlns="{NS_PTZ}"><ProfileToken>{profile}</ProfileToken><Position>'
                f'<PanTilt xmlns="{NS_TT}" x="{x:.5f}" y="{y:.5f}"/><Zoom xmlns="{NS_TT}" x="{z:.5f}"/>'
                "</Position></AbsoluteMove>")
        self.call("ptz_service", body)

    def stop(self, profile):
        self.call("ptz_service", f'<Stop xmlns="{NS_PTZ}"><ProfileToken>{profile}</ProfileToken>'
                                 "<PanTilt>true</PanTilt><Zoom>true</Zoom></Stop>")


class OnvifPTZ:
    """PTZ head with the same interface as SimPTZ, driven by a worker thread.

    Commands are rate limited and always carry a short ONVIF timeout, so the head
    stops by itself if this program stalls or dies.
    """

    def __init__(self, cam_cfg):
        p, r, o = cam_cfg["ptz"], cam_cfg["rtsp"], cam_cfg["onvif"]
        self.p = p
        self.client = OnvifClient(r["host"], o["port"], r["user"], r["password"])
        self.profile = o.get("profile")
        self.max_zoom = p["max_zoom"]
        self.hfov_wide = p["hfov_wide_deg"]
        h = p["home"]
        self.home = (h["az"], h["el"], h["zoom"])
        self.kind = "ONVIF"
        self.ok = False
        self.error = ""
        self.info = {}
        self.lock = threading.Lock()
        self.raw = (0.0, 0.0, 0.0)
        self.az = self.el = 0.0
        self.zoom = 1.0
        self.moving = False
        self.t_status = 0.0
        self.want = (0.0, 0.0, 0.0)
        self.want_until = 0.0
        self.sent = (0.0, 0.0, 0.0)
        self.sent_t = 0.0
        self.last_cmd_t = 0.0
        self.pending_abs = None
        self.pending_stop = False
        self.hist = deque(maxlen=120)  # (t, az, el, zoom) from status polls, for looking up past poses
        self.poll_ms = 0.0
        self.errors = 0
        self.running = True
        # Position polls run on their own thread and connection: queued behind move commands (each takes ~170 ms
        # while the head moves) they fell to ~2.5 a second just when the pose changes fastest.
        self.poll_client = OnvifClient(r["host"], o["port"], r["user"], r["password"])
        self.thread = threading.Thread(target=self._loop, daemon=True, name="onvif-ptz")
        self.thread.start()
        self.poll_thread = threading.Thread(target=self._poll_loop, daemon=True, name="onvif-pose")
        self.poll_thread.start()

    # ------------------------------------------------------------ mapping
    def raw_to_deg(self, x, y, z):
        p = self.p
        pan = p["pan_offset"] + p["pan_scale"] * x
        tilt = p["tilt_offset"] + p["tilt_scale"] * y + p.get("level_offset_deg", 0.0)
        zmin = p.get("zoom_min_raw", 0.0)
        zf = 1.0 + (self.max_zoom - 1.0) * max(0.0, (z - zmin) / max(1e-6, 1.0 - zmin))
        return (pan + p["north_offset_deg"]) % 360.0, tilt, zf

    def deg_to_raw(self, az, el, zf):
        p = self.p
        pan = geo.wrap180(az - p["north_offset_deg"] - p["pan_offset"]) / p["pan_scale"]
        if abs(pan) > 1:
            pan = geo.wrap180((az - p["north_offset_deg"] - p["pan_offset"]) + 360) / p["pan_scale"]
        y = (el - p.get("level_offset_deg", 0.0) - p["tilt_offset"]) / p["tilt_scale"]
        zmin = p.get("zoom_min_raw", 0.0)
        z = zmin + (zf - 1.0) / (self.max_zoom - 1.0) * (1.0 - zmin)
        clamp = lambda v, lo, hi: max(lo, min(hi, v))
        return clamp(pan, -1, 1), clamp(y, -1, 1), clamp(z, 0, 1)

    # ------------------------------------------------------------ worker
    def _connect(self):
        self.info = self.client.device_info()
        if not self.profile:
            profs = self.client.profiles()
            self.profile = profs[0] if profs else "MediaProfile00000"
        log.info("ONVIF connected: %s %s profile %s", self.info.get("Manufacturer"), self.info.get("Model"),
                 self.profile)

    def _poll(self):
        t0 = time.time()
        x, y, z, moving = self.poll_client.ptz_status(self.profile)
        t1 = time.time()
        az, el, zf = self.raw_to_deg(x, y, z)
        with self.lock:
            self.raw, self.az, self.el, self.zoom, self.moving = (x, y, z), az, el, zf, moving
            self.t_status = (t0 + t1) / 2  # the camera sampled its position mid-request
            self.poll_ms = 0.8 * self.poll_ms + 0.2 * (t1 - t0) * 1000
            self.hist.append((self.t_status, az, el, zf))

    def _loop(self):
        while self.running:
            try:
                if not self.ok:
                    self._connect()
                    self.ok, self.error = True, ""
                now = time.time()
                with self.lock:
                    want = self.want if now < self.want_until else (0.0, 0.0, 0.0)
                    abs_cmd, self.pending_abs = self.pending_abs, None
                    stop, self.pending_stop = self.pending_stop, False
                if stop:
                    self.client.stop(self.profile)
                    self.sent = (0.0, 0.0, 0.0)
                if abs_cmd:
                    self.client.absolute_move(self.profile, *self.deg_to_raw(*abs_cmd))
                    self.sent = (0.0, 0.0, 0.0)
                nonzero = any(abs(v) > 1e-3 for v in want)
                changed = max(abs(a - b) for a, b in zip(want, self.sent)) > 0.01
                if nonzero and (changed or now - self.sent_t > 0.4):
                    self.client.continuous_move(self.profile, *want, timeout_s=1.0)
                    self.sent, self.sent_t = want, now
                elif not nonzero and any(abs(v) > 1e-3 for v in self.sent):
                    self.client.stop(self.profile)
                    self.sent, self.sent_t = (0.0, 0.0, 0.0), now
                time.sleep(0.04)
            except Exception as e:  # network errors: report and retry
                self.ok, self.error = False, str(e)[:160]
                self.errors += 1
                log.warning("ONVIF error: %s", self.error)
                time.sleep(2)

    def _poll_loop(self):
        """Read the head's position: ~10 a second while it moves or was just told to, twice a second at rest."""
        while self.running:
            if not self.ok or not self.profile:
                time.sleep(0.2)
                continue
            try:
                t0 = time.time()
                self._poll()
                with self.lock:
                    active = (self.moving or time.time() - self.last_cmd_t < 1.5
                              or any(abs(v) > 1e-3 for v in self.sent))
                time.sleep(max(0.02, (0.1 if active else 0.5) - (time.time() - t0)))
            except Exception as e:
                self.errors += 1
                log.warning("ONVIF status error: %s", str(e)[:160])
                time.sleep(1.0)

    # ------------------------------------------------------------ interface
    def status(self, now=None):
        now = now or time.time()
        with self.lock:
            az, el, zf = self.az, self.el, self.zoom
            h = self.hist
            if len(h) >= 2 and now < h[-1][0]:
                # A frame older than the newest status (video lags the head): interpolate the pose history.
                for i in range(len(h) - 1, 0, -1):
                    if h[i - 1][0] <= now or i == 1:
                        (t0, a0, e0, z0), (t1, a1, e1, z1) = h[i - 1], h[i]
                        f = max(0.0, min(1.0, (now - t0) / max(1e-6, t1 - t0)))
                        az, el, zf = a0 + geo.wrap180(a1 - a0) * f, e0 + (e1 - e0) * f, z0 + (z1 - z0) * f
                        break
            elif len(h) >= 2 and 0 < h[-1][0] - h[-2][0] < 0.6:
                # Newer than the last poll: carry on at the speed the head was last seen moving. Not the
                # commanded speed: the head starts ~0.5 s after a command and coasts ~0.5 s after a stop, so
                # the command ran ahead of the readout and the pose jumped, then snapped back at the next poll.
                dt = min(0.25, max(0.0, now - h[-1][0]))
                span = h[-1][0] - h[-2][0]
                az += geo.wrap180(h[-1][1] - h[-2][1]) / span * dt
                el += (h[-1][2] - h[-2][2]) / span * dt
            return {"az": az % 360.0, "el": el, "zoom": zf, "hfov": geo.hfov_from_cfg(self.p, zf),
                    "moving": self.moving or time.time() - self.last_cmd_t < 0.6,
                    "cmd_active": time.time() - self.last_cmd_t < 0.6, "ok": self.ok, "raw": self.raw,
                    "t": self.t_status}

    pose = status

    def _v_to_rate(self, v, axis):
        p = self.p
        if axis == "pan":
            return v * p["max_pan_dps"] * self._rate_sign("pan")
        return v * p["max_tilt_dps"] * self._rate_sign("tilt")

    def _rate_sign(self, axis):
        """+1 when a positive speed command turns the head right / up (the ONVIF convention).

        This is separate from the position readout: a Dahua head counts its pan and tilt position backwards
        (negative pan_scale / tilt_scale) yet still moves right and up for positive speeds."""
        return -1 if float(self.p.get(f"{axis}_rate_sign", 1)) < 0 else 1

    def set_rates(self, pan_dps, tilt_dps, zoom_rate=0.0, hold=0.5):
        p = self.p
        vx = pan_dps / p["max_pan_dps"] * self._rate_sign("pan")
        vy = tilt_dps / p["max_tilt_dps"] * self._rate_sign("tilt")
        vz = max(-1.0, min(1.0, zoom_rate))
        clamp = lambda v: max(-1.0, min(1.0, v))
        with self.lock:
            self.want = (clamp(vx), clamp(vy), vz)
            self.want_until = time.time() + hold
            if pan_dps or tilt_dps or zoom_rate:
                self.last_cmd_t = time.time()

    def stop(self):
        with self.lock:
            self.want, self.want_until, self.pending_stop = (0.0, 0.0, 0.0), 0.0, True

    def goto(self, az, el, zoom=None):
        with self.lock:
            self.pending_abs = (az, el, zoom if zoom else self.zoom)
            self.want_until = 0.0
            self.last_cmd_t = time.time()

    def go_home(self):
        self.goto(*self.home)

    def set_home(self):
        with self.lock:
            self.home = (self.az, self.el, self.zoom)
        return self.home

    def close(self):
        self.running = False
        try:
            self.client.stop(self.profile)
        except Exception:
            pass
