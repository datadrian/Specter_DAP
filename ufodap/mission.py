"""Mission Control: owns the DAUs and sensors, fuses them and runs events.

* triangulates a target seen by two DAUs at different sites
* rules out known objects (ADS-B aircraft, moon/sun, slow celestial drift, birds)
* raises triggers (qualified track, RF anomaly, sensor anomaly, operator) and
  records every source into one event folder
"""
import datetime
import glob
import json
import logging
import math
import os
import threading
import time
from collections import deque

import numpy as np

from . import airfusion, astro, report
from . import config as cfgmod
from . import geo
from .calibrate import Calibrator
from .notify import Notifier
from .adsb import ADSBReceiver
from .dau import DAU
from .onvif import OnvifPTZ
from .recorder import EventRecorder, RawSegmentBuffer, utc_iso
from .rf import RFScanner
from . import msdau
from .sensors import EnvSensors, Weather, moon_azel, sun_azel
from .sim import SimCameraSource, SimPTZ, SimWorld
from .sources import RTSPSource, rtsp_url

log = logging.getLogger("ufodap.mission")


def internet_ok(timeout=2.5):
    """Can this PC reach the internet? Opens a connection and sends nothing."""
    import socket
    for host in ("api.adsb.lol", "celestrak.org"):
        try:
            socket.create_connection((host, 443), timeout=timeout).close()
            return True
        except OSError:
            continue
    return False


class Mission:
    def __init__(self, cfg, rehearsal=False):
        self.cfg = cfg
        self.rehearsal = rehearsal
        self.data_dir = cfgmod.data_dir(cfg)
        self.ffmpeg = cfgmod.find_ffmpeg(cfg)
        sites = cfg["sites"]
        a = sites["A"]
        self.ref = (a["lat"], a["lon"], a["alt_m"])
        self.sites_enu = {sid: geo.enu_from_ll(s["lat"], s["lon"], s["alt_m"], *self.ref) for sid, s in sites.items()}
        cams = [c for c in cfg["cameras"] if c.get("enabled", True)]
        self.mode = cfg["system"].get("mode", "dual")
        if self.mode == "single":
            cams = cams[:1]
        self.project = cfg["system"].get("project", {})
        self.live = False
        self.session = None
        need_world = any(c["source"] == "sim" for c in cams) or cfg["adsb"]["source"] == "sim"
        self.world = SimWorld(cfg, self.sites_enu) if need_world else None
        self.log_lines = deque(maxlen=400)
        self.lock = threading.Lock()
        self.aircraft_cache = []
        self.air_align = {}         # cam id -> {lock key: how far off a confidently matched aircraft appeared}
        self.air_aligned_at = {}    # cam id -> when its north / level last changed
        self.hud_state = {}
        self.recording = False
        self.recorder = None
        self.event_targets = {}
        self.event_tracks = {}
        self.event_triggers = []
        self.last_trigger_t = 0.0
        self.manual_record = False
        self.events = self._load_events()
        self.tri = None
        self.tri_hist = deque(maxlen=900)
        self.tri_smooth = None
        self.raw_buffers = {}
        self.started = time.time()
        self.running = True
        self.finalizers = []
        self.last_cue = {}
        self.event_thumb = (0, None)
        self.cal = {}
        self.focus_moves = {}
        self.reports = self._load_reports()
        self.last_disk_warn = 0.0
        self.last_disk_check = 0.0
        self.disk_free_gb = 999.0
        self.sky_cache = (0.0, [])
        self.overlay_cache = {}
        self.star_checks = {}
        self.photos = {}            # camera id -> PhotoSession (the newest, running or finished)
        from .skyid import SkyID
        self.skyid = SkyID(self)        # catalogue stars on the video, matched to the dots in the picture
        self.save_config = None     # set by the app: writes the settings file (not in rehearsal)
        self.notifier = Notifier(cfg)
        self.satcat = astro.SatCatalog(cfg, self.data_dir, a["lat"], a["lon"], a["alt_m"])

        self.adsb = ADSBReceiver(cfg, self.ref, self.sites_enu, self.world)
        self.rf = RFScanner(cfg, self.data_dir)
        self.sensors = EnvSensors(cfg)
        msdau.link_for(cfg)               # so the unit's GPS can be read even when its sensors are not selected
        self.weather = Weather(cfg, a["lat"], a["lon"])
        self.daus = []
        W, H = cfg["processing"]["width"], cfg["processing"]["height"]
        for c in cams:
            sid = c["site"]
            if c["source"] == "sim":
                ptz = SimPTZ(c)
                src = SimCameraSource(self.world, self.sites_enu[sid], ptz, W, H, cfg["sim"]["fps"], c["id"])
            else:
                src = RTSPSource(c, c["id"])
                ptz = OnvifPTZ(c) if c["onvif"].get("enabled", True) else SimPTZ(c)
                if self.ffmpeg and cfg["record"].get("raw_segments"):
                    self.raw_buffers[c["id"]] = RawSegmentBuffer(
                        self.ffmpeg, rtsp_url(c), os.path.join(self.data_dir, "buffer", c["id"]),
                        keep_s=int(cfg["record"]["max_s"] + cfg["record"]["pre_s"] + 120))
            self.daus.append(DAU(c, cfg, sid, sites[sid], self.sites_enu[sid], src, ptz, self))
        from .pair import Pair
        self.pair = Pair(self)          # two cameras: matched, linked, or splitting the sky
        self.thread = threading.Thread(target=self._loop, daemon=True, name="mission")
        self.say("SYS", f"UFO DAP mission control online. {len(self.daus)} DAU(s), "
                        f"ffmpeg {'OK' if self.ffmpeg else 'MISSING - recording disabled'}")

    # ---------------------------------------------------------------- run
    def start(self):
        for th in [self.adsb, self.rf, self.sensors, self.weather, self.satcat, *self.raw_buffers.values()]:
            th.start()
        for d in self.daus:
            d.source.start()
            d.start()
        self.thread.start()
        self.skyid.start()
        self._resume_session()
        threading.Thread(target=self._read_focus_modes, daemon=True, name="focus-mode").start()

    def _read_focus_modes(self):
        """Whether each real camera's focus is locked, for the dashboard's FOCUS LOCK button."""
        from .dahua import Dahua
        for d in self.daus:
            if not d.simulated:
                d.focus_locked = Dahua.for_camera(d.cam).focus_locked()

    def stop(self):
        self.running = False
        if self.recorder:
            self._close_event(time.time())
        for th in self.finalizers:
            th.join(timeout=60)
        for d in self.daus:
            d.running = False
            d.viewer.running = False
            d.source.stop()
            d.ptz.close()
        for b in self.raw_buffers.values():
            b.stop()
        for c in self.cal.values():
            c.cancel = True
        for ph in self.photos.values():
            ph.running = False
        for th in (self.adsb, self.rf, self.sensors, self.weather, self.satcat, self.skyid):
            th.running = False
        self.adsb.close()
        self.rf.close()
        proc = getattr(self.rf, "proc", None)
        if proc and proc.poll() is None:
            proc.terminate()
        self.thread.join(timeout=2)
        for d in self.daus:
            d.join(timeout=2)

    # ---------------------------------------------------------------- live session
    # A live session outlives a restart of the program (an update, a crash, a settings reload): it is saved to
    # data/live_session.json and picked back up when the engine starts again within RESUME_S.
    RESUME_S = 1800

    def _session_file(self):
        return os.path.join(self.data_dir, "live_session.json")

    def _session_key(self):
        return [[d.id, bool(d.simulated)] for d in self.daus]

    def _save_session(self):
        if self.rehearsal or not self.session:
            return
        try:
            tmp = self._session_file() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"session": self.session, "saved": time.time(), "cameras": self._session_key()}, f)
            os.replace(tmp, self._session_file())
        except OSError as e:
            log.warning("could not save the live session: %s", e)

    def _resume_session(self):
        """Go live again with the session that was running when the program stopped, if it stopped recently."""
        if self.rehearsal or self.live:
            return
        try:
            with open(self._session_file(), encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        s = saved.get("session") or {}
        age = time.time() - float(saved.get("saved", 0))
        if not s.get("id") or not 0 <= age <= self.RESUME_S or saved.get("cameras") != self._session_key():
            return
        self.go_live(session=s)

    def go_live(self, session=None):
        if self.live:
            return
        t = time.time()
        self.live = True
        resumed = bool(session)
        self.session = session or {"id": "SES-" + datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime(
            "%Y%m%d-%H%M%SZ"), "start": t, "events": 0, "event_ids": []}
        for d in self.daus:
            d.armed = True
            d.follow = True
        self._save_session()
        if resumed:
            self.say("MC", f"=== LIVE AGAIN === session {self.session['id']} continues after a restart "
                           f"({self.session['events']} event(s) so far) - detection armed, recording armed", "warn")
            return
        self.say("MC", f"=== GO LIVE === session {self.session['id']} - project "
                       f"'{self.project.get('name', '')}' - detection armed, recording armed", "warn")
        self.notifier.send("session", "UFO DAP is LIVE", f"{self.project.get('name', '')}: session started, "
                           f"{len(self.daus)} camera(s) armed.", tags="red_circle")

    def standby(self, keep=False):
        """End the live session. keep=True only pauses it for an engine swap: no report, the session carries on."""
        if not self.live:
            return
        s = self.session
        if keep:
            self.live = False
            for d in self.daus:
                d.armed = False
            return
        try:
            os.remove(self._session_file())
        except OSError:
            pass
        self.live = False
        self.manual_record = False
        for d in self.daus:
            d.armed = False
            if d.lock:
                d.release(ignore=False, why="session ended")
        dur = time.time() - s["start"] if s else 0
        self.say("MC", f"=== SESSION ENDED === {s['id'] if s else ''} after {dur / 60:.1f} min, "
                       f"{s['events'] if s else 0} event(s) recorded", "warn")
        self.session = None
        if s:
            s["end"] = time.time()
            self.notifier.send("session", "UFO DAP session ended", f"{s['events']} event(s) in {dur / 60:.0f} min.")
            threading.Thread(target=self._write_report, args=(s,), daemon=True, name="report").start()

    def _write_report(self, s):
        """Wait for the session's last recordings to finish saving, then write the report."""
        time.sleep(self.cfg["record"]["post_s"] + 1.5)
        for th in list(self.finalizers):
            th.join(timeout=90)
        try:
            with self.lock:
                evs = [e for e in self.events if e["id"] in s["event_ids"]]
                lines = [l for l in self.log_lines if s["start"] <= l["t"] <= s["end"]]
            rel = report.build(self.data_dir, cfgmod.project_slug(self.cfg), self.project, s, evs, self.cfg,
                               self.mode, lines, any(d.simulated for d in self.daus))
            entry = {"id": s["id"], "path": rel, "start_utc": utc_iso(s["start"]), "events": len(evs),
                     "project": self.project.get("name", "")}
            self.reports = [r for r in self.reports if r["id"] != s["id"]] + [entry]
            self.say("MC", f"session report ready: {s['id']}")
        except Exception:
            log.exception("session report")

    def _load_reports(self):
        out = []
        for p in glob.glob(os.path.join(self.data_dir, "projects", "*", "reports", "SES-*.html")):
            sid = os.path.basename(p)[:-5]
            out.append({"id": sid, "path": os.path.relpath(p, self.data_dir).replace(os.sep, "/"),
                        "start_utc": f"{sid[4:8]}-{sid[8:10]}-{sid[10:12]}T{sid[13:15]}:{sid[15:17]}:{sid[17:19]}Z",
                        "events": None, "project": os.path.basename(os.path.dirname(os.path.dirname(p)))})
        return sorted(out, key=lambda r: r["id"])[-30:]

    def preflight(self):
        """Checks shown before going live. Each: name, ok (True/False/None=warning), detail."""
        import shutil
        out = []
        add = lambda n, ok, d: out.append({"name": n, "ok": ok, "detail": d})
        for d in self.daus:
            add(f"{d.name} video", d.connected and d.proc_fps > 5,
                f"{d.proc_fps:.0f} fps" + (" (simulator)" if d.simulated else "") if d.connected else
                f"no video ({getattr(d.source, 'error', '') or 'waiting'})")
            if not d.simulated:
                rc = getattr(d.source, "reconnects", 0)
                add(f"{d.name} network link", None if rc > 2 or d.stalls > 2 else True,
                    f"{rc} reconnect(s), {d.stalls} stall(s), status round-trip {getattr(d.ptz, 'poll_ms', 0):.0f} ms")
                cal = d.cam["ptz"].get("calibrated_utc")
                add(f"{d.name} calibration", True if cal else None,
                    f"calibrated {cal}" if cal else "not calibrated - run it in Setup > Aim & Align")
            ok = bool(d.pose.get("ok", True))
            add(f"{d.name} PTZ", ok, f"{getattr(d.ptz, 'kind', '')} " + ("responding" if ok else
                                                                        getattr(d.ptz, "error", "no response")))
            s = self.cfg["sites"][d.site_id]
            placeholder = abs(s["lat"] - 36.2) < 0.05 and abs(s["lon"] + 115.38) < 0.05
            add(f"{d.name} location", None if placeholder else True,
                f"{s['lat']:.5f}, {s['lon']:.5f}, {s['alt_m']:.0f} m" + (" - placeholder, set in Setup" if placeholder else ""))
        if self.mode == "dual" and len(self.daus) >= 2:
            b = float(np.linalg.norm(self.sites_enu[self.daus[0].site_id] - self.sites_enu[self.daus[1].site_id]))
            add("Triangulation baseline", b >= 300 if b >= 50 else False,
                f"{b:.0f} m between sites" + ("" if b >= 300 else " - short; ranges will be coarse"))
        add("Recorder (ffmpeg)", bool(self.ffmpeg), self.ffmpeg or "not found - video will not be saved")
        free = shutil.disk_usage(self.data_dir).free / 1e9
        add("Disk space", True if free > 20 else (None if free > 5 else False), f"{free:.0f} GB free")
        bad = lambda st: st.startswith(("no ", "NO ")) or "stopped" in st
        soft = lambda st: False if bad(st) else (None if st == "off" else True)
        add("Aircraft (ADS-B)", soft(self.adsb.status), self.adsb.status)
        add("RF monitor", soft(self.rf.status), self.rf.status)
        add("Sensor package", soft(self.sensors.status), self.sensors.status)
        sat = self.satcat.status
        add("Satellite catalogue", True if "tracked" in sat else None, sat)
        if self.notifier.enabled:
            add("Push alerts", None if self.notifier.error else True, self.notifier.error or "ntfy topic set")
        needs = [n for n, on in (("online aircraft", self.cfg["adsb"]["source"] in ("online", "hybrid")),
                                 ("weather", self.cfg["weather"]["source"] == "open-meteo"),
                                 ("satellite updates", self.cfg["satellites"]["source"] == "celestrak"),
                                 ("push alerts", self.notifier.enabled)) if on]
        if needs and not self.rehearsal:
            ok = internet_ok()
            add("Internet", True if ok else None,
                f"reachable (used for {', '.join(needs)})" if ok else
                f"not reachable - {', '.join(needs)} will not update. If Wi-Fi is connected, Windows may be sending "
                f"internet traffic to the camera network: give the Ethernet adapter a fixed address with no gateway")
        return out

    def align(self, cam_id, ref, az=None, el=None):
        """Set north/level offsets so the camera's current pointing equals a known direction."""
        d = self.dau(cam_id)
        site = self.cfg["sites"][d.site_id]
        t = time.time()
        if ref == "moon":
            az, el, _ = astro.moon_azel(t, site["lat"], site["lon"], site["alt_m"])
        elif ref == "sun":
            az, el = sun_azel(t, site["lat"], site["lon"])
        elif ref not in ("custom", None):
            obj = next((o for o in astro.bright_objects(t, site["lat"], site["lon"], 0.0)
                        if o["name"] == str(ref).upper()), None)
            if not obj:
                return {"ok": False, "error": f"{ref} is not above the horizon"}
            az, el = obj["az"], obj["el"]
        az, el = float(az), float(el)
        p = d.cam["ptz"]
        daz = geo.wrap180(az - d.pose["az"])
        del_ = el - d.pose["el"]
        if d.simulated:
            return {"ok": False, "error": "alignment applies to real cameras (simulator is already aligned)"}
        p["north_offset_deg"] = round((p["north_offset_deg"] + daz) % 360.0, 3)
        p["level_offset_deg"] = round(p.get("level_offset_deg", 0.0) + del_, 3)
        self.alignment_changed(d)
        self.say(d.name, f"aligned to {ref.upper()} (az {az:.2f}, el {el:.2f}): north offset "
                         f"{p['north_offset_deg']:.2f}, level offset {p['level_offset_deg']:.2f}")
        return {"ok": True, "north_offset_deg": p["north_offset_deg"], "level_offset_deg": p["level_offset_deg"],
                "correction": [round(daz, 3), round(del_, 3)]}

    def dau(self, cam_id):
        for d in self.daus:
            if d.id == cam_id:
                return d
        raise KeyError(cam_id)

    def say(self, src, msg, level="info"):
        t = time.time()
        with self.lock:
            self.log_lines.append({"t": t, "utc": utc_iso(t), "src": src, "msg": msg, "level": level})
        if self.recorder:
            self.recorder.add_log(t, f"[{src}] {msg}")
        getattr(log, "warning" if level == "warn" else "info")("[%s] %s", src, msg)

    # ---------------------------------------------------------------- DAU callbacks
    def on_lock_start(self, dau, lk):
        self.say(dau.name, f"TARGET ACQUIRED TGT-{lk.id:03d} ({lk.source}) at AZ {lk.az:.2f}")

    def on_lock_end(self, dau, lk, why):
        rej = getattr(lk, "rejected", None)
        self.say(dau.name, f"TGT-{lk.id:03d} {why} after {lk.duration:.1f}s - {lk.classification}",
                 "warn" if rej else "info")
        if rej and self.recorder:
            e = self.event_targets.setdefault(f"{dau.id}:{lk.id}", {
                "camera": dau.id, "target_id": lk.id, "source": lk.source, "classification": lk.classification})
            e["rejected"] = rej

    def on_frame(self, dau, ts, jpeg, raw, row, lk):
        rec = self.recorder
        if rec:
            rec.on_frame(dau.id, ts, jpeg, raw, row)
            if lk and lk.misses == 0 and self.event_thumb[0] < 45 and lk.hits > self.event_thumb[0]:
                self.event_thumb = (lk.hits, jpeg)
                rec.thumb = jpeg
            if lk and lk.misses == 0 and lk.azel:
                self.event_tracks.setdefault(dau.id, []).append(lk.azel[-1])
                e = self.event_targets.setdefault(f"{dau.id}:{lk.id}", {
                    "camera": dau.id, "target_id": lk.id, "first_utc": utc_iso(ts), "source": lk.source,
                    "max_rate_dps": 0.0, "min_el": 90.0, "max_el": -90.0})
                e.update({"last_utc": utc_iso(ts), "classification": lk.classification,
                          "adsb_match": lk.match, "sharp_turns": len(lk.turns), "duration_s": round(lk.duration, 2),
                          "ruleouts": getattr(lk, "ruleouts", {})})
                e["max_rate_dps"] = round(max(e["max_rate_dps"], lk.rate[2]), 3)
                e["min_el"], e["max_el"] = round(min(e["min_el"], lk.el), 3), round(max(e["max_el"], lk.el), 3)

    def identify(self, dau, lk, t):
        """Run the rule-out checks for a locked target and set its classification."""
        lat, lon = self.cfg["sites"][dau.site_id]["lat"], self.cfg["sites"][dau.site_id]["lon"]
        ro = {}
        m = self.adsb.match(dau.site_id, lk.az, lk.el, t)
        moving = None if m else self._moves_with_aircraft(dau, lk, t)
        if m:
            a, sep, rng = m
            ro["aircraft"] = {"result": "MATCH", "detail": f"{a['flight']} {sep:.2f} deg, {rng / 1000:.1f} km, "
                                                           f"{int(a['alt_ft']):,} ft"}
            lk.match = {"flight": a["flight"], "hex": a["hex"], "sep_deg": round(sep, 3), "range_km": round(rng / 1000, 2),
                        "alt_ft": a["alt_ft"]}
            self._learn_alignment(dau, lk, a, t)
        elif moving:
            a, cmp = moving
            rng = a["sites"][dau.site_id]["range_m"]
            ro["aircraft"] = {"result": "MATCH", "detail": f"{a['flight']} moves with it, {cmp['sep']:.1f} deg off "
                                                           f"(camera alignment or feed delay), {rng / 1000:.1f} km, "
                                                           f"{int(a['alt_ft']):,} ft"}
            lk.match = {"flight": a["flight"], "hex": a["hex"], "sep_deg": round(cmp["sep"], 3), "by": "motion",
                        "range_km": round(rng / 1000, 2), "alt_ft": a["alt_ft"]}
            self._learn_alignment(dau, lk, a, t)
        else:
            n = len(self.aircraft_cache)
            ro["aircraft"] = {"result": "CLEAR", "detail": f"no ADS-B within {self.cfg['adsb']['match_deg']} deg "
                                                           f"({n} tracked)" if self.adsb.status != "off" else "ADS-B off"}
            lk.match = None
        tri = self.tri if self.tri and self.tri.get("fresh") else None
        if tri and not m:
            near = self.adsb.nearest_3d(np.array(tri["enu"]), 1500)
            if near:
                ro["aircraft"] = {"result": "MATCH", "detail": f"3D fix {near[1]:.0f} m from {near[0]['flight']}"}
                lk.match = {"flight": near[0]["flight"], "hex": near[0]["hex"], "sep_m": round(near[1])}
        maz, mel, _ = moon_azel(t, lat, lon)
        saz, sel = sun_azel(t, lat, lon)
        msep, ssep = geo.ang_sep(lk.az, lk.el, maz, mel), geo.ang_sep(lk.az, lk.el, saz, sel)
        ro["moon_sun"] = {"result": "MATCH" if (msep < 1.5 and mel > 0) or (ssep < 2 and sel > 0) else "CLEAR",
                          "detail": f"moon {msep:.1f} deg, sun {ssep:.1f} deg"}
        # Stars, planets and fixed lights barely move: sidereal rate is ~0.004 deg/s.
        # Judge on net drift over the last 30 s so a briefly hovering target isn't flagged.
        net = None
        if lk.azel and lk.azel[-1][0] - lk.azel[0][0] >= 30:
            old = next(h for h in lk.azel if lk.azel[-1][0] - h[0] <= 30)
            span = lk.azel[-1][0] - old[0]
            net = geo.ang_sep(old[1], old[2], lk.az, lk.el) / max(span, 1e-3)
        slow = net is not None and net < 0.012
        ro["celestial"] = {"result": "MATCH" if slow else ("CLEAR" if net is not None or lk.rate[2] > 0.05
                                                           else "UNKNOWN"),
                           "detail": (f"30 s drift {net:.4f} deg/s" if net is not None else
                                      f"rate {lk.rate[2]:.3f} deg/s") + (" (sidereal-like)" if slow else "")}
        # Named stars and planets, and catalogued satellites (real sky only: the simulator's sky is invented).
        star = sat = None
        if not dau.simulated:
            if lk.rate[2] < 0.05:
                star = astro.match_bright(lk.az, lk.el, t, lat, lon, self.cfg["catalog"]["match_deg"])
            if star:
                ro["celestial"] = {"result": "MATCH", "detail": f"{star[0]['name']} ({star[0]['kind']}) "
                                                                f"{star[1]:.2f} deg away"}
            if lk.rate[2] > 0.02:
                sat = self.satcat.match(lk.az, lk.el, self.cfg["satellites"]["match_deg"])
        if tri:
            bird = tri["range_m"][dau.site_id] < 400 and tri["speed_mps"] < 25
            ro["bird"] = {"result": "PROBABLE" if bird else "CLEAR",
                          "detail": f"range {tri['range_m'][dau.site_id]:.0f} m, {tri['speed_mps']:.0f} m/s"}
            ro["satellite"] = {"result": "MATCH" if tri["alt_agl_m"] > 150000 else "CLEAR",
                               "detail": f"altitude {tri['alt_agl_m'] / 1000:.1f} km"}
        else:
            ro["bird"] = {"result": "UNKNOWN", "detail": "needs second-site fix for range"}
            cat = self.satcat.status
            ro["satellite"] = {"result": "CLEAR", "detail": f"none of {cat} within "
                                                            f"{self.cfg['satellites']['match_deg']} deg"} \
                if "tracked" in cat and not dau.simulated else \
                {"result": "UNKNOWN", "detail": "satellite catalogue " + ("not used in simulation" if dau.simulated
                                                                          else cat)}
        if sat:
            ro["satellite"] = {"result": "MATCH", "detail": f"{sat[0]['name']} {sat[1]:.2f} deg away, "
                                                            f"{sat[0]['range_km']} km"
                                                            + ("" if sat[0]["sunlit"] else " (in shadow)")}
        lk.ruleouts = ro
        if lk.match:
            cls = f"AIRCRAFT {lk.match['flight']}"
        elif ro["moon_sun"]["result"] == "MATCH":
            cls = "MOON/SUN"
        elif star:
            cls = f"{star[0]['kind'].upper()} {star[0]['name']}"
        elif ro["celestial"]["result"] == "MATCH":
            cls = "CELESTIAL/STATIC"
        elif sat:
            cls = f"SATELLITE {sat[0]['name']}"[:34]
        elif ro["satellite"]["result"] == "MATCH":
            cls = "SATELLITE"
        elif ro["bird"]["result"] == "PROBABLE":
            cls = "PROBABLE BIRD"
        else:
            cls = "UNIDENTIFIED"
        if cls != lk.classification:
            if lk.classification != "UNIDENTIFIED" or cls != "UNIDENTIFIED":
                self.say(dau.name, f"TGT-{lk.id:03d} classified {cls}")
            lk.classification = cls
            lk.identified_since = t if cls != "UNIDENTIFIED" else None
        # wait long enough for an aircraft to be recognised by its motion before calling it unidentified
        if cls == "UNIDENTIFIED" and self.live and lk.duration > 8 and not getattr(lk, "notified", False):
            lk.notified = True
            self.notifier.send("unidentified", f"UNIDENTIFIED target - {dau.name}",
                               f"TGT-{lk.id:03d} at AZ {lk.az:.1f} EL {lk.el:.1f}, {lk.rate[2]:.2f} deg/s, "
                               f"tracked {lk.duration:.0f} s. Not an aircraft, star, planet or known satellite.",
                               priority="high", tags="rotating_light", min_gap=30)

    # ---------------------------------------------------------------- aircraft by motion, and alignment from them
    @staticmethod
    def _recent_track(lk, t, span=15.0, most=60):
        tr = [h for h in lk.azel if t - h[0] <= span]
        step = max(1, len(tr) // most)
        return tr[::-1][::step][::-1]

    def _moves_with_aircraft(self, dau, lk, t):
        """(aircraft, comparison) when the target moves with an ADS-B aircraft beyond the plain match distance."""
        if not self.aircraft_cache or not lk.azel:
            return None
        c = self.cfg["adsb"]
        gate, min_s = float(c.get("motion_gate_deg", 6.0)), float(c.get("motion_min_s", 3.0))
        site = self.sites_enu[dau.site_id]
        track = self._recent_track(lk, t)
        prev = getattr(lk, "fused_hex", None)
        if prev:                    # once recognised, keep it while that aircraft stays near
            a = next((x for x in self.aircraft_cache if x["hex"] == prev), None)
            cmp = airfusion.compare(track, a, site) if a else None
            if cmp and cmp["sep"] <= gate + 1.0:
                return a, cmp
        if t - getattr(lk, "fused_try_t", 0.0) < 1.0:
            return None
        lk.fused_try_t = t
        a, cmp = airfusion.best_match(track, self.aircraft_cache, dau.site_id, site, gate, min_s)
        lk.fused_hex = a["hex"] if a else None
        return (a, cmp) if a else None

    def _learn_alignment(self, dau, lk, a, t):
        """A plane is a light at a known place: how far off the camera sees it measures the camera's alignment.
        Keeps, per lock, the cleanest stretch of at least 8 s along which the target followed the aircraft."""
        if t - getattr(lk, "align_t", 0.0) < 1.0:
            return
        lk.align_t = t
        if t - 12.0 < self.air_aligned_at.get(dau.id, 0.0):    # part of the track was seen before a re-alignment
            return
        cmp = airfusion.compare(self._recent_track(lk, t), a, self.sites_enu[dau.site_id])
        if not cmp or cmp["span_s"] < 8.0 or cmp["scatter"] > 0.3:
            return
        ok, _ = airfusion.moves_with(cmp, float(self.cfg["adsb"].get("motion_gate_deg", 6.0)) + 2.0, 8.0)
        if not ok:
            return
        rows = self.air_align.setdefault(dau.id, {})
        k = f"{lk.id}:{a['hex']}"
        old = rows.get(k)
        if old is None or cmp["scatter"] <= old["scatter"] or cmp["span_s"] > old["span_s"] + 4:
            rows[k] = {"t": t, "hex": a["hex"], "flight": a["flight"], "src": a.get("src", ""),
                       "d_az": round(cmp["d_az"], 3), "d_el": round(cmp["d_el"], 3), "scatter": round(cmp["scatter"], 3),
                       "span_s": round(cmp["span_s"], 1), "az": round(cmp["az"], 1), "el": round(cmp["el"], 1)}

    def air_alignment(self, cam_id, t=None):
        """What the aircraft seen in the last few hours say about this camera's alignment, or None."""
        t = t or time.time()
        rows = [r for r in self.air_align.get(cam_id, {}).values() if t - r["t"] < 4 * 3600]
        if not rows:
            return None
        best = {}
        for r in rows:              # one vote per aircraft: its cleanest pass
            if r["hex"] not in best or r["scatter"] < best[r["hex"]]["scatter"]:
                best[r["hex"]] = r
        v = list(best.values())
        d_az = float(np.median([r["d_az"] for r in v]))
        d_el = float(np.median([r["d_el"] for r in v]))
        spread = max(math.hypot(geo.wrap180(r["d_az"] - d_az) * math.cos(math.radians(r["el"])), r["d_el"] - d_el)
                     for r in v)
        return {"planes": len(v), "d_az": round(d_az, 2), "d_el": round(d_el, 2), "spread": round(spread, 2),
                "flights": [f"{r['flight']} at az {r['az']:.0f} el {r['el']:.0f}" for r in v][:6]}

    def alignment_changed(self, d):
        """North or level changed: what the aircraft measured was against the old alignment."""
        self.air_align.pop(d.id, None)
        self.air_aligned_at[d.id] = time.time()

    def align_aircraft(self, d):
        """Correct north and level by what the aircraft measured (camera minus ADS-B, taken out)."""
        est = self.air_alignment(d.id)
        if not est:
            return {"ok": False, "error": "no aircraft measured yet: let the camera follow a plane that ADS-B "
                                          "reports for 10 s or more, then try again"}
        p = d.cam["ptz"]
        old = (p["north_offset_deg"], p.get("level_offset_deg", 0.0))
        p["north_offset_deg"] = round((p["north_offset_deg"] - est["d_az"]) % 360.0, 3)
        p["level_offset_deg"] = round(p.get("level_offset_deg", 0.0) - est["d_el"], 3)
        p["aligned_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.alignment_changed(d)
        d.sky_fix = None
        if self.save_config:
            self.save_config()
        msg = (f"aligned to {est['planes']} aircraft: north {-est['d_az']:+.2f} deg, level {-est['d_el']:+.2f} deg "
               f"(north offset {old[0]:.2f} -> {p['north_offset_deg']:.2f}, level {old[1]:.2f} -> "
               f"{p['level_offset_deg']:.2f})")
        self.say(d.name, msg)
        return {"ok": True, "message": msg}

    # ---------------------------------------------------------------- fusion loop
    def _loop(self):
        last_air = 0.0
        while self.running:
            t = time.time()
            try:
                acs, trails = self.adsb.snapshot()
                self.aircraft_cache = acs
                if t - self.last_disk_check > 30:
                    import shutil
                    self.last_disk_check = t
                    self.disk_free_gb = shutil.disk_usage(self.data_dir).free / 1e9
                    if self.live:
                        self._save_session()  # heartbeat: a restart soon after picks the session back up
                self._triangulate(t)
                self._auto_cue(t)
                self.pair.step(t)
                self._triggers(t)
                if self.recorder and t - last_air >= 1.0:
                    last_air = t
                    for a in acs:
                        s = a["sites"].get("A", {})
                        self.recorder.air_rows.append([utc_iso(t), a["hex"], a["flight"], f"{a['lat']:.5f}",
                                                       f"{a['lon']:.5f}", a["alt_ft"], a["gs_kt"], a["track"],
                                                       a["squawk"], f"{s.get('az', 0):.3f}", f"{s.get('el', 0):.3f}",
                                                       f"{s.get('range_m', 0) / 1000:.2f}"])
            except Exception:
                log.exception("mission loop")
            time.sleep(0.1)

    def _triangulate(self, t):
        locked = [d for d in self.daus if d.lock and d.lock.misses < 3 and d.lock.azel and t - d.lock.t < 0.5]
        fresh = False
        if len(locked) >= 2:
            d1, d2 = locked[0], locked[1]
            if d1.site_id != d2.site_id:
                l1, l2 = d1.lock, d2.lock
                r = geo.triangulate(self.sites_enu[d1.site_id], geo.dir_from_azel(l1.az, l1.el),
                                    self.sites_enu[d2.site_id], geo.dir_from_azel(l2.az, l2.el))
                if r and r["convergence_deg"] > 1.0 and r["miss_m"] < max(150.0, 0.05 * r["range1_m"]):
                    p = r["point"]
                    self.tri_smooth = p if self.tri_smooth is None or \
                        np.linalg.norm(p - self.tri_smooth) > 2000 else self.tri_smooth * 0.6 + p * 0.4
                    self.tri_hist.append((t, self.tri_smooth.copy()))
                    speed = 0.0
                    pts = [h for h in self.tri_hist if t - h[0] < 1.5]
                    if len(pts) >= 4 and pts[-1][0] - pts[0][0] > 0.3:
                        tt = np.array([q[0] for q in pts]) - t
                        P = np.array([q[1] for q in pts])
                        v = np.polyfit(tt, P, 1)[0]
                        speed = float(np.linalg.norm(v))
                    lat, lon, alt = geo.ll_from_enu(self.tri_smooth, *self.ref)
                    ground = self.ref[2]
                    q = "GOOD" if r["miss_m"] < 40 and r["convergence_deg"] > 4 else (
                        "FAIR" if r["miss_m"] < 120 else "POOR")
                    self.tri = {
                        "fresh": True, "t": t, "enu": [round(float(v), 1) for v in self.tri_smooth],
                        "lat": lat, "lon": lon, "alt_msl_m": alt, "alt_agl_m": alt - ground,
                        "range_m": {d1.site_id: r["range1_m"], d2.site_id: r["range2_m"]},
                        "miss_m": r["miss_m"], "convergence_deg": r["convergence_deg"], "speed_mps": speed,
                        "quality": q, "targets": [f"{d1.id}:TGT-{l1.id:03d}", f"{d2.id}:TGT-{l2.id:03d}"],
                        "baseline_m": float(np.linalg.norm(self.sites_enu[d1.site_id] - self.sites_enu[d2.site_id])),
                    }
                    fresh = True
                    if self.recorder:
                        e, n, u = self.tri_smooth
                        self.recorder.tri_rows.append([utc_iso(t), f"{t:.3f}", f"{e:.1f}", f"{n:.1f}", f"{u:.1f}",
                                                       f"{lat:.6f}", f"{lon:.6f}", f"{alt:.1f}",
                                                       f"{r['range1_m']:.1f}", f"{r['range2_m']:.1f}",
                                                       f"{r['miss_m']:.1f}", f"{r['convergence_deg']:.2f}",
                                                       f"{speed:.1f}", q])
        if not fresh:
            if self.tri:
                self.tri["fresh"] = False
                if t - self.tri["t"] > 5:
                    self.tri_smooth = None
        self.hud_state = {"tri": self.tri}

    def _auto_cue(self, t):
        """Hand an unidentified target to a DAU that is idle or busy with a known aircraft,
        so a second site can get a fix for triangulation."""
        if not self.cfg["follow"].get("auto_cue", True) or len(self.daus) < 2 or self.pair.active():
            return
        for src in self.daus:
            lk = src.lock
            if not lk or lk.classification != "UNIDENTIFIED" or lk.duration < 2 or lk.misses:
                continue
            for dst in self.daus:
                if dst is src or dst.site_id == src.site_id or not dst.follow:
                    continue
                dl = dst.lock
                busy = dl and (dl.classification == "UNIDENTIFIED" or dl.source == "manual")
                if busy or t - self.last_cue.get(dst.id, 0) < 8:
                    continue
                self.last_cue[dst.id] = t
                r = self._cue({"from": src.id, "to": dst.id})
                if r.get("ok"):
                    dst.cue_hint = (r["az"], r["el"], t + 8)

    def _triggers(self, t):
        reasons = []
        if any(d.pose.get("moving") or d.pose.get("cmd_active") for d in self.daus if not d.simulated):
            self.sensors.hold(t + 3.0)
        hold = self.cfg["track"].get("trigger_hold_s", 1.5)
        for d in self.daus:
            lk = d.lock
            # Only a lock that has held up for a moment starts a recording; the pre-roll still has its start.
            if lk and lk.hits > 5 and (lk.source == "manual" or lk.duration >= hold):
                reasons.append(f"{d.name} track TGT-{lk.id:03d}")
        rf = self.rf.active_trigger
        if rf and self.cfg["rf"]["trigger_records"]:
            reasons.append(f"RF {rf['f_mhz']} MHz +{rf['excess_db']} dB")
        st = self.sensors.active_trigger
        if st and self.cfg["sensors"]["trigger_records"]:
            reasons.append(f"sensor {st['sensor']}")
        if not self.live:
            reasons = []  # standby: watch, but nothing records automatically
        if self.manual_record:
            reasons.append("operator")
        for trig, kind in ((rf, "RF"), (st, "SENSOR")):
            if trig and trig.get("t") and not trig.get("_logged"):
                trig["_logged"] = True
                if kind == "RF":
                    self.say("RF", f"RF ANOMALY {trig['f_mhz']} MHz ({trig['band']}) +{trig['excess_db']} dB", "warn")
                else:
                    self.say("MSDAU", f"SENSOR ANOMALY {trig['sensor']} = {trig['value']} "
                                      f"(baseline {trig['baseline']})", "warn")
                if self.recorder:
                    self.event_triggers.append({"utc": utc_iso(t), "kind": kind, **{k: v for k, v in trig.items()
                                                                                   if not k.startswith("_")}})
        if reasons:
            self.last_trigger_t = t
            if not self.recorder:
                self._open_event(t, "; ".join(reasons))
        if self.recorder:
            rc = self.cfg["record"]
            if (t - self.last_trigger_t > rc["post_s"] and not self.manual_record) or \
                    t - self.recorder.t_start > rc["max_s"]:
                self._close_event(t)

    # ---------------------------------------------------------------- events
    def _open_event(self, t, reason):
        import shutil
        self.disk_free_gb = shutil.disk_usage(self.data_dir).free / 1e9
        if self.disk_free_gb < self.cfg["record"].get("min_free_gb", 2.0) and not self.manual_record:
            if t - self.last_disk_warn > 60:
                self.last_disk_warn = t
                self.say("MC", f"DISK NEARLY FULL ({self.disk_free_gb:.1f} GB free) - automatic recording paused. "
                               f"Free up space; manual record (R) still works.", "warn")
            return
        eid = "EVT-" + datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y%m%d-%H%M%SZ")
        sim = any(d.simulated for d in self.daus)
        self.event_targets, self.event_tracks, self.event_triggers = {}, {}, []
        self.tri_count0 = 0
        rec = EventRecorder(self.cfg, self.data_dir, self.ffmpeg, eid, t, reason, sim, cfgmod.project_slug(self.cfg))
        self.event_thumb = (0, None)
        if self.session:
            self.session["events"] += 1
            self.session["event_ids"].append(eid)
            self._save_session()
        for d in self.daus:
            rec.add_camera(d.id, d.preroll())
        self.recorder = rec
        self.recording = True
        self.say("MC", f"TRIGGER - recording {eid}: {reason}", "warn")

    def _close_event(self, t):
        rec = self.recorder
        if not rec:
            return
        self.recorder = None
        self.recording = False
        turns = {}
        for cam_id, hist in self.event_tracks.items():
            tc = self.cfg["track"]
            turns[cam_id] = geo.find_sharp_turns(hist, tc["sharp_turn_deg"], tc["sharp_turn_window_s"])
        targets = list(self.event_targets.values())
        tags = []
        kept = [x for x in targets if not x.get("rejected")]
        planes_only = bool(kept) and all((x.get("classification") or "").startswith("AIRCRAFT") for x in kept)
        if any(turns.values()) and not planes_only:     # a plane's "turns" are the lock wobbling, not the plane
            tags.append("SHARPTURN")
        if len(rec.tri_rows) > 5:
            tags.append("TRI")
        if any((x.get("classification") or "").startswith("AIRCRAFT") for x in targets):
            tags.append("ADSB")
        real = [x for x in targets if not x.get("rejected")]
        if any(x.get("classification") == "UNIDENTIFIED" for x in real):
            tags.append("UNID")
        if targets and not real and not self.event_triggers and "operator" not in rec.reason:
            tags.append("REJECTED")   # every lock in it failed the sanity checks (horizon, speed, path, camera travel)
        if rec.simulated:
            tags.append("SIM")
        site = self.cfg["sites"]["A"]
        maz, mel, ill = moon_azel(rec.t_start, site["lat"], site["lon"])
        saz, sel = sun_azel(rec.t_start, site["lat"], site["lon"])
        tri_summary = None
        if rec.tri_rows:
            alts = [float(r[7]) for r in rec.tri_rows]
            rngs = [float(r[8]) for r in rec.tri_rows]
            spd = [float(r[12]) for r in rec.tri_rows]
            tri_summary = {"fixes": len(rec.tri_rows), "alt_msl_m": [round(min(alts)), round(max(alts))],
                           "min_range_a_m": round(min(rngs)), "max_speed_mps": round(max(spd), 1)}
        summary = {
            "id": rec.id, "project": self.project.get("name", ""), "session": (self.session or {}).get("id"),
            "mode": self.mode, "start_utc": utc_iso(rec.t_start), "end_utc": utc_iso(t),
            "duration_s": round(t - rec.t_start, 2), "pre_s": self.cfg["record"]["pre_s"], "reason": rec.reason,
            "simulated": rec.simulated, "tags": tags, "targets": targets,
            "cameras": {d.id: {"name": d.name, "site": d.site_id, "model": d.model, "simulated": d.simulated,
                               "frames": rec.frame_counts.get(d.id, 0), "turns": turns.get(d.id, [])}
                        for d in self.daus},
            "triangulation": tri_summary, "triggers": self.event_triggers,
            "weather": dict(self.weather.current), "sun": {"az": round(saz, 2), "el": round(sel, 2)},
            "moon": {"az": round(maz, 2), "el": round(mel, 2), "illum": round(ill, 2)},
            "sites": self.cfg["sites"],
        }
        hist = {k: list(v) for k, v in self.event_tracks.items()}
        self.finalizers.append(rec.finish(t, summary, self.rf, self.sensors, self.weather, self.raw_buffers, hist,
                                          self._event_done))
        self.say("MC", f"EVENT CLOSED {rec.id} ({summary['duration_s']:.1f}s) tags: {' '.join(tags) or '-'}")

    def _event_done(self, eid, folder, summary):
        rel = os.path.relpath(folder, self.data_dir).replace(os.sep, "/")
        entry = self._event_entry(summary, rel)
        with self.lock:
            self.events = [e for e in self.events if e["id"] != eid] + [entry]
        self.say("MC", f"{eid} saved: {len(summary.get('files', []))} files")
        if "REJECTED" in summary.get("tags", []):
            return    # no push alert for a lock the sanity checks threw out
        self.notifier.send("event", f"Event recorded: {' '.join(summary.get('tags', [])) or 'no tags'}",
                           f"{eid}, {summary['duration_s']:.0f} s. {summary.get('reason', '')}")

    @staticmethod
    def _event_entry(s, rel):
        return {"id": s["id"], "dir": rel, "project": s.get("project", ""), "start_utc": s["start_utc"],
                "duration_s": s["duration_s"],
                "tags": s.get("tags", []), "reason": s.get("reason", ""), "files": s.get("files", []),
                "session": s.get("session"), "thumb": "thumb.jpg" in s.get("files", []),
                "video": next((f for f in s.get("files", []) if f.endswith("_annotated.mp4")), None),
                "targets": [{"camera": x["camera"], "target_id": x["target_id"], "classification": x.get("classification"),
                             "duration_s": x.get("duration_s"), "sharp_turns": x.get("sharp_turns", 0)}
                            for x in s.get("targets", [])],
                "triangulation": s.get("triangulation"), "simulated": s.get("simulated")}

    def _load_events(self):
        out = []
        for p in glob.glob(os.path.join(self.data_dir, "**", "event.json"), recursive=True):
            if "submissions" in p:
                continue
            try:
                with open(p, encoding="utf-8") as f:
                    s = json.load(f)
                out.append(self._event_entry(s, os.path.relpath(os.path.dirname(p), self.data_dir).replace(os.sep, "/")))
            except Exception:
                pass
        out.sort(key=lambda e: e["start_utc"])
        return out[-300:]

    # ---------------------------------------------------------------- commands
    def command(self, c):
        cmd = c.get("cmd")
        cam = c.get("cam")
        d = self.dau(cam) if cam else None
        if cmd == "pair_mode":
            return self.pair.set_mode(c.get("value", "independent"))
        if cmd == "match_cameras":
            return self.pair.match()
        if cmd in ("jog", "aim", "goto", "home", "stop", "set_home") and d and not c.get("_fanned"):
            group = self.pair.fan_out(c)
            if group:
                # LINKED: the same move for both cameras (each to the same direction, at the same zoom)
                r = None
                for g in group:
                    cg = dict(c, cam=g.id, _fanned=True)
                    if cmd == "home" and g is not group[0]:
                        cg = dict(cg, cmd="aim", az=group[0].ptz.home[0], el=group[0].ptz.home[1],
                                  zoom=group[0].ptz.home[2])
                    rr = self.command(cg)
                    r = r or rr
                return r if r is not None else {"ok": True}
            if cmd == "set_home" and self.pair.mode == "split" and d in self.pair.cams[1:]:
                self.pair.set_split_home(d)
        if cmd == "go_live":
            self.go_live()
        elif cmd == "standby":
            self.standby()
        elif cmd == "align":
            return self.align(cam, c.get("ref", "moon"), c.get("az"), c.get("el"))
        elif cmd == "arm":
            d.armed = bool(c.get("value", not d.armed))
            self.say(d.name, "detection ARMED" if d.armed else "detection STANDBY")
        elif cmd == "follow":
            d.follow = bool(c.get("value", not d.follow))
            if not d.follow:
                d.ptz.stop()
            self.say(d.name, f"PTZ follow {'ON' if d.follow else 'OFF'}")
        elif cmd == "manual":
            d.manual = bool(c.get("value", not d.manual))
            if d.manual:
                if d.lock:
                    d.release(ignore=False, why="operator took manual control")
                d.ptz.stop()
            self.say(d.name, "MANUAL control: the operator steers, tracking is paused" if d.manual
                     else "TRACKING control: the camera locks and follows targets")
        elif cmd == "aim":
            if d.calibrating:
                return {"ok": False, "error": "calibration is running"}
            if c.get("release") and d.lock:           # pointed somewhere else from the sky view
                d.release(ignore=False, why="operator re-aimed the camera")
            az = float(c["az"]) % 360.0 if c.get("az") is not None else d.pose["az"]
            el = max(-5.0, min(89.5, float(c["el"]))) if c.get("el") is not None else d.pose["el"]
            zoom = c.get("zoom")
            if zoom is not None:
                zoom = max(1.0, min(float(d.cam["ptz"].get("max_zoom", 25.0)), float(zoom)))
            d.ptz.goto(az, el, zoom)
        elif cmd == "auto_zoom":
            d.auto_zoom = bool(c.get("value", not d.auto_zoom))
        elif cmd == "debug":
            d.debug_view = bool(c.get("value", not d.debug_view))
        elif cmd == "sky":
            d.sky_overlay = bool(c.get("value", not d.sky_overlay))
        elif cmd == "sky_all":
            d.sky_all = bool(c.get("value", not d.sky_all))
        elif cmd == "sky_const":
            d.sky_const = bool(c.get("value", not d.sky_const))
        elif cmd == "release":
            d.release()
        elif cmd == "lock_at":
            d.lock_at(c["x"], c["y"])
            self.say(d.name, f"operator designated target at ({c['x']:.0f},{c['y']:.0f})")
        elif cmd == "jog":
            sp = float(c.get("speed", 0.25))
            d.ptz.set_rates(float(c.get("pan", 0)) * sp * d.cam["ptz"]["max_pan_dps"],
                            float(c.get("tilt", 0)) * sp * d.cam["ptz"]["max_tilt_dps"],
                            float(c.get("zoom", 0)) * 0.8, hold=float(c.get("hold", 0.35)))
        elif cmd == "stop":
            d.ptz.stop()
        elif cmd == "home":
            if d.lock:
                d.release()
            d.ptz.go_home()
            self.say(d.name, "slewing to home position")
        elif cmd == "set_home":
            h = d.ptz.set_home()
            self.say(d.name, f"home set to AZ {h[0]:.2f} EL {h[1]:.2f} Z {h[2]:.1f}")
        elif cmd == "goto":
            d.ptz.goto(float(c["az"]), float(c["el"]), c.get("zoom"))
        elif cmd == "cue":
            return self._cue(c)
        elif cmd == "record":
            self.manual_record = bool(c.get("value", not self.manual_record))
            self.say("MC", "operator recording " + ("START" if self.manual_record else "STOP"))
        elif cmd == "mark":
            self.say("OPERATOR", c.get("text") or "MARK")
        elif cmd == "sim_spawn":
            if not self.world:
                return {"ok": False, "error": "simulator not running"}
            oid = self.world.spawn(c.get("kind", "anomaly"))
            self.say("SIM", f"spawned {c.get('kind')} #{oid}")
        elif cmd == "sim_mode":
            if self.world:
                self.world.set_mode(c.get("value", "night"))
                for dd in self.daus:
                    dd.det.reset()
        elif cmd == "calibrate":
            return self.calibrate(d, c)
        elif cmd in ("sky_mode", "lock_focus", "autofocus", "restore_camera"):
            return self.camera_prep(d, cmd)
        elif cmd == "focus":
            return self.focus(d, c)
        elif cmd == "star_check":
            return self.star_check(d)
        elif cmd == "photo":
            return self.photo(d, c)
        elif cmd == "star_align":
            return self.star_align(d)
        elif cmd == "align_aircraft":
            return self.align_aircraft(d)
        elif cmd == "identify_at":
            t = time.time()
            res = self.skyid.identify(d, float(c["x"]), float(c["y"]), t, self.overlay_objects(d, t))
            top = res["matches"][0] if res["matches"] else None
            if top:
                d.highlight = {"az": top["az"], "el": top["el"], "name": top.get("label") or top["name"].upper()}
            else:
                d.highlight = {"az": res["point"]["az"], "el": res["point"]["el"], "name": "?"}
            d.highlight_until = t + 8.0
            return res
        elif cmd == "test_push":
            if not self.notifier.enabled:
                return {"ok": False, "error": "set a push topic first"}
            self.notifier.send("test", "UFO DAP test alert", "Push alerts are working.", tags="white_check_mark")
        elif cmd == "rf_burst":
            self.rf.inject_burst()
        elif cmd == "sensor_disturb":
            self.sensors.disturb()
        else:
            return {"ok": False, "error": f"unknown command {cmd}"}
        return {"ok": True}

    def star_check(self, d):
        """Tell stars from hot pixels and grain by nudging the camera, then set the night view's levels."""
        from .starcheck import StarCheck
        cur = self.star_checks.get(d.id)
        if cur and cur.state == "running":
            return {"ok": False, "error": "a star check is already running"}
        if d.calibrating:
            return {"ok": False, "error": "calibration is running"}
        if self.live:
            return {"ok": False, "error": "end the live session first (the check moves the camera)"}
        if not d.connected:
            return {"ok": False, "error": "no video from this camera"}
        if d.lock:
            return {"ok": False, "error": "release the target first"}
        sc = StarCheck(d, self)
        self.star_checks[d.id] = sc
        sc.start()
        return {"ok": True}

    def calibrate(self, d, c):
        act = c.get("action", "start")
        cur = self.cal.get(d.id)
        if act == "start":
            if cur and cur.state == "running":
                return {"ok": False, "error": "calibration already running"}
            if self.live:
                return {"ok": False, "error": "end the live session before calibrating"}
            if not d.connected:
                return {"ok": False, "error": "no video from this camera"}
            steps = tuple(x for x in c.get("steps", ("angles", "optics", "zoom", "speed"))
                          if x in ("angles", "optics", "zoom", "speed", "stars", "sun", "sky"))
            self.cal[d.id] = Calibrator(d, self, steps)
            self.cal[d.id].start()
            self.say(d.name, f"calibration started ({', '.join(steps)})")
        elif not cur:
            return {"ok": False, "error": "no calibration has been run"}
        elif act == "cancel":
            cur.cancel = True
        elif act == "apply":
            if cur.state != "done":
                return {"ok": False, "error": "calibration did not finish"}
            changes = cur.apply()
            self.alignment_changed(d)
            self.say(d.name, "calibration applied: " + ("; ".join(changes) or "no changes needed"))
            return {"ok": True, "changes": changes}
        elif act == "discard":
            cur.revert_trial()
            del self.cal[d.id]
        return {"ok": True}

    def photo(self, d, c):
        """Star photography: start an exposure, a sky survey or an all-night program, or stop one."""
        from .photo import PhotoSession
        act = c.get("action", "start")
        cur = self.photos.get(d.id)
        busy = cur and cur.state not in ("done",)
        if act == "stop":
            if not busy:
                return {"ok": False, "error": "no photography running"}
            cur.running = False
            return {"ok": True}
        if busy:
            return {"ok": False, "error": "photography is already running on this camera"}
        if d.calibrating:
            return {"ok": False, "error": "calibration or a star check is running"}
        if not d.connected:
            return {"ok": False, "error": "no video from this camera"}
        if d.lock:
            return {"ok": False, "error": "release the target first"}
        mode = c.get("mode", "exposure")
        if mode not in ("exposure", "survey", "program"):
            return {"ok": False, "error": f"unknown photo mode {mode}"}
        if d.pose.get("el", 0) < 5 and mode != "survey":
            return {"ok": False, "error": "point the camera at the sky first"}
        ph = PhotoSession(d, self, mode,
                          duration_s=float(c.get("duration_s", 300 if mode == "exposure" else 0) or 0),
                          survey_every_s=float(c.get("survey_every_min", 15)) * 60.0,
                          trails=bool(c.get("trails", True)),
                          events_priority=bool(c.get("events_priority", True)),
                          until_dawn=bool(c.get("until_dawn", mode == "program")))
        self.photos[d.id] = ph
        ph.start()
        return {"ok": True, "dir": ph.rel}

    def star_align(self, d):
        """Calibrate from the stars in view: north, level and this zoom's true field of view, from the sky fit."""
        from .skyid import unapply_fix
        f = getattr(d, "sky_fix", None)
        if d.simulated:
            return {"ok": False, "error": "the simulated camera is already aligned"}
        if not f or time.time() - f["t"] > 20 or f["n"] < 10:
            return {"ok": False, "error": "needs a recent sky fit with at least 10 stars - turn SKY on and keep the "
                                          "camera still on a clear patch of sky for a few seconds"}
        if d.pose.get("moving") or abs(d.pose["zoom"] - f["zoom"]) > 0.02 * f["zoom"]:
            return {"ok": False, "error": "the camera moved since the fit - wait a few seconds and try again"}
        pose, w, h = dict(d.pose), d.W, d.H
        ux, uy = unapply_fix(f, pose, w, h, w / 2.0, h / 2.0)
        az_t, el_t = geo.pixel_to_azel(ux, uy, w, h, pose["az"], pose["el"], pose["hfov"])
        d_az, d_el = geo.wrap180(az_t - pose["az"]), el_t - pose["el"]
        p = d.cam["ptz"]
        ch = []

        def setv(k, v):
            ch.append(f"{k}: {p.get(k)} -> {v}")
            p[k] = v
        setv("north_offset_deg", round((p["north_offset_deg"] + d_az) % 360.0, 3))
        setv("level_offset_deg", round(p.get("level_offset_deg", 0.0) + d_el, 3))
        hf = round(f["hfov_true"], 3)
        z = round(float(pose["zoom"]), 2)
        tab = [list(r) for r in (p.get("zoom_table") or [])]
        if abs(z - 1.0) < 0.05:
            setv("hfov_wide_deg", hf)
            if tab:
                tab = [r for r in tab if abs(r[0] - 1.0) > 0.05] + [[1.0, hf]]
        else:
            if not tab:
                tab = [[1.0, p["hfov_wide_deg"]]]
            tab = [r for r in tab if abs(r[0] - z) > 0.03 * z] + [[z, hf]]
        if tab:
            setv("zoom_table", sorted(tab))
        p["aligned_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        d.sky_fix = None                               # the pointing it was measured against has changed
        self.alignment_changed(d)
        if self.save_config:
            self.save_config()
        roll = f.get("rot_deg", 0.0)
        msg = (f"aligned to {f['n']} stars: north {d_az:+.2f} deg, level {d_el:+.2f} deg, field of view {hf:.2f} deg "
               f"at {z:g}x" + (f"; the camera is rolled {roll:+.2f} deg (the sky labels allow for it)" if abs(roll) > 0.2 else ""))
        self.say(d.name, msg)
        return {"ok": True, "changes": ch, "message": msg}

    def focus(self, d, c):
        """Focus from the dashboard. action: auto (focus once), near / far (hold: send again every few tenths of
        a second; the lens stops by itself hold seconds after the last one), stop, lock (manual), unlock
        (semi-auto), status."""
        if d.simulated:
            return {"ok": False, "error": "focus applies to real cameras"}
        from .dahua import Dahua, DahuaError
        act = c.get("action", "auto")
        dh = Dahua.for_camera(d.cam)
        fm = self.focus_moves.setdefault(d.id, {"code": None, "until": 0.0, "lock": threading.Lock()})
        try:
            if act in ("near", "far"):
                with fm["lock"]:
                    want = "FocusNear" if act == "near" else "FocusFar"
                    if fm["code"] and fm["code"] != want:
                        dh.focus_stop(fm["code"])
                        fm["code"] = None
                    if not fm["code"]:
                        fm["code"] = dh.focus_move(-1 if act == "near" else 1, c.get("speed", 3))
                        threading.Thread(target=self._focus_watch, args=(d, fm), daemon=True).start()
                    fm["until"] = time.time() + min(1.0, float(c.get("hold", 0.4)))
                return {"ok": True}
            if act == "stop":
                with fm["lock"]:
                    if fm["code"]:
                        dh.focus_stop(fm["code"])
                        fm["code"] = None
                return {"ok": True}
            if act == "auto":
                dh.autofocus()
                self.say(d.name, "camera: focusing once")
            elif act in ("lock", "unlock"):
                rows = dh.lock_focus() if act == "lock" else dh.unlock_focus()
                for r in rows:
                    self.say(d.name, f"camera: {r['name']} - {r['detail']}")
            d.focus_locked = dh.focus_locked()
            return {"ok": True, "locked": d.focus_locked}
        except DahuaError as e:
            return {"ok": False, "error": str(e)}

    def _focus_watch(self, d, fm):
        """Stop a held focus move once the dashboard stops asking for it (button released, page closed)."""
        from .dahua import Dahua, DahuaError
        while True:
            time.sleep(0.05)
            with fm["lock"]:
                if not fm["code"]:
                    return
                if time.time() >= fm["until"]:
                    try:
                        Dahua.for_camera(d.cam).focus_stop(fm["code"])
                    except DahuaError as e:
                        log.warning("focus stop failed: %s", e)
                    fm["code"] = None
                    return

    def camera_prep(self, d, cmd):
        """Dahua camera settings for sky work. Returns per-setting results."""
        if d.simulated:
            return {"ok": False, "error": "camera settings apply to real cameras"}
        from .dahua import Dahua, DahuaError
        dh = Dahua.for_camera(d.cam)
        try:
            if not dh.available():
                return {"ok": False, "error": "this camera does not answer the Dahua settings API"}
            if cmd == "sky_mode":
                rows = dh.sky_mode()
            elif cmd == "lock_focus":
                rows = dh.lock_focus()
            elif cmd == "restore_camera":
                rows = dh.restore()
            else:
                dh.autofocus()
                rows = [{"name": "Autofocus", "ok": True, "detail": "focusing once - wait for it to settle"}]
        except DahuaError as e:
            return {"ok": False, "error": str(e)}
        for r in rows:
            self.say(d.name, f"camera: {r['name']} - {r['detail']}")
        if cmd in ("lock_focus", "restore_camera"):
            d.focus_locked = dh.focus_locked()
        return {"ok": True, "rows": rows}

    def sky_objects(self, t):
        """Bright stars and planets above site A, refreshed every few seconds."""
        if t - self.sky_cache[0] > 5:
            a = self.cfg["sites"]["A"]
            objs = [{"name": o["name"], "kind": o["kind"], "az": round(o["az"], 2), "el": round(o["el"], 2),
                     "mag": o["mag"]} for o in astro.bright_objects(t, a["lat"], a["lon"], 3.0, 2.3)]
            self.sky_cache = (t, objs)
        return self.sky_cache[1]

    def overlay_objects(self, d, t):
        """What the video overlay labels for one camera: planets, bright stars, the Moon and Sun, and
        catalogued satellites. Fixed-sky positions are recomputed each second (they drift ~0.004 deg/s);
        satellites carry rates so the overlay can place them at frame time."""
        site = self.cfg["sites"][d.site_id]
        cache = self.overlay_cache.get(d.site_id)
        if not cache or t - cache[0] > 1.0:
            objs = [{"name": o["name"].title(), "kind": o["kind"], "az": o["az"], "el": o["el"], "mag": o["mag"]}
                    for o in astro.bright_objects(t, site["lat"], site["lon"], -1.0, 3.5) if o["kind"] == "planet"]
            maz, mel, frac = astro.moon_azel(t, site["lat"], site["lon"], site["alt_m"])
            if mel > -1:
                objs.append({"name": f"Moon {frac * 100:.0f}%", "kind": "moon", "az": maz, "el": mel, "mag": -10})
            saz, sel = sun_azel(t, site["lat"], site["lon"])
            if sel > -1:
                objs.append({"name": "Sun", "kind": "sun", "az": saz, "el": sel, "mag": -26})
            cache = (t, objs)
            self.overlay_cache[d.site_id] = cache
        out = list(cache[1])
        for s in self.satcat.snapshot(200):
            dt = max(0.0, min(3.0, t - s.get("t", t)))
            out.append({"name": s["name"], "kind": "sat", "az": s["az"] + s.get("daz", 0) * dt,
                        "el": s["el"] + s.get("del", 0) * dt, "sunlit": s.get("sunlit", True)})
        return out

    def _cue(self, c):
        """Point one DAU at the target another DAU holds (handoff for triangulation)."""
        src, dst = self.dau(c["from"]), self.dau(c["to"])
        lk = src.lock
        if not lk:
            return {"ok": False, "error": f"{src.name} has no target"}
        if self.tri and self.tri.get("fresh"):
            p = np.array(self.tri["enu"])
            how = "3D fix"
        elif lk.match and lk.match.get("range_km"):
            p = self.sites_enu[src.site_id] + geo.dir_from_azel(lk.az, lk.el) * lk.match["range_km"] * 1000
            how = "ADS-B range"
        else:
            rng = float(c.get("range_m", self.cfg["follow"]["cue_range_m"]))
            p = self.sites_enu[src.site_id] + geo.dir_from_azel(lk.az, lk.el) * rng
            how = f"assumed range {rng / 1000:.1f} km"
        az, el, _ = geo.azel_range(self.sites_enu[dst.site_id], p)
        if dst.lock:
            dst.release(ignore=False, why=f"dropped for cue from {src.name}")
        dst.ptz.goto(az, el, 1.0)
        dst.no_autolock_until = time.time() + 1.5
        self.say("MC", f"CUE {src.name} TGT-{lk.id:03d} -> {dst.name}: AZ {az:.2f} EL {el:.2f} ({how})")
        return {"ok": True, "az": az, "el": el}

    # ---------------------------------------------------------------- state
    def state(self):
        t = time.time()
        acs, trails = self.adsb.snapshot()
        site = self.cfg["sites"]["A"]
        maz, mel, ill = moon_azel(t, site["lat"], site["lon"])
        saz, sel = sun_azel(t, site["lat"], site["lon"])
        tri = None
        if self.tri:
            tri = dict(self.tri)
            tri["age_s"] = round(t - tri["t"], 1)
            tri["trail"] = [[round(float(p[0])), round(float(p[1])), round(float(p[2]))]
                            for _, p in list(self.tri_hist)[-200::2]]
        with self.lock:
            log_tail = list(self.log_lines)[-80:]
            events = self.events[-40:]
        return {
            "t": t, "utc": utc_iso(t), "uptime_s": round(t - self.started),
            "system": self.cfg["system"]["name"], "mission_id": id(self), "mode": self.mode,
            "project": self.project, "setup_done": bool(self.cfg["system"].get("setup_done")),
            "live": self.live, "rehearsal": self.rehearsal,
            "disk_free_gb": round(self.disk_free_gb, 1),
            "cal": {k: c.summary() for k, c in self.cal.items()},
            "photo": {k: ph.summary() for k, ph in self.photos.items()},
            "pair": self.pair.state(),
            "air_align": {d.id: self.air_alignment(d.id, t) for d in self.daus},
            "reports": self.reports[-12:],
            "notify": {"enabled": self.notifier.enabled, "sent": self.notifier.sent, "error": self.notifier.error},
            "adsb_detail": self.adsb.detail,
            "session": None if not self.session else {**self.session, "elapsed_s": round(t - self.session["start"])},
            "sites": {sid: {**s, "enu": [round(float(v), 1) for v in self.sites_enu[sid]]}
                      for sid, s in self.cfg["sites"].items()},
            "daus": [d.state() for d in self.daus],
            "aircraft": [{"hex": a["hex"], "flight": a["flight"], "alt_ft": a["alt_ft"], "gs_kt": a["gs_kt"],
                          "track": a["track"], "squawk": a["squawk"], "lat": a["lat"], "lon": a["lon"], "src": a.get("src", ""),
                          "e": round(float(a["enu"][0])), "n": round(float(a["enu"][1])),
                          "sites": {k: {kk: round(vv, 3) for kk, vv in v.items()} for k, v in a["sites"].items()},
                          "trail": trails.get(a["hex"], [])[-30:]} for a in acs],
            "adsb_status": self.adsb.status,
            "tri": tri,
            "rf": self.rf.snapshot(),
            "sensors": self.sensors.snapshot(),
            "msdau": msdau.snapshot_for(self.cfg),
            "weather": {"status": self.weather.status, **self.weather.current},
            "sky": {"sun": {"az": round(saz, 2), "el": round(sel, 2)},
                    "moon": {"az": round(maz, 2), "el": round(mel, 2), "illum": round(ill, 2)},
                    "objects": self.sky_objects(t), "sats": self.satcat.snapshot(25),
                    "sat_status": self.satcat.status},
            "recording": self.recording,
            "event": None if not self.recorder else {
                "id": self.recorder.id, "elapsed_s": round(t - self.recorder.t_start, 1),
                "reason": self.recorder.reason},
            "manual_record": self.manual_record,
            "log": log_tail,
            "events": events,
            "sim": {"active": self.world is not None, "mode": self.world.mode if self.world else None},
            "ffmpeg": bool(self.ffmpeg),
        }
