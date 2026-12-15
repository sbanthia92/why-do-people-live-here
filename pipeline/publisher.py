"""Publish content to X (Twitter) and record the post in the DB."""

import asyncio
import io
import os
import tempfile
import urllib.parse
from pathlib import Path

import httpx
import tweepy
from rich.console import Console
from rich.panel import Panel

from pipeline import costs
from pipeline.attribution import MAX_OUTLETS
from pipeline.candidate_selector import _HEADERS
from pipeline.content_generator import card_facts
from pipeline.facts_card import enabled as _facts_card_enabled
from pipeline.facts_card import facts_card_for_candidate
from pipeline.map_card import map_card_for_candidate
from pipeline.photos import enabled as _images_enabled
from pipeline.photos import photos_for_candidate
from pipeline.preview import write_preview
from pipeline.xtext import MAX_POST_LENGTH, weighted_length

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


def _source_link_enabled() -> bool:
    """Whether the closing reply links to the Wikipedia article (SOURCE_LINK=true).

    Off by default: X charges many times more for a post containing a link than for
    a plain one, so the source is named in text instead.
    """
    return os.getenv("SOURCE_LINK", "false").strip().lower() in {"1", "true", "yes"}


def _map_cards_enabled() -> bool:
    """Whether the first post carries a locator map we draw ourselves (on unless MAP_CARDS=false)."""
    return os.getenv("MAP_CARDS", "true").strip().lower() in {"1", "true", "yes"}


# The poll on the closing reply (issue #102). X allows up to four options of at most 25
# characters, and a poll can't share a post with images, so it never goes on the first post.
POLL_QUESTION = "Would you live here?"
POLL_OPTIONS = ("Yes, tomorrow", "Yes, for a year", "Only if paid", "Absolutely not")
# 24 hours: the votes are in by the time the next place posts
POLL_DURATION_MINUTES = 24 * 60


def _polls_enabled() -> bool:
    """Whether the closing reply carries the "Would you live here?" poll (on unless POLL=false)."""
    return (os.getenv("POLL") or "true").strip().lower() in {"1", "true", "yes"}


def _poll() -> dict | None:
    """The poll for the closing reply, or None when polls are switched off."""
    if not _polls_enabled():
        return None
    return {
        "question": POLL_QUESTION,
        "options": list(POLL_OPTIONS),
        "minutes": POLL_DURATION_MINUTES,
    }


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
    thread_parts: list[str] | None,
    image_url: str | None,
    dry_run: bool = False,
    alt_text: str | None = None,
    extra_images: list[dict] | None = None,
    require_image: bool = False,
    poll: dict | None = None,
    result: dict | None = None,
) -> str | None:
    """Post to X and return the post ID.

    If dry_run=True, logs the content but does not call the X API.
    Handles single post and thread (reply-chaining) cases. The image, if any, is
    attached to the first post, followed by `extra_images` ({"path", "alt_text"} each;
    X allows four images on a post). An image that fails to upload is left off; with
    `require_image`, ImageUploadError is raised before anything is posted if none uploaded.

    If the first post fails, the error propagates and nothing was published. If a
    later reply fails, the thread is left as far as it got and the first post's ID is
    still returned: the hook is already public, and retrying the whole thread on the
    next run would post it twice.

    `poll` ({"question", "options", "minutes"}, from `_poll`) goes on the last post, which must
    then be a reply: a poll can't share a post with images. X's documentation doesn't say
    whether a reply may carry a poll, so if X refuses the last post with its poll, it is sent
    once more without the poll and without the question line. `result`, when given, is filled
    in with "poll" ("attached", "refused" or absent) and "poll_post_id".
    """
    parts = [post_text, *(thread_parts or [])]
    if poll and len(parts) < 2:
        raise ValueError("a poll can only go on a reply, not on the first post")
    result = result if result is not None else {}
    if dry_run:
        for i, part in enumerate(parts, start=1):
            title = f"DRY RUN — post {i}/{len(parts)} ({weighted_length(part)} chars)"
            if i == 1 and image_url:
                title += " + image"
            if poll and i == len(parts):
                title += f" + poll ({' / '.join(poll['options'])}; {poll['minutes'] // 60} h)"
            console.print(Panel(part, title=title, title_align="left"))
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
    client = _x_client()
    first_id: str | None = None
    reply_to: str | None = None
    for i, part in enumerate(parts):
        with_poll = poll if i == len(parts) - 1 else None
        try:
            try:
                response = await asyncio.to_thread(
                    client.create_tweet,
                    text=part,
                    media_ids=media_ids if i == 0 and media_ids else None,
                    in_reply_to_tweet_id=reply_to,
                    **(
                        {
                            "poll_options": with_poll["options"],
                            "poll_duration_minutes": with_poll["minutes"],
                        }
                        if with_poll
                        else {}
                    ),
                )
            except tweepy.TweepyException as exc:
                if not with_poll:
                    raise
                # The thread still ends with its sources; the poll is reported, not dropped quietly
                console.log(
                    f"[publisher] X refused the poll on post {i + 1}: {_describe_error(exc)}."
                    " Sending that post without the poll."
                )
                result["poll"] = "refused"
                with_poll = None
                response = await asyncio.to_thread(
                    client.create_tweet,
                    text=_without_question(part, poll["question"]),
                    in_reply_to_tweet_id=reply_to,
                )
        except tweepy.TweepyException as exc:
            if first_id is None:
                console.log(f"[publisher] X refused post 1 of {len(parts)}: {_describe_error(exc)}")
                raise
            console.log(
                f"[publisher] Thread stopped at post {i + 1} of {len(parts)}: {_describe_error(exc)}."
                f" The first {i} are published."
            )
            break
        reply_to = str(response.data["id"])
        first_id = first_id or reply_to
        if with_poll:
            result["poll"] = "attached"
            result["poll_post_id"] = reply_to
    return first_id


def _without_question(text: str, question: str) -> str:
    """The closing reply without its poll question, for when X refuses the poll."""
    return text.removesuffix(question).rstrip()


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
             sources, facts, poll_post_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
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


# Closes every thread. It rides on the source reply instead of being a post of its own.
FOLLOW_LINE = "A new remote, harsh or strange place every day. Follow for more."


def _footer(
    wikipedia_url: str,
    photo: dict | None,
    sources: list[str] | None = None,
    question: str | None = None,
) -> str:
    """Closing reply: where the facts (and any photo) came from, and an invitation to follow.

    `question` is the poll's question, put last so it sits right above the poll's options.

    `sources` are the other outlets the post's facts came from. They are named after the
    Wikipedia article so a reader checks the right place; as many as fit in one post are kept.
    Photos are CC0 or public domain, so no credit is owed; the line is a courtesy and
    carries no links (a link would put the reply on X's link rate).
    """
    if _source_link_enabled():
        article = wikipedia_url
    else:
        title = urllib.parse.unquote(wikipedia_url.rstrip("/").split("/wiki/")[-1])
        article = f"Wikipedia, “{title.replace('_', ' ')}”"
    tail = []
    if photo:
        parts = [photo.get("credit"), photo["license"], "via Wikimedia Commons"]
        tail.append("Photo: " + ", ".join(filter(None, parts)))
    tail += ["", FOLLOW_LINE]
    if question:
        tail += ["", question]

    names = list(sources or [])[:MAX_OUTLETS]
    while True:
        first = f"Sources: {'; '.join([article, *names])}" if names else f"Source: {article}"
        footer = "\n".join([first, *tail])
        if not names or weighted_length(footer) <= MAX_POST_LENGTH:
            return footer
        names.pop()


async def run_publish(db_pool, candidate_id: int, content: dict, dry_run: bool = False) -> None:
    """Orchestrate the image, X posting, and DB persistence for a single candidate."""
    candidate = await db_pool.fetchrow(
        "SELECT place_name, wikipedia_url, story_category, region FROM candidates WHERE id = $1",
        candidate_id,
    )
    name, url = candidate["place_name"], candidate["wikipedia_url"]

    # On the first post: the map card we draw, then photos of the place when there are any
    # free of conditions, and the key-facts card when it is switched on or as the fallback
    # second image
    card = facts = None
    photos: list[dict] = []
    map_error: Exception | None = None
    required = _image_required()
    context = " · ".join(
        filter(None, [(candidate["story_category"] or "").replace("_", " "), candidate["region"]])
    )
    directory = Path(os.getenv("PREVIEW_DIR") or tempfile.gettempdir())
    if _map_cards_enabled():
        try:
            card = await map_card_for_candidate(name, url, context, directory)
        except httpx.HTTPError as exc:
            map_error = exc
            console.log(f"[publisher] Could not reach Wikipedia for {name}'s map: {exc!r}")
    if _images_enabled():
        photos = await photos_for_candidate(name, url, directory)
    found = [i for i in (card, *photos) if i]
    fallback = required and not _facts_card_enabled() and len(found) < TARGET_IMAGES
    if fallback and not content.get("facts"):
        # Saved with the post, so a previewed post is published with the same card
        content = {**content, "facts": await _fallback_facts(db_pool, candidate_id, name)}
    if _facts_card_enabled() or fallback:
        facts = facts_card_for_candidate(name, context, content.get("facts"), directory)
    # X shows at most four images: the cards first, photos in what room is left
    images = [i for i in (card, facts) if i] + photos
    if required and not images:
        if map_error:
            # Temporary: the place stays in the queue and the run stops, as for an X error
            raise map_error
        raise NoImageError(f"no image for the first post of {name} (no map, photo or facts card)")
    image_source = images[0]["path"] if images else None
    alt_text = images[0]["alt_text"] if images else None
    extra = images[1:MAX_IMAGES]
    photos = [p for p in photos if p in images[:MAX_IMAGES]]
    kinds = [_kind(i, card, facts) for i in images[:MAX_IMAGES]]
    console.log(f"[publisher] {name}: {len(kinds)} images ({', '.join(kinds) or 'none'})")

    poll = _poll()
    replies = [
        *(content["thread_parts"] or []),
        _footer(url, None, content.get("sources"), poll["question"] if poll else None),
    ]

    outcome: dict = {}
    x_post_id = await post_to_x(
        content["post_text"],
        replies,
        image_source,
        dry_run=dry_run,
        alt_text=alt_text,
        extra_images=extra,
        require_image=required,
        poll=poll,
        result=outcome,
    )
    if outcome.get("poll") == "refused":
        console.log(f"[publisher] {name}: posted without the poll (X refused it)")
    if x_post_id:
        # The closing reply is the only post that can carry a link. If a thread stopped
        # early some of these were never sent, so this can slightly overstate.
        posts = 1 + len(replies)
        link = costs.X_LINK_POST_USD if _source_link_enabled() else costs.X_POST_USD
        costs.add(
            candidate_id, "x posting", "x-api", (posts - 1) * costs.X_POST_USD + link, requests=posts
        )
    # Leave a Markdown copy of what was previewed or posted (the daily workflow turns
    # these into notifications).
    if preview_dir := os.getenv("PREVIEW_DIR"):
        file = await write_preview(
            db_pool,
            candidate_id,
            [content["post_text"], *replies],
            preview_dir,
            x_post_id=x_post_id,
            images=kinds,
            poll=poll,
            poll_outcome=outcome,
            image_note=" ".join(
                filter(
                    None,
                    [
                        alt_text,
                        *(e["alt_text"] for e in extra),
                        *(f"({p['license']}: {p['page_url']})" for p in photos),
                    ],
                )
            )
            or None,
        )
        console.log(f"[publisher] {'Preview' if dry_run else 'Record'} written to {file}")

    await persist_post(
        db_pool,
        candidate_id,
        {
            "post_text": content["post_text"],
            "thread_parts": content["thread_parts"],
            # Kept so that a previewed post is published with the same closing reply
            "sources": content.get("sources"),
            # Kept so that a previewed post is published with the same facts card
            "facts": content.get("facts"),
            "image_url": Path(image_source).name if image_source else None,
            # The Commons pages record which files were used and the licence they had then
            "image_credit": " ".join(f"({p['license']}) {p['page_url']}" for p in photos) or None,
            "x_post_id": x_post_id,
            # The closing reply that carries the poll, for reading its votes later
            "poll_post_id": outcome.get("poll_post_id"),
            "dry_run": dry_run,
        },
    )


def _kind(image: dict, card: dict | None, facts: dict | None) -> str:
    """What an image on the first post is, for the run log and the post's issue."""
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
