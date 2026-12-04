"""Data submission packages (the equivalent of the UFODAP Upload form).

A package is a zip with a manifest (contributor, unique identifier, sensor
locations and types), the narrative, and the selected event folders. Videos can be
trimmed to a Start..Stop window (seconds from the start of each clip).
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile

from .recorder import NOWIN

EXTS = (".txt", ".pdf", ".mp4", ".avi", ".json", ".csv", ".jpg", ".png", ".doc", ".docx")


def sub_dir(data_dir):
    d = os.path.join(data_dir, "submissions")
    os.makedirs(d, exist_ok=True)
    return d


def make_identifier(contributor, t=None):
    name = re.sub(r"[^A-Za-z]", "", contributor or "") or "Contributor"
    d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc) if t else datetime.datetime.now(datetime.timezone.utc)
    return f"{name}-{d.strftime('%m-%d-%y-%H%M%S')}"


def build(data_dir, events, form, ffmpeg=None):
    ident = form.get("identifier") or make_identifier(form.get("contributor"))
    out = os.path.join(sub_dir(data_dir), ident + ".zip")
    start_s = float(form.get("start_s") or 0)
    stop_s = float(form.get("stop_s") or 0)
    manifest = {
        "identifier": ident,
        "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "contributor": form.get("contributor", ""),
        "sensor_locations": form.get("sensor_locations", ""),
        "sensor_types": form.get("sensor_types", ""),
        "start_s": start_s, "stop_s": stop_s,
        "events": [e["id"] for e in events],
        "software": "UFO DAP",
        "contains_simulated_data": any(e.get("simulated") for e in events),
    }
    tmp = tempfile.mkdtemp(prefix="ufodap-sub-")
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest.json", json.dumps(manifest, indent=2))
            z.writestr(f"Narrative-{datetime.date.today().strftime('%m-%d-%y')}.txt", form.get("narrative", ""))
            for e in events:
                src = os.path.join(data_dir, e["dir"])
                for root, _, files in os.walk(src):
                    for fn in files:
                        if not fn.lower().endswith(EXTS):
                            continue
                        p = os.path.join(root, fn)
                        arc = os.path.join(e["id"], os.path.relpath(p, src))
                        if fn.endswith(".mp4") and ffmpeg and stop_s > start_s:
                            trimmed = os.path.join(tmp, fn)
                            r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss",
                                                str(start_s), "-to", str(stop_s), "-i", p, "-c", "copy", trimmed],
                                               capture_output=True, creationflags=NOWIN)
                            if r.returncode == 0:
                                z.write(trimmed, arc, compress_type=zipfile.ZIP_STORED)
                                continue
                        z.write(p, arc, compress_type=zipfile.ZIP_STORED if fn.endswith(".mp4") else zipfile.ZIP_DEFLATED)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    with open(os.path.join(sub_dir(data_dir), ident + ".json"), "w", encoding="utf-8") as f:
        json.dump({**manifest, "narrative": form.get("narrative", ""), "zip": os.path.basename(out),
                   "size_bytes": os.path.getsize(out)}, f, indent=2)
    return ident, out


def list_all(data_dir):
    out = []
    d = sub_dir(data_dir)
    for fn in sorted(os.listdir(d)):
        if fn.endswith(".json"):
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as f:
                    out.append(json.load(f))
            except ValueError:
                pass
    return out


def withdraw(data_dir, ident):
    ident = os.path.basename(ident)
    removed = 0
    for ext in (".zip", ".json"):
        p = os.path.join(sub_dir(data_dir), ident + ext)
        if os.path.exists(p):
            os.remove(p)
            removed += 1
    return removed
