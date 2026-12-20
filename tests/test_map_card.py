"""Tests for pipeline.map_card: the locator card drawn for each post."""

import io
import itertools
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from PIL import Image

from pipeline import map_card
from pipeline.map_card import (
    HEIGHT,
    MAP_LAND,
    MAP_WATER,
    WIDTH,
    distance_km,
    map_card_for_candidate,
    nearest_major_city,
    render_map_card,
)


def _close(colour: tuple, expected: tuple, tolerance: int = 12) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(colour[:3], expected, strict=True))


def _card(name: str, lat: float, lon: float) -> Image.Image:
    return Image.open(io.BytesIO(render_map_card(name, lat, lon, "test · Somewhere"))).convert("RGB")


def test_distance_and_nearest_city():
    assert distance_km(51.5, -0.13, 48.86, 2.35) == pytest.approx(344, abs=5)  # London–Paris
    name, km = nearest_major_city(76.42, -82.90)  # Grise Fiord
    assert name == "Ottawa" and km == pytest.approx(3460, abs=30)


def test_card_is_a_16_by_9_png_small_enough_for_x():
    png = render_map_card("Heimaey", 63.43, -20.27, "island community · Europe")
    assert Image.open(io.BytesIO(png)).size == (WIDTH, HEIGHT) == (1600, 900)
    assert len(png) < 5 * 1024 * 1024  # X's limit for an image


@pytest.mark.parametrize(
    ("name", "lat", "lon", "at_the_place"),
    [
        ("Vostok Station", -78.46, 106.84, MAP_LAND),  # deep inside Antarctica
        ("Funafuti", -8.52, 179.2, MAP_WATER),  # mid-Pacific, with Africa exactly opposite
        ("Point Nemo", -48.88, -123.39, MAP_WATER),  # as far from land as it gets
        ("South Pole", -90.0, 0.0, MAP_LAND),
        ("North Pole", 90.0, 0.0, MAP_WATER),
    ],
)
def test_land_and_sea_are_right_at_awkward_places(name, lat, lon, at_the_place):
    """A landmass on the far side of the globe must not flood the map."""
    image = _card(name, lat, lon)
    # Just outside the dot and its halo, on the regional map and on the small globe
    assert _close(image.getpixel((450 + 40, 450)), at_the_place), "regional map"
    assert _close(image.getpixel((1434 + 16, 178)), at_the_place), "globe"


def test_long_and_accented_names_fit():
    for name in ("Amundsen–Scott South Pole Station", "Ittoqqortoormiit", "Llívia", "Træna"):
        assert _card(name, 60.0, 10.0).size == (WIDTH, HEIGHT)


async def test_map_card_for_candidate_writes_a_file_with_alt_text(tmp_path):
    summary = MagicMock()
    summary.json.return_value = {"coordinates": {"lat": 63.43, "lon": -20.27}}
    with patch("pipeline.map_card._get", new=AsyncMock(return_value=summary)):
        card = await map_card_for_candidate(
            "Heimaey", "https://en.wikipedia.org/wiki/Heimaey", "island community · Europe", tmp_path
        )

    assert card["path"] == str(tmp_path / "heimaey.png")
    assert Image.open(card["path"]).size == (WIDTH, HEIGHT)
    assert card["alt_text"] == (
        "Map showing the location of Heimaey at 63.43°N  20.27°W, with Iceland shaded."
        " The nearest major city, Dublin, is about 1,380 km away."
    )


async def test_map_card_for_candidate_gives_up_quietly(tmp_path):
    """No coordinates: no card and no exception. Wikipedia unreachable is temporary, so it
    is raised for the publisher to decide (a post may not go out without an image)."""
    no_coordinates = MagicMock()
    no_coordinates.json.return_value = {"title": "Neutral Moresnet"}
    with patch("pipeline.map_card._get", new=AsyncMock(return_value=no_coordinates)):
        assert await map_card_for_candidate("X", "https://en.wikipedia.org/wiki/X", "", tmp_path) is None

    with (
        patch("pipeline.map_card._get", new=AsyncMock(side_effect=httpx.ConnectError("down"))),
        pytest.raises(httpx.ConnectError),
    ):
        await map_card_for_candidate("X", "https://en.wikipedia.org/wiki/X", "", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_map_data_is_bundled():
    data = map_card._data()
    assert len(data["land"]) > 1000 and len(data["cities"]) > 200


def test_nearest_major_city_is_labelled_on_the_map(monkeypatch):
    """The panel names the nearest city, so the map must show it even if larger ones crowd in."""
    labels: list[str] = []
    real_text = map_card.ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        labels.append(text)
        return real_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(map_card.ImageDraw.ImageDraw, "text", record)
    render_map_card("Valka", 57.77, 26.0, "border oddity · Europe")  # Riga is 150 km away

    assert labels.count("Riga") == 2  # once on the map, once in the panel
    assert {"Moscow", "London"} <= set(labels)  # the largest cities in view are still there


def test_the_map_reaches_far_enough_to_show_the_continent_and_names_do_not_collide():
    """Robinson Crusoe Island once showed only a strip of Chile's coast."""
    drawn = []
    real = map_card.ImageDraw.ImageDraw.text

    def spy(self, xy, text, **kwargs):
        if kwargs.get("fill") == map_card.MAP_INK:
            drawn.append((text, self.textbbox(xy, text, font=kwargs["font"], anchor=kwargs["anchor"])))
        return real(self, xy, text, **kwargs)

    with patch.object(map_card.ImageDraw.ImageDraw, "text", new=spy):
        render_map_card("Robinson Crusoe Island", -33.64, -78.84)

    names = [name for name, _ in drawn]
    # The nearest city, and one on the far side of the continent, 1,900 km away
    assert "Valparaíso" in names and "Buenos Aires" in names
    for (_, a), (_, b) in itertools.combinations(drawn, 2):
        assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]


def test_the_place_country_is_found_even_for_an_enclave():
    from pipeline.map_card import home_country

    assert home_country(42.466, 1.983)[0] == "Spain"  # Llívia, inside France
    assert home_country(-5.55, 12.2)[0] == "Angola"  # Cabinda, the exclave
    assert home_country(-78.46, 106.84) is None  # Antarctica is not shaded
    assert home_country(-48.88, -123.39) is None  # open sea


def test_an_exclave_gets_a_close_up_and_a_label():
    from pipeline.map_card import MAP_HOME, MAP_INK

    plain = _card("Testville", 52.0, 10.0)  # inland Germany: no close-up
    cabinda = Image.open(
        io.BytesIO(render_map_card("Cabinda", -5.55, 12.2, "", "Cut off from Angola"))
    ).convert("RGB")
    # The close-up's frame in the top-left corner, only for the exclave
    assert _close(cabinda.getpixel((21, 200)), MAP_INK)
    assert not _close(plain.getpixel((21, 200)), MAP_INK)
    # Some of the close-up is the shaded exclave
    inset = cabinda.crop((22, 22, 348, 348))
    assert any(_close(c, MAP_HOME) for _n, c in inset.getcolors(1_000_000))
    # The label sits across the foot of the map
    assert _close(cabinda.getpixel((40, 846)), (255, 255, 255)) or _close(
        cabinda.getpixel((60, 846)), (255, 255, 255)
    )


def test_a_long_label_is_cut_at_a_word():
    from pipeline.map_card import MAX_MAP_NOTE, _shorten

    text = "word " * 30
    cut = _shorten(text.strip(), MAX_MAP_NOTE)
    assert len(cut) <= MAX_MAP_NOTE and cut.endswith("word…")
    assert _shorten("Short", MAX_MAP_NOTE) == "Short"


async def test_the_label_is_in_the_alt_text(tmp_path):
    summary = MagicMock()
    summary.json.return_value = {"coordinates": {"lat": -5.55, "lon": 12.2}}
    with patch("pipeline.map_card._get", new=AsyncMock(return_value=summary)):
        card = await map_card_for_candidate(
            "Cabinda", "https://en.wikipedia.org/wiki/Cabinda", "", tmp_path,
            note="Cut off from Angola by a strip of DR Congo",
        )
    assert "with Angola shaded" in card["alt_text"]
    assert card["alt_text"].endswith("Label: Cut off from Angola by a strip of DR Congo")
