"""Add country outlines to pipeline/data/natural_earth.json.gz.

Usage:
    curl -sSfo /tmp/countries.geojson \
      https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_admin_0_countries.geojson
    python scripts/add_country_borders.py /tmp/countries.geojson

Natural Earth's 1:10m admin-0 countries are in the public domain. Each country is kept as
[name, [ring, ...]] with only the outer rings, coordinates rounded to three decimal places
(about 100 m), fine enough for the map card's close-up of a small enclave. Running it again replaces the "countries" key.
"""

import gzip
import json
import sys
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "pipeline" / "data" / "natural_earth.json.gz"


def _rings(geometry: dict) -> list:
    polygons = geometry["coordinates"]
    if geometry["type"] == "Polygon":
        polygons = [polygons]
    out = []
    for polygon in polygons:
        ring = [[round(x, 3), round(y, 3)] for x, y in polygon[0]]
        # Drop repeated points left by the rounding
        ring = [p for i, p in enumerate(ring) if i == 0 or p != ring[i - 1]]
        if len(ring) >= 4:
            out.append(ring)
    return out


def main(path: str) -> None:
    source = json.loads(Path(path).read_text())
    countries = [
        [f["properties"]["NAME"], rings]
        for f in source["features"]
        if f.get("geometry") and (rings := _rings(f["geometry"]))
    ]
    data = json.loads(gzip.decompress(DATA.read_bytes()))
    data["countries"] = countries
    DATA.write_bytes(gzip.compress(json.dumps(data, separators=(",", ":")).encode(), 9))
    print(f"{len(countries)} countries written to {DATA}")


if __name__ == "__main__":
    main(sys.argv[1])
