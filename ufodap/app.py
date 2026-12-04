"""Holds the running Mission and swaps it for a new one when setup changes (no restart needed)."""
import logging
import threading

from . import config as cfgmod
from .mission import Mission

log = logging.getLogger("ufodap.app")


class App:
    def __init__(self, cfg, cfg_path):
        self.cfg, self.cfg_path = cfg, cfg_path
        self.mission = None
        self.lock = threading.Lock()

    def start(self):
        self.mission = Mission(self.cfg)
        self.mission.start()

    def reload(self, cfg=None):
        """Apply a new configuration: save it, stop the engine, start a fresh one."""
        with self.lock:
            if cfg is not None:
                self.cfg = cfg
            cfgmod.save(self.cfg, self.cfg_path)
            old = self.mission
            was_live = old.live if old else False
            if old:
                old.stop()
            self.mission = Mission(self.cfg)
            self.mission.start()
            self.mission.say("SYS", "configuration applied, engine restarted")
            if was_live:
                self.mission.go_live()
            return self.mission

    def stop(self):
        if self.mission:
            self.mission.stop()
