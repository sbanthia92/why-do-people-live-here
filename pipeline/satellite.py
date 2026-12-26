"""A satellite picture of a place, for the front of its post when the view is worth it.

The pictures are Copernicus Sentinel-2 scenes, read from a public store on AWS that needs no
account or key. The Copernicus terms allow copying, changing and publishing them as long as the
source is named, so the credit is drawn on every picture here and cannot be left off.

Sentinel-2 sees 10 metres to a pixel: an atoll, a crater or a border between fields is clear, a
single street is not, and many places look like nothing much. So clear days are found first
(from the clouds mapped in each scene), a few views are cut out at different distances, and
Claude picks the best one or none. A place with no good view is posted as it was before.
"""

import asyncio
import base64
import io
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path

import anthropic
import httpx
import mgrs
import numpy as np
import rasterio
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field
from rasterio.enums import Resampling
from rasterio.warp import transform
from rasterio.windows import from_bounds
from rich.console import Console

from pipeline import llm
from pipeline.map_card import _contains, _fit, _font, fetch_coordinates

console = Console()

_STORE = "https://sentinel-cogs.s3.us-west-2.amazonaws.com/"
_SCENES = "sentinel-s2-l2a-cogs"
WIDTH, HEIGHT = 1600, 900
# How many kilometres each view covers from top to bottom, closest first
VIEWS_KM = (8, 16, 32)
# Scenes are looked for in this month and the ones before it
_MONTHS = 36
# A scene cloudier than this overall is not looked at (the place itself may still be clear)
_MAX_SCENE_CLOUD = 40
# Below this the sun is so low that the land is mostly dark (polar winter)
_MIN_SUN_ELEVATION = 20
# Scenes whose clouds over the place are measured, and how many of the clearest are drawn
_MAX_MEASURED = 24
_MAX_DRAWN = 2
# The most of a view that may be cloud or cloud shadow
MAX_VIEW_CLOUD = 0.03
# Classes in the scene's own land-cover map: shadow, two densities of cloud, thin cirrus
_CLOUD_CLASSES = (3, 8, 9, 10)
_MAX_CONNECTIONS = 16
_MAX_READERS = 8
# The whole search gives up after this long, so a slow store can't hold up a post
_TIMEOUT_S = 180
# Views are shown to Claude at this width; plenty to judge them by, and cheap
_JUDGE_WIDTH = 800

# A read that stalls fails instead of hanging, and only the files asked for are fetched
_GDAL = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
    "GDAL_HTTP_CONNECTTIMEOUT": "10",
    "GDAL_HTTP_TIMEOUT": "30",
    "GDAL_HTTP_MAX_RETRY": "2",
}


class SatelliteVerdict(BaseModel):
    # The reason is written first, so the choice follows from it
    reason: str = Field(description="One sentence: what makes the best view striking, or why none is.")
    best: int = Field(description="The number of the best view, or 0 when none is good enough.")
    what_it_shows: str = Field(
        description="One plain sentence, at most 200 characters, describing the best view for"
        " someone who cannot see it. Only what is visible. Empty when best is 0."
    )


_SYSTEM = """\
You choose the lead picture for an X account that explains why people live in places that seem \
impossible to live in. You get a place, the post about it, and numbered satellite views of it at \
different distances and sometimes on different days. The best one would go first on the post, in \
front of a map, where it has about a second to make a stranger stop scrolling.

Pick the single most striking view, or 0 for none. Be strict: most places look dull from space, \
and a dull picture is worse than none.

A view is good enough only if all of these hold:
- A stranger sees something surprising at a glance, with no explanation: a thin ring of land in \
open ocean, a village inside a crater, a green strip in a desert, a town that stops dead at a line.
- It is plainly about this place and what the post says about it, not just nice scenery nearby.
- It is clear: no cloud, haze, darkness, sun glare or missing part gets in the way.

Say 0 for specks of buildings in plain country, an ordinary town or coast, featureless snow, sea \
or forest, or anything blurry. When two views are close, prefer the one where the odd thing fills \
more of the frame without being cut off."""


def enabled() -> bool:
    """Whether posts may lead with a satellite picture (on unless SATELLITE_IMAGES=false)."""
    # An unset repository variable arrives as an empty string, which also means "on"
    return (os.getenv("SATELLITE_IMAGES") or "true").strip().lower() in {"1", "true", "yes"}


def credit(taken: str) -> str:
    """The notice the Copernicus terms ask for on changed data, with the year it was taken."""
    return f"Contains modified Copernicus Sentinel data {taken[:4]}"


def _tiles(lat: float, lon: float) -> list[str]:
    """Store folders of the 110 km tiles that may cover the place, its own tile first.

    Tiles overlap by about 10 km, so a place near the edge of its own may sit well inside the
    next one.
    """
    folders = []
    step = 0.09  # about 10 km north to south
    for dlat, dlon in ((0, 0), (step, 0), (-step, 0), (0, step), (0, -step)):
        east = (lon + dlon / max(0.1, np.cos(np.radians(lat))) + 180) % 360 - 180
        code = mgrs.MGRS().toMGRS(lat + dlat, east, MGRSPrecision=0)
        folder = f"{_SCENES}/{int(code[:-3])}/{code[-3]}/{code[-2:]}/"
        if folder not in folders:
            folders.append(folder)
    return folders


def _months(today: date) -> list[str]:
    """The last _MONTHS months as "2026/12/", the way the store names its folders."""
    count = today.year * 12 + today.month - 1
    return [f"{m // 12}/{m % 12 + 1}/" for m in range(count, count - _MONTHS, -1)]


def _covers(footprint: dict, lat: float, lon: float) -> bool:
    """Whether the photographed part of a scene holds the place (many cover a strip of a tile)."""
    ring = footprint["coordinates"][0]
    if footprint["type"] != "Polygon" or max(x for x, _ in ring) - min(x for x, _ in ring) > 180:
        return True  # in pieces or across the date line: the cut-out itself will tell
    return _contains(ring, lon, lat)


async def find_scenes(lat: float, lon: float, today: date | None = None) -> list[dict]:
    """Recent daylight scenes of the place, least cloudy first: {"folder", "taken", "cloud"}."""
    months = _months(today or datetime.now(UTC).date())
    limit = asyncio.Semaphore(_MAX_CONNECTIONS)
    async with httpx.AsyncClient(timeout=20.0) as client:

        async def listing(prefix: str) -> list[str]:
            async with limit:
                resp = await client.get(
                    _STORE, params={"list-type": "2", "delimiter": "/", "prefix": prefix}
                )
            resp.raise_for_status()
            return re.findall(r"<CommonPrefixes><Prefix>([^<]+)", resp.text)

        async def details(folder: str) -> dict | None:
            name = folder.rstrip("/").rsplit("/", 1)[-1]
            try:
                async with limit:
                    resp = await client.get(f"{_STORE}{folder}{name}.json")
                resp.raise_for_status()
                item = resp.json()
                if not _covers(item["geometry"], lat, lon):
                    return None
                properties = item["properties"]
                scene = {
                    "folder": folder,
                    "taken": properties["datetime"][:10],
                    "cloud": float(properties["eo:cloud_cover"]),
                }
                sun = float(properties.get("view:sun_elevation", 90))
            except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
                return None  # one scene without usable details is no loss
            return scene if scene["cloud"] <= _MAX_SCENE_CLOUD and sun >= _MIN_SUN_ELEVATION else None

        prefixes = [tile + month for tile in _tiles(lat, lon) for month in months]
        folders = [f for found in await asyncio.gather(*map(listing, prefixes)) for f in found]
        scenes = [s for s in await asyncio.gather(*map(details, folders)) if s]
    return sorted(scenes, key=lambda s: s["cloud"])


def _address(scene: dict, name: str) -> str:
    """Where one of a scene's image files is read from, as rasterio wants it."""
    return f"/vsicurl/{_STORE}{scene['folder']}{name}.tif"


def _read(scene: dict, name: str, lat: float, lon: float, km: float, height: int) -> np.ndarray:
    """A 16:9 cut-out of one of a scene's files, `km` from top to bottom, centred on the place."""
    nearest = name == "SCL"  # class numbers must not be blended
    with rasterio.Env(**_GDAL), rasterio.open(_address(scene, name)) as source:
        [x], [y] = transform("EPSG:4326", source.crs, [lon], [lat])
        half_h, width = km * 500, round(height * WIDTH / HEIGHT)
        half_w = half_h * WIDTH / HEIGHT
        window = from_bounds(x - half_w, y - half_h, x + half_w, y + half_h, source.transform)
        return source.read(
            window=window,
            out_shape=(source.count, height, width),
            boundless=True,
            fill_value=0,
            resampling=Resampling.nearest if nearest else Resampling.cubic,
        )


def cloud_share(classes: np.ndarray) -> float:
    """How much of a view is cloud or cloud shadow; 1.0 when part of it was not photographed."""
    if (classes == 0).any():
        return 1.0
    return float(np.isin(classes, _CLOUD_CLASSES).mean())


def expose(bands: np.ndarray) -> np.ndarray:
    """Red, green and blue reflectance (0 to 10,000) as an ordinary picture.

    The scenes' ready-made pictures use one fixed exposure, which turns bright desert white and
    leaves sea and forest nearly black. Here the brightest part of the view sets the exposure.
    """
    light = np.moveaxis(bands, 0, 2).astype(np.float32) / 10_000
    white = min(0.9, max(0.2, float(np.percentile(light.max(axis=2), 99.5))))
    return (255 * np.clip(light / white, 0, 1) ** 0.8).astype(np.uint8)


def _views(scenes: list[dict], lat: float, lon: float) -> list[dict]:
    """The clear views of the place from its clearest scenes: {"image", "km", "scene"}."""

    def clear_views(scene: dict) -> dict[int, float]:
        """Each clear distance, with how much cloud is over it. Not the scene's overall figure."""
        try:
            shares = {km: cloud_share(_read(scene, "SCL", lat, lon, km, 90)) for km in VIEWS_KM}
        except (rasterio.errors.RasterioError, ValueError):
            return {}
        return {km: share for km, share in shares.items() if share <= MAX_VIEW_CLOUD}

    def draw(view: tuple[dict, int]) -> dict | None:
        scene, km = view
        try:
            bands = [_read(scene, band, lat, lon, km, HEIGHT)[0] for band in ("B04", "B03", "B02")]
        except (rasterio.errors.RasterioError, ValueError):
            return None
        return {"image": Image.fromarray(expose(np.stack(bands))), "km": km, "scene": scene}

    with ThreadPoolExecutor(_MAX_READERS) as readers:
        scenes = scenes[:_MAX_MEASURED]
        measured = [m for m in zip(scenes, readers.map(clear_views, scenes), strict=True) if m[1]]
        measured.sort(key=lambda m: min(m[1].values()))
        wanted = [(scene, km) for scene, clear in measured[:_MAX_DRAWN] for km in clear]
        return [view for view in readers.map(draw, wanted) if view]


async def choose(place: str, post_text: str, views: list[dict]) -> tuple[dict, str] | None:
    """Claude's pick of the views and a description of it, or None when none is good enough."""
    content: list[dict] = []
    for number, view in enumerate(views, start=1):
        out = io.BytesIO()
        small = view["image"].resize((_JUDGE_WIDTH, _JUDGE_WIDTH * HEIGHT // WIDTH), Image.LANCZOS)
        small.save(out, format="JPEG", quality=85)
        label = f"View {number}: {view['km']} km from top to bottom, taken {view['scene']['taken']}"
        content += [
            {"type": "text", "text": label},
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/jpeg",
                    "data": base64.standard_b64encode(out.getvalue()).decode(),
                },
            },
        ]
    content.append({"type": "text", "text": f"Place: {place}\n\nThe post:\n{post_text}"})
    verdict = await llm.parse(
        system=_SYSTEM,
        user=content,
        output_format=SatelliteVerdict,
        effort="low",
        model=llm.SATELLITE_MODEL,
    )
    if not 1 <= verdict.best <= len(views):
        console.log(f"[satellite] {place}: no view is striking enough: {verdict.reason}")
        return None
    console.log(f"[satellite] {place}: view {verdict.best} of {len(views)}: {verdict.reason}")
    return views[verdict.best - 1], verdict.what_it_shows.strip()


def draw_picture(image: Image.Image, place: str, region: str, km: float, taken: str) -> bytes:
    """JPEG bytes of a view with the place's name, a scale bar and the credit drawn on it."""
    image = image.convert("RGB")
    draw = ImageDraw.Draw(image)

    def write(x: float, y: float, text: str, font, anchor: str) -> None:
        outline = max(2, font.size // 14)
        draw.text((x, y), text, font=font, fill="white", anchor=anchor,
                  stroke_width=outline, stroke_fill="black")  # fmt: skip

    left, right = 48, WIDTH - 48
    write(left, HEIGHT - 82 if region else HEIGHT - 40, place, _fit(draw, place, 900, 58), "ls")
    if region:
        write(left, HEIGHT - 32, region, _font(30), "ls")

    # A scale bar: a round distance at most a fifth of the view's height
    bar_km = max(k for k in (1, 2, 5, 10) if k <= max(1, km / 5))
    start = right - bar_km * HEIGHT / km
    draw.line([start, HEIGHT - 78, right, HEIGHT - 78], fill="black", width=12)
    draw.line([start + 3, HEIGHT - 78, right - 3, HEIGHT - 78], fill="white", width=6)
    write((start + right) / 2, HEIGHT - 94, f"{bar_km} km", _font(24, bold=True), "ms")
    write(right, HEIGHT - 32, credit(taken), _font(18), "rs")

    out = io.BytesIO()
    image.save(out, format="JPEG", quality=92)
    return out.getvalue()


async def _picture(
    place: str, wikipedia_url: str, region: str, post_text: str, directory: Path
) -> dict | None:
    coordinates = await fetch_coordinates(wikipedia_url)
    if coordinates is None:
        return None
    lat, lon = coordinates
    scenes = await find_scenes(lat, lon)
    views = await asyncio.to_thread(_views, scenes, lat, lon)
    if not views:
        console.log(f"[satellite] {place}: no clear view in {len(scenes)} scenes")
        return None
    chosen = await choose(place, post_text, views)
    if chosen is None:
        return None
    view, shows = chosen
    scene = view["scene"]
    scene_name = scene["folder"].rstrip("/").rsplit("/", 1)[-1]
    directory.mkdir(parents=True, exist_ok=True)
    slug = "".join(c if c.isalnum() else "-" for c in place.lower()).strip("-")
    path = directory / f"{slug}-satellite.jpg"
    path.write_bytes(draw_picture(view["image"], place, region, view["km"], scene["taken"]))
    alt_text = f"Satellite picture of {place}, taken {scene['taken']}"
    return {
        "path": str(path),
        "alt_text": (f"{alt_text}: {shows}" if shows else f"{alt_text}.")[:420],
        # Kept with the post, like a photo's: which scene it was and on what terms
        "page_url": f"{_STORE}{scene['folder']}{scene_name}.json",
        "license": credit(scene["taken"]),
    }


async def satellite_for_candidate(
    place: str, wikipedia_url: str, region: str, post_text: str, directory: Path
) -> dict | None:
    """The best satellite picture of a place, saved to `directory`, or None.

    Returns {"path", "alt_text", "page_url", "license"}. Never raises: the post goes out with
    the map in front, as it did before, when there is no good view or something fails.
    """
    try:
        return await asyncio.wait_for(
            _picture(place, wikipedia_url, region, post_text, directory), _TIMEOUT_S
        )
    except (
        TimeoutError,
        httpx.HTTPError,
        anthropic.APIError,
        llm.LLMRefusalError,
        rasterio.errors.RasterioError,
        mgrs.core.MGRSError,
        OSError,
        ValueError,
        KeyError,
    ) as exc:
        console.log(f"[satellite] No picture for {place}: {exc!r}")
        return None
