"""RF spectrum monitor: wideband power sweeps from an RTL-SDR (rtl_power) or the simulator.

Each sweep is compared to a slowly learned baseline per frequency bin; bins that
rise more than trigger_db above it on two consecutive sweeps raise an RF trigger.
"""
import base64
import logging
import math
import os
import random
import shutil
import subprocess
import threading
import time
from collections import deque

import numpy as np

log = logging.getLogger("ufodap.rf")

BANDS = [
    (88.0, 108.0, "FM BCST"), (108.0, 137.0, "AIRBAND"), (144.0, 148.0, "2M"), (156.0, 163.0, "MARINE/WX"),
    (225.0, 400.0, "MIL AIR"), (420.0, 450.0, "70CM/ISM"), (470.0, 608.0, "UHF TV"), (698.0, 806.0, "LTE 700"),
    (824.0, 894.0, "CELL 850"), (902.0, 928.0, "ISM 915"), (960.0, 1215.0, "DME/ADS-B"),
    (1215.0, 1300.0, "GNSS L2/RADAR"), (1525.0, 1660.0, "GNSS/SATCOM"),
]


def bin_spectrum(f_mhz, p_db, grid):
    """Peak power in each cell of grid (MHz). None unless the sweep covers most of the grid (a stale sweep
    from a previous band setting does not)."""
    f, p = np.asarray(f_mhz, float), np.asarray(p_db, float)
    if f.size < 8:
        return None
    step = grid[1] - grid[0]
    idx = np.round((f - grid[0]) / step).astype(int)
    ok = (idx >= 0) & (idx < grid.size)
    if ok.sum() < 8:
        return None
    row = np.full(grid.size, -np.inf)
    np.maximum.at(row, idx[ok], p[ok])
    have = np.isfinite(row)
    if have.mean() < 0.8:
        return None
    row[~have] = np.interp(grid[~have], grid[have], row[have])
    return row


WF_COLS = 800        # waterfall width: peak power in this many cells across the band
WF_ROWS = 1000       # rows kept (a row per sweep, or per piece from the sensor unit)


class Waterfall:
    """The waterfall's history, kept by the engine so it fills whether or not a page is open, and saved to disk
    (real receivers only) so it survives a restart. Rows are whole dB, one byte per cell."""

    def __init__(self, freqs, source, path=None):
        n = freqs.size
        self.cols = min(WF_COLS, n)
        self.starts = np.linspace(0, n, self.cols, endpoint=False).astype(int)
        self.key = f"{source}|{float(freqs[0]):.3f}|{float(freqs[-1]):.3f}|{self.cols}"
        self.rows = deque(maxlen=WF_ROWS)      # (seq, t, int8 row)
        self.seq = 0
        self.path = path
        self.saved = 0.0
        self._load()

    def push(self, row, t=None):
        r = np.asarray(row, float)
        if not np.isfinite(r).any():
            return
        r = np.where(np.isfinite(r), r, np.nanmin(r))
        cells = np.maximum.reduceat(r, self.starts)
        self.seq += 1
        self.rows.append((self.seq, t or time.time(), np.clip(np.round(cells), -128, 127).astype(np.int8)))
        if self.path and time.time() - self.saved > 60:
            self.save()

    def since(self, seq):
        return [x for x in self.rows if x[0] > seq]

    def save(self):
        if not self.path or not self.rows:
            return
        self.saved = time.time()
        try:
            rows = list(self.rows)
            tmp = self.path + ".tmp.npz"
            np.savez_compressed(tmp, key=np.array(self.key), t=np.array([x[1] for x in rows]),
                                rows=np.stack([x[2] for x in rows]))
            os.replace(tmp, self.path)
        except Exception as e:                       # a full disk must not stop the receiver
            log.warning("RF waterfall not saved: %s", e)

    def _load(self):
        if not self.path or not os.path.isfile(self.path):
            return
        try:
            z = np.load(self.path)
            if str(z["key"]) != self.key:        # another receiver or band: start afresh
                return
            for t, r in zip(z["t"], z["rows"]):
                self.seq += 1
                self.rows.append((self.seq, float(t), r.astype(np.int8)))
        except Exception as e:
            log.warning("RF waterfall history not read: %s", e)


class RFScanner(threading.Thread):
    def __init__(self, cfg, data_dir=None):
        super().__init__(daemon=True, name="rf")
        self.c = cfg["rf"]
        self.cfg = cfg
        if self.c["source"] == "msdau":       # the sensor unit's SDR: its own band, swept piece by piece
            f0, f1 = sorted((float(self.c.get("msdau_start_mhz", 24.0)), float(self.c.get("msdau_stop_mhz", 1766.0))))
            f0, f1 = max(24.0, f0), min(1766.0, f1)
            self.freqs = np.linspace(f0, f1, int(max(self.c["bins"], min(1800, (f1 - f0) / 1.0))))
        else:
            self.freqs = np.linspace(self.c["f_start_mhz"], self.c["f_stop_mhz"], self.c["bins"])
        self.row = np.full(self.freqs.size, np.nan)        # nothing measured yet
        real = self.c["source"] in ("msdau", "rtl_power")  # simulated sweeps are never kept on disk
        self.wf = Waterfall(self.freqs, self.c["source"],
                            os.path.join(data_dir, "rf_waterfall.npz") if data_dir and real else None)
        self.baseline = None
        self.envelope = None
        self.threshold = None
        self.history = deque(maxlen=600)
        self.triggers = deque(maxlen=50)
        self.active_trigger = None
        self.prev_hot = np.zeros(self.c["bins"], bool)
        self.lock = threading.Lock()
        self.running = True
        self.status = "starting"
        self.sweeps = 0
        self.rng = random.Random(11)
        self._sim_setup()

    # -------------------------------------------------------------- sim
    def _sim_setup(self):
        r = self.rng
        self.sim_carriers = []
        for _ in range(14):
            self.sim_carriers.append((round(r.uniform(88.1, 107.9), 1), r.uniform(-72, -42), 0.2))
        self.sim_carriers += [(162.55, -84, 0.03), (1090.0, -200, 1.0)]
        for ch in (14, 17, 20, 27, 31, 36):
            f = 470 + (ch - 14) * 6 + 3
            self.sim_carriers.append((f, r.uniform(-66, -55), 6.0))
        self.sim_carriers += [(742.0, -58, 28.0), (881.0, -55, 25.0)]
        self.sim_burst = None

    def _sim_sweep(self):
        r = self.rng
        f = self.freqs
        df = f[1] - f[0]
        floor = -101 + 0.0018 * (f - f[0]) + np.random.normal(0, 1.4, f.size)
        pw = 10 ** (floor / 10)

        def add(fc, dbm, bw):
            lo, hi = fc - max(bw, df) / 2, fc + max(bw, df) / 2
            m = (f >= lo - df / 2) & (f <= hi + df / 2)
            pw[m] += 10 ** ((dbm + np.random.normal(0, 1.0, m.sum())) / 10)

        for fc, dbm, bw in self.sim_carriers:
            if fc == 1090.0:
                if r.random() < 0.85:
                    add(fc, r.uniform(-74, -62), 1.0)
                continue
            add(fc, dbm, bw)
        if r.random() < 0.35:
            add(r.uniform(118, 136), r.uniform(-78, -64), 0.025)
        if r.random() < 0.12:
            add(433.92, r.uniform(-75, -60), 0.2)
        if r.random() < 0.2:
            add(915.0 + r.uniform(-10, 10), r.uniform(-78, -66), 0.5)
        if self.sim_burst is None and r.random() < 1 / 300:
            self.sim_burst = [r.uniform(200, 1650), r.randint(3, 8), r.uniform(-62, -48)]
        if self.sim_burst:
            add(self.sim_burst[0], self.sim_burst[2], 0.5)
            self.sim_burst[1] -= 1
            if self.sim_burst[1] <= 0:
                self.sim_burst = None
        return 10 * np.log10(pw)

    def inject_burst(self, f_mhz=None, dbm=-50, sweeps=6):
        self.sim_burst = [f_mhz or self.rng.uniform(200, 1650), sweeps, dbm]

    # -------------------------------------------------------------- direct sweep (rtlsdr.dll)
    RATE, KEEP, NFFT, SEGS = 2_400_000, 2_000_000, 256, 24

    def _native(self):
        """Sweep the band by retuning the dongle ourselves. Returns False if the driver library is missing."""
        from . import sdr
        if sdr.load_library() is None:
            return False
        idx = int(self.c.get("device_index", 0))
        try:
            dev = sdr.RtlSdr(idx)
        except sdr.SdrError as e:
            self.status = f"NO SDR ({e})"
            return True
        got = False
        try:
            dev.setup(self.RATE, self.c.get("gain_db"))
            f0, f1 = self.c["f_start_mhz"] * 1e6, self.c["f_stop_mhz"] * 1e6
            centres = np.arange(f0 + self.KEEP / 2, f1 + self.KEEP / 2, self.KEEP)
            n = self.NFFT * self.SEGS
            win = np.hanning(self.NFFT).astype(np.float32)
            fbin = np.fft.fftshift(np.fft.fftfreq(self.NFFT, 1.0 / self.RATE))
            keep = np.abs(fbin) <= self.KEEP / 2
            edges = np.linspace(f0, f1, self.c["bins"] + 1)
            # Uncalibrated: scaled so a quiet band sits near the bottom of the display.
            offset = -10.0 * math.log10(self.NFFT * float((win ** 2).sum())) - float(getattr(dev, "gain_db", 30.0)) - 20.0
            self.status = f"LIVE RTL-SDR (dongle {idx})"
            while self.running:
                t0 = time.time()
                row = np.full(self.c["bins"], -200.0)
                for fc in centres:
                    if not self.running:
                        return True
                    if not dev.tune(fc):
                        continue
                    dev.read(4096)                      # samples from before the tuner settled
                    raw = dev.read(2 * n)
                    if raw is None:
                        raise sdr.SdrError("dongle stopped answering (unplugged?)")
                    iq = (np.frombuffer(raw, np.uint8).astype(np.float32) - 127.5) / 127.5
                    z = (iq[0::2] + 1j * iq[1::2]).reshape(self.SEGS, self.NFFT) * win
                    p = (np.abs(np.fft.fftshift(np.fft.fft(z, axis=1), axes=1)) ** 2).mean(axis=0)
                    mid = self.NFFT // 2
                    p[mid - 1:mid + 2] = (p[mid - 3] + p[mid + 3]) / 2   # the tuner's own DC spike
                    db = 10.0 * np.log10(p[keep] + 1e-12) + offset
                    k = np.clip(np.searchsorted(edges, fc + fbin[keep]) - 1, 0, self.c["bins"] - 1)
                    np.maximum.at(row, k, db)           # peak-hold: a narrow signal is not averaged away
                seen = row > -199
                if seen.any():
                    row[~seen] = np.interp(self.freqs[~seen], self.freqs[seen], row[seen])
                    self._ingest(row)
                    got = True
                    self.status = f"LIVE RTL-SDR (dongle {idx}, {time.time() - t0:.0f} s per sweep)"
        except sdr.SdrError as e:
            self.status = f"NO SDR ({e})" if not got else f"SDR stopped ({e})"
        finally:
            dev.close()
        return True

    # -------------------------------------------------------------- rtl_power (fallback)
    def _rtl_power(self):
        from . import sdr
        exe = sdr.find_tool("rtl_power")
        if not exe:
            self.status = "NO SDR (rtlsdr.dll not found in the tools folder - see docs/FIELD_SETUP.md)"
            return False
        step = (self.c["f_stop_mhz"] - self.c["f_start_mhz"]) / self.c["bins"]
        cmd = [exe, "-f", f"{self.c['f_start_mhz']}M:{self.c['f_stop_mhz']}M:{step:.3f}M",
               "-i", str(max(1, int(self.c["interval_s"]))), "-g", str(self.c["gain_db"]), "-d", str(int(self.c.get("device_index", 0))), "-"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                creationflags=sdr.NO_WINDOW)
        self.proc = proc
        self.status = f"LIVE RTL-SDR (dongle {int(self.c.get('device_index', 0))})"
        got = False
        fx, px, last_low = [], [], None
        for line in proc.stdout:
            if not self.running:
                break
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 7:
                continue
            lo, step_hz = float(parts[2]), float(parts[4])
            vals = [float(v) for v in parts[6:] if v not in ("", "nan", "-nan")]
            if last_low is not None and lo < last_low and fx:
                got = True
                self._ingest(np.interp(self.freqs, np.array(fx) / 1e6, px))
                fx, px = [], []
            last_low = lo
            fx += [lo + step_hz * (i + 0.5) for i in range(len(vals))]
            px += vals
        proc.terminate()
        if self.running:
            self.status = "NO SDR (rtl_power stopped - is the dongle plugged in and free?)" if not got                 else "SDR stopped (rtl_power exited)"
        return True

    # -------------------------------------------------------------- common
    def run(self):
        src = self.c["source"]
        if src == "off":
            self.status = "off"
            return
        if src == "msdau":
            self._msdau()
            return
        if src == "rtl_power":
            # A real receiver was asked for: never substitute simulated data for it.
            while self.running:
                if not self._native():
                    self._rtl_power()
                if not self.running:
                    return
                log.warning("RF: %s", self.status)
                for _ in range(40):
                    if not self.running:
                        return
                    time.sleep(0.1)
            return
        self.status = "SIM SDR"
        while self.running:
            self._ingest(self._sim_sweep())
            time.sleep(self.c["interval_s"])

    def _msdau(self):
        """Spectrum from the SDR inside the camera's sensor unit (see msdau.py)."""
        from . import msdau
        link = msdau.link_for(self.cfg)
        if link is None:
            self.status = "NO RECEIVER (sensor unit address not set)"
            return
        f0, f1 = float(self.freqs[0]), float(self.freqs[-1])
        gain = self.c.get("gain_db", 40)
        # The unit only sends a sweep once it has covered the whole band it was given, at about 6 MHz a second.
        # For a wide band, step it through pieces and draw each one as it arrives; anomaly checks run once
        # every piece has been seen, so each part of the band is compared with its own last reading.
        piece = float(self.c.get("msdau_piece_mhz", 100.0))
        edges = list(np.arange(f0, f1, piece)) + [f1] if f1 - f0 > piece * 1.2 else [f0, f1]
        pieces = list(zip(edges[:-1], edges[1:]))
        full = np.full(self.freqs.size, np.nan)
        k, last, t_piece, t_pass = 0, None, time.time(), time.time()
        link.set_rf(*pieces[0], gain)
        while self.running:
            r = link.latest
            if not link.connected or r is None:
                self.status = f"NO RECEIVER ({link.status})"
            elif not r["sdr"]:
                self.status = "NO RECEIVER (no SDR plugged into the sensor unit)"
            elif r["sweep"] != last:
                last = r["sweep"]
                a, b = pieces[k]
                sel = (self.freqs >= a - 1e-6) & (self.freqs <= b + 1e-6)
                part = bin_spectrum(r["freqs_mhz"], r["power_db"], self.freqs[sel]) if sel.sum() >= 2 else None
                if part is not None:
                    full[sel] = part
                    with self.lock:                     # draw the new piece straight away
                        self.row = np.where(np.isnan(full), self.row, full)
                    k += 1
                    t_piece = time.time()
                    if k < len(pieces):                 # a waterfall row per piece, so it moves at a useful pace
                        with self.lock:
                            self.wf.push(self.row)
                    else:                               # every piece seen: one complete sweep
                        self._ingest(full.copy())
                        self.pass_s = time.time() - t_pass
                        k, t_pass = 0, time.time()
                    link.set_rf(*pieces[k], gain)
                a, b = pieces[k]
                self.status = (f"SENSOR UNIT SDR {f0:.0f}-{f1:.0f} MHz · now {a:.0f}-{b:.0f}"
                               + (f" · full sweep every {self.pass_s / 60:.1f} min" if getattr(self, "pass_s", 0)
                                  else f" · piece {k + 1}/{len(pieces)}"))
            if time.time() - t_piece > 90:                # a piece never arrived: ask again
                link.set_rf(*pieces[k], gain)
                t_piece = time.time()
            time.sleep(0.25)

    def _ingest(self, row):
        now = time.time()
        with self.lock:
            if self.baseline is None:
                self.baseline = row.copy()
                self.envelope = row.copy()
            # Threshold = the higher of (noise baseline + trigger_db) and (decaying max-hold + 6 dB).
            # Signals that recur here (airband, ISM, ADS-B) raise the envelope and stop triggering;
            # something new in a quiet part of the band still does.
            thr = np.maximum(self.baseline + self.c["trigger_db"], self.envelope + 6.0)
            self.threshold = thr
            excess = row - self.baseline
            hot = (row > thr) & (self.sweeps > 30)
            confirmed = hot & self.prev_hot
            self.prev_hot = hot
            upd = np.where(row > self.baseline + self.c["trigger_db"], self.baseline + 0.01 * excess,
                           self.baseline * 0.95 + row * 0.05)
            self.baseline = upd if self.sweeps > 5 else self.baseline * 0.7 + row * 0.3
            # Max-hold learns quickly during warm-up, then only from signals that don't trigger.
            learn = ~hot | (self.sweeps <= 30)
            self.envelope = np.where(learn, np.maximum(self.envelope - 0.02, row), self.envelope - 0.02)
            self.row = row
            self.wf.push(row, now)
            self.history.append((now, row.astype(np.float32)))
            self.sweeps += 1
            self.active_trigger = None
            if confirmed.any() and self.sweeps > 10:
                i = int(np.argmax(np.where(confirmed, excess, -999)))
                trig = {"t": now, "f_mhz": round(float(self.freqs[i]), 2), "excess_db": round(float(excess[i]), 1),
                        "dbm": round(float(row[i]), 1), "band": band_name(self.freqs[i])}
                self.active_trigger = trig
                if not self.triggers or now - self.triggers[-1]["t"] > 5 \
                        or abs(self.triggers[-1]["f_mhz"] - trig["f_mhz"]) > 5:
                    self.triggers.append(trig)

    def _shown(self):
        """The row for display: parts not measured yet sit at the floor of what has been."""
        r = self.row
        fin = np.isfinite(r)
        return np.where(fin, r, float(r[fin].min()) if fin.any() else -100.0)

    def snapshot(self):
        with self.lock:
            return {
                "status": self.status, "f_start": float(self.freqs[0]), "f_stop": float(self.freqs[-1]),
                "row": [round(float(v), 1) for v in self._shown()],
                "baseline": [round(float(v), 1) for v in self.baseline] if self.baseline is not None else [],
                "threshold": [round(float(v), 1) for v in self.threshold] if self.threshold is not None else [],
                "trigger_db": self.c["trigger_db"], "active": self.active_trigger,
                "triggers": list(self.triggers)[-8:], "sweeps": self.sweeps, "bands": BANDS, "wf_seq": self.wf.seq,
                "peak": self._peak(),
            }

    def _peak(self):
        i = int(np.nanargmax(self.row)) if np.isfinite(self.row).any() else 0
        return {"f_mhz": round(float(self.freqs[i]), 2), "dbm": round(float(self.row[i]), 1)}

    def waterfall(self, since=0):
        """Waterfall rows newer than since, for the page: whole dB as base64 bytes (signed)."""
        with self.lock:
            rows = self.wf.since(since)
            return {"seq": self.wf.seq, "cols": self.wf.cols, "f_start": float(self.freqs[0]),
                    "f_stop": float(self.freqs[-1]),
                    "rows": [[s, round(t, 1), base64.b64encode(r.tobytes()).decode()] for s, t, r in rows]}

    def close(self):
        with self.lock:
            self.wf.save()

    def rows_since(self, t0):
        with self.lock:
            return [(t, r) for t, r in self.history if t >= t0]


def band_name(f):
    for lo, hi, name in BANDS:
        if lo <= f <= hi:
            return name
    return "UNALLOCATED/OTHER"


def dbm_to_s(dbm):
    return max(0, min(9, int(math.floor((dbm + 127) / 6))))
