"""An AI-generated aerial picture of each place, made with Google's Gemini image model.

One is made for every post, whatever Wikipedia, Commons or the satellite search turned up, and it
leads the post, with the map second. The picture is invented from a short description but looks
like a real photograph, so the reply under a post that carries one says so (REPLY_NOTE), and so
does its description. Neither can be switched off.
"""

import asyncio
import io
import os
import tempfile
from pathlib import Path

from google import genai
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field
from rich.console import Console

from pipeline import costs, llm

console = Console()

# "gemini-nano-banana-2.1" takes the same request at the same price
MODEL = "gemini-nano-banana-3"
ASPECT_RATIO = "16:9"
IMAGE_SIZE = "1K"
# US dollars per 1K picture (January 2027). Update when Google's prices or IMAGE_SIZE change.
IMAGE_USD = 0.0336
# One try may take this long, and a busy or failing service is tried twice
_REQUEST_TIMEOUT_MS = 80_000
_ATTEMPTS = 2
# The whole step gives up after this long, so a slow service can't hold up the post
_TIMEOUT_S = 200

# The line under the sources in the reply. The picture is made from words alone, with no photo
# behind it, so this must not call it an enhanced or edited photo.
REPLY_NOTE = "Aerial view imagined with AI, based on real facts about the place."

PROMPT = (
    "Photorealistic 3D aerial view of {place_and_country}, overlooking {key_geographic_features}."
    " Crisp natural daylight, realistic terrain and architecture, no text, no watermarks, no logos."
)


class AerialDetails(BaseModel):
    country: str = Field(description="The country or territory the place is in, as commonly named.")
    key_geographic_features: str = Field(
        description="Two to four physical features, as one lowercase phrase of at most 25 words"
        " that can follow the word 'overlooking'. No full stop."
    )


_SYSTEM = """\
You fill in an image prompt for an aerial view of a real settlement. From the research brief, \
give the country and the two to four physical features that most define how the place looks from \
the air: landforms, water, vegetation, ice, and how the settlement sits in them.

Use only what the brief says or plainly implies. Leave out history, people, numbers and anything \
that cannot be seen. Example: "a narrow gravel barrier island between the Chukchi Sea and a \
shallow lagoon, with rows of small houses"."""


def enabled() -> bool:
    """Whether posts lead with an AI-generated aerial picture (on unless AERIAL_IMAGES=false)."""
    # An unset repository variable arrives as an empty string, which also means "on"
    return (os.getenv("AERIAL_IMAGES") or "true").strip().lower() in {"1", "true", "yes"}


def _named(place: str, country: str) -> str:
    """"Qaanaaq, Greenland", or just the title when it already names the country."""
    place, country = place.strip(), country.strip()
    return place if place.lower().endswith(country.lower()) else f"{place}, {country}"


def build_prompt(place: str, country: str, key_geographic_features: str) -> str:
    """The image prompt for one place."""
    return PROMPT.format(
        place_and_country=_named(place, country),
        key_geographic_features=key_geographic_features.strip().rstrip("."),
    )


def generate_image(prompt: str) -> bytes:
    """Ask Gemini for one picture, as an image file's bytes. Raises when it returns none."""
    # The key is passed by hand because the SDK would otherwise prefer GOOGLE_API_KEY
    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(
            timeout=_REQUEST_TIMEOUT_MS,
            retry_options=types.HttpRetryOptions(attempts=_ATTEMPTS),
        ),
    )
    response = client.models.generate_content(
        model=MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_modalities=["IMAGE"],
            image_config=types.ImageConfig(aspect_ratio=ASPECT_RATIO, image_size=IMAGE_SIZE),
        ),
    )
    for part in response.parts or []:
        blob = part.inline_data
        if blob and blob.data and (blob.mime_type or "").startswith("image/"):
            return blob.data
    # A refusal comes back as an ordinary answer with a reason and no picture
    reason = response.candidates[0].finish_reason if response.candidates else None
    raise ValueError(
        f"Gemini returned no image (finish_reason={reason}, feedback={response.prompt_feedback})"
    )


def to_jpeg(data: bytes) -> bytes:
    """The picture as a JPEG, whatever format Gemini sent. Raises if it can't be read."""
    out = io.BytesIO()
    Image.open(io.BytesIO(data)).convert("RGB").save(out, format="JPEG", quality=92)
    return out.getvalue()


async def _generate(db_pool, candidate_id: int, place: str) -> dict:
    brief = await db_pool.fetchval(
        "SELECT raw_research FROM research WHERE candidate_id = $1"
        " ORDER BY researched_at DESC LIMIT 1",
        candidate_id,
    )
    details = await llm.parse(
        system=_SYSTEM,
        user=f"Place: {place}\n\n<research_brief>\n{brief}\n</research_brief>",
        output_format=AerialDetails,
        effort="low",
        model=llm.CHEAP_MODEL,
    )
    prompt = build_prompt(place, details.country, details.key_geographic_features)
    console.log(f"[aerial] {place}: {prompt}")
    data = await asyncio.to_thread(generate_image, prompt)
    costs.add(candidate_id, "aerial image", MODEL, IMAGE_USD)

    directory = Path(os.getenv("PREVIEW_DIR") or tempfile.gettempdir())
    directory.mkdir(parents=True, exist_ok=True)
    slug = "".join(c if c.isalnum() else "-" for c in place.lower()).strip("-")
    path = directory / f"{slug}-aerial.jpg"
    path.write_bytes(to_jpeg(data))
    features = details.key_geographic_features.strip().rstrip(".")
    return {
        "path": str(path),
        "alt_text": f"AI-generated aerial view of {_named(place, details.country)}, showing {features}."
        " It is not a real photograph.",
        # Kept with the post, like a photo's licence and page
        "credit": f"(AI-generated image: {MODEL})",
    }


async def aerial_for_candidate(db_pool, candidate_id: int, place: str) -> dict | None:
    """Generate and save an aerial picture of a place, or return None.

    Returns {"path", "alt_text", "credit"}.
    Never raises: a missing key, an API error or a refusal is logged and the post goes ahead.
    """
    if not enabled():
        return None
    if not os.getenv("GEMINI_API_KEY"):
        console.log("[aerial] GEMINI_API_KEY is not set, so no aerial picture is made")
        return None
    try:
        picture = await asyncio.wait_for(_generate(db_pool, candidate_id, place), _TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - whatever fails here must not cost the day its post
        console.log(f"[aerial] No picture for {place}: {exc!r}")
        return None
    console.log(f"[aerial] {place}: saved to {picture['path']}")
    return picture
