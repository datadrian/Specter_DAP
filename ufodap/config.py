"""System configuration: one JSON file describes sites, cameras and every module.

The full config is copied into every event folder so recorded data always carries
the settings it was collected with.
"""
import copy
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_DIR = os.path.join(ROOT, "config")
DEFAULT_PATH = os.path.join(CONFIG_DIR, "system.json")


def _camera(cid, name, site, home_az, password=""):
    return {
        "id": cid,
        "name": name,
        "site": site,
        "enabled": True,
        # "sim" renders the shared simulated sky; "rtsp" uses a real IP camera.
        "source": "sim",
        "model": "Dahua 5A825GANR",
        "rtsp": {
            "host": "192.168.1.109",
            "port": 554,
            "user": "admin",
            "password": password,
            "path": "/cam/realmonitor?channel=1&subtype=0",
        },
        "onvif": {"enabled": True, "port": 80, "profile": None},
        # Seconds the video runs behind real time (measured by calibration).
        "video_latency_s": 0.3,
        "ptz": {
            "max_zoom": 25.0,
            "hfov_wide_deg": 58.0,
            # Raw ONVIF generic space -> degrees: deg = offset + scale * raw.
            # Fitted from one sample (raw 0.891,-0.471 == OSD P19.6 T62.2); calibrate.
            "pan_offset": 180.0,
            "pan_scale": -180.0,
            "tilt_offset": 0.0,
            "tilt_scale": -132.06,
            "zoom_min_raw": 0.04,
            # Alignment to the real sky, kept apart from the raw mapping above so that refitting the mapping
            # to the camera's degree readout (calibration's angle step) cannot wipe it out.
            "north_offset_deg": 0.0,
            "level_offset_deg": 0.0,
            # +1: a positive speed command turns right / up (ONVIF convention). Calibration flips it if not.
            "pan_rate_sign": 1,
            "tilt_rate_sign": 1,
            "max_pan_dps": 100.0,
            "max_tilt_dps": 60.0,
            # Seconds between a move command and the head responding (measured by calibration).
            "lag_s": 0.0,
            "home": {"az": home_az, "el": 35.0, "zoom": 1.0},
        },
    }


DEFAULT = {
    "system": {
        "name": "UFO DAP",
        # "dual": two DAUs at two sites (triangulation); "single": first camera only.
        "mode": "dual",
        "setup_done": False,
        "project": {"name": "Untitled Project", "operator": "", "location": "", "notes": ""},
        "data_dir": "data",
        "http_host": "127.0.0.1",
        "http_port": 8040,
        "ffmpeg": "",
    },
    "sites": {
        "A": {"name": "SITE ALPHA", "lat": 36.2000, "lon": -115.4000, "alt_m": 900.0},
        "B": {"name": "SITE BRAVO", "lat": 36.2080, "lon": -115.3600, "alt_m": 912.0},
    },
    "cameras": [
        _camera("cam1", "DAU-1", "A", 40.0),
        _camera("cam2", "DAU-2", "B", 335.0),
    ],
    "processing": {"width": 1280, "height": 720, "jpeg_quality": 80},
    "detect": {
        "bg_alpha": 0.04,
        "warmup_frames": 12,
        "k_sigma": 5.0,
        "min_threshold": 10.0,
        "min_area": 2,
        "max_area": 4000,
        "max_blobs": 60,
        "local_k_sigma": 4.0,
        "local_min_threshold": 8.0,
        # Normalised [x0, y0, x1, y1] regions ignored by detection (camera OSD text).
        "mask_rects": [[0.0, 0.88, 0.25, 1.0], [0.70, 0.88, 1.0, 1.0]],
    },
    "track": {
        "gate_px": 40.0,
        "confirm_hits": 10,
        "confirm_ratio": 0.6,
        "min_travel_px": 8.0,
        # A candidate is only confirmed if its detections follow a steady path (rules out grain strung together)
        "require_steady_motion": True,
        "max_path_rms_px": 1.6,
        "min_straightness": 0.7,
        "max_misses": 8,
        "lock_max_misses": 45,
        "lock_roi_px": 90,
        "lock_roi_slew_s": 0.2,        # the search window also widens by the head speed x this (delay error)
        # Sanity limits on a held lock. Breaking one drops the lock, stops the camera and marks the event REJECTED.
        "min_target_el": 0.0,          # below the horizon is not a sky object
        "max_target_rate_dps": 10.0,   # faster than this for 0.5 s (a close bird, or the lock riding the camera's own motion)
        "max_path_ratio": 3.0,         # distance travelled vs ground covered over 6 s (erratic, not a real path)
        "max_head_travel_deg": 300.0,  # the camera dragged most of a full turn by one lock
        "trigger_hold_s": 1.5,         # a lock must hold this long before it starts a recording (pre-roll keeps the start)
        "sharp_turn_deg": 50.0,
        "sharp_turn_window_s": 0.6,
    },
    "follow": {
        "kp": 2.2,
        "kff": 1.0,
        "deadband_frac": 0.02,
        # Stability: the gain is capped so gain x (video delay + head lag) stays below max_loop_gain. Above ~1.5 the
        # camera overshoots, reverses, overshoots further, and drags itself round the sky.
        "max_loop_gain": 0.6,
        "min_head_lag_s": 0.35,        # used when calibration has not measured the head's lag
        "max_slew_factor": 1.5,        # never slew faster than 1.5x the target's own rate + a quarter view per second
        "min_el": -2.0,                # never drive the head below this elevation
        # Seconds to keep following a target identified as a known aircraft before
        # releasing it and ignoring that aircraft for skip_identified_s (0 = never).
        "release_identified_s": 45,
        "skip_identified_s": 180,
        "return_home_s": 10,
        "auto_zoom": True,
        "auto_zoom_target_frac": 0.035,
        "auto_zoom_max": 12.0,
        "cue_range_m": 4000.0,
        "auto_cue": True,
        # Extra seconds to lead a moving target, on top of the measured head lag and video delay.
        "lead_s": 0.0,
        # Acquiring a new lock: come round gently (gain x delay 0.35, at most a tenth of the view per second)
        # until the target has sat within 8% of the centre for 0.8 s; back to acquiring if it slips 30% off.
        "acquire_loop_gain": 0.35,
        "acquire_slew_frac": 0.1,
        "track_slew_frac": 0.25,
        "acquire_centre_frac": 0.08,
        "acquire_settle_s": 0.8,
        "reacquire_frac": 0.3,
        # Auto zoom closes in by short pulses with a pause after each, only while the target is centred and
        # steady. The view is kept wide enough that the target takes zoom_cross_s to cross half of it and the
        # tracking wobble stays under zoom_wobble_frac of it. It backs out when the target slips 20% off.
        "zoom_cross_s": 4.0,
        "zoom_wobble_frac": 0.05,
        "zoom_min_hfov_deg": 1.5,
        "zoom_pulse_s": 1.2,         # ~x1.3 a step on the real head
        "zoom_dwell_s": 1.8,
        "zoom_in_rate": 0.2,
        "zoom_out_frac": 0.2,
    },
    "record": {
        "pre_s": 4.0,
        "post_s": 4.0,
        "max_s": 180.0,
        "fps": 25,
        "codec": "libx264",
        "crf": 23,
        "frame_interval": 15,
        "raw_segments": True,
        "path_video": True,
        # Automatic recording pauses below this much free disk space.
        "min_free_gb": 2.0,
    },
    "adsb": {
        # "sim", "receiver" (RTL-SDR dongle + dump1090/readsb), "online" (free community feed),
        # "hybrid" (receiver, with online filling the gaps), or "off"
        "source": "sim",
        # Which RTL-SDR dongle decodes ADS-B (the RF sweep uses rf.device_index).
        "device_index": 1,
        # "auto": built-in decoder when rtlsdr.dll is in tools/, else dump1090; "builtin"; "dump1090"
        "decoder": "auto",
        "gain": "",
        "manage_decoder": True,
        "decoder_exe": "",
        "sbs_host": "127.0.0.1",
        "sbs_port": 30003,
        "url": "http://127.0.0.1:8080/data/aircraft.json",
        "online_provider": "adsb.lol",
        "online_poll_s": 5.0,
        "poll_s": 1.0,
        "radius_km": 60.0,
        "match_deg": 1.5,
        # A target further off than match_deg is still this aircraft when it moves with it: same direction and
        # speed across the sky, at a steady offset (camera alignment, feed delay) of up to motion_gate_deg.
        "motion_gate_deg": 6.0,
        "motion_min_s": 3.0,
    },
    "rf": {
        # "sim", "rtl_power" (an RTL-SDR on this PC), "msdau" (the SDR in the camera's sensor unit), or "off"
        "source": "sim",
        "device_index": 0,
        # Band the sensor unit's SDR watches: its whole tuner range by default (RTL-SDR R820T: 24-1766 MHz).
        # It covers about 6 MHz a second, so the full range takes ~5 min; it is swept in pieces of this size.
        "msdau_start_mhz": 24.0,
        "msdau_stop_mhz": 1766.0,
        "msdau_piece_mhz": 100.0,
        "f_start_mhz": 24.0,
        "f_stop_mhz": 1700.0,
        "bins": 400,
        "interval_s": 1.0,
        "gain_db": 40,
        "trigger_db": 15.0,
        "trigger_records": False,
    },
    # The Raspberry Pi sensor unit mounted with a camera (GPS, magnetometer, motion, SDR). See msdau.py.
    "msdau": {"host": "", "port": 1500},
    "sensors": {
        # "sim", "serial" (JSON lines from a microcontroller), "msdau" (the camera's sensor unit), or "off"
        "source": "sim",
        "serial_port": "",
        "baud": 115200,
        "interval_s": 1.0,
        "triggers": {
            "mag_total_ut": 1.5,
            "emf_mg": 2.0,
            "rad_cpm": 25.0,
        },
        "trigger_records": False,
    },
    "weather": {
        # "sim" or "open-meteo" (sends site A coordinates to api.open-meteo.com)
        "source": "sim",
        "poll_s": 600,
    },
    "satellites": {
        # "celestrak" downloads public orbital elements once a day (sends nothing about the site); "off"
        "source": "off",
        "groups": ["visual", "stations", "starlink"],
        "min_el": 8.0,
        "max_age_h": 24,
        "match_deg": 1.2,
    },
    "catalog": {"match_deg": 0.8},
    "notify": {
        # ntfy push alerts: set a topic to turn on (see notify.py)
        "ntfy_server": "https://ntfy.sh",
        "ntfy_topic": "",
        "unidentified": True,
        "event": False,
        "session": True,
    },
    "remote": {
        # Phone / tablet view over the local network, protected by a PIN.
        "enabled": False,
        "pin": "",
        # Full control from a signed-in device (cameras, go live, settings, everything the main screen does).
        # Off: remote devices only watch and add log notes.
        "control": False,
    },
    "sim": {
        "mode": "night",
        "seed": 7,
        "fps": 25,
        "aircraft": 4,
        "auto_anomaly_s": 75,
        "birds": True,
        "satellites": True,
    },
}


def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load(path=None):
    path = path or DEFAULT_PATH
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        save(DEFAULT, path)
        return copy.deepcopy(DEFAULT)
    with open(path, encoding="utf-8") as f:
        user = json.load(f)
    cfg = deep_merge(DEFAULT, {k: v for k, v in user.items() if k != "cameras"})
    # Cameras are a list: merge each against the default camera template.
    if "cameras" in user:
        cams = []
        for i, c in enumerate(user["cameras"]):
            tmpl = DEFAULT["cameras"][min(i, len(DEFAULT["cameras"]) - 1)]
            cams.append(deep_merge(tmpl, c))
        cfg["cameras"] = cams
    return cfg


def save(cfg, path=None):
    path = path or DEFAULT_PATH
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, path)


def data_dir(cfg):
    d = cfg["system"]["data_dir"]
    if not os.path.isabs(d):
        d = os.path.join(ROOT, d)
    os.makedirs(d, exist_ok=True)
    return d


def project_slug(cfg):
    import re
    name = cfg["system"].get("project", {}).get("name") or "project"
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")[:60] or "project"


def find_ffmpeg(cfg):
    import shutil

    cands = [cfg["system"].get("ffmpeg") or "", shutil.which("ffmpeg") or "",
             r"C:\Program Files (x86)\OTDAU\_internal\ffmpeg.exe"]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None
