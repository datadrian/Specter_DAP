"""Holds the running Mission and swaps it for a new one when setup changes (no restart needed)."""
import copy
import logging
import threading

from . import config as cfgmod
from .mission import Mission

log = logging.getLogger("ufodap.app")


class App:
    def __init__(self, cfg, cfg_path):
        self.cfg, self.cfg_path = cfg, cfg_path
        self.mission = None
        self.rehearsal = False
        self.lock = threading.Lock()

    def _build(self):
        if not self.rehearsal:
            m = Mission(self.cfg)
            m.save_config = lambda: cfgmod.save(self.cfg, self.cfg_path)
            return m
        # Rehearsal: the same project and settings, but every camera and sensor is simulated.
        # Works on a copy, so the real configuration is never touched.
        cfg = copy.deepcopy(self.cfg)
        for c in cfg["cameras"]:
            c["source"] = "sim"
        for sec in ("adsb", "rf", "sensors", "weather"):
            cfg[sec]["source"] = "sim"
        cfg["satellites"]["source"] = "off"
        return Mission(cfg, rehearsal=True)

    def start(self):
        self.mission = self._build()
        self.mission.start()

    def reload(self, cfg=None, rehearsal=None):
        """Apply a new configuration: save it, stop the engine, start a fresh one."""
        with self.lock:
            if cfg is not None:
                self.cfg = cfg
            cfgmod.save(self.cfg, self.cfg_path)
            old = self.mission
            was_live = old.live if old else False
            if rehearsal is not None:
                if rehearsal != self.rehearsal:
                    was_live = False
                self.rehearsal = rehearsal
            session = None
            if old:
                if old.live:
                    if was_live:   # same sky, new settings: the session carries on
                        session = old.session
                        old.standby(keep=True)
                    else:
                        old.standby()
                old.stop()
            self.mission = self._build()
            self.mission.start()
            self.mission.say("SYS", "REHEARSAL MODE - simulated sky, real cameras are not used" if self.rehearsal
                             else "configuration applied, engine restarted")
            if was_live and not self.mission.live:
                self.mission.go_live(session=session)
            return self.mission

    def stop(self):
        if self.mission:
            self.mission.stop()
