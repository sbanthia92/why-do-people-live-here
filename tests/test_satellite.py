"""Tests for pipeline.satellite: finding a clear view of a place and drawing it."""

import io
from datetime import date
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import rasterio
from PIL import Image
from rasterio.transform import from_origin

from pipeline import satellite
from pipeline.satellite import SatelliteVerdict

_NUKUORO = (3.85, 154.95)
_SCENE = {"folder": "s/56/N/QK/2025/8/S2A_X/", "taken": "2025-08-07", "cloud": 1.0}


def test_a_place_near_a_tile_edge_is_looked_for_in_the_next_tile_too():
    tiles = satellite._tiles(*_NUKUORO)
    assert tiles[0] == "sentinel-s2-l2a-cogs/56/N/QK/"
    assert len(tiles) == len(set(tiles)) <= 5
    # Zones below 10 have no leading zero in the store, and the date line does not break it
    assert satellite._tiles(-17.0, -179.99)[0].startswith("sentinel-s2-l2a-cogs/1/K/")


def test_months_run_back_over_the_new_year():
    months = satellite._months(date(2026, 2, 3))
    assert months[:3] == ["2026/2/", "2026/1/", "2025/12/"] and len(months) == satellite._MONTHS


def _item(cloud, sun=60, west=154.0, east=156.0):
    ring = [[west, 3], [east, 3], [east, 5], [west, 5], [west, 3]]
    return {
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "properties": {
            "datetime": "2025-08-07T00:15:37Z", "eo:cloud_cover": cloud, "view:sun_elevation": sun
        },
    }  # fmt: skip


async def test_scenes_that_are_cloudy_dark_or_beside_the_place_are_left_out(monkeypatch):
    items = {
        "ok": _item(8), "clearest": _item(1), "cloudy": _item(80), "dark": _item(0, sun=5),
        "beside": _item(0, west=155.5), "broken": {"properties": {}},
    }  # fmt: skip
    folder = "sentinel-s2-l2a-cogs/56/N/QK/2025/8/"

    def answer(request):
        if request.url.path == "/":
            found = items if request.url.params["prefix"] == folder else {}
            keys = "".join(f"<CommonPrefixes><Prefix>{folder}{n}/</Prefix></CommonPrefixes>" for n in found)
            return httpx.Response(200, text=f"<ListBucketResult>{keys}</ListBucketResult>")
        return httpx.Response(200, json=items[request.url.path.rsplit("/", 1)[-1].removesuffix(".json")])

    real = httpx.AsyncClient
    monkeypatch.setattr(
        satellite.httpx, "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(answer), **kwargs),
    )  # fmt: skip

    scenes = await satellite.find_scenes(*_NUKUORO, today=date(2025, 9, 1))

    assert [s["folder"] for s in scenes] == [f"{folder}clearest/", f"{folder}ok/"]
    assert scenes[0]["taken"] == "2025-08-07"


def test_a_cut_out_is_centred_on_the_place_and_empty_outside_the_scene(monkeypatch, tmp_path):
    lon, lat = 153.0, 0.0  # the middle of UTM zone 56: 500 km east, 0 km north
    data = np.full((1, 1000, 1000), 4, dtype="uint8")
    data[0, 495:505, 495:505] = 9
    with rasterio.open(
        tmp_path / "SCL.tif", "w", driver="GTiff", width=1000, height=1000, count=1, dtype="uint8",
        crs="EPSG:32656", transform=from_origin(490_000, 10_000, 20, 20),
    ) as out:  # fmt: skip
        out.write(data)
    monkeypatch.setattr(satellite, "_address", lambda scene, name: str(tmp_path / f"{name}.tif"))

    near = satellite._read(_SCENE, "SCL", lat, lon, 8, 90)
    assert near.shape == (1, 90, 160)
    assert near[0, 45, 80] == 9 and near[0, 0, 0] == 4
    assert satellite.cloud_share(near) < 0.01
    # 32 km from top to bottom reaches past the scene, so the view is unusable
    assert satellite.cloud_share(satellite._read(_SCENE, "SCL", lat, lon, 32, 90)) == 1.0


def test_exposure_keeps_a_bright_desert_and_a_dark_sea_readable():
    desert = satellite.expose(np.random.default_rng(1).integers(4000, 7000, (3, 50, 50)))
    assert (desert == 255).mean() < 0.05
    sea = np.full((3, 50, 50), 300)
    sea[:, :10, :10] = 3000  # a reef
    assert satellite.expose(sea)[0, 0, 0] > 200 and 20 < satellite.expose(sea)[40, 40, 0] < 80


def test_only_clear_views_are_drawn_from_the_clearest_scenes(monkeypatch):
    scenes = [{**_SCENE, "folder": name} for name in ("cloudy", "fair", "clear", "best", "down")]
    cloud = {"cloudy": 50, "fair": 2, "clear": 1, "best": 0}

    def read(scene, name, lat, lon, km, height):
        if scene["folder"] == "down":
            raise rasterio.errors.RasterioIOError("unreachable")
        if name != "SCL":
            return np.full((1, height, height * 16 // 9), 2000)
        classes = np.full(10_000, 4)
        classes[: cloud[scene["folder"]] * 100] = 9
        if km == 32:
            classes[0] = 0  # partly outside the scene
        return classes

    monkeypatch.setattr(satellite, "_read", read)
    views = satellite._views(scenes, *_NUKUORO)

    assert [(v["scene"]["folder"], v["km"]) for v in views] == [
        ("best", 8), ("best", 16), ("clear", 8), ("clear", 16),
    ]  # fmt: skip
    assert views[0]["image"].size == (satellite.WIDTH, satellite.HEIGHT)


def test_the_credit_is_drawn_on_the_picture(monkeypatch):
    written = []
    real = satellite.ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        written.append(text)
        return real(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(satellite.ImageDraw.ImageDraw, "text", record)
    blank = Image.new("RGB", (satellite.WIDTH, satellite.HEIGHT))
    data = satellite.draw_picture(blank, "Nukuoro", "Oceania", 8, "2024-08-07")

    assert Image.open(io.BytesIO(data)).size == (1600, 900)
    assert written == ["Nukuoro", "Oceania", "1 km", "Contains modified Copernicus Sentinel data 2024"]


def _world(monkeypatch, best, views=2):
    image = Image.new("RGB", (satellite.WIDTH, satellite.HEIGHT))
    found = [{"image": image, "km": km, "scene": _SCENE} for km in (8, 16)][:views]
    parse = AsyncMock(
        return_value=SatelliteVerdict(reason="r", best=best, what_it_shows="A thin ring of islets.")
    )
    monkeypatch.setattr(satellite, "fetch_coordinates", AsyncMock(return_value=_NUKUORO))
    monkeypatch.setattr(satellite, "find_scenes", AsyncMock(return_value=[_SCENE]))
    monkeypatch.setattr(satellite, "_views", lambda *args: found)
    monkeypatch.setattr(satellite.llm, "parse", parse)
    return parse


async def _get(tmp_path):
    return await satellite.satellite_for_candidate(
        "Nukuoro", "https://en.wikipedia.org/wiki/Nukuoro", "Oceania", "The post.", tmp_path
    )


async def test_the_chosen_view_is_saved_with_its_description_and_source(monkeypatch, tmp_path):
    parse = _world(monkeypatch, best=2)
    picture = await _get(tmp_path)

    assert (tmp_path / "nukuoro-satellite.jpg").read_bytes().startswith(b"\xff\xd8")
    assert picture == {
        "path": str(tmp_path / "nukuoro-satellite.jpg"),
        "alt_text": "Satellite picture of Nukuoro, taken 2025-08-07: A thin ring of islets.",
        "page_url": f"{satellite._STORE}{_SCENE['folder']}S2A_X.json",
        "license": "Contains modified Copernicus Sentinel data 2025",
    }
    content = parse.await_args.kwargs["user"]
    assert [c["type"] for c in content] == ["text", "image", "text", "image", "text"]
    assert content[2]["text"].startswith("View 2: 16 km") and "The post." in content[-1]["text"]


@pytest.mark.parametrize("best", [0, 3, -1])
async def test_no_striking_view_means_no_picture(monkeypatch, tmp_path, best):
    _world(monkeypatch, best=best)
    assert await _get(tmp_path) is None
    assert list(tmp_path.iterdir()) == []


async def test_without_a_clear_view_claude_is_not_asked(monkeypatch, tmp_path):
    parse = _world(monkeypatch, best=1, views=0)
    assert await _get(tmp_path) is None
    parse.assert_not_awaited()


async def test_a_failure_never_stops_the_post(monkeypatch, tmp_path):
    _world(monkeypatch, best=1)
    for error in (httpx.ConnectError("down"), TimeoutError(), rasterio.errors.RasterioIOError("x")):
        monkeypatch.setattr(satellite, "find_scenes", AsyncMock(side_effect=error))
        assert await _get(tmp_path) is None


def test_on_by_default_and_can_be_switched_off(monkeypatch):
    monkeypatch.delenv("SATELLITE_IMAGES", raising=False)
    assert satellite.enabled()
    monkeypatch.setenv("SATELLITE_IMAGES", "")  # an unset repository variable
    assert satellite.enabled()
    monkeypatch.setenv("SATELLITE_IMAGES", "false")
    assert not satellite.enabled()
