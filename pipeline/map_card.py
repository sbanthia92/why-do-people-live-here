"""Draw a locator card for a place: where on Earth it is, and how far from anywhere.

Everything on the card is drawn here from Natural Earth's public-domain coastlines and
city list (see pipeline/data/README.md), so there is no photograph and no licence to
get wrong.
"""

import gzip
import io
import itertools
import json
import math
import urllib.parse
from functools import lru_cache
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont
from rich.console import Console

from pipeline.candidate_selector import _HEADERS, _WP_REST, _get

console = Console()

_DATA = Path(__file__).parent / "data" / "natural_earth.json.gz"
EARTH_RADIUS_KM = 6371.0

WIDTH, HEIGHT = 1600, 900
# Shapes are drawn at this multiple and scaled down, which smooths their edges
_SCALE = 2
_MAP = HEIGHT  # the regional map is a square filling the card's height

# Black and greys, with yellow, orange and red accents. (NAVY and SEA keep their names from
# the first, blue palette: NAVY is the page background, SEA the water and the tiles.)
NAVY = (13, 13, 15)
SEA = (27, 28, 31)
LAND = (78, 80, 86)
LAKE = SEA
RING = (120, 122, 130)
ORANGE = (255, 140, 26)
CREAM = (246, 245, 241)
MUTED = (166, 168, 176)
YELLOW = (255, 208, 40)
RED = (238, 62, 50)

# The map itself is drawn light, in the colours people know from online maps: pale blue
# water, pale green land. The text panel beside it stays dark, like the facts card.
MAP_WATER = (168, 212, 236)
MAP_LAND = (207, 232, 196)
MAP_RING = (92, 124, 150)
MAP_INK = (34, 40, 48)
MAP_HALO = (255, 255, 255)
# The country the place is in, and the borders between countries
MAP_HOME = (246, 226, 150)
MAP_BORDER = (128, 146, 128)
MAP_HOME_BORDER = (150, 110, 30)
# A close-up of the place goes in the map's top-left corner when the piece of land it is on
# (an exclave, an enclave, a small island) is smaller than the map's radius divided by this
_INSET_BELOW = 12
_INSET = 330
_MIN_INSET_KM, _MAX_INSET_KM = 6, 400
_INSET_MARGIN = 20
# The longest label drawn on the map; a longer one is cut at a word
MAX_MAP_NOTE = 70

# A city this large counts as "major" for the nearest-city line
_MAJOR_CITY_POPULATION = 300_000
# The regional map shows at least this far in every direction, so that a coastline comes
# with enough of its continent and its large cities to be recognised...
_MIN_RADIUS_KM = 2500
# ...and never more than this, however far the nearest city is
_MAX_RADIUS_KM = 4500
_MAX_CITY_LABELS = 5

_BOLD_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)
_REGULAR_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)


@lru_cache(maxsize=1)
def _data() -> dict:
    return json.loads(gzip.decompress(_DATA.read_bytes()))


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for path in _BOLD_FONTS if bold else _REGULAR_FONTS:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    # Pillow's built-in font: always available, but one weight and fewer accented letters
    return ImageFont.load_default(size)


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def _nearest_major(lat: float, lon: float) -> list:
    """The [name, lat, lon, population] entry of the closest major city."""
    cities = [c for c in _data()["cities"] if c[3] >= _MAJOR_CITY_POPULATION]
    return min(cities, key=lambda c: distance_km(lat, lon, c[1], c[2]))


def nearest_major_city(lat: float, lon: float) -> tuple[str, float]:
    """(name, distance in km) of the closest city of at least _MAJOR_CITY_POPULATION."""
    name, clat, clon, _ = _nearest_major(lat, lon)
    return name, distance_km(lat, lon, clat, clon)


class _Projection:
    """Views of the globe centred on one point."""

    def __init__(self, lat: float, lon: float):
        self.lat0, self.lon0 = math.radians(lat), math.radians(lon)
        self.sin0, self.cos0 = math.sin(self.lat0), math.cos(self.lat0)

    def _parts(self, lon: float, lat: float) -> tuple[float, float, float]:
        """Unit-sphere x (east), y (north) and cosine of the angle from the centre."""
        phi, dl = math.radians(lat), math.radians(lon) - self.lon0
        sin_p, cos_p = math.sin(phi), math.cos(phi)
        x = cos_p * math.sin(dl)
        y = self.cos0 * sin_p - self.sin0 * cos_p * math.cos(dl)
        cos_c = self.sin0 * sin_p + self.cos0 * cos_p * math.cos(dl)
        return x, y, max(-1.0, min(1.0, cos_c))

    def equidistant(self, lon: float, lat: float) -> tuple[float, float]:
        """Kilometres east and north of the centre, true to distance and direction."""
        x, y, cos_c = self._parts(lon, lat)
        # Near the far side of the globe the projection blows up; hold it at 170°
        c = min(math.acos(cos_c), math.radians(170))
        norm = math.hypot(x, y)
        if norm < 1e-12:
            return 0.0, 0.0
        k = c * EARTH_RADIUS_KM / norm
        return x * k, y * k

    def globe(self, ring: list) -> list[tuple[float, float]] | None:
        """A coastline's positions on a unit disc as seen from above the centre.

        Returns None if the whole shape is on the far side. Otherwise its hidden
        points are pushed to the rim, which keeps a coastline that crosses the
        horizon closed.
        """
        parts = [self._parts(lon, lat) for lon, lat in ring]
        if all(cos_c < 0 for _, _, cos_c in parts):
            return None
        points = []
        for x, y, cos_c in parts:
            if cos_c < 0:
                norm = math.hypot(x, y) or 1.0
                x, y = x / norm, y / norm
            points.append((x, y))
        return points


def _contains(ring: list, lon: float, lat: float) -> bool:
    """Whether a coastline encloses a point, treating longitude and latitude as flat."""
    inside = False
    for (x1, y1), (x2, y2) in itertools.pairwise(ring):
        if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _far_side_landmass(rings: list, lat: float, lon: float) -> list | None:
    """The landmass holding the point exactly opposite (lat, lon) on the globe, if any.

    Seen from the centre, that landmass lies in every direction at once, so its
    coastline wraps around the whole view and has to be drawn inside out: land
    everywhere, then the coastline's interior filled back in as sea.
    """
    anti_lon = lon - 180 if lon > 0 else lon + 180
    return next((ring for ring in rings if _contains(ring, anti_lon, -lat)), None)


def _nice_ring_step(radius_km: float) -> int:
    """A round distance that puts two to four rings inside the map."""
    for step in (250, 500, 1000, 2000):
        if radius_km / step <= 4:
            return step
    return 2000


def _fit(draw: ImageDraw.ImageDraw, text: str, width: int, size: int, bold: bool = True):
    """The largest font, at most `size`, at which `text` fits in `width`."""
    while size > 24:
        font = _font(size, bold)
        if draw.textlength(text, font=font) <= width:
            return font
        size -= 4
    return _font(size, bold)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if line and draw.textlength(trial, font=font) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    return [*lines, line]


def _shorten(text: str, limit: int) -> str:
    """`text`, cut at a word to at most `limit` characters, with an ellipsis if cut."""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _format_coordinates(lat: float, lon: float) -> str:
    return f"{abs(lat):.2f}°{'N' if lat >= 0 else 'S'}  {abs(lon):.2f}°{'E' if lon >= 0 else 'W'}"


def home_country(lat: float, lon: float) -> tuple[str, list, list] | None:
    """(name, all its rings, the ring holding the point) of the place's country, or None.

    A place on an island too small for the 1:10m outlines is in none of them. Only outer
    rings are kept, so an enclave (Llívia) also lies inside the country around it: the
    smallest ring holding the point wins.
    """
    # Antarctica is in the outlines but is no country; shading it would say nothing
    found = [
        (_bbox_area(ring), name, rings, ring)
        for name, rings in _data().get("countries", [])
        if name != "Antarctica"
        for ring in rings
        if _contains(ring, lon, lat)
    ]
    if not found:
        return None
    _area, name, rings, ring = min(found, key=lambda f: f[0])
    return name, rings, ring


def _bbox_area(ring: list) -> float:
    xs, ys = [x for x, _ in ring], [y for _, y in ring]
    return (max(xs) - min(xs)) * (max(ys) - min(ys))


def _extent_km(ring: list, lat: float, lon: float) -> float:
    """How far the ring reaches from the point, in km (its farthest vertex)."""
    return max(distance_km(lat, lon, y, x) for x, y in ring[:: max(1, len(ring) // 400)])


def _inset(lat: float, lon: float, home: tuple[str, list, list], size: int):
    """A square close-up of the piece of land the place is on, with the place marked.

    At the regional map's scale an exclave, an enclave or a small island is hidden under
    the place's dot; the close-up shows its shape against the borders around it, its
    country shaded. It is centred on that piece, not on the place.
    """
    piece = home[2]
    xs, ys = [x for x, _ in piece], [y for _, y in piece]
    clat, clon = (min(ys) + max(ys)) / 2, (min(xs) + max(xs)) / 2
    reach = max(_extent_km(piece, clat, clon), distance_km(clat, clon, lat, lon))
    radius_km = max(_MIN_INSET_KM, min(_MAX_INSET_KM, reach * 1.5))
    projection, data = _Projection(clat, clon), _data()
    image = Image.new("RGB", (size, size), MAP_WATER)
    draw = ImageDraw.Draw(image)
    centre, px_per_km = size / 2, (size / 2) / radius_km

    def on_map(lon_: float, lat_: float) -> tuple[float, float]:
        east, north = projection.equidistant(lon_, lat_)
        return centre + east * px_per_km, centre - north * px_per_km

    def near(ring: list) -> bool:
        xs, ys = [x for x, _ in ring], [y for _, y in ring]
        dlat = radius_km * 1.5 / 111
        dlon = dlat / max(0.05, math.cos(math.radians(clat)))
        return (
            min(ys) <= clat + dlat and max(ys) >= clat - dlat
            and min(xs) <= clon + dlon and max(xs) >= clon - dlon
        )

    s = _SCALE
    # Other countries first, then the place's own on top, so an enclave is not painted over
    for name, rings in data.get("countries", []):
        for ring in rings:
            if name != home[0] and near(ring):
                draw.polygon([on_map(x, y) for x, y in ring], fill=MAP_LAND, outline=MAP_BORDER)
    for ring in home[1]:
        if near(ring):
            points = [on_map(x, y) for x, y in ring]
            draw.polygon(points, fill=MAP_HOME)
            draw.line(points, fill=MAP_HOME_BORDER, width=2 * s)
    for ring in data["lakes"]:
        if near(ring):
            draw.polygon([on_map(x, y) for x, y in ring], fill=MAP_WATER)
    px, py = on_map(lon, lat)
    draw.ellipse([px - 7 * s, py - 7 * s, px + 7 * s, py + 7 * s], fill=RED,
                 outline=MAP_HALO, width=2 * s)

    # A scale bar: a round distance about a quarter of the width
    km = max([1, *(k for k in (2, 5, 10, 20, 50, 100, 200) if k <= radius_km / 2)])
    bar = km * px_per_km
    x0, y0 = 14 * s, size - 18 * s
    font = _font(18 * s, bold=True)
    draw.line([x0, y0, x0 + bar, y0], fill=MAP_INK, width=3 * s)
    draw.text((x0, y0 - 6 * s), f"{km:,} km", font=font, fill=MAP_INK, anchor="ls",
              stroke_width=2 * s, stroke_fill=MAP_HALO)
    return image


def render_map_card(
    place_name: str, lat: float, lon: float, context: str = "", note: str = ""
) -> bytes:
    """PNG bytes of the locator card for a place.

    `context` is a short line shown under the name, such as "island community · Europe".
    `note` is a short label drawn across the foot of the map that points at what the map
    shows ("Cut off from Angola by a strip of DR Congo"); it must already be fact-checked.
    The country the place is in is shaded, and borders are drawn, so an exclave or an odd
    border shows at a glance.
    """
    s = _SCALE
    image = Image.new("RGB", (WIDTH * s, HEIGHT * s), NAVY)
    draw = ImageDraw.Draw(image)
    data, projection = _data(), _Projection(lat, lon)
    city_name, city_km = nearest_major_city(lat, lon)

    # --- Regional map: a square on the left, centred on the place ----------------
    radius_km = max(_MIN_RADIUS_KM, min(_MAX_RADIUS_KM, city_km * 1.18))
    size = _MAP * s
    centre = size / 2
    px_per_km = (size / 2) / radius_km

    def on_map(lon_: float, lat_: float) -> tuple[float, float]:
        east, north = projection.equidistant(lon_, lat_)
        return centre + east * px_per_km, centre - north * px_per_km

    reach_km = radius_km * 3  # shapes entirely beyond this can't touch the map

    def in_reach(ring: list) -> bool:
        sample = ring[:: max(1, len(ring) // 40)]
        return min(distance_km(lat, lon, y, x) for x, y in sample) <= reach_km

    draw.rectangle([0, 0, size, size], fill=MAP_WATER)
    far_side = _far_side_landmass(data["land"], lat, lon)
    if far_side is not None and in_reach(far_side):
        draw.rectangle([0, 0, size, size], fill=MAP_LAND)
        draw.polygon([on_map(x, y) for x, y in far_side], fill=MAP_WATER)
    for shapes, colour in ((data["land"], MAP_LAND), (data["lakes"], MAP_WATER)):
        for ring in shapes:
            if ring is not far_side and in_reach(ring):
                draw.polygon([on_map(x, y) for x, y in ring], fill=colour)

    # Country borders, then the place's own country shaded on top
    home = home_country(lat, lon)
    for _name, rings in data.get("countries", []):
        for ring in rings:
            if in_reach(ring):
                draw.line([on_map(x, y) for x, y in ring], fill=MAP_BORDER, width=s)
    inset = None
    if home is not None:
        extent = _extent_km(home[2], lat, lon)
        if extent < radius_km / _INSET_BELOW:
            inset = _inset(lat, lon, home, _INSET * s)
        for ring in home[1]:
            if in_reach(ring):
                points = [on_map(x, y) for x, y in ring]
                draw.polygon(points, fill=MAP_HOME)
                draw.line(points, fill=MAP_HOME_BORDER, width=2 * s)
        for ring in data["lakes"]:
            if in_reach(ring):
                draw.polygon([on_map(x, y) for x, y in ring], fill=MAP_WATER)

    step = _nice_ring_step(radius_km)
    small = _font(22 * s)
    for km in range(step, int(radius_km * 1.5), step):
        r = km * px_per_km
        draw.ellipse([centre - r, centre - r, centre + r, centre + r], outline=MAP_RING, width=2 * s)
        if r < size / 2 - 30 * s:
            draw.text(
                (centre, centre - r - 6 * s),
                f"{km:,} km",
                font=small,
                fill=MAP_RING,
                anchor="ms",
                stroke_width=2 * s,
                stroke_fill=MAP_HALO,
            )

    # Cities inside the map: the nearest major one first, since the panel names it,
    # then the largest, with room kept around the place itself
    nearest = _nearest_major(lat, lon)
    shown = 0
    taken: list[tuple[float, float, float, float]] = []  # label boxes already drawn
    if inset is not None:
        edge = (_INSET_MARGIN + _INSET + 8) * s
        taken.append((0, 0, edge, edge))
    pad = 6 * s
    for city in [nearest, *(c for c in data["cities"] if c is not nearest)]:
        name, clat, clon, _population = city
        km = distance_km(lat, lon, clat, clon)
        # The nearest city may sit close in; it only has to clear the dot's halo
        closest_allowed = radius_km * (0.045 if city is nearest else 0.12)
        if shown >= _MAX_CITY_LABELS or km > radius_km * 0.96 or km < closest_allowed:
            continue
        x, y = on_map(clon, clat)
        # The name goes right of its dot, or left of it near the map's right edge
        width = draw.textlength(name, font=small)
        on_right = x + 12 * s + width < size - 10 * s
        gap = 12 * s
        if math.hypot(x - centre, y - centre) < 60 * s:
            # Close in, the name goes on the city's own side and starts clear of the halo
            on_right = x >= centre
            gap = max(gap, 36 * s - abs(x - centre))
        x0 = x - 5 * s if on_right else x - gap - width
        x1 = x + gap + width if on_right else x + 5 * s
        box = (x0 - pad, y - 16 * s - pad, x1 + pad, y + 16 * s + pad)
        # A name that would run into one already drawn is left off, never the nearest city
        if (city is not nearest or inset is not None) and any(
            box[0] < b[2] and b[0] < box[2] and box[1] < b[3] and b[1] < box[3] for b in taken
        ):
            continue
        taken.append(box)
        draw.ellipse([x - 5 * s, y - 5 * s, x + 5 * s, y + 5 * s], fill=MAP_INK)
        draw.text(
            (x + gap if on_right else x - gap, y),
            name,
            font=small,
            fill=MAP_INK,
            anchor="lm" if on_right else "rm",
            stroke_width=2 * s,
            stroke_fill=MAP_HALO,
        )
        shown += 1

    # The place: a dot with a halo
    for r, colour in ((26, None), (11, RED)):
        box = [centre - r * s, centre - r * s, centre + r * s, centre + r * s]
        if colour:
            draw.ellipse(box, fill=colour, outline=MAP_HALO, width=2 * s)
        else:
            draw.ellipse(box, outline=RED, width=3 * s)

    if inset is not None:
        x0 = _INSET_MARGIN * s
        image.paste(inset, (x0, x0))
        draw.rectangle([x0, x0, x0 + _INSET * s, x0 + _INSET * s], outline=MAP_INK, width=3 * s)

    if note := _shorten(note.strip(), MAX_MAP_NOTE):
        note_font = _fit(draw, note, size - 64 * s, 30 * s)
        width = draw.textlength(note, font=note_font)
        x0, y1 = 24 * s, size - 24 * s
        y0 = y1 - note_font.size - 28 * s
        draw.rounded_rectangle(
            [x0, y0, x0 + width + 36 * s, y1], radius=10 * s, fill=MAP_HALO, outline=MAP_INK, width=2 * s
        )
        draw.rectangle([x0, y0 + 10 * s, x0 + 8 * s, y1 - 10 * s], fill=RED)
        draw.text((x0 + 22 * s, (y0 + y1) / 2), note, font=note_font, fill=MAP_INK, anchor="lm")

    # Everything right of the map is the text panel
    draw.rectangle([size, 0, WIDTH * s, HEIGHT * s], fill=NAVY)
    left = size + 56 * s
    panel = WIDTH * s - left - 48 * s

    # --- Globe: where on Earth the regional map is --------------------------------
    globe_r = 118 * s
    gx, gy = WIDTH * s - 48 * s - globe_r, 60 * s + globe_r
    disc = [gx - globe_r, gy - globe_r, gx + globe_r, gy + globe_r]

    def on_globe(points: list) -> list:
        return [(gx + x * globe_r, gy - y * globe_r) for x, y in points]

    draw.ellipse(disc, fill=MAP_WATER)
    far_side = _far_side_landmass(data["land_coarse"], lat, lon)
    if far_side is not None and (points := projection.globe(far_side)):
        draw.ellipse(disc, fill=MAP_LAND)
        draw.polygon(on_globe(points), fill=MAP_WATER)
    for ring in data["land_coarse"]:
        if ring is not far_side and (points := projection.globe(ring)):
            draw.polygon(on_globe(points), fill=MAP_LAND)
    draw.ellipse([gx - globe_r, gy - globe_r, gx + globe_r, gy + globe_r], outline=RING, width=2 * s)
    draw.ellipse([gx - 9 * s, gy - 9 * s, gx + 9 * s, gy + 9 * s], fill=RED)

    # --- Text ----------------------------------------------------------------------
    # The name: as large as fits on two lines
    for name_size in range(84, 36, -4):
        name_font = _fit(draw, max(place_name.split(), key=len), panel, name_size * s)
        lines = _wrap(draw, place_name, name_font, panel)
        if len(lines) <= 2:
            break
    y = (410 if len(lines) == 1 else 370) * s
    for line in lines[:2]:
        draw.text((left, y), line, font=name_font, fill=CREAM, anchor="ls")
        y += int(name_font.size * 1.12)
    y -= int(name_font.size * 0.55)

    body = _font(30 * s)
    if context:
        draw.text((left, y), context, font=body, fill=MUTED, anchor="ls")
        y += 46 * s
    draw.text((left, y), _format_coordinates(lat, lon), font=body, fill=MUTED, anchor="ls")

    y += 78 * s
    draw.text((left, y), "NEAREST MAJOR CITY", font=_font(22 * s, bold=True), fill=YELLOW, anchor="ls")
    y += 50 * s
    city_font = _fit(draw, city_name, panel, 44 * s)
    draw.text((left, y), city_name, font=city_font, fill=CREAM, anchor="ls")
    y += 58 * s
    rounded = round(city_km, -1) if city_km >= 100 else round(city_km)
    draw.text((left, y), f"{rounded:,.0f} km away", font=_font(38 * s, bold=True), fill=CREAM, anchor="ls")

    draw.text(
        (left, HEIGHT * s - 52 * s),
        "Why do people live here?",
        font=_font(28 * s, bold=True),
        fill=MUTED,
        anchor="ls",
    )

    out = io.BytesIO()
    image.resize((WIDTH, HEIGHT), Image.LANCZOS).save(out, format="PNG", optimize=True)
    return out.getvalue()


async def fetch_coordinates(wikipedia_url: str) -> tuple[float, float] | None:
    """(lat, lon) from the article's Wikipedia summary, or None if it has none."""
    title = urllib.parse.unquote(wikipedia_url.rstrip("/").split("/wiki/")[-1])
    async with httpx.AsyncClient(timeout=15.0, headers=_HEADERS) as client:
        resp = await _get(client, f"{_WP_REST}/{urllib.parse.quote(title)}")
        resp.raise_for_status()
        coordinates = resp.json().get("coordinates")
    if not coordinates:
        return None
    return float(coordinates["lat"]), float(coordinates["lon"])


async def map_card_for_candidate(
    place_name: str, wikipedia_url: str, context: str, directory: Path, note: str = ""
) -> dict | None:
    """Draw the card for a candidate and save it to `directory`.

    Returns {"path", "alt_text"}, or None if the place has no coordinates or the card
    cannot be drawn. Raises httpx.HTTPError when Wikipedia cannot be reached: that is
    temporary, and the publisher decides whether the post can go without the map.
    """
    coordinates = await fetch_coordinates(wikipedia_url)
    if coordinates is None:
        console.log(f"[map_card] No coordinates for {place_name}; no map card")
        return None
    lat, lon = coordinates
    try:
        png = render_map_card(place_name, lat, lon, context, note)
    except (OSError, ValueError) as exc:
        console.log(f"[map_card] Could not draw a map for {place_name}: {exc!r}")
        return None

    directory.mkdir(parents=True, exist_ok=True)
    slug = "".join(c if c.isalnum() else "-" for c in place_name.lower()).strip("-")
    path = directory / f"{slug}.png"
    path.write_bytes(png)
    city, km = nearest_major_city(lat, lon)
    home = home_country(lat, lon)
    alt_text = (
        f"Map showing the location of {place_name} at {_format_coordinates(lat, lon)}"
        + (f", with {home[0]} shaded" if home else "")
        + f". The nearest major city, {city}, is about {round(km, -1):,.0f} km away."
    )
    if note.strip():
        alt_text += f" Label: {_shorten(note.strip(), MAX_MAP_NOTE)}"
    return {"path": str(path), "alt_text": alt_text}
