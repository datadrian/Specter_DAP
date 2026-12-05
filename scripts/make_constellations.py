"""Build ufodap/catalog/constellations.csv (stick figures) and constellation_names.csv (label positions) from
d3-celestial's constellations.lines.json and constellations.json (Olaf Frohn, BSD 3-clause; see
ufodap/catalog/CREDITS.md).

    python scripts/make_constellations.py path/to/constellations.lines.json path/to/constellations.json

Each line vertex is matched to the nearest star of bsc5.csv, so the figures are stored as pairs of HR numbers
and move with the same precession and proper motion as the stars they join.
"""
import csv
import json
import math
import os
import sys

HERE = os.path.join(os.path.dirname(__file__), "..", "ufodap", "catalog")


def main(lines_path, names_path):
    stars = list(csv.DictReader(open(os.path.join(HERE, "bsc5.csv"), encoding="utf-8")))
    pos = [(int(r["hr"]), float(r["ra"]), float(r["dec"]), float(r["vmag"])) for r in stars]

    def nearest(ra, dec):
        ra %= 360.0
        best, bd = None, 1e9
        for hr, r, d, m in pos:
            if abs(d - dec) > 0.5:
                continue
            dra = (r - ra + 180) % 360 - 180
            s = math.hypot(dra * math.cos(math.radians(dec)), d - dec)
            if s < bd:
                best, bd = hr, s
        return best, bd

    pairs, worst, missed = [], 0.0, 0
    for f in json.load(open(lines_path, encoding="utf-8"))["features"]:
        con = f["id"]
        for line in f["geometry"]["coordinates"]:
            hrs = []
            for ra, dec in line:
                hr, s = nearest(ra, dec)
                if hr is None or s > 0.3:
                    missed += 1
                    hrs.append(None)
                    continue
                worst = max(worst, s)
                hrs.append(hr)
            for a, b in zip(hrs, hrs[1:]):
                if a and b and a != b:
                    pairs.append((con, a, b))
    with open(os.path.join(HERE, "constellations.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["con", "hr1", "hr2"])
        w.writerows(pairs)
    with open(os.path.join(HERE, "constellation_names.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["con", "name", "ra", "dec"])
        for f in json.load(open(names_path, encoding="utf-8"))["features"]:
            ra, dec = f["geometry"]["coordinates"]
            w.writerow([f["id"], f["properties"]["name"], f"{ra % 360:.3f}", f"{dec:.3f}"])
    print(f"{len(pairs)} segments, worst vertex match {worst * 60:.1f}', {missed} vertices without a star")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
