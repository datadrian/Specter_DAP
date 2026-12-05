"""Build ufodap/catalog/bsc5.csv from the Yale Bright Star Catalogue, 5th revised edition (Hoffleit & Warren 1991,
public domain; http://tdc-www.harvard.edu/catalogs/bsc5.html).

    python scripts/make_star_catalog.py path/to/bsc5.dat

Keeps every star with a position: HR number, J2000 RA/Dec in degrees, V magnitude, proper motion (arcsec/yr),
Bayer letter, Flamsteed number, constellation, and a proper name where one is in common use.
"""
import csv
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ufodap.astro import STARS  # noqa: E402  the 65 named stars the sky catalogue has always had

# Well-known proper names (IAU WGSN where it has one), by Bayer or Flamsteed designation as BSC writes it.
NAMES = {
    "Bet Per": "Algol", "Omi Cet": "Mira", "Alp Cet": "Menkar", "Bet Cyg": "Albireo", "Eps Cyg": "Aljanah",
    "Alp Dra": "Thuban", "Bet Dra": "Rastaban", "Alp Cep": "Alderamin", "Gam Cep": "Errai", "Del Cas": "Ruchbah",
    "Eps Cas": "Segin", "Gam Peg": "Algenib", "Eta Peg": "Matar", "Bet Ari": "Sheratan", "Gam Ari": "Mesarthim",
    "Eta Tau": "Alcyone", "17 Tau": "Electra", "20 Tau": "Maia", "23 Tau": "Merope", "19 Tau": "Taygeta",
    "27 Tau": "Atlas", "28 Tau": "Pleione", "Eps Tau": "Ain", "Iot Aur": "Hassaleh", "Eps Aur": "Almaaz",
    "Eta Aur": "Haedus", "Lam Ori": "Meissa", "Del Ori": "Mintaka", "Iot Ori": "Hatysa", "Bet Eri": "Cursa",
    "Gam Eri": "Zaurak", "Del Gem": "Wasat", "Eps Gem": "Mebsuta", "Mu Gem": "Tejat", "Eta Gem": "Propus",
    "Xi Gem": "Alzirr", "Bet CMi": "Gomeisa", "Alp Cnc": "Acubens", "Bet Cnc": "Tarf", "Gam Cnc": "Asellus Borealis",
    "Del Cnc": "Asellus Australis", "Gam Leo": "Algieba", "Del Leo": "Zosma", "The Leo": "Chertan",
    "Zet Leo": "Adhafera", "Mu Leo": "Rasalas", "Del UMa": "Megrez", "Lam UMa": "Tania Borealis",
    "Mu UMa": "Tania Australis", "Iot UMa": "Talitha", "Xi UMa": "Alula Australis", "Nu UMa": "Alula Borealis",
    "Omi UMa": "Muscida", "80 UMa": "Alcor", "Alp CVn": "Cor Caroli", "Bet CVn": "Chara",
    "Eps Vir": "Vindemiatrix", "Gam Vir": "Porrima", "Bet Vir": "Zavijava", "Eps Boo": "Izar", "Eta Boo": "Muphrid",
    "Gam Boo": "Seginus", "Bet Boo": "Nekkar", "Alp Lib": "Zubenelgenubi", "Bet Lib": "Zubeneschamali",
    "Alp Ser": "Unukalhai", "Alp Her": "Rasalgethi", "Bet Her": "Kornephoros", "Bet Lyr": "Sheliak",
    "Gam Lyr": "Sulafat", "Del Cyg": "Fawaris", "Bet Aql": "Alshain", "Gam Aql": "Tarazed", "Alp Del": "Sualocin",
    "Bet Del": "Rotanev", "Alp Aqr": "Sadalmelik", "Bet Aqr": "Sadalsuud", "Del Cap": "Deneb Algedi",
    "Bet Cap": "Dabih", "Alp Phe": "Ankaa", "Alp Psc": "Alrescha", "Gam UMi": "Pherkad", "Alp Crt": "Alkes",
    "Gam Crv": "Gienah", "Del Crv": "Algorab", "Bet Crv": "Kraz", "Eps Crv": "Minkar", "Del Sgr": "Kaus Media",
    "Lam Sgr": "Kaus Borealis", "Zet Sgr": "Ascella", "Ups Sco": "Lesath", "Bet Sco": "Acrab", "Eta Oph": "Sabik",
    "Bet Oph": "Cebalrai", "Alp Lep": "Arneb", "Bet Lep": "Nihal", "Alp Col": "Phact", "Eta CMa": "Aludra",
    "Zet Pup": "Naos", "Bet UMi": "Kochab", "Alp UMi": "Polaris", "Gam Cas": "Gamma Cassiopeiae",
    "Alp Tri": "Mothallah", "Gam Del": "Gamma Delphini", "Zet UMa": "Mizar",
}


def parse(path):
    for ln in open(path, encoding="ascii", errors="replace"):
        if len(ln) < 107 or not ln[75:77].strip():
            continue                                        # novae and other entries without a position
        hr = int(ln[0:4])
        flam = ln[4:7].strip()
        bayer = ln[7:10].strip()
        comp = ln[10].strip()
        con = ln[11:14].strip()
        ra = (int(ln[75:77]) + int(ln[77:79]) / 60 + float(ln[79:83]) / 3600) * 15.0
        dec = (int(ln[84:86]) + int(ln[86:88]) / 60 + int(ln[88:90]) / 3600) * (-1 if ln[83] == "-" else 1)
        try:
            vmag = float(ln[102:107])
        except ValueError:
            continue
        pmra = float(ln[148:154] or 0) if ln[148:154].strip() else 0.0
        pmde = float(ln[154:160] or 0) if ln[154:160].strip() else 0.0
        yield hr, ra, dec, vmag, pmra, pmde, bayer, comp, flam, con


def main(src, dst):
    rows = list(parse(src))
    named = {}
    for name, ra, dec, mag in STARS:                         # the long-standing list, matched by position
        best = min(rows, key=lambda r: (r[1] - ra) ** 2 * math.cos(math.radians(dec)) ** 2 + (r[2] - dec) ** 2
                   + (0 if abs(r[3] - mag) < 0.6 else 1))
        named[best[0]] = name
    # A name given by designation goes to the brightest star with that designation (alpha-2 Lib, not alpha-1).
    brightest = {}
    for r in rows:
        key = f"{r[6]} {r[9]}" if r[6] else f"{r[8]} {r[9]}"
        if key in NAMES and (key not in brightest or r[3] < brightest[key][3]):
            brightest[key] = r
    by_key = {r[0]: NAMES[k] for k, r in brightest.items()}
    taken = set(named.values())
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["hr", "ra", "dec", "vmag", "pmra", "pmdec", "bayer", "comp", "flam", "con", "name"])
        for hr, ra, dec, vmag, pmra, pmde, bayer, comp, flam, con in rows:
            name = named.get(hr) or ("" if by_key.get(hr) in taken else by_key.get(hr, ""))
            w.writerow([hr, f"{ra:.5f}", f"{dec:.5f}", f"{vmag:.2f}", f"{pmra:.3f}", f"{pmde:.3f}",
                        bayer, comp, flam, con, name])
    print(f"{len(rows)} stars, {sum(1 for r in rows if named.get(r[0]))} from the old list, -> {dst}")


if __name__ == "__main__":
    main(sys.argv[1], os.path.join(os.path.dirname(__file__), "..", "ufodap", "catalog", "bsc5.csv"))
