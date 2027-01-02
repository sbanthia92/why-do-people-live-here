"""Tests for pipeline.publisher and pipeline.image_sourcer."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pipeline.image_sourcer import search_wikimedia

_URL = "https://en.wikipedia.org/wiki/Testville"


def _response(data: dict) -> MagicMock:
    resp = MagicMock()
    resp.json.return_value = data
    return resp


_LICENSES = {  # Commons machine code -> (short name, AttributionRequired), as Commons reports them
    "cc0": ("CC0", "false"),
    "pd": ("Public domain", "false"),
    "cc-by-sa-4.0": ("CC BY-SA 4.0", "true"),
    "cc-by-2.0": ("CC BY 2.0", "true"),
}


def _imageinfo(
    license_code: str = "pd",
    *,
    mime: str = "image/jpeg",
    repository: str = "shared",
    artist: str = '<a href="//commons.wikimedia.org/wiki/User:Jo">Jo Bloggs</a>',
    **meta_overrides,
) -> dict:
    short_name, attribution = _LICENSES.get(license_code, (license_code, "true"))
    meta = {
        "License": {"value": license_code},
        "LicenseShortName": {"value": short_name},
        "AttributionRequired": {"value": attribution},
        "Restrictions": {"value": ""},
        "Artist": {"value": artist},
        **{k: {"value": v} for k, v in meta_overrides.items()},
    }
    info = {
        "url": "https://upload.wikimedia.org/full.jpg",
        "thumburl": "https://upload.wikimedia.org/thumb.jpg",
        "descriptionurl": "https://commons.wikimedia.org/wiki/File:Testville.jpg",
        "mime": mime,
        "extmetadata": meta,
    }
    return {"query": {"pages": [{"imagerepository": repository, "imageinfo": [info]}]}}


async def _search(imageinfo: dict) -> dict | None:
    pageimage = {"query": {"pages": [{"pageimage": "Testville.jpg"}]}}
    get = AsyncMock(side_effect=[_response(pageimage), _response(imageinfo)])
    with patch("pipeline.image_sourcer._get", new=get):
        return await search_wikimedia("Testville", _URL)


async def test_search_wikimedia_returns_photo_details():
    image = await _search(_imageinfo("pd"))

    assert image == {
        "url": "https://upload.wikimedia.org/thumb.jpg",
        "credit": "Jo Bloggs",  # HTML stripped
        "license": "public domain",
        "page_url": "https://commons.wikimedia.org/wiki/File:Testville.jpg",
    }


@pytest.mark.parametrize(("license_code", "label"), [("cc0", "CC0"), ("pd", "public domain")])
async def test_search_wikimedia_accepts_only_condition_free_licenses(license_code, label):
    assert (await _search(_imageinfo(license_code)))["license"] == label


@pytest.mark.parametrize("artist", ["", "x" * 101])
async def test_missing_or_rambling_author_gives_no_credit_name(artist):
    assert (await _search(_imageinfo("cc0", artist=artist)))["credit"] is None


@pytest.mark.parametrize(
    "imageinfo",
    [
        # Attribution licences: the X licence grant and attribution slips are the risk
        _imageinfo("cc-by-sa-4.0"),
        _imageinfo("cc-by-2.0"),
        _imageinfo("gfdl"),
        _imageinfo(""),
        # A free licence code that still asks for attribution
        _imageinfo("pd", AttributionRequired="true"),
        _imageinfo("pd", AttributionRequired=""),
        # Rights beyond copyright that Commons flags
        _imageinfo("pd", Restrictions="personality"),
        _imageinfo("cc0", Restrictions="trademarked"),
        # Local Wikipedia uploads can be public domain in the US only, or non-free
        _imageinfo("pd", repository="local"),
        _imageinfo("pd", NonFree="true"),
        _imageinfo("pd", mime="image/svg+xml"),  # flags and locator maps
    ],
)
async def test_search_wikimedia_rejects_files_with_any_condition(imageinfo):
    assert await _search(imageinfo) is None


_CANDIDATE = {
    "place_name": "Testville",
    "wikipedia_url": _URL,
    "story_category": "ghost_town",
    "region": "Asia",
}
_CARD = {"path": "/tmp/testville.png", "alt_text": "Map showing Testville."}


_FACTS = [{"figure": str(n), "caption": f"things {n}"} for n in (12, 34, 56)]


async def _publish(
    monkeypatch, *, env: dict, card, photos=(), facts=None, saved_facts=None, tmp_path=None,
    satellite=None, aerial=None,
) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    """Run run_publish in a dry run with the given settings; returns the mocks it used.

    `facts` is what the fallback facts step finds (`_publish.fallback` is its mock),
    `saved_facts` what a preview stored with the content, and `_publish.pool` the database.
    A `card` that is an exception is raised by the map card step.
    """
    from pipeline.publisher import run_publish

    for key in ("MAP_CARDS", "POST_IMAGES", "SATELLITE_IMAGES", "PREVIEW_DIR", "SOURCE_LINK", "FACTS_CARD", "REQUIRE_IMAGE", "POLL", "POST_WINDOW"):
        monkeypatch.delenv(key, raising=False)
    if tmp_path is not None:
        monkeypatch.setattr("pipeline.publisher.tempfile.gettempdir", lambda: str(tmp_path))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    pool = AsyncMock()
    pool.fetchrow.return_value = _CANDIDATE
    draw = AsyncMock(side_effect=card) if isinstance(card, Exception) else AsyncMock(return_value=card)
    lookup, post = AsyncMock(return_value=list(photos)), AsyncMock(return_value=None)
    fallback = AsyncMock(return_value=facts)
    reply = AsyncMock(return_value=None)
    _publish.fallback, _publish.pool, _publish.reply = fallback, pool, reply
    _publish.satellite = AsyncMock(return_value=satellite)
    content = {"post_text": "Hook.", "thread_parts": None, "reply_text": "Extra fact.", "facts": saved_facts}

    with (
        patch("pipeline.publisher.map_card_for_candidate", new=draw),
        patch("pipeline.publisher.photos_for_candidate", new=lookup),
        patch("pipeline.publisher.satellite_for_candidate", new=_publish.satellite),
        patch("pipeline.publisher.post_to_x", new=post),
        patch("pipeline.publisher.post_reply", new=reply),
        patch("pipeline.publisher._fallback_facts", new=fallback),
    ):
        await run_publish(pool, 1, content, dry_run=True, aerial=aerial)
    return draw, lookup, post


async def test_the_map_leads_then_the_aerial_picture_then_everything_else(monkeypatch):
    aerial = {"path": "/tmp/testville-aerial.jpg", "alt_text": "AI view", "credit": "(AI)"}
    satellite = {"path": "/tmp/testville-satellite.jpg", "alt_text": "Sat", "license": "C",
                 "page_url": "https://s"}  # fmt: skip
    _, _, post = await _publish(
        monkeypatch, env={}, card=_CARD, photos=_PHOTOS, satellite=satellite, aerial=aerial
    )

    assert post.await_args.args[1] == "/tmp/testville.png"
    assert post.await_args.kwargs["extra_images"][0]["alt_text"] == "AI view"
    assert [e["path"] for e in post.await_args.kwargs["extra_images"]] == [
        "/tmp/testville-aerial.jpg", "/tmp/testville-satellite.jpg", "/tmp/testville-photo-1.jpg"
    ]  # fmt: skip
    insert = next(c for c in _publish.pool.execute.await_args_list if "INSERT INTO posts" in c.args[0])
    assert insert.args[5] == "(AI) (C) https://s (CC0) https://commons.example/File:1.jpg"
    # The reply says the picture is AI-made; the saved preview doesn't, or it would be said twice
    assert _publish.reply.await_args.args[0] == (
        "Extra fact.\nAerial view imagined with AI, based on real facts about the place."
    )
    assert insert.args[11] == "Extra fact."  # $11: reply_text
    _publish.fallback.assert_not_awaited()


async def test_map_card_goes_on_the_first_post_by_default(monkeypatch):
    draw, lookup, post = await _publish(monkeypatch, env={}, card=_CARD)

    assert draw.await_args.args[:3] == ("Testville", _URL, "ghost town · Asia")
    lookup.assert_awaited_once()  # photos are looked for, and this place has none
    _publish.fallback.assert_awaited_once()  # one image: the facts card is tried, and fails
    assert post.await_args.args[1] == "/tmp/testville.png"
    assert post.await_args.kwargs["extra_images"] == []
    assert post.await_args.kwargs["alt_text"] == "Map showing Testville."
    assert post.await_args.kwargs["require_image"] is True


async def test_a_post_with_no_image_is_not_published(monkeypatch):
    """Posts with no image had a median of 6 views in the audit: the place is skipped."""
    from pipeline.publisher import NoImageError

    # Coordinates missing, no usable photo and too few checked facts
    with pytest.raises(NoImageError):
        await _publish(monkeypatch, env={}, card=None)
    _publish.fallback.assert_awaited_once()

    # Everything switched off, but the rule still holds
    off = {"MAP_CARDS": "false", "POST_IMAGES": "false", "SATELLITE_IMAGES": "false"}
    with pytest.raises(NoImageError):
        await _publish(monkeypatch, env=off, card=_CARD, photos=_PHOTOS)


async def test_the_image_rule_can_be_switched_off(monkeypatch):
    off = {"MAP_CARDS": "false", "POST_IMAGES": "false", "SATELLITE_IMAGES": "false", "REQUIRE_IMAGE": "false"}
    draw, lookup, post = await _publish(monkeypatch, env=off, card=_CARD, photos=_PHOTOS)
    draw.assert_not_awaited()
    lookup.assert_not_awaited()
    _publish.fallback.assert_not_awaited()  # no fallback card either
    assert post.await_args.args[1] is None
    assert post.await_args.kwargs["require_image"] is False


async def test_wikipedia_unreachable_for_the_map(monkeypatch):
    """Temporary, so it is raised (the place stays queued) unless a photo can carry the post."""
    import httpx

    down = httpx.ConnectError("down")
    with pytest.raises(httpx.ConnectError):
        await _publish(monkeypatch, env={}, card=down)

    _, _, post = await _publish(monkeypatch, env={}, card=down, photos=_PHOTOS)
    assert post.await_args.args[1] == "/tmp/testville-photo-1.jpg"


async def test_with_no_photo_the_facts_card_is_the_second_image(monkeypatch, tmp_path):
    _, _, post = await _publish(monkeypatch, env={}, card=_CARD, facts=_FACTS, tmp_path=tmp_path)

    assert post.await_args.args[1] == "/tmp/testville.png"  # the map stays first
    [facts] = post.await_args.kwargs["extra_images"]
    assert facts["path"].endswith("testville-facts.png")
    assert facts["alt_text"].startswith("Key facts about Testville: 12 things 12")
    # Saved with the post, so publishing a preview draws the same card
    insert = next(c for c in _publish.pool.execute.await_args_list if "INSERT INTO posts" in c.args[0])
    assert insert.args[9] == _FACTS  # $9: facts


async def test_the_fallback_reuses_saved_facts_and_is_not_needed_with_a_photo(monkeypatch, tmp_path):
    _, _, post = await _publish(monkeypatch, env={}, card=_CARD, saved_facts=_FACTS, tmp_path=tmp_path)
    _publish.fallback.assert_not_awaited()  # a preview already picked them
    assert len(post.await_args.kwargs["extra_images"]) == 1

    _, _, post = await _publish(monkeypatch, env={}, card=_CARD, photos=_PHOTOS[:1], tmp_path=tmp_path)
    _publish.fallback.assert_not_awaited()  # map and photo: two images already
    assert [e["path"] for e in post.await_args.kwargs["extra_images"]] == ["/tmp/testville-photo-1.jpg"]


_PHOTOS = [
    {"path": f"/tmp/testville-photo-{i}.jpg", "alt_text": f"Photo {i}", "license": "CC0",
     "page_url": f"https://commons.example/File:{i}.jpg"}
    for i in (1, 2)
]  # fmt: skip


async def test_photos_are_added_after_the_map_and_never_replace_it(monkeypatch):
    _, _, post = await _publish(monkeypatch, env={}, card=_CARD, photos=_PHOTOS)

    assert post.await_args.args[1] == "/tmp/testville.png"
    assert [e["path"] for e in post.await_args.kwargs["extra_images"]] == [
        "/tmp/testville-photo-1.jpg",
        "/tmp/testville-photo-2.jpg",
    ]
    # The post carries no photo credit: none is required for CC0 or public domain
    assert "Photo:" not in post.await_args.args[0]


async def test_without_a_map_the_first_photo_is_the_posts_image(monkeypatch):
    _, _, post = await _publish(monkeypatch, env={}, card=None, photos=_PHOTOS)

    assert post.await_args.args[1] == "/tmp/testville-photo-1.jpg"
    assert post.await_args.kwargs["alt_text"] == "Photo 1"
    assert [e["path"] for e in post.await_args.kwargs["extra_images"]] == ["/tmp/testville-photo-2.jpg"]


async def test_photos_can_be_switched_off(monkeypatch):
    _, lookup, post = await _publish(
        monkeypatch, env={"POST_IMAGES": "false"}, card=_CARD, photos=_PHOTOS
    )

    lookup.assert_not_awaited()
    assert post.await_args.kwargs["extra_images"] == []


_SATELLITE = {
    "path": "/tmp/testville-satellite.jpg", "alt_text": "Satellite picture of Testville.",
    "license": "Contains modified Copernicus Sentinel data 2025",
    "page_url": "https://store.example/scene.json",
}  # fmt: skip


async def test_a_satellite_picture_goes_first_and_the_map_second(monkeypatch):
    _, _, post = await _publish(
        monkeypatch, env={}, card=_CARD, photos=_PHOTOS * 2, satellite=_SATELLITE
    )

    assert _publish.satellite.await_args.args[:4] == ("Testville", _URL, "Asia", "Hook.")
    assert post.await_args.args[1] == "/tmp/testville-satellite.jpg"
    assert post.await_args.kwargs["alt_text"] == "Satellite picture of Testville."
    extra = [e["path"] for e in post.await_args.kwargs["extra_images"]]
    assert extra == ["/tmp/testville.png", "/tmp/testville-photo-1.jpg", "/tmp/testville-photo-2.jpg"]
    insert = next(c for c in _publish.pool.execute.await_args_list if "INSERT INTO posts" in c.args[0])
    assert insert.args[5].startswith(  # $5: image_credit
        "(Contains modified Copernicus Sentinel data 2025) https://store.example/scene.json (CC0)"
    )


async def test_satellite_and_map_are_two_images_so_no_facts_card_is_needed(monkeypatch):
    await _publish(monkeypatch, env={}, card=_CARD, satellite=_SATELLITE)
    _publish.fallback.assert_not_awaited()


async def test_satellite_pictures_can_be_switched_off(monkeypatch):
    off = {"SATELLITE_IMAGES": "false"}
    _, _, post = await _publish(monkeypatch, env=off, card=_CARD, satellite=_SATELLITE)
    _publish.satellite.assert_not_awaited()
    assert post.await_args.args[1] == "/tmp/testville.png"


async def test_failure_on_first_post_raises():
    """Nothing was published, so the run should fail and the candidate stay ready."""
    import tweepy

    from pipeline.publisher import post_to_x

    client = MagicMock()
    client.create_tweet.side_effect = tweepy.TweepyException("unauthorized")
    with (
        patch("pipeline.publisher._x_client", return_value=client),
        pytest.raises(tweepy.TweepyException),
    ):
        await post_to_x("Hook.", None)


async def test_both_cards_are_attached_to_the_main_post(monkeypatch):
    from pipeline.publisher import post_to_x

    for key in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.setenv(key, "x")
    uploads = AsyncMock(side_effect=["map-id", "facts-id"])
    client = MagicMock()
    client.create_tweet.side_effect = [MagicMock(data={"id": "1"}), MagicMock(data={"id": "2"})]
    extra = [{"path": "/tmp/facts.png", "alt_text": "Key facts."}]

    with (
        patch("pipeline.publisher.upload_image", new=uploads),
        patch("pipeline.publisher._x_client", return_value=client),
    ):
        assert await post_to_x("Hook.", "/tmp/map.png", alt_text="Map.", extra_images=extra) == "1"

    assert [c.args for c in uploads.call_args_list] == [("/tmp/map.png", "Map."), ("/tmp/facts.png", "Key facts.")]
    [first] = client.create_tweet.call_args_list
    assert first.kwargs["media_ids"] == ["map-id", "facts-id"]


async def test_an_image_that_fails_to_upload_is_left_off_and_the_post_still_goes_out(monkeypatch):
    from pipeline.publisher import post_to_x

    for key in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.setenv(key, "x")
    client = MagicMock()
    client.create_tweet.return_value = MagicMock(data={"id": "1"})
    extra = [{"path": "/tmp/facts.png", "alt_text": "Key facts."}]

    with (
        patch("pipeline.publisher.upload_image", new=AsyncMock(side_effect=["map-id", None])),
        patch("pipeline.publisher._x_client", return_value=client),
    ):
        await post_to_x("Hook.", "/tmp/map.png", extra_images=extra)

    assert client.create_tweet.call_args.kwargs["media_ids"] == ["map-id"]


async def test_when_an_image_is_required_and_none_uploads_nothing_is_posted(monkeypatch):
    from pipeline.publisher import ImageUploadError, post_to_x

    for key in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.setenv(key, "x")
    client = MagicMock()
    with (
        patch("pipeline.publisher.upload_image", new=AsyncMock(return_value=None)),
        patch("pipeline.publisher._x_client", return_value=client),
        pytest.raises(ImageUploadError),
    ):
        await post_to_x("Hook.", "/tmp/map.png", require_image=True)
    client.create_tweet.assert_not_called()


def _forbidden(body: dict):
    """A 403 as tweepy raises it from a real X response. The request carries a fake token
    in its headers, so tests can check it never reaches the log."""
    import json

    import requests
    import tweepy

    response = requests.Response()
    response.status_code = 403
    response.reason = "Forbidden"
    response._content = json.dumps(body).encode()
    response.request = requests.Request(
        "POST", "https://api.x.com/2/tweets", headers={"Authorization": "OAuth secret-token-123"}
    ).prepare()
    return tweepy.Forbidden(response)


_DUPLICATE = {
    "detail": "You are not allowed to create a Tweet with duplicate content.",
    "type": "about:blank",
    "title": "Forbidden",
    "status": 403,
}


def _logged(log: MagicMock) -> str:
    return "\n".join(str(c.args[0]) for c in log.call_args_list)


async def test_a_403_on_the_first_post_logs_why_and_still_raises():
    import tweepy

    from pipeline.publisher import post_to_x

    client = MagicMock()
    client.create_tweet.side_effect = _forbidden(_DUPLICATE)
    with (
        patch("pipeline.publisher._x_client", return_value=client),
        patch("pipeline.publisher.console.log") as log,
        pytest.raises(tweepy.Forbidden),
    ):
        await post_to_x("Hook.", None)

    assert client.create_tweet.call_count == 1  # nothing more was tried
    text = _logged(log)
    assert "X refused the main post" in text
    assert "status=403" in text
    assert "You are not allowed to create a Tweet with duplicate content." in text
    assert "secret-token-123" not in text and "Authorization" not in text


async def test_the_logged_error_body_is_cut_short():
    from pipeline.publisher import MAX_ERROR_BODY, _describe_error

    text = _describe_error(_forbidden({"detail": "x" * 5000}))
    assert "x" * MAX_ERROR_BODY in text
    assert "x" * (MAX_ERROR_BODY + 1) not in text.split("body=")[1]


async def test_a_403_on_image_upload_logs_why_and_posts_without_it(monkeypatch):
    from pipeline.publisher import upload_image

    for key in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.setenv(key, "x")
    api = MagicMock()
    api.media_upload.side_effect = _forbidden(_DUPLICATE)
    with (
        patch("pipeline.publisher._x_media_api", return_value=api),
        patch("pipeline.publisher.Path.read_bytes", return_value=b"png"),
        patch("pipeline.publisher.console.log") as log,
    ):
        assert await upload_image("/tmp/map.png", "Map.") is None

    text = _logged(log)
    assert "Image upload failed" in text and "status=403" in text
    assert "duplicate content" in text and "secret-token-123" not in text


# The reply posted after the main post, and the "Would you live here?" poll on it (issue #102)

_POLL = {"question": "Would you live here?", "options": ["A", "B", "C", "D"], "minutes": 1440}

async def test_the_reply_answers_the_main_post_and_carries_the_poll():
    from pipeline.publisher import post_reply

    client = MagicMock()
    client.create_tweet.return_value = MagicMock(data={"id": 2})
    result: dict = {}
    with patch("pipeline.publisher._x_client", return_value=client):
        assert await post_reply("Extra fact.", "1", poll=_POLL, result=result) == "2"

    call = client.create_tweet.call_args
    assert call.kwargs["text"] == "Extra fact.\n\nWould you live here?"  # right above the options
    assert call.kwargs["in_reply_to_tweet_id"] == "1"
    assert call.kwargs["poll_options"] == ["A", "B", "C", "D"]
    assert call.kwargs["poll_duration_minutes"] == 1440
    assert result == {"poll": "attached", "poll_post_id": "2"}


async def test_a_refused_poll_sends_the_reply_without_it_and_says_so():
    from pipeline.publisher import post_reply

    client = MagicMock()
    client.create_tweet.side_effect = [
        _forbidden({"detail": "Polls are not allowed on replies."}),
        MagicMock(data={"id": 2}),
    ]
    result: dict = {}
    with (
        patch("pipeline.publisher._x_client", return_value=client),
        patch("pipeline.publisher.console.log") as log,
    ):
        assert await post_reply("Extra fact.", "1", poll=_POLL, result=result) == "2"

    retry = client.create_tweet.call_args
    assert retry.kwargs["text"] == "Extra fact." and "poll_options" not in retry.kwargs
    assert retry.kwargs["in_reply_to_tweet_id"] == "1"
    assert result == {"poll": "refused"}
    assert "X refused the poll on the reply" in _logged(log)


async def test_a_failed_reply_is_logged_and_never_raises():
    """The main post is already public: a failed reply must not fail the run."""
    from pipeline.publisher import post_reply

    client = MagicMock()
    client.create_tweet.side_effect = _forbidden({"errors": [{"code": 187, "message": "Dup."}]})
    with (
        patch("pipeline.publisher._x_client", return_value=client),
        patch("pipeline.publisher.console.log") as log,
    ):
        assert await post_reply("Extra fact.", "1") is None
    text = _logged(log)
    assert "X refused the reply" in text and "api_codes=[187]" in text
    assert "secret-token-123" not in text


async def test_run_publish_replies_with_the_poll_unless_switched_off(monkeypatch):
    from pipeline.publisher import POLL_OPTIONS

    assert all(len(option) <= 25 for option in POLL_OPTIONS) and len(POLL_OPTIONS) <= 4

    _, _, post = await _publish(monkeypatch, env={}, card=_CARD, photos=_PHOTOS[:1])
    assert "poll" not in post.await_args.kwargs  # never on the post with the images
    reply = _publish.reply.await_args
    assert reply.args[0] == "Extra fact."
    assert reply.kwargs["poll"]["options"] == list(POLL_OPTIONS)

    await _publish(monkeypatch, env={"POLL": "false"}, card=_CARD, photos=_PHOTOS[:1])
    assert _publish.reply.await_args.kwargs["poll"] is None


async def test_a_real_post_waits_for_the_window_then_records_before_replying(monkeypatch):
    """The post is saved as posted before the wait for the reply, so it is never sent twice."""
    from pipeline.publisher import run_publish

    for key in ("PREVIEW_DIR", "POLL", "POST_WINDOW", "REPLY_DELAY_MINUTES"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("POST_IMAGES", "false")
    order: list[str] = []
    pool = AsyncMock()
    pool.fetchrow.return_value = _CANDIDATE
    pool.execute.side_effect = lambda sql, *a: order.append(sql.split()[0])
    sleeps: list[float] = []

    async def sleep(seconds):
        sleeps.append(seconds)
        order.append("sleep")

    async def post(*args, **kwargs):
        order.append("post")
        return "111"

    async def reply(text, reply_to, **kwargs):
        order.append("reply")
        assert reply_to == "111"
        return "222"

    content = {"post_text": "Hook.", "thread_parts": None, "reply_text": "Extra fact.", "facts": None}
    with (
        patch("pipeline.publisher.map_card_for_candidate", new=AsyncMock(return_value=_CARD)),
        patch("pipeline.publisher.satellite_for_candidate", new=AsyncMock(return_value=None)),
        patch("pipeline.publisher._fallback_facts", new=AsyncMock(return_value=None)),
        patch("pipeline.publisher.seconds_until_posting", return_value=1800.0),
        patch("pipeline.publisher.post_to_x", new=post),
        patch("pipeline.publisher.post_reply", new=reply),
        patch("pipeline.publisher._sleep", new=sleep),
    ):
        await run_publish(pool, 1, content, dry_run=False)

    assert sleeps[0] == 1800.0 and 300 <= sleeps[1] <= 600
    # wait, post, INSERT post + UPDATE candidate + INSERT variety_log, wait, reply, UPDATE post
    assert order == ["sleep", "post", "INSERT", "UPDATE", "INSERT", "sleep", "reply", "UPDATE"]
    assert pool.execute.call_args.args[1:] == (1, "111", "222", None)


async def test_a_dry_run_never_waits(monkeypatch):
    sleep = AsyncMock()
    with patch("pipeline.publisher._sleep", new=sleep):
        await _publish(monkeypatch, env={"POST_WINDOW": "00:00-23:59"}, card=_CARD, photos=_PHOTOS)
    sleep.assert_not_awaited()


def _pacific(hour: int, minute: int = 0):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime(2026, 12, 18, hour, minute, tzinfo=ZoneInfo("America/Los_Angeles"))


@pytest.mark.parametrize(
    ("now", "low", "high"),
    [
        ((7, 45), 45 * 60, 105 * 60),  # before the window: wait into it
        ((9, 0), 0, 30 * 60),  # inside it: at most until it closes
        ((10, 17), 0, 0),  # after it (the backup run): post at once
    ],
)
def test_the_posting_window_defaults_to_830_to_930_pacific(monkeypatch, now, low, high):
    from pipeline.publisher import seconds_until_posting

    monkeypatch.delenv("POST_WINDOW", raising=False)
    monkeypatch.delenv("POST_TIMEZONE", raising=False)
    for _ in range(50):
        assert low <= seconds_until_posting(_pacific(*now)) <= high


def test_the_posting_window_can_be_changed_or_switched_off(monkeypatch):
    from pipeline.publisher import seconds_until_posting

    monkeypatch.setenv("POST_WINDOW", "off")
    assert seconds_until_posting(_pacific(7)) == 0
    monkeypatch.setenv("POST_WINDOW", "12:00-12:00")
    assert seconds_until_posting(_pacific(11)) == 3600
    monkeypatch.setenv("POST_WINDOW", "9am")
    with pytest.raises(ValueError, match="POST_WINDOW"):
        seconds_until_posting(_pacific(7))


def test_the_reply_delay_is_5_to_10_minutes_by_default(monkeypatch):
    from pipeline.publisher import reply_delay_seconds

    monkeypatch.delenv("REPLY_DELAY_MINUTES", raising=False)
    assert all(300 <= reply_delay_seconds() <= 600 for _ in range(50))
    monkeypatch.setenv("REPLY_DELAY_MINUTES", "0")
    assert reply_delay_seconds() == 0


async def test_zero_decimals_are_dropped_from_the_post_and_reply_before_posting(monkeypatch):
    """A preview saved with "6.0 km" goes out as "6 km"."""
    from pipeline.publisher import run_publish

    for key in ("PREVIEW_DIR", "POST_WINDOW"):
        monkeypatch.delenv(key, raising=False)
    pool = AsyncMock()
    pool.fetchrow.return_value = _CANDIDATE
    post, reply = AsyncMock(return_value=None), AsyncMock(return_value=None)
    content = {"post_text": "2. About 6.0 km away", "thread_parts": None, "reply_text": "It is 3.00 m high.", "facts": None}
    with (
        patch("pipeline.publisher.map_card_for_candidate", new=AsyncMock(return_value=_CARD)),
        patch("pipeline.publisher.satellite_for_candidate", new=AsyncMock(return_value=None)),
        patch("pipeline.publisher.photos_for_candidate", new=AsyncMock(return_value=_PHOTOS)),
        patch("pipeline.publisher.post_to_x", new=post),
        patch("pipeline.publisher.post_reply", new=reply),
    ):
        await run_publish(pool, 1, content, dry_run=True)
    assert post.await_args.args[0] == "2. About 6 km away"
    assert reply.await_args.args[0] == "It is 3 m high."
