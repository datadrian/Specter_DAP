"""RTL-SDR helpers: find the command-line tools and list the dongles plugged in.

UFO DAP uses two dongles: one for the wideband RF sweep (rtl_power) and one for
ADS-B on 1090 MHz (dump1090 / readsb). Each program needs a dongle to itself.
Tools are looked for in <project>/tools first, then on PATH.
"""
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


def list_dongles():
    """{"ok", "tool", "devices": [{"index", "name", "serial"}], "error"} using rtl_test."""
    exe = find_tool("rtl_test")
    out = {"ok": False, "tool": exe, "devices": [], "error": "",
           "tools": {"rtl_test": exe, "rtl_power": find_tool("rtl_power"),
                     "adsb_decoder": find_tool("dump1090", "readsb", "dump1090-fa", "dump1090-mutability")}}
    if not exe:
        out["error"] = "rtl_test not found - put the rtl-sdr tools in the tools folder (see docs/FIELD_SETUP.md)"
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
