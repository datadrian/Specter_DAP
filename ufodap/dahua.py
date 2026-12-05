"""Dahua camera HTTP API (digest auth): true pan/tilt angles, and "sky mode" camera prep.

ONVIF tells us where the head is only in abstract -1..1 units. Dahua's own API reports
real degrees, which lets calibration fit the ONVIF mapping exactly. The same API can
turn off the things that fight a sky tracker: burned-in text overlays, the camera's own
auto-tracking / video analytics, and its habit of wandering back to a preset when idle.

Every change is read first and the original value saved, so it can be restored.
NOTE: written from Dahua's HTTP API documentation; verify on the real camera.
"""
import json
import logging
import os
import re
import urllib.parse
import urllib.request

from .config import CONFIG_DIR

log = logging.getLogger("ufodap.dahua")


class DahuaError(Exception):
    pass


class Dahua:
    def __init__(self, host, user, password, port=80, timeout=4.0):
        self.host, self.base, self.timeout = host, f"http://{host}:{port}", timeout
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, self.base, user, password)
        self.opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr),
                                                  urllib.request.HTTPBasicAuthHandler(mgr))

    @classmethod
    def for_camera(cls, cam_cfg):
        r = cam_cfg["rtsp"]
        return cls(r["host"], r["user"], r["password"], int(cam_cfg.get("http_port", 80)))

    def get(self, path):
        try:
            with self.opener.open(self.base + path, timeout=self.timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            raise DahuaError(str(e)[:120]) from e

    @staticmethod
    def _kv(text):
        out = {}
        for line in text.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def available(self):
        try:
            return "=" in self.get("/cgi-bin/magicBox.cgi?action=getDeviceType")
        except DahuaError:
            return False

    def ptz_degrees(self):
        """(pan_deg, tilt_deg, zoom_value) as the camera itself reports them."""
        kv = self._kv(self.get("/cgi-bin/ptz.cgi?action=getStatus&channel=1"))
        pos = {}
        for k, v in kv.items():
            m = re.match(r"status\.Postion\[(\d)\]", k) or re.match(r"status\.Position\[(\d)\]", k)
            if m:
                pos[int(m[1])] = float(v)
        if 0 not in pos or 1 not in pos:
            raise DahuaError("camera did not report PTZ angles")
        return pos[0], pos[1], pos.get(2, 0.0)

    def get_config(self, name):
        kv = self._kv(self.get(f"/cgi-bin/configManager.cgi?action=getConfig&name={name}"))
        return {k[6:] if k.startswith("table.") else k: v for k, v in kv.items()}

    def set_config(self, pairs):
        q = "&".join(f"{urllib.parse.quote(k, safe='[].')}={urllib.parse.quote(str(v))}" for k, v in pairs.items())
        res = self.get("/cgi-bin/configManager.cgi?action=setConfig&" + q)
        if "OK" not in res.upper():
            raise DahuaError(f"camera refused: {res.strip()[:80]}")

    def autofocus(self):
        return self.get("/cgi-bin/devVideoInput.cgi?action=autoFocus")

    def focus_move(self, direction, speed=3):
        """Start the lens focusing nearer (direction < 0) or farther (> 0) until focus_stop()."""
        code = "FocusNear" if direction < 0 else "FocusFar"
        self.get(f"/cgi-bin/ptz.cgi?action=start&channel=1&code={code}&arg1=0&arg2={max(1, min(8, int(speed)))}&arg3=0")
        return code

    def focus_stop(self, code="FocusFar"):
        return self.get(f"/cgi-bin/ptz.cgi?action=stop&channel=1&code={code}&arg1=0&arg2=0&arg3=0")

    def focus_locked(self):
        """True when the focus profile in use is manual (mode 4), False when it focuses itself, None if unknown."""
        try:
            ex = self.get_config("VideoInMode").get("VideoInMode[0].ConfigEx", "Day")
            f = self.get_config("VideoInFocus")
        except DahuaError:
            return None
        names = {k[:-5]: v for k, v in f.items() if k.startswith("VideoInFocus[0][") and k.endswith(".Name")}
        key = next((k for k, v in names.items() if v == ex), "VideoInFocus[0][0]")
        mode = f.get(key + ".Mode")
        return None if mode is None else mode == "4"

    def unlock_focus(self):
        """Semi-automatic focus (mode 3): the camera refocuses after a zoom, then holds."""
        return [self._switch("VideoInFocus", "3", lambda k, v: k.endswith(".Mode"), "Unlock focus (semi-auto)")]

    # ------------------------------------------------------------ sky mode
    def _backup_path(self):
        return os.path.join(CONFIG_DIR, f"camera_backup_{self.host.replace('.', '_')}.json")

    def _remember(self, originals):
        path, old = self._backup_path(), {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
        for k, v in originals.items():
            old.setdefault(k, v)  # keep the very first value seen: that is the factory/user setting
        with open(path, "w", encoding="utf-8") as f:
            json.dump(old, f, indent=2)

    def _switch(self, name, want, select, label):
        """Set every key of config `name` chosen by select(key, value) to `want`. Returns a report row."""
        try:
            cfg = self.get_config(name)
        except DahuaError as e:
            return {"name": label, "ok": None, "detail": f"not available on this camera ({e})"}
        change = {k: v for k, v in cfg.items() if select(k, v) and v.lower() != str(want).lower()}
        if not change:
            return {"name": label, "ok": True, "detail": "already set"}
        try:
            self._remember(change)
            keys = list(change)
            for i in range(0, len(keys), 12):  # keep URLs short
                self.set_config({k: want for k in keys[i:i + 12]})
            return {"name": label, "ok": True, "detail": f"changed {len(change)} setting(s)"}
        except DahuaError as e:
            return {"name": label, "ok": False, "detail": str(e)}

    def sky_mode(self):
        """Prepare the camera for sky tracking. Returns [{name, ok, detail}]."""
        on = lambda suffix: (lambda k, v: k.endswith(suffix) and v.lower() == "true")
        rows = [
            self._switch("VideoWidget", "false", on(".EncodeBlend"), "Remove text overlays from the video"),
            self._switch("IdleMotion", "false", on(".Enable"), "Stop the camera wandering when idle"),
            self._switch("VideoAnalyseRule", "false", on(".Enable"), "Turn off the camera's own auto-tracking"),
            self._switch("PtzAutoMovement", "false", on(".Enable"), "Turn off scheduled tours and scans"),
        ]
        return rows

    def lock_focus(self):
        """Manual focus (mode 4) so the lens stops hunting on a dark sky. Autofocus on something distant first."""
        return [self._switch("VideoInFocus", "4", lambda k, v: k.endswith(".Mode"), "Lock focus (manual)")]

    def restore(self):
        path = self._backup_path()
        if not os.path.exists(path):
            return [{"name": "Restore camera settings", "ok": None, "detail": "nothing was changed"}]
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        try:
            keys = list(old)
            for i in range(0, len(keys), 12):
                self.set_config({k: old[k] for k in keys[i:i + 12]})
            os.remove(path)
            return [{"name": "Restore camera settings", "ok": True, "detail": f"{len(old)} setting(s) restored"}]
        except DahuaError as e:
            return [{"name": "Restore camera settings", "ok": False, "detail": str(e)}]
