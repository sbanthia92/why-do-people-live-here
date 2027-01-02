"""Tests for pipeline.aerial: the prompt, the Gemini request, and never stopping a post."""

import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import types
from PIL import Image, ImageChops

from pipeline import aerial, costs, llm
from pipeline.aerial import AerialDetails

_PLACE = "Kivalina, Alaska"


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (1344, 756), "navy").save(out, format="PNG")
    return out.getvalue()


def _response(*parts, **kwargs):
    content = types.Content(role="model", parts=list(parts))
    return types.GenerateContentResponse(candidates=[types.Candidate(content=content, **kwargs)])


@pytest.fixture
def gemini(monkeypatch):
    """A fake Gemini: set `.answer` to a response or an exception; requests land in `.calls`."""
    fake = SimpleNamespace(answer=None, calls=[], client=None)

    def generate_content(**kwargs):
        fake.calls.append(kwargs)
        if isinstance(fake.answer, Exception):
            raise fake.answer
        return fake.answer

    def client(**kwargs):
        fake.client = kwargs
        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    monkeypatch.setattr(aerial.genai, "Client", client)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    details = AerialDetails(country="United States", key_geographic_features="a gravel island.")
    monkeypatch.setattr(llm, "parse", AsyncMock(return_value=details))
    monkeypatch.setattr(costs, "_ledger", {})
    return fake


def _pool():
    return SimpleNamespace(fetchval=AsyncMock(return_value="The brief [W]."))


async def test_picture_is_requested_in_16_9_and_saved(gemini, monkeypatch, tmp_path):
    monkeypatch.setenv("PREVIEW_DIR", str(tmp_path / "previews"))
    monkeypatch.setenv("GOOGLE_API_KEY", "another-key")
    gemini.answer = _response(
        types.Part(text="Here it is"),
        types.Part(inline_data=types.Blob(data=_png(), mime_type="image/png")),
    )

    picture = await aerial.aerial_for_candidate(_pool(), 7, _PLACE)

    assert picture == {
        "path": str(tmp_path / "previews" / "kivalina--alaska-aerial.jpg"),
        "alt_text": "AI-generated aerial view of Kivalina, Alaska, United States, showing a gravel"
        " island. It is not a real photograph.",
        "credit": "(AI-generated image: gemini-nano-banana-3)",
    }
    with Image.open(picture["path"]) as image:
        assert (image.format, image.size) == ("JPEG", (1344, 756))
        # Only the label changed, and it sits in the bottom right corner
        changed = ImageChops.difference(image, Image.new("RGB", image.size, "navy")).convert("L")
        left, top, right, bottom = changed.point(lambda v: 255 * (v > 60)).getbbox()
    assert left > 672 and top > 680 and right <= 1344 and bottom <= 756
    [call] = gemini.calls
    assert call["model"] == "gemini-nano-banana-3"
    assert call["config"].image_config.aspect_ratio == "16:9"
    assert call["contents"] == (
        "Photorealistic 3D aerial view of Kivalina, Alaska, United States, overlooking a gravel"
        " island. Crisp natural daylight, realistic terrain and architecture, no text, no"
        " watermarks, no logos."
    )
    assert gemini.client["api_key"] == "test-key"
    assert "The brief [W]." in llm.parse.await_args.kwargs["user"]
    assert costs._ledger[(7, "aerial image", aerial.MODEL)]["usd"] == aerial.IMAGE_USD


@pytest.mark.parametrize(
    "answer",
    [
        RuntimeError("503 overloaded"),
        _response(types.Part(inline_data=types.Blob(data=b"broken", mime_type="image/png"))),
        _response(types.Part(text="I can't draw that"), finish_reason="IMAGE_SAFETY"),
        types.GenerateContentResponse(candidates=None),
    ],
)
async def test_an_error_or_an_answer_without_a_picture_is_logged_not_raised(
    gemini, monkeypatch, tmp_path, capsys, answer
):
    monkeypatch.setenv("PREVIEW_DIR", str(tmp_path))
    gemini.answer = answer
    assert await aerial.aerial_for_candidate(_pool(), 7, _PLACE) is None
    assert "No picture for Kivalina" in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


async def test_a_slow_service_is_given_up_on(gemini, monkeypatch):
    async def never(*args):
        await aerial.asyncio.sleep(60)

    monkeypatch.setattr(aerial, "_generate", never)
    monkeypatch.setattr(aerial, "_TIMEOUT_S", 0.01)
    assert await aerial.aerial_for_candidate(_pool(), 7, _PLACE) is None


@pytest.mark.parametrize("setting", [("GEMINI_API_KEY", ""), ("AERIAL_IMAGES", "false")])
async def test_without_a_key_or_switched_off_nothing_is_asked(gemini, monkeypatch, setting):
    monkeypatch.setenv(*setting)
    assert await aerial.aerial_for_candidate(_pool(), 7, _PLACE) is None
    assert gemini.calls == [] and llm.parse.await_count == 0
