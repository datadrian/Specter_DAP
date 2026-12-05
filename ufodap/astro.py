"""Sky catalogue: bright stars, planets, the Moon and (optionally) satellites.

Used to name what the camera is looking at ("VENUS", "SIRIUS", "ISS") so known
objects are ruled out, and to align a camera on a star or planet whose true
direction is known far better than the Moon's.

Accuracy: stars ~0.01 deg, planets ~0.1 deg, Moon ~0.3 deg (topocentric).
Satellites need the optional `sgp4` package and orbital elements from CelesTrak.
"""
import logging
import math
import os
import threading
import time
import urllib.request

import numpy as np

log = logging.getLogger("ufodap.astro")
D2R = math.pi / 180.0

# name, RA (h m s), Dec (d m s), visual magnitude  (J2000)
_STARS = """
Sirius 6 45 08.9 -16 42 58 -1.46|Canopus 6 23 57.1 -52 41 44 -0.74|Arcturus 14 15 39.7 19 10 57 -0.05
Rigil Kentaurus 14 39 36.5 -60 50 02 -0.27|Vega 18 36 56.3 38 47 01 0.03|Capella 5 16 41.4 45 59 53 0.08
Rigel 5 14 32.3 -8 12 06 0.13|Procyon 7 39 18.1 5 13 30 0.34|Betelgeuse 5 55 10.3 7 24 25 0.50
Achernar 1 37 42.8 -57 14 12 0.46|Hadar 14 03 49.4 -60 22 23 0.61|Altair 19 50 47.0 8 52 06 0.76
Acrux 12 26 35.9 -63 05 57 0.76|Aldebaran 4 35 55.2 16 30 33 0.86|Antares 16 29 24.5 -26 25 55 0.96
Spica 13 25 11.6 -11 09 41 0.97|Pollux 7 45 18.9 28 01 34 1.14|Fomalhaut 22 57 39.0 -29 37 20 1.16
Deneb 20 41 25.9 45 16 49 1.25|Mimosa 12 47 43.3 -59 41 20 1.25|Regulus 10 08 22.3 11 58 02 1.39
Adhara 6 58 37.5 -28 58 20 1.50|Castor 7 34 36.0 31 53 18 1.58|Shaula 17 33 36.5 -37 06 14 1.62
Bellatrix 5 25 07.9 6 20 59 1.64|Elnath 5 26 17.5 28 36 27 1.65|Alnilam 5 36 12.8 -1 12 07 1.69
Alnitak 5 40 45.5 -1 56 34 1.77|Alioth 12 54 01.7 55 57 35 1.77|Dubhe 11 03 43.7 61 45 03 1.79
Mirfak 3 24 19.4 49 51 40 1.80|Wezen 7 08 23.5 -26 23 36 1.84|Kaus Australis 18 24 10.3 -34 23 05 1.85
Alkaid 13 47 32.4 49 18 48 1.86|Sargas 17 37 19.1 -42 59 52 1.87|Menkalinan 5 59 31.7 44 56 51 1.90
Alhena 6 37 42.7 16 23 57 1.92|Peacock 20 25 38.9 -56 44 06 1.94|Polaris 2 31 49.1 89 15 51 1.98
Mirzam 6 22 42.0 -17 57 21 1.98|Alphard 9 27 35.2 -8 39 31 1.98|Hamal 2 07 10.4 23 27 45 2.00
Diphda 0 43 35.4 -17 59 12 2.02|Nunki 18 55 15.9 -26 17 48 2.02|Alpheratz 0 08 23.3 29 05 26 2.06
Mirach 1 09 43.9 35 37 14 2.05|Saiph 5 47 45.4 -9 40 11 2.06|Kochab 14 50 42.3 74 09 20 2.08
Rasalhague 17 34 56.1 12 33 36 2.07|Algol 3 08 10.1 40 57 20 2.12|Almach 2 03 54.0 42 19 47 2.17
Denebola 11 49 03.6 14 34 19 2.13|Alnair 22 08 14.0 -46 57 40 1.74|Sadr 20 22 13.7 40 15 24 2.20
Schedar 0 40 30.4 56 32 14 2.23|Eltanin 17 56 36.4 51 29 20 2.23|Mizar 13 23 55.5 54 55 31 2.27
Alphecca 15 34 41.3 26 42 53 2.23|Caph 0 09 10.7 59 08 59 2.27|Dschubba 16 00 20.0 -22 37 18 2.32
Merak 11 01 50.5 56 22 57 2.37|Enif 21 44 11.2 9 52 30 2.39|Phecda 11 53 49.8 53 41 41 2.44
Scheat 23 03 46.5 28 04 58 2.42|Markab 23 04 45.7 15 12 19 2.49
"""


def _parse_stars():
    out = []
    for item in _STARS.replace("\n", "|").split("|"):
        p = item.split()
        if len(p) < 8:
            continue
        name = " ".join(p[:-7])
        h, m, s, d, dm, ds, mag = p[-7:]
        ra = (float(h) + float(m) / 60 + float(s) / 3600) * 15.0
        sign = -1.0 if d.startswith("-") else 1.0
        dec = sign * (abs(float(d)) + float(dm) / 60 + float(ds) / 3600)
        out.append((name, ra, dec, float(mag)))
    return out


STARS = _parse_stars()

# Keplerian elements at J2000 and rates per century (JPL "approximate positions", 1800-2050):
# a [au], e, I, L, long. of perihelion, long. of ascending node [deg]
_PLANETS = {
    "Mercury": ((0.38709927, 0.20563593, 7.00497902, 252.25032350, 77.45779628, 48.33076593),
                (0.00000037, 0.00001906, -0.00594749, 149472.67411175, 0.16047689, -0.12534081), -0.2),
    "Venus": ((0.72333566, 0.00677672, 3.39467605, 181.97909950, 131.60246718, 76.67984255),
              (0.00000390, -0.00004107, -0.00078890, 58517.81538729, 0.00268329, -0.27769418), -4.2),
    "Earth": ((1.00000261, 0.01671123, -0.00001531, 100.46457166, 102.93768193, 0.0),
              (0.00000562, -0.00004392, -0.01294668, 35999.37244981, 0.32327364, 0.0), 0),
    "Mars": ((1.52371034, 0.09339410, 1.84969142, -4.55343205, -23.94362959, 49.55953891),
             (0.00001847, 0.00007882, -0.00813131, 19140.30268499, 0.44441088, -0.29257343), 0.5),
    "Jupiter": ((5.20288700, 0.04838624, 1.30439695, 34.39644051, 14.72847983, 100.47390909),
                (-0.00011607, -0.00013253, -0.00183714, 3034.74612775, 0.21252668, 0.20469106), -2.3),
    "Saturn": ((9.53667594, 0.05386179, 2.48599187, 49.95424423, 92.59887831, 113.66242448),
               (-0.00125060, -0.00050991, 0.00193609, 1222.49362201, -0.41897216, -0.28867794), 0.6),
}
OBLIQUITY = 23.43928 * D2R


def days_j2000(t):
    return t / 86400.0 + 2440587.5 - 2451545.0


def gmst_deg(t):
    return (280.46061837 + 360.98564736629 * days_j2000(t)) % 360.0


def radec_to_azel(ra_deg, dec_deg, t, lat, lon):
    ha = ((gmst_deg(t) + lon - ra_deg) % 360.0) * D2R
    dec, la = dec_deg * D2R, lat * D2R
    el = math.asin(max(-1.0, min(1.0, math.sin(la) * math.sin(dec) + math.cos(la) * math.cos(dec) * math.cos(ha))))
    az = math.atan2(-math.sin(ha) * math.cos(dec), math.sin(dec) * math.cos(la) - math.cos(dec) * math.sin(la) * math.cos(ha))
    return math.degrees(az) % 360.0, math.degrees(el)


def refraction_deg(el):
    """Atmospheric refraction lifts objects near the horizon (Bennett)."""
    if el < -1:
        return 0.0
    return 1.0 / math.tan((el + 7.31 / (el + 4.4)) * D2R) / 60.0


def _precess(ra, dec, years):
    """J2000 -> date (good to a few arcseconds over decades)."""
    r, d = ra * D2R, dec * D2R
    m, n = 3.07496 * 15 / 3600, 20.0431 / 3600  # deg / year
    return ra + (m + n * math.sin(r) * math.tan(d)) * years, dec + n * math.cos(r) * years


def _helio(name, T):
    el0, rate, _ = _PLANETS[name]
    a, e, inc, L, wbar, node = (el0[i] + rate[i] * T for i in range(6))
    w, M = (wbar - node) * D2R, ((L - wbar + 180) % 360 - 180) * D2R
    E = M
    for _ in range(8):
        E -= (E - e * math.sin(E) - M) / (1 - e * math.cos(E))
    xp, yp = a * (math.cos(E) - e), a * math.sqrt(1 - e * e) * math.sin(E)
    cw, sw, co, so = math.cos(w), math.sin(w), math.cos(node * D2R), math.sin(node * D2R)
    ci, si = math.cos(inc * D2R), math.sin(inc * D2R)
    return np.array([(cw * co - sw * so * ci) * xp + (-sw * co - cw * so * ci) * yp,
                     (cw * so + sw * co * ci) * xp + (-sw * so + cw * co * ci) * yp,
                     (sw * si) * xp + (cw * si) * yp])


def planet_radec(name, t):
    T = days_j2000(t) / 36525.0
    g = _helio(name, T) - _helio("Earth", T)
    ce, se = math.cos(OBLIQUITY), math.sin(OBLIQUITY)
    x, y, z = g[0], ce * g[1] - se * g[2], se * g[1] + ce * g[2]
    return math.degrees(math.atan2(y, x)) % 360.0, math.degrees(math.atan2(z, math.hypot(x, y))), float(np.linalg.norm(g))


def sun_radec(t):
    d = days_j2000(t)
    g = ((357.529 + 0.98560028 * d) % 360) * D2R
    L = ((280.459 + 0.98564736 * d) % 360 + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g)) * D2R
    e = (23.439 - 0.00000036 * d) * D2R
    return math.degrees(math.atan2(math.cos(e) * math.sin(L), math.cos(L))) % 360.0, \
        math.degrees(math.asin(math.sin(e) * math.sin(L)))


def moon_azel(t, lat, lon, alt_m=0.0):
    """Topocentric Moon (az, el, illuminated fraction). Astronomical Almanac low-precision series
    (~0.3 deg) with the observer's parallax removed, which alone is worth up to 1 deg."""
    T = days_j2000(t) / 36525.0
    s = lambda a, b: math.sin((a + b * T) * D2R)
    c = lambda a, b: math.cos((a + b * T) * D2R)
    lam = (218.32 + 481267.881 * T + 6.29 * s(135.0, 477198.87) - 1.27 * s(259.3, -413335.36)
           + 0.66 * s(235.7, 890534.22) + 0.21 * s(269.9, 954397.74) - 0.19 * s(357.5, 35999.05)
           - 0.11 * s(186.5, 966404.03)) * D2R
    beta = (5.13 * s(93.3, 483202.02) + 0.28 * s(228.2, 960400.89) - 0.28 * s(318.3, 6003.15)
            - 0.17 * s(217.6, -407332.21)) * D2R
    par = (0.9508 + 0.0518 * c(135.0, 477198.87) + 0.0095 * c(259.3, -413335.36)
           + 0.0078 * c(235.7, 890534.22) + 0.0028 * c(269.9, 954397.74)) * D2R
    r = 1.0 / math.sin(par)  # Earth radii
    ce, se = math.cos(OBLIQUITY), math.sin(OBLIQUITY)
    x = r * math.cos(beta) * math.cos(lam)
    y = r * (ce * math.cos(beta) * math.sin(lam) - se * math.sin(beta))
    z = r * (se * math.cos(beta) * math.sin(lam) + ce * math.sin(beta))
    lst = (gmst_deg(t) + lon) * D2R
    la = lat * D2R
    rho = 1.0 + alt_m / 6378137.0
    x -= rho * math.cos(la) * math.cos(lst)
    y -= rho * math.cos(la) * math.sin(lst)
    z -= rho * math.sin(la)
    ra, dec = math.degrees(math.atan2(y, x)) % 360.0, math.degrees(math.atan2(z, math.hypot(x, y)))
    az, el = radec_to_azel(ra, dec, t, lat, lon)
    sra, sdec = sun_radec(t)
    cosel = (math.sin(sdec * D2R) * math.sin(dec * D2R)
             + math.cos(sdec * D2R) * math.cos(dec * D2R) * math.cos((sra - ra) * D2R))
    return az, el + refraction_deg(el), (1 - cosel) / 2


def bright_objects(t, lat, lon, min_el=-2.0, max_mag=2.6):
    """Planets and bright stars above min_el: [{name, kind, az, el, mag}] brightest first."""
    out = []
    years = days_j2000(t) / 365.25
    for name in ("Venus", "Jupiter", "Mars", "Saturn", "Mercury"):
        ra, dec, _ = planet_radec(name, t)
        ra, dec = _precess(ra, dec, years)
        az, el = radec_to_azel(ra, dec, t, lat, lon)
        if el >= min_el:
            out.append({"name": name.upper(), "kind": "planet", "az": az, "el": el + refraction_deg(el),
                        "mag": _PLANETS[name][2]})
    for name, ra, dec, mag in STARS:
        if mag > max_mag:
            continue
        ra2, dec2 = _precess(ra, dec, years)
        az, el = radec_to_azel(ra2, dec2, t, lat, lon)
        if el >= min_el:
            out.append({"name": name.upper(), "kind": "star", "az": az, "el": el + refraction_deg(el), "mag": mag})
    out.sort(key=lambda o: o["mag"])
    return out


def ang_sep(az1, el1, az2, el2):
    a1, e1, a2, e2 = az1 * D2R, el1 * D2R, az2 * D2R, el2 * D2R
    c = math.sin(e1) * math.sin(e2) + math.cos(e1) * math.cos(e2) * math.cos(a1 - a2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


CONSTELLATIONS = {
    "And": "Andromeda", "Ant": "Antlia", "Aps": "Apus", "Aqr": "Aquarius", "Aql": "Aquila", "Ara": "Ara",
    "Ari": "Aries", "Aur": "Auriga", "Boo": "Bootes", "Cae": "Caelum", "Cam": "Camelopardalis", "Cnc": "Cancer",
    "CVn": "Canes Venatici", "CMa": "Canis Major", "CMi": "Canis Minor", "Cap": "Capricornus", "Car": "Carina",
    "Cas": "Cassiopeia", "Cen": "Centaurus", "Cep": "Cepheus", "Cet": "Cetus", "Cha": "Chamaeleon",
    "Cir": "Circinus", "Col": "Columba", "Com": "Coma Berenices", "CrA": "Corona Australis",
    "CrB": "Corona Borealis", "Crv": "Corvus", "Crt": "Crater", "Cru": "Crux", "Cyg": "Cygnus",
    "Del": "Delphinus", "Dor": "Dorado", "Dra": "Draco", "Equ": "Equuleus", "Eri": "Eridanus", "For": "Fornax",
    "Gem": "Gemini", "Gru": "Grus", "Her": "Hercules", "Hor": "Horologium", "Hya": "Hydra", "Hyi": "Hydrus",
    "Ind": "Indus", "Lac": "Lacerta", "Leo": "Leo", "LMi": "Leo Minor", "Lep": "Lepus", "Lib": "Libra",
    "Lup": "Lupus", "Lyn": "Lynx", "Lyr": "Lyra", "Men": "Mensa", "Mic": "Microscopium", "Mon": "Monoceros",
    "Mus": "Musca", "Nor": "Norma", "Oct": "Octans", "Oph": "Ophiuchus", "Ori": "Orion", "Pav": "Pavo",
    "Peg": "Pegasus", "Per": "Perseus", "Phe": "Phoenix", "Pic": "Pictor", "Psc": "Pisces",
    "PsA": "Piscis Austrinus", "Pup": "Puppis", "Pyx": "Pyxis", "Ret": "Reticulum", "Sge": "Sagitta",
    "Sgr": "Sagittarius", "Sco": "Scorpius", "Scl": "Sculptor", "Sct": "Scutum", "Ser": "Serpens",
    "Sex": "Sextans", "Tau": "Taurus", "Tel": "Telescopium", "Tri": "Triangulum", "TrA": "Triangulum Australe",
    "Tuc": "Tucana", "UMa": "Ursa Major", "UMi": "Ursa Minor", "Vel": "Vela", "Vir": "Virgo", "Vol": "Volans",
    "Vul": "Vulpecula",
}
GREEK = {"Alp": "α", "Bet": "β", "Gam": "γ", "Del": "δ", "Eps": "ε", "Zet": "ζ", "Eta": "η", "The": "θ", "Iot": "ι",
         "Kap": "κ", "Lam": "λ", "Mu": "μ", "Nu": "ν", "Xi": "ξ", "Omi": "ο", "Pi": "π", "Rho": "ρ", "Sig": "σ",
         "Tau": "τ", "Ups": "υ", "Phi": "φ", "Chi": "χ", "Psi": "ψ", "Ome": "ω"}
SUPER = {"1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵"}


def _precession_matrix(t):
    """J2000 -> mean equator and equinox of date (IAU 1976). Rotates unit vectors; fine at the pole too."""
    T = days_j2000(t) / 36525.0
    zeta = (2306.2181 * T + 0.30188 * T * T) / 3600 * D2R
    z = (2306.2181 * T + 1.09468 * T * T) / 3600 * D2R
    th = (2004.3109 * T - 0.42665 * T * T) / 3600 * D2R
    cz, sz, cZ, sZ, ct, st = math.cos(zeta), math.sin(zeta), math.cos(z), math.sin(z), math.cos(th), math.sin(th)
    return np.array([[cZ * ct * cz - sZ * sz, -cZ * ct * sz - sZ * cz, -cZ * st],
                     [sZ * ct * cz + cZ * sz, -sZ * ct * sz + cZ * cz, -sZ * st],
                     [st * cz, -st * sz, ct]])


def radec_j2000_to_azel(ra, dec, t, lat, lon):
    """J2000 RA/Dec arrays (deg) -> apparent az/el at time t for a site: precession, then refraction."""
    r, d = np.radians(ra), np.radians(dec)
    v = np.stack([np.cos(d) * np.cos(r), np.cos(d) * np.sin(r), np.sin(d)])
    v = _precession_matrix(t) @ v
    ra = np.degrees(np.arctan2(v[1], v[0]))
    dec = np.degrees(np.arcsin(np.clip(v[2], -1, 1)))
    ha = np.radians((gmst_deg(t) + lon - ra) % 360.0)
    dr, la = np.radians(dec), math.radians(lat)
    el = np.degrees(np.arcsin(np.clip(math.sin(la) * np.sin(dr) + math.cos(la) * np.cos(dr) * np.cos(ha), -1, 1)))
    az = np.degrees(np.arctan2(-np.sin(ha) * np.cos(dr),
                               np.sin(dr) * math.cos(la) - np.cos(dr) * math.sin(la) * np.cos(ha))) % 360.0
    e = np.maximum(el, -1.0)
    el = el + np.where(el > -1, 1.0 / np.tan(np.radians(e + 7.31 / (e + 4.4))) / 60.0, 0.0)
    return az, el


class StarCatalog:
    """The Yale Bright Star Catalogue (9,096 stars, nearly all of them to V 6.5), from ufodap/catalog/bsc5.csv."""

    PATH = os.path.join(os.path.dirname(__file__), "catalog", "bsc5.csv")
    _shared = None

    @classmethod
    def get(cls):
        if cls._shared is None:
            cls._shared = cls(cls.PATH)
        return cls._shared

    def __init__(self, path):
        import csv
        with open(path, encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.rows = rows
        self.ra = np.array([float(r["ra"]) for r in rows])
        self.dec = np.array([float(r["dec"]) for r in rows])
        self.mag = np.array([float(r["vmag"]) for r in rows])
        self.pmra = np.array([float(r["pmra"]) for r in rows])      # arcsec/yr of RA (great circle in BSC5)
        self.pmdec = np.array([float(r["pmdec"]) for r in rows])

        self.hr_index = {int(r["hr"]): k for k, r in enumerate(rows)}
        self.segments = np.zeros((0, 2), int)            # constellation stick figures, catalogue index pairs
        self.seg_con = []
        self.con_names = []                              # (abbr, name, ra, dec) label positions
        cpath = os.path.join(os.path.dirname(path), "constellations.csv")
        if os.path.exists(cpath):
            with open(cpath, encoding="utf-8") as fh:
                segs = [(r["con"], self.hr_index.get(int(r["hr1"])), self.hr_index.get(int(r["hr2"])))
                        for r in csv.DictReader(fh)]
            segs = [x for x in segs if x[1] is not None and x[2] is not None]
            self.segments = np.array([[x[1], x[2]] for x in segs], int).reshape(-1, 2)
            self.seg_con = [x[0] for x in segs]
        npath = os.path.join(os.path.dirname(path), "constellation_names.csv")
        if os.path.exists(npath):
            with open(npath, encoding="utf-8") as fh:
                self.con_names = [(r["con"], r["name"], float(r["ra"]), float(r["dec"])) for r in csv.DictReader(fh)]

    def azel(self, t, lat, lon, max_mag=6.5):
        """(index, az, el) arrays of the catalogue stars at time t for a site, refraction included."""
        i = np.nonzero(self.mag <= max_mag)[0]
        yrs = days_j2000(t) / 365.25
        dec = self.dec[i] + self.pmdec[i] * yrs / 3600
        ra = self.ra[i] + self.pmra[i] * yrs / 3600 / np.maximum(0.01, np.cos(np.radians(dec)))
        az, el = radec_j2000_to_azel(ra, dec, t, lat, lon)
        return i, az, el

    def names_azel(self, t, lat, lon):
        """(abbr, name, az, el) for each constellation's label position."""
        if not self.con_names:
            return []
        az, el = radec_j2000_to_azel(np.array([c[2] for c in self.con_names]),
                                     np.array([c[3] for c in self.con_names]), t, lat, lon)
        return [(c[0], c[1], float(x), float(y)) for c, x, y in zip(self.con_names, az, el)]

    def label(self, k):
        """Short ASCII label for the video: the proper name, else the Bayer or Flamsteed designation."""
        r = self.rows[k]
        if r["name"]:
            return r["name"]
        if r["bayer"]:
            return f"{r['bayer']}{r['comp']} {r['con']}"
        if r["flam"]:
            return f"{r['flam']} {r['con']}"
        return f"HR {r['hr']}"

    def describe(self, k):
        """Everything worth saying about one star, for the identify card."""
        r = self.rows[k]
        desig = []
        if r["bayer"]:
            desig.append(f"{GREEK.get(r['bayer'], r['bayer'])}{SUPER.get(r['comp'], '')} {r['con']}")
        if r["flam"]:
            desig.append(f"{r['flam']} {r['con']}")
        desig.append(f"HR {r['hr']}")
        return {"name": r["name"] or desig[0], "proper": r["name"], "designations": desig,
                "constellation": CONSTELLATIONS.get(r["con"], r["con"]), "mag": float(r["vmag"]),
                "ra": float(r["ra"]), "dec": float(r["dec"])}


def match_bright(az, el, t, lat, lon, max_deg=0.8):
    best = None
    for o in bright_objects(t, lat, lon, min_el=0.0):
        sep = ang_sep(az, el, o["az"], o["el"])
        if sep <= max_deg and (best is None or sep < best[1]):
            best = (o, sep)
    return best


# ---------------------------------------------------------------- satellites
def observer_ecef(lat, lon, alt_m):
    a, f = 6378.137, 1 / 298.257223563
    e2 = f * (2 - f)
    la, lo = lat * D2R, lon * D2R
    N = a / math.sqrt(1 - e2 * math.sin(la) ** 2)
    h = alt_m / 1000.0
    return np.array([(N + h) * math.cos(la) * math.cos(lo), (N + h) * math.cos(la) * math.sin(lo),
                     (N * (1 - e2) + h) * math.sin(la)])


def teme_to_azel(r_teme_km, t, lat, lon, alt_m):
    """Positions (N,3) in the TEME frame -> (az deg, el deg, range km) arrays for an observer."""
    r = np.atleast_2d(np.asarray(r_teme_km, float))
    th = gmst_deg(t) * D2R
    c, s = math.cos(th), math.sin(th)
    ecef = np.stack([c * r[:, 0] + s * r[:, 1], -s * r[:, 0] + c * r[:, 1], r[:, 2]], axis=1)
    d = ecef - observer_ecef(lat, lon, alt_m)
    la, lo = lat * D2R, lon * D2R
    e = -math.sin(lo) * d[:, 0] + math.cos(lo) * d[:, 1]
    n = -math.sin(la) * math.cos(lo) * d[:, 0] - math.sin(la) * math.sin(lo) * d[:, 1] + math.cos(la) * d[:, 2]
    u = math.cos(la) * math.cos(lo) * d[:, 0] + math.cos(la) * math.sin(lo) * d[:, 1] + math.sin(la) * d[:, 2]
    rng = np.linalg.norm(d, axis=1)
    return np.degrees(np.arctan2(e, n)) % 360.0, np.degrees(np.arcsin(u / np.maximum(rng, 1e-9))), rng


def sunlit(r_teme_km, t):
    """True where a satellite is outside the Earth's shadow (cylindrical shadow model)."""
    ra, dec = sun_radec(t)
    sv = np.array([math.cos(dec * D2R) * math.cos(ra * D2R), math.cos(dec * D2R) * math.sin(ra * D2R),
                   math.sin(dec * D2R)])
    r = np.atleast_2d(r_teme_km)
    along = r @ sv
    perp = np.linalg.norm(r - np.outer(along, sv), axis=1)
    return (along > 0) | (perp > 6378.0)


class SatCatalog(threading.Thread):
    """Satellites currently above the site, from CelesTrak elements propagated with SGP4."""
    URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP={group}&FORMAT=tle"

    def __init__(self, cfg, data_dir, lat, lon, alt_m):
        super().__init__(daemon=True, name="satcat")
        self.c = cfg.get("satellites", {})
        self.dir = os.path.join(data_dir, "tle")
        self.site = (lat, lon, alt_m)
        self.running = True
        self.status = "off"
        self.names, self.sats, self.array = [], [], None
        self.visible = []
        self.lock = threading.Lock()

    def _load(self):
        try:
            from sgp4.api import Satrec, SatrecArray
        except ImportError:
            self.status = "needs the sgp4 package (pip install sgp4)"
            return False
        os.makedirs(self.dir, exist_ok=True)
        names, sats, seen, fetched, failed = [], [], set(), 0, 0
        for group in self.c.get("groups", ["visual", "stations"]):
            path = os.path.join(self.dir, f"{group}.tle")
            age = time.time() - os.path.getmtime(path) if os.path.exists(path) else 1e9
            if age > float(self.c.get("max_age_h", 24)) * 3600 and self.c.get("source") == "celestrak":
                try:
                    req = urllib.request.Request(self.URL.format(group=group), headers={"User-Agent": "skywatch-client/1.0"})
                    with urllib.request.urlopen(req, timeout=15) as r:
                        text = r.read().decode("ascii", "replace")
                    if text.count("\n1 ") >= 1:
                        with open(path, "w", encoding="ascii", errors="replace") as f:
                            f.write(text)
                        fetched += 1
                except Exception as e:
                    failed += 1
                    log.warning("TLE download for %s failed: %s", group, e)
            if not os.path.exists(path):
                continue
            with open(path, encoding="ascii", errors="replace") as f:
                lines = [ln.rstrip() for ln in f if ln.strip()]
            for i in range(len(lines) - 2):
                if lines[i + 1].startswith("1 ") and lines[i + 2].startswith("2 "):
                    cat = lines[i + 1][2:7]
                    if cat in seen:
                        continue
                    try:
                        sats.append(Satrec.twoline2rv(lines[i + 1], lines[i + 2]))
                        names.append(lines[i].strip().lstrip("0 ").strip() or cat)
                        seen.add(cat)
                    except Exception:
                        pass
        if not sats:
            self.status = "no orbital elements (needs internet once)" if failed or not fetched else "no satellites loaded"
            return False
        self.names, self.sats, self.array = names, sats, SatrecArray(sats)
        self.status = f"{len(sats)} satellites tracked"
        log.info("satellite catalogue: %d objects", len(sats))
        return True

    def run(self):
        if self.c.get("source", "off") == "off":
            return
        self.status = "loading"
        if not self._load():
            return
        from sgp4.api import jday
        loaded = time.time()
        while self.running:
            t = time.time()
            try:
                g = time.gmtime(t)
                jd, fr = jday(g.tm_year, g.tm_mon, g.tm_mday, g.tm_hour, g.tm_min, g.tm_sec + t % 1)
                err, r, v = self.array.sgp4(np.array([jd]), np.array([fr]))
                r = r[:, 0, :]
                ok = (err[:, 0] == 0) & np.isfinite(r).all(axis=1)
                az, el, rng = teme_to_azel(np.where(ok[:, None], r, 1e7), t, *self.site)
                lit = sunlit(r, t)
                idx = np.nonzero(ok & (el > float(self.c.get("min_el", 8))))[0]
                # Rates from the previous pass let the video overlay place a satellite at frame time.
                prev = {s["name"]: s for s in self.visible}
                vis = []
                for i in idx:
                    s = {"name": self.names[i], "az": round(float(az[i]), 3), "el": round(float(el[i]), 3),
                         "range_km": round(float(rng[i])), "sunlit": bool(lit[i]), "t": t, "daz": 0.0, "del": 0.0}
                    p = prev.get(s["name"])
                    if p and 0 < t - p["t"] < 5:
                        s["daz"] = round(((s["az"] - p["az"] + 180) % 360 - 180) / (t - p["t"]), 4)
                        s["del"] = round((s["el"] - p["el"]) / (t - p["t"]), 4)
                    vis.append(s)
                vis.sort(key=lambda s: -s["el"])
                with self.lock:
                    self.visible, self.t = vis, t
            except Exception:
                log.exception("satellite propagation")
            if t - loaded > 6 * 3600:
                loaded = t
                self._load()
            time.sleep(1.0)

    def snapshot(self, limit=40):
        with self.lock:
            return list(self.visible[:limit])

    def match(self, az, el, max_deg=1.2):
        best = None
        with self.lock:
            vis = list(self.visible)
        for s in vis:
            sep = ang_sep(az, el, s["az"], s["el"])
            if sep <= max_deg and (best is None or sep < best[1]):
                best = (s, sep)
        return best
