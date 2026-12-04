"""Built-in ADS-B receiver: decodes aircraft broadcasts on 1090 MHz straight from an RTL-SDR.

No dump1090 needed. The dongle is sampled at 2 MS/s; each Mode S message is a fixed
preamble followed by 112 bits, one bit per microsecond, sent as "pulse then gap" (1)
or "gap then pulse" (0). We look for the preamble shape in the signal strength, read
the bits, and keep only messages whose 24-bit checksum is correct.

Decoded here (extended squitter, DF17/DF18): callsign, barometric altitude, position
and velocity. Position needs an "even" and an "odd" message from the same aircraft
within ten seconds the first time; after that each message is placed relative to the
aircraft's last known position.
"""
import logging
import math
import threading
import time

import numpy as np

log = logging.getLogger("ufodap.modes")

FREQ_HZ, RATE = 1_090_000_000, 2_000_000
MSG_BITS, MSG_SAMPLES = 112, 16 + 224      # preamble is 8 us = 16 samples
CHARSET = "#ABCDEFGHIJKLMNOPQRSTUVWXYZ##### ###############0123456789######"


# ---------------------------------------------------------------- checksum
def _crc_table():
    t = []
    for b in range(256):
        c = b << 16
        for _ in range(8):
            c = ((c << 1) ^ 0xFFF409) if c & 0x800000 else (c << 1)
        t.append(c & 0xFFFFFF)
    return t


CRC_TABLE = _crc_table()


def syndrome(msg):
    """0 when a 14-byte extended squitter is intact."""
    c = 0
    for b in msg[:11]:
        c = ((c << 8) & 0xFFFFFF) ^ CRC_TABLE[((c >> 16) ^ b) & 0xFF]
    return c ^ (msg[11] << 16 | msg[12] << 8 | msg[13])


def _single_bit_syndromes():
    out = {}
    for bit in range(5, MSG_BITS):          # never "repair" the message type
        m = bytearray(14)
        m[bit // 8] = 0x80 >> (bit % 8)
        out[syndrome(m)] = bit
    return out


FIX = _single_bit_syndromes()


# ---------------------------------------------------------------- position maths (compact position reporting)
def _nl(lat):
    """Number of longitude zones at this latitude."""
    lat = abs(lat)
    if lat < 1e-9:
        return 59
    if lat >= 87.0:
        return 1 if lat > 87.0 else 2
    a = 1 - (1 - math.cos(math.pi / 30)) / math.cos(math.radians(lat)) ** 2
    return int(math.floor(2 * math.pi / math.acos(max(-1.0, min(1.0, a)))))


def cpr_global(even, odd, latest_is_odd):
    """Position from an even and an odd message: (lat, lon) or None. Each is (lat17, lon17)."""
    le, lo = even[0] / 131072.0, odd[0] / 131072.0
    ge, go = even[1] / 131072.0, odd[1] / 131072.0
    j = math.floor(59 * le - 60 * lo + 0.5)
    lat_e = (360.0 / 60) * (j % 60 + le)
    lat_o = (360.0 / 59) * (j % 59 + lo)
    lat_e -= 360.0 if lat_e >= 270 else 0.0
    lat_o -= 360.0 if lat_o >= 270 else 0.0
    if abs(lat_e) > 90 or abs(lat_o) > 90 or _nl(lat_e) != _nl(lat_o):
        return None                                     # the pair straddles a zone boundary: wait for the next
    lat = lat_o if latest_is_odd else lat_e
    nl = _nl(lat)
    ni = max(nl - (1 if latest_is_odd else 0), 1)
    m = math.floor(ge * (nl - 1) - go * nl + 0.5)
    lon = (360.0 / ni) * (m % ni + (go if latest_is_odd else ge))
    return lat, lon - 360.0 if lon >= 180 else lon


def cpr_local(lat17, lon17, is_odd, ref_lat, ref_lon):
    """Position from one message, given somewhere within ~180 NM of the aircraft."""
    dlat = 360.0 / (59 if is_odd else 60)
    yz = lat17 / 131072.0
    j = math.floor(ref_lat / dlat) + math.floor(0.5 + (ref_lat % dlat) / dlat - yz)
    lat = dlat * (j + yz)
    dlon = 360.0 / max(_nl(lat) - (1 if is_odd else 0), 1)
    xz = lon17 / 131072.0
    m = math.floor(ref_lon / dlon) + math.floor(0.5 + (ref_lon % dlon) / dlon - xz)
    return lat, dlon * (m + xz)


# ---------------------------------------------------------------- demodulator + aircraft table
class ModeSDecoder:
    """Raw I/Q bytes in, aircraft out. No hardware in here, so it can be tested with synthetic signals."""

    def __init__(self):
        self.tail = np.zeros(0, np.float32)
        self.ac = {}
        self.lock = threading.Lock()
        self.msgs = 0           # messages with a good checksum
        self.fixed = 0          # of those, repaired single-bit errors
        self.peak_db = None     # strongest pulses above the noise floor in recent blocks: tells a dead antenna
                                # (no pulses at all) from a quiet sky (pulses, but no aircraft close enough)
        self._bit_idx = 16 + 2 * np.arange(MSG_BITS)

    # ------------------------------------------------------------ signal -> messages
    def feed(self, raw, now=None):
        """Decode one block of interleaved unsigned 8-bit I/Q. Returns the messages found (bytes)."""
        now = time.time() if now is None else now
        iq = np.frombuffer(raw, np.uint8).astype(np.float32) - 127.5
        m = np.concatenate([self.tail, np.hypot(iq[0::2], iq[1::2])])
        n = len(m) - MSG_SAMPLES
        if n <= 0:
            self.tail = m
            return []
        self.tail = m[n:]                              # a message cut by the block edge is finished next time
        floor = float(np.median(m)) + 1e-3
        top = float(np.max(m))
        db = 20.0 * np.log10(top / floor)
        self.peak_db = db if self.peak_db is None else max(db, self.peak_db - 0.5)
        s = [m[k:n + k] for k in range(15)]
        high = (s[0] + s[2] + s[7] + s[9]) / 6.0
        cand = ((s[0] > s[1]) & (s[1] < s[2]) & (s[2] > s[3]) & (s[3] < s[0]) & (s[4] < s[0]) & (s[5] < s[0])
                & (s[6] < s[0]) & (s[7] > s[8]) & (s[8] < s[9]) & (s[9] > s[6])
                & (s[4] < high) & (s[5] < high) & (s[11] < high) & (s[12] < high) & (s[13] < high) & (s[14] < high))
        pos = np.flatnonzero(cand)
        if not len(pos):
            return []
        idx = pos[:, None] + self._bit_idx
        bits = m[idx] > m[idx + 1]
        df = bits[:, 0] * 16 + bits[:, 1] * 8 + bits[:, 2] * 4 + bits[:, 3] * 2 + bits[:, 4]
        ok = (df == 17) | (df == 18)                   # extended squitter only
        out, last = [], -MSG_SAMPLES
        for p, row in zip(pos[ok], np.packbits(bits[ok], axis=1)):
            if p - last < MSG_SAMPLES:
                continue                               # still inside the message just decoded
            msg = bytearray(row.tobytes())
            syn = syndrome(msg)
            if syn:
                bit = FIX.get(syn)
                icao = "%02X%02X%02X" % (msg[1], msg[2], msg[3])
                if bit is None or bit < 32 or icao not in self.ac:
                    continue                           # only repair messages from aircraft already heard cleanly
                msg[bit // 8] ^= 0x80 >> (bit % 8)
                self.fixed += 1
            last = p
            self.msgs += 1
            self._update(bytes(msg), now)
            out.append(bytes(msg))
        return out

    # ------------------------------------------------------------ messages -> aircraft
    def _update(self, msg, now):
        icao = "%02X%02X%02X" % (msg[1], msg[2], msg[3])
        me = int.from_bytes(msg[4:11], "big")           # the 56-bit payload
        tc = me >> 51
        with self.lock:
            a = self.ac.setdefault(icao, {"hex": icao, "n": 0})
            a["seen_t"] = now
            a["n"] += 1
            if 1 <= tc <= 4:
                name = "".join(CHARSET[(me >> (42 - 6 * i)) & 0x3F] for i in range(8)).replace("#", "").strip()
                if name:
                    a["flight"] = name
            elif 9 <= tc <= 18 or 20 <= tc <= 22:
                alt = (me >> 36) & 0xFFF
                if tc <= 18 and alt and alt & 0x10:     # 25 ft steps
                    a["alt_baro"] = (((alt & 0xFE0) >> 1) | (alt & 0xF)) * 25 - 1000
                odd = (me >> 34) & 1
                fix = ((me >> 17) & 0x1FFFF, me & 0x1FFFF, now)
                a["odd" if odd else "even"] = fix
                pos = None
                if "lat" in a and now - a["pos_t"] < 180:
                    pos = cpr_local(fix[0], fix[1], odd, a["lat"], a["lon"])
                    if abs(pos[0] - a["lat"]) > 1.0 or abs(pos[1] - a["lon"]) > 2.0:
                        pos = None                      # jumped: start again from a fresh pair
                        a.pop("lat", None)
                if pos is None and "odd" in a and "even" in a and abs(a["odd"][2] - a["even"][2]) < 10:
                    pos = cpr_global(a["even"], a["odd"], bool(odd))
                if pos:
                    a["lat"], a["lon"], a["pos_t"] = pos[0], pos[1], now
            elif tc == 19 and ((me >> 48) & 7) in (1, 2):
                k = 4 if ((me >> 48) & 7) == 2 else 1   # subtype 2 = supersonic, 4 kt steps
                ew, ns = (me >> 32) & 0x3FF, (me >> 21) & 0x3FF
                if ew and ns:
                    vx = (ew - 1) * k * (-1 if (me >> 42) & 1 else 1)
                    vy = (ns - 1) * k * (-1 if (me >> 31) & 1 else 1)
                    a["gs"] = round(math.hypot(vx, vy), 1)
                    a["track"] = round(math.degrees(math.atan2(vx, vy)) % 360.0, 1)
                vr = (me >> 10) & 0x1FF
                if vr:
                    a["baro_rate"] = (vr - 1) * 64 * (-1 if (me >> 19) & 1 else 1)

    def reports(self, max_age=20.0, now=None):
        """Aircraft with a recent position, in the same shape the other feeds use."""
        now = time.time() if now is None else now
        out = []
        with self.lock:
            for hx in [h for h, a in self.ac.items() if now - a["seen_t"] > 60]:
                del self.ac[hx]
            for a in self.ac.values():
                # one stray message that happens to pass the checksum must not become an aircraft
                if a["n"] >= 2 and "pos_t" in a and now - a["pos_t"] <= max_age:
                    out.append({k: v for k, v in a.items() if k not in ("odd", "even", "n")} | {"seen_pos": now - a["pos_t"]})
        return out


class NativeADSB(threading.Thread):
    """Runs ModeSDecoder on a dongle. Same face as adsb.SBSFeed: connected, rate, msgs, reports()."""

    BLOCK = 262144  # bytes per read = 65 ms of signal

    def __init__(self, device_index=1, gain_db=None):
        super().__init__(daemon=True, name="adsb-native")
        self.index, self.gain = int(device_index), gain_db
        self.dec = ModeSDecoder()
        self.running = True
        self.connected = False
        self.rate = 0.0
        self.error = ""

    @property
    def msgs(self):
        return self.dec.msgs

    def reports(self, max_age=20.0):
        return self.dec.reports(max_age)

    def run(self):
        from . import sdr
        while self.running:
            dev = None
            try:
                dev = sdr.RtlSdr(self.index)
                # ADS-B wants all the gain the tuner has unless the operator set one
                dev.setup(RATE, 49.6 if self.gain in (None, "", "auto") else float(self.gain))
                if not dev.tune(FREQ_HZ):
                    raise sdr.SdrError("dongle would not tune to 1090 MHz")
                dev.read(self.BLOCK)
                self.connected, self.error = True, ""
                log.info("built-in ADS-B decoder running on dongle %d", self.index)
                t0, n0 = time.time(), self.dec.msgs
                while self.running:
                    raw = dev.read(self.BLOCK)
                    if raw is None:
                        raise sdr.SdrError("dongle stopped answering (unplugged?)")
                    self.dec.feed(raw)
                    now = time.time()
                    if now - t0 >= 2.0:
                        self.rate = (self.dec.msgs - n0) / (now - t0)
                        t0, n0 = now, self.dec.msgs
            except sdr.SdrError as e:
                self.error = str(e)
            except Exception as e:  # keep trying: a show must not lose aircraft data to one bad block
                self.error = f"decoder error: {str(e)[:80]}"
                log.exception("built-in ADS-B decoder")
            finally:
                self.connected, self.rate = False, 0.0
                if dev is not None:
                    dev.close()
            for _ in range(30):
                if not self.running:
                    return
                time.sleep(0.1)
