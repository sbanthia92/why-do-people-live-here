"""Publish content to X (Twitter) and record the post in the DB."""

import asyncio
import io
import os
import random
import tempfile
import urllib.parse
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import tweepy
from rich.console import Console
from rich.panel import Panel

from pipeline import costs
from pipeline.aerial import REPLY_NOTE
from pipeline.candidate_selector import _HEADERS
from pipeline.content_generator import _source_link_enabled, card_facts
from pipeline.facts_card import enabled as _facts_card_enabled
from pipeline.facts_card import facts_card_for_candidate
from pipeline.map_card import map_card_for_candidate
from pipeline.photos import enabled as _images_enabled
from pipeline.photos import photos_for_candidate
from pipeline.preview import write_preview
from pipeline.satellite import enabled as _satellite_enabled
from pipeline.satellite import satellite_for_candidate
from pipeline.xtext import tidy_numbers, weighted_length

console = Console()

# The most images X allows on one post
MAX_IMAGES = 4
# Images the first post aims for. Below this, the key-facts card is added as the fallback
# second image: in the December 2026 audit, posts with two or more images had a median of
# 36 views, posts with one 15, and posts with none 6.
TARGET_IMAGES = 2


class NoImageError(ValueError):
    """The first post would carry no image, so the place is not posted."""


class ImageUploadError(RuntimeError):
    """None of the first post's images reached X, so nothing was posted."""


def _image_required() -> bool:
    """Whether a post may only go out with at least one image (on unless REQUIRE_IMAGE=false).

    It also turns on the fallback that adds the key-facts card when a place has fewer than
    TARGET_IMAGES images.
    """
    return (os.getenv("REQUIRE_IMAGE") or "true").strip().lower() in {"1", "true", "yes"}

# How much of X's error response body goes into the log
MAX_ERROR_BODY = 500


def _describe_error(exc: Exception) -> str:
    """The exception, plus why X refused the request when X answered.

    For an HTTP error that is the status, X's error codes and messages, and the response
    body cut to MAX_ERROR_BODY characters. Only the response is read, never the request,
    so keys, tokens and headers can't reach the log.
    """
    if not isinstance(exc, tweepy.HTTPException):
        return repr(exc)
    response = exc.response
    status = getattr(response, "status_code", None) or getattr(response, "status", None)
    body = getattr(response, "text", None)
    body = " ".join(body.split())[:MAX_ERROR_BODY] if isinstance(body, str) else ""
    return (
        f"{exc!r} (status={status} api_codes={exc.api_codes}"
        f" api_messages={exc.api_messages} body={body!r})"
    )


def _map_cards_enabled() -> bool:
    """Whether the first post carries a locator map we draw ourselves (on unless MAP_CARDS=false)."""
    return os.getenv("MAP_CARDS", "true").strip().lower() in {"1", "true", "yes"}


# The poll (issue #102) goes on the reply posted a few minutes after the main post. X allows up
# to four options of at most 25 characters, and a poll can't share a post with images, so it
# can't go on the main post, which carries the map card and photos.
POLL_QUESTION = "Would you live here?"
POLL_OPTIONS = ("Yes, tomorrow", "Yes, for a year", "Only if paid", "Absolutely not")
# 24 hours: the votes are in by the time the next place posts
POLL_DURATION_MINUTES = 24 * 60


def _polls_enabled() -> bool:
    """Whether the reply carries the "Would you live here?" poll (on unless POLL=false)."""
    return (os.getenv("POLL") or "true").strip().lower() in {"1", "true", "yes"}


def _poll() -> dict | None:
    """The poll for the reply, or None when polls are switched off."""
    if not _polls_enabled():
        return None
    return {
        "question": POLL_QUESTION,
        "options": list(POLL_OPTIONS),
        "minutes": POLL_DURATION_MINUTES,
    }


# When a real post goes out: a random minute in this window, in POST_TIMEZONE. The daily run
# starts earlier (7:45am Pacific), researches and writes, then waits for it. Set POST_WINDOW
# to "off" to post as soon as the post is ready; a run that starts after the window posts at once.
DEFAULT_POST_WINDOW = "08:30-09:30"
DEFAULT_POST_TIMEZONE = "America/Los_Angeles"
# Minutes between the main post and its reply, picked at random in this range
DEFAULT_REPLY_DELAY_MINUTES = "5-10"


def _posting_window() -> tuple[time, time, ZoneInfo] | None:
    """(start, end, zone) from POST_WINDOW ("HH:MM-HH:MM") and POST_TIMEZONE, or None when off."""
    raw = (os.getenv("POST_WINDOW") or DEFAULT_POST_WINDOW).strip().lower()
    if raw in {"off", "none", "now", "false", "0"}:
        return None
    try:
        start, end = (time.fromisoformat(part.strip()) for part in raw.split("-"))
    except ValueError as exc:
        raise ValueError(f'POST_WINDOW must look like "08:30-09:30" or "off", not {raw!r}') from exc
    if end < start:
        raise ValueError(f"POST_WINDOW ends before it starts: {raw!r}")
    return start, end, ZoneInfo(os.getenv("POST_TIMEZONE") or DEFAULT_POST_TIMEZONE)


def seconds_until_posting(now: datetime | None = None) -> float:
    """How long to wait before posting: until a random moment in today's posting window.

    Inside the window, the moment is picked between now and its end; after it, or with the
    window off, there is no wait (a late run still posts the same day).
    """
    window = _posting_window()
    if window is None:
        return 0.0
    start, end, zone = window
    now = (now or datetime.now(zone)).astimezone(zone)
    opens = datetime.combine(now.date(), start, zone)
    closes = datetime.combine(now.date(), end, zone)
    if now >= closes:
        return 0.0
    earliest = max(now, opens)
    moment = earliest + timedelta(seconds=random.uniform(0, (closes - earliest).total_seconds()))
    return (moment - now).total_seconds()


def reply_delay_seconds() -> float:
    """A random wait between the main post and its reply, from REPLY_DELAY_MINUTES ("5-10")."""
    raw = (os.getenv("REPLY_DELAY_MINUTES") or DEFAULT_REPLY_DELAY_MINUTES).strip()
    low, _, high = raw.partition("-")
    low_m, high_m = float(low), float(high or low)
    return 60 * random.uniform(min(low_m, high_m), max(low_m, high_m))


async def _sleep(seconds: float) -> None:
    """asyncio.sleep, kept separate so tests can skip the wait."""
    await asyncio.sleep(seconds)


def _x_client() -> tweepy.Client:
    return tweepy.Client(
        consumer_key=os.environ["X_API_KEY"],
        consumer_secret=os.environ["X_API_SECRET"],
        access_token=os.environ["X_ACCESS_TOKEN"],
        access_token_secret=os.environ["X_ACCESS_SECRET"],
    )


def _x_media_api() -> tweepy.API:
    # Media upload is only available on the v1.1 API
    auth = tweepy.OAuth1UserHandler(
        os.environ["X_API_KEY"],
        os.environ["X_API_SECRET"],
        os.environ["X_ACCESS_TOKEN"],
        os.environ["X_ACCESS_SECRET"],
    )
    return tweepy.API(auth)


async def post_to_x(
    post_text: str,
    image_url: str | None,
    dry_run: bool = False,
    alt_text: str | None = None,
    extra_images: list[dict] | None = None,
    require_image: bool = False,
) -> str | None:
    """Publish the main post and return its ID.

    If dry_run=True, logs the content but does not call the X API. The image, if any, is
    attached first, followed by `extra_images` ({"path", "alt_text"} each; X allows four
    images on a post). An image that fails to upload is left off; with `require_image`,
    ImageUploadError is raised before anything is posted if none uploaded. If X refuses the
    post, the error propagates and nothing was published.
    """
    if dry_run:
        title = f"DRY RUN — main post ({weighted_length(post_text)} chars)"
        console.print(Panel(post_text, title=title + (" + image" if image_url else ""), title_align="left"))
        for image in [image_url, *(e["path"] for e in extra_images or [])]:
            if image:
                console.print(f"Image: {image}")
        return None

    images = [(image_url, alt_text)] if image_url else []
    images += [(e["path"], e["alt_text"]) for e in extra_images or []]
    # An image that fails to upload is left off; the post still goes out
    media_ids = [m for m in [await upload_image(src, alt) for src, alt in images[:MAX_IMAGES]] if m]
    if require_image and not media_ids:
        raise ImageUploadError(f"none of the {len(images)} images uploaded to X; nothing posted")
    if len(media_ids) < len(images[:MAX_IMAGES]):
        console.log(f"[publisher] {len(media_ids)} of {len(images[:MAX_IMAGES])} images uploaded")
    try:
        response = await asyncio.to_thread(
            _x_client().create_tweet, text=post_text, media_ids=media_ids or None
        )
    except tweepy.TweepyException as exc:
        console.log(f"[publisher] X refused the main post: {_describe_error(exc)}")
        raise
    return str(response.data["id"])


async def post_reply(
    text: str,
    reply_to: str,
    dry_run: bool = False,
    poll: dict | None = None,
    result: dict | None = None,
) -> str | None:
    """Reply to the main post, with the poll if given, and return the reply's ID.

    With a poll, the poll's question is added under the text, right above its options (an X
    poll has no question of its own). Never raises for an X error: the main post is already public, so a failed reply is
    logged and None returned. If X refuses the reply with its poll, it is sent once more
    without the poll. `result`, when given, is filled in with "poll" ("attached", "refused"
    or absent) and "poll_post_id".
    """
    result = result if result is not None else {}
    if dry_run:
        title = f"DRY RUN — reply ({weighted_length(text)} chars)"
        if poll:
            title += f" + poll ({' / '.join(poll['options'])}; {poll['minutes'] // 60} h)"
        console.print(Panel(text, title=title, title_align="left"))
        return None
    client = _x_client()
    try:
        try:
            response = await asyncio.to_thread(
                client.create_tweet,
                text=f"{text}\n\n{poll['question']}" if poll else text,
                in_reply_to_tweet_id=reply_to,
                **(
                    {"poll_options": poll["options"], "poll_duration_minutes": poll["minutes"]}
                    if poll
                    else {}
                ),
            )
        except tweepy.TweepyException as exc:
            if not poll:
                raise
            # The fact still goes out, without the question; the poll is reported, not dropped
            console.log(
                f"[publisher] X refused the poll on the reply: {_describe_error(exc)}."
                " Sending the reply without the poll."
            )
            result["poll"] = "refused"
            poll = None
            response = await asyncio.to_thread(
                client.create_tweet, text=text, in_reply_to_tweet_id=reply_to
            )
    except tweepy.TweepyException as exc:
        console.log(
            f"[publisher] X refused the reply: {_describe_error(exc)}. The main post is published."
        )
        return None
    reply_id = str(response.data["id"])
    if poll:
        result["poll"] = "attached"
        result["poll_post_id"] = reply_id
    return reply_id


async def upload_image(source: str, alt_text: str | None = None) -> str | None:
    """Upload an image to X, from a local file or a URL, and describe it for screen readers.

    Returns the X media_id string, or None on failure.
    """
    try:
        if source.startswith(("http://", "https://")):
            async with httpx.AsyncClient(timeout=30.0, headers=_HEADERS) as client:
                resp = await client.get(source, follow_redirects=True)
                resp.raise_for_status()
            data = resp.content
            # Path only: Wikimedia thumbnail URLs carry a query string after the extension
            filename = urllib.parse.urlparse(source).path.rsplit("/", 1)[-1] or "image.jpg"
        else:
            data = Path(source).read_bytes()
            filename = Path(source).name
        api = _x_media_api()
        media = await asyncio.to_thread(api.media_upload, filename=filename, file=io.BytesIO(data))
    except (httpx.HTTPError, OSError, tweepy.TweepyException) as exc:
        console.log(f"[publisher] Image upload failed, posting without it: {_describe_error(exc)}")
        return None

    if alt_text:
        try:
            await asyncio.to_thread(api.create_media_metadata, media.media_id, alt_text[:1000])
        except tweepy.TweepyException as exc:
            # The image is still usable without its description
            console.log(f"[publisher] Could not set image description: {_describe_error(exc)}")
    return str(media.media_id)


async def persist_post(db_pool, candidate_id: int, post_data: dict) -> None:
    """Write a row to the posts table and update the candidate's status.

    A real post sets status 'posted' and appends a row to variety_log. A dry run sets
    status 'approved' instead — content is ready but nothing went out — and leaves
    variety_log alone, so a later real run can still publish the candidate.
    """
    dry_run = post_data["dry_run"]
    await db_pool.execute(
        """
        INSERT INTO posts
            (candidate_id, post_text, thread_parts, image_url, image_credit, x_post_id, dry_run,
             sources, facts, poll_post_id, reply_text, reply_post_id, map_note)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
        """,
        candidate_id,
        post_data["post_text"],
        post_data["thread_parts"],
        post_data.get("image_url"),
        post_data.get("image_credit"),
        post_data.get("x_post_id"),
        dry_run,
        post_data.get("sources"),
        post_data.get("facts"),
        post_data.get("poll_post_id"),
        post_data.get("reply_text"),
        post_data.get("reply_post_id"),
        post_data.get("map_note"),
    )
    await db_pool.execute(
        "UPDATE candidates SET status = $2, updated_at = now() WHERE id = $1",
        candidate_id,
        "approved" if dry_run else "posted",
    )
    if not dry_run:
        await db_pool.execute(
            """
            INSERT INTO variety_log (region, story_category)
            SELECT COALESCE(region, 'Unknown'), story_category FROM candidates WHERE id = $1
            """,
            candidate_id,
        )


async def _record_reply(db_pool, candidate_id: int, x_post_id: str, outcome: dict) -> None:
    """Save the reply's ID, and the poll's, on the post already recorded."""
    await db_pool.execute(
        "UPDATE posts SET reply_post_id = $3, poll_post_id = $4"
        " WHERE candidate_id = $1 AND x_post_id = $2",
        candidate_id,
        x_post_id,
        outcome.get("reply_post_id"),
        outcome.get("poll_post_id"),
    )


async def run_publish(
    db_pool, candidate_id: int, content: dict, dry_run: bool = False, aerial: dict | None = None
) -> None:
    """Orchestrate the image, X posting, and DB persistence for a single candidate.

    `aerial` is the AI-generated picture from pipeline/aerial.py, when one was made.
    """
    # "6.0 km" reads as "6 km"; done here so a preview saved before this rule is tidied too
    content = {
        **content,
        "post_text": tidy_numbers(content["post_text"]),
        "reply_text": tidy_numbers(content["reply_text"]) if content.get("reply_text") else None,
    }
    candidate = await db_pool.fetchrow(
        "SELECT place_name, wikipedia_url, story_category, region FROM candidates WHERE id = $1",
        candidate_id,
    )
    name, url = candidate["place_name"], candidate["wikipedia_url"]

    # On the first post: the map card we draw, the AI-generated aerial picture, a satellite
    # picture when the place has a striking one (it leads, before the map, when there is no aerial picture), photos of
    # the place when there are any free of conditions, and the key-facts card when it is switched on or as the fallback second image
    card = facts = satellite = None
    photos: list[dict] = []
    map_error: Exception | None = None
    required = _image_required()
    context = " · ".join(
        filter(None, [(candidate["story_category"] or "").replace("_", " "), candidate["region"]])
    )
    directory = Path(os.getenv("PREVIEW_DIR") or tempfile.gettempdir())
    if _map_cards_enabled():
        try:
            card = await map_card_for_candidate(
                name, url, context, directory, note=content.get("map_note") or ""
            )
        except httpx.HTTPError as exc:
            map_error = exc
            console.log(f"[publisher] Could not reach Wikipedia for {name}'s map: {exc!r}")
    if _satellite_enabled():
        satellite = await satellite_for_candidate(
            name, url, candidate["region"] or "", content["post_text"], directory
        )
    if _images_enabled():
        photos = await photos_for_candidate(name, url, directory)
    lead = [i for i in ((card, aerial, satellite) if aerial else (satellite, card)) if i]
    found = lead + photos
    fallback = required and not _facts_card_enabled() and len(found) < TARGET_IMAGES
    if fallback and not content.get("facts"):
        # Saved with the post, so a previewed post is published with the same card
        content = {**content, "facts": await _fallback_facts(db_pool, candidate_id, name)}
    if _facts_card_enabled() or fallback:
        facts = facts_card_for_candidate(name, context, content.get("facts"), directory)
    # X shows at most four images: the pictures and the cards first, photos in what
    # room is left
    images = lead + ([facts] if facts else []) + photos
    if required and not images:
        if map_error:
            # Temporary: the place stays in the queue and the run stops, as for an X error
            raise map_error
        raise NoImageError(f"no image for the first post of {name} (no aerial or satellite picture, map, photo or facts card)")
    image_source = images[0]["path"] if images else None
    alt_text = images[0]["alt_text"] if images else None
    extra = images[1:MAX_IMAGES]
    credited = [i for i in (satellite, *photos) if i and i in images[:MAX_IMAGES]]
    credits = [f"({p['license']}) {p['page_url']}" for p in credited]
    if aerial:
        credits.insert(0, aerial["credit"])
    kinds = [_kind(i, card, facts, satellite, aerial) for i in images[:MAX_IMAGES]]
    console.log(f"[publisher] {name}: {len(kinds)} images ({', '.join(kinds) or 'none'})")

    poll = _poll()
    reply = content.get("reply_text")
    if reply and aerial:
        reply = f"{reply}\n{REPLY_NOTE}"
    if not dry_run and (wait := seconds_until_posting()) > 0:
        at = datetime.now().astimezone() + timedelta(seconds=wait)
        console.log(f"[publisher] {name}: waiting {wait / 60:.0f} min, until {at:%H:%M %Z}, to post")
        await _sleep(wait)

    x_post_id = await post_to_x(
        content["post_text"],
        image_source,
        dry_run=dry_run,
        alt_text=alt_text,
        extra_images=extra,
        require_image=required,
    )
    record = {
        "post_text": content["post_text"],
        "thread_parts": content.get("thread_parts"),
        # A preview is saved without the note on the AI picture: publishing it makes a new
        # picture, or none, and adds the note then
        "reply_text": content.get("reply_text") if dry_run else reply,
        # Kept so that a previewed post is published with the same sources
        "sources": content.get("sources"),
        # Kept so that a previewed post is published with the same facts card
        "facts": content.get("facts"),
        # ...and the same label on its map card
        "map_note": content.get("map_note"),
        "image_url": Path(image_source).name if image_source else None,
        # Which model made the aerial picture, and which Commons files and satellite scene were
        # used, with the licence they had then
        "image_credit": " ".join(credits) or None,
        "x_post_id": x_post_id,
        "dry_run": dry_run,
    }
    # Recorded before the wait for the reply: if the run dies during it, the main post is
    # already marked posted and is never published twice
    await persist_post(db_pool, candidate_id, record)

    outcome: dict = {}
    if reply and (dry_run or x_post_id):
        if not dry_run:
            delay = reply_delay_seconds()
            console.log(f"[publisher] {name}: replying in {delay / 60:.1f} min")
            await _sleep(delay)
        outcome["reply_post_id"] = await post_reply(
            reply, x_post_id or "", dry_run=dry_run, poll=poll, result=outcome
        )
        if x_post_id:
            await _record_reply(db_pool, candidate_id, x_post_id, outcome)
    if outcome.get("poll") == "refused":
        console.log(f"[publisher] {name}: replied without the poll (X refused it)")
    if x_post_id:
        posts = 1 + bool(outcome.get("reply_post_id"))
        link = costs.X_LINK_POST_USD if _source_link_enabled() else costs.X_POST_USD
        costs.add(candidate_id, "x posting", "x-api", link + (posts - 1) * costs.X_POST_USD, requests=posts)

    # Leave a Markdown copy of what was previewed or posted (the daily workflow turns
    # these into notifications).
    if preview_dir := os.getenv("PREVIEW_DIR"):
        file = await write_preview(
            db_pool,
            candidate_id,
            [content["post_text"], *([reply] if reply else [])],
            preview_dir,
            x_post_id=x_post_id,
            reply_post_id=outcome.get("reply_post_id"),
            images=kinds,
            poll=poll if reply else None,
            poll_outcome=outcome,
            image_note=" ".join(
                filter(
                    None,
                    [
                        alt_text,
                        *(e["alt_text"] for e in extra),
                        *(f"({p['license']}: {p['page_url']})" for p in credited),
                    ],
                )
            )
            or None,
        )
        console.log(f"[publisher] {'Preview' if dry_run else 'Record'} written to {file}")


def _kind(
    image: dict,
    card: dict | None,
    facts: dict | None,
    satellite: dict | None = None,
    aerial: dict | None = None,
) -> str:
    """What an image on the first post is, for the run log and the post's issue."""
    if image is aerial:
        return "AI aerial picture"
    if image is satellite:
        return "satellite picture"
    if image is card:
        return "map card"
    if image is facts:
        return "facts card"
    return "photo"


async def _fallback_facts(db_pool, candidate_id: int, place_name: str) -> list[dict] | None:
    """Pick the key-facts card's figures for a place with too few images: two Opus calls."""
    raw_research = await db_pool.fetchval(
        "SELECT raw_research FROM research WHERE candidate_id = $1"
        " ORDER BY researched_at DESC LIMIT 1",
        candidate_id,
    )
    if not raw_research:
        return None
    console.log(f"[publisher] {place_name}: too few images, picking figures for a facts card")
    return await card_facts(place_name, raw_research, force=True)
