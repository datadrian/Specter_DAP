"""RTL-SDR helpers: find the command-line tools and list the dongles plugged in.

UFO DAP uses two dongles: one for the wideband RF sweep and one for ADS-B on 1090 MHz
(dump1090 / readsb). Each needs a dongle to itself. The RF sweep and dongle detection
talk to the driver library (rtlsdr.dll) directly; rtl_power / rtl_test are only a
fallback. Everything is looked for in <project>/tools first, then on PATH.
"""
import ctypes
import os
import re
import shutil
import subprocess

from .config import ROOT

TOOLS_DIR = os.path.join(ROOT, "tools")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_tool(*names, explicit=""):
    """Path of the first tool found (explicit path, tools/ folder incl. subfolders, PATH) or None."""
    if explicit and os.path.isfile(explicit):
        return explicit
    for n in names:
        for ext in ("", ".exe"):
            p = os.path.join(TOOLS_DIR, n + ext)
            if os.path.isfile(p):
                return p
    if os.path.isdir(TOOLS_DIR):
        want = {n.lower() for n in names} | {n.lower() + ".exe" for n in names}
        for root, _, files in os.walk(TOOLS_DIR):
            for f in files:
                if f.lower() in want:
                    return os.path.join(root, f)
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


# ---------------------------------------------------------------- direct access (rtlsdr.dll)
class SdrError(Exception):
    pass


_lib = None


def find_library():
    """Path of the RTL-SDR driver library (rtlsdr.dll / librtlsdr) in tools/ or on PATH, or None."""
    names = ("rtlsdr.dll", "librtlsdr.dll") if os.name == "nt" else ("librtlsdr.so.0", "librtlsdr.so", "librtlsdr.dylib")
    if os.path.isdir(TOOLS_DIR):
        for root, _, files in os.walk(TOOLS_DIR):
            for f in files:
                if f.lower() in names:
                    return os.path.join(root, f)
    for n in names:
        for d in os.environ.get("PATH", "").split(os.pathsep):
            p = os.path.join(d, n)
            if d and os.path.isfile(p):
                return p
    return None


def load_library():
    """The driver library with its functions typed, or None when it is not installed."""
    global _lib
    if _lib is not None:
        return _lib
    path = find_library()
    if not path:
        return None
    try:
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(os.path.dirname(path))  # libusb-1.0.dll sits next to it
        lib = ctypes.CDLL(path)
    except OSError:
        return None
    vp, u32, ci, cp = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_char_p
    sig = {
        "rtlsdr_get_device_count": (u32, []),
        "rtlsdr_get_device_name": (cp, [u32]),
        "rtlsdr_get_device_usb_strings": (ci, [u32, cp, cp, cp]),
        "rtlsdr_open": (ci, [ctypes.POINTER(vp), u32]),
        "rtlsdr_close": (ci, [vp]),
        "rtlsdr_set_sample_rate": (ci, [vp, u32]),
        "rtlsdr_set_center_freq": (ci, [vp, u32]),
        "rtlsdr_set_tuner_gain_mode": (ci, [vp, ci]),
        "rtlsdr_get_tuner_gains": (ci, [vp, ctypes.POINTER(ci)]),
        "rtlsdr_set_tuner_gain": (ci, [vp, ci]),
        "rtlsdr_reset_buffer": (ci, [vp]),
        "rtlsdr_read_sync": (ci, [vp, vp, ci, ctypes.POINTER(ci)]),
    }
    try:
        for name, (res, args) in sig.items():
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, args
    except AttributeError:
        return None
    _lib = lib
    return lib


class RtlSdr:
    """One dongle, opened through the driver library. Only the calls the RF sweep needs."""

    def __init__(self, index=0):
        self.lib = load_library()
        if self.lib is None:
            raise SdrError("rtlsdr.dll not found")
        self.dev = ctypes.c_void_p()
        if self.lib.rtlsdr_open(ctypes.byref(self.dev), int(index)) != 0 or not self.dev:
            self.dev = None
            raise SdrError(f"dongle {index} could not be opened (unplugged, or in use by another program)")

    def setup(self, sample_rate, gain_db=None):
        self.lib.rtlsdr_set_sample_rate(self.dev, int(sample_rate))
        if gain_db is None:
            self.lib.rtlsdr_set_tuner_gain_mode(self.dev, 0)
        else:
            self.lib.rtlsdr_set_tuner_gain_mode(self.dev, 1)
            n = self.lib.rtlsdr_get_tuner_gains(self.dev, None)
            want = int(float(gain_db) * 10)
            if n > 0:
                arr = (ctypes.c_int * n)()
                self.lib.rtlsdr_get_tuner_gains(self.dev, arr)
                want = min(arr, key=lambda g: abs(g - want))  # the tuner accepts only its own steps
            self.lib.rtlsdr_set_tuner_gain(self.dev, want)
            self.gain_db = want / 10.0
        self.lib.rtlsdr_reset_buffer(self.dev)

    def tune(self, hz):
        return self.lib.rtlsdr_set_center_freq(self.dev, int(hz)) == 0

    def read(self, n_bytes):
        """Raw interleaved I/Q bytes, or None if the dongle stopped answering."""
        buf = (ctypes.c_ubyte * n_bytes)()
        got = ctypes.c_int(0)
        if self.lib.rtlsdr_read_sync(self.dev, buf, n_bytes, ctypes.byref(got)) != 0 or got.value != n_bytes:
            return None
        return buf

    def close(self):
        if self.dev:
            self.lib.rtlsdr_close(self.dev)
            self.dev = None


def list_dongles():
    """{"ok", "devices": [{"index", "name", "serial"}], "error", "tools"}: what is plugged in and what is installed.

    Uses the driver library when present (no extra programs needed), else rtl_test.
    """
    lib = load_library()
    exe = find_tool("rtl_test")
    out = {"ok": False, "tool": exe, "devices": [], "error": "",
           "tools": {"library": find_library() if lib else None, "rtl_test": exe, "rtl_power": find_tool("rtl_power"),
                     "adsb_decoder": find_tool("dump1090", "readsb", "dump1090-fa", "dump1090-mutability")}}
    if lib is not None:
        for i in range(lib.rtlsdr_get_device_count()):
            m, p, sn = (ctypes.create_string_buffer(256) for _ in range(3))
            lib.rtlsdr_get_device_usb_strings(i, m, p, sn)
            name = (lib.rtlsdr_get_device_name(i) or b"").decode("utf-8", "replace")
            out["devices"].append({"index": i, "name": name or p.value.decode("utf-8", "replace"),
                                   "serial": sn.value.decode("utf-8", "replace")})
        out["ok"] = True
        if not out["devices"]:
            out["error"] = "no RTL-SDR dongles detected (check the USB connection)"
        return out
    if not exe:
        out["error"] = "RTL-SDR driver library not found - put rtlsdr.dll and libusb-1.0.dll in the tools folder (see docs/FIELD_SETUP.md)"
        return out
    try:
        # "rtl_test -d 99" lists the devices and exits at once because index 99 does not exist.
        p = subprocess.run([exe, "-d", "99"], capture_output=True, text=True, timeout=6, creationflags=NO_WINDOW)
        text = (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired as e:
        text = ((e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")) + \
               ((e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or ""))
    except OSError as e:
        out["error"] = str(e)
        return out
    for m in re.finditer(r"^\s*(\d+):\s*(.+?)(?:,\s*SN:\s*(\S+))?\s*$", text, re.M):
        out["devices"].append({"index": int(m[1]), "name": m[2].strip(), "serial": m[3] or ""})
    out["ok"] = True
    if not out["devices"]:
        out["error"] = "no RTL-SDR dongles detected (check USB and the WinUSB driver)"
    return out
