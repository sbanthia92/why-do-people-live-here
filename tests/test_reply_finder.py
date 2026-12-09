"""Tests for pipeline.reply_finder: X search and Claude are faked, nothing reaches either."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import tweepy

from pipeline import reply_finder
from pipeline.content_generator import FactCheck, UnsupportedClaim
from pipeline.reply_finder import (
    KEEP,
    MAX_READS,
    Post,
    ReplyDraft,
    find_reply_ideas,
    max_reads,
    rank,
    search,
)

_PASSAGES = [{"url": "https://example.org/a", "snippet": "Tristan has 245 people.", "source_name": "A"}]
_CLEAN = FactCheck(unsupported=[])
_FLAGGED = FactCheck(
    unsupported=[UnsupportedClaim(post=1, claim="250 people", problem="the source says 245")]
)


def _tweet(i: int, likes=0, replies=0, reposts=0, author=100, kind=None, reply_to=None, text=None):
    data = {
        "id": str(i),
        "text": text or f"Post {i} about a remote island",
        "edit_history_tweet_ids": [str(i)],
        "author_id": str(author),
        "public_metrics": {"like_count": likes, "reply_count": replies, "retweet_count": reposts},
    }
    if kind:
        data["referenced_tweets"] = [{"type": kind, "id": "1"}]
    if reply_to:
        data["in_reply_to_user_id"] = str(reply_to)
    return tweepy.Tweet(data)


class FakeX:
    """Records every search; returns the given tweets, however many were asked for."""

    def __init__(self, tweets):
        self.tweets = tweets
        self.calls = []

    def search_recent_tweets(self, query, **params):
        self.calls.append((query, params))
        authors = {t.author_id for t in self.tweets}
        users = [tweepy.User({"id": a, "name": "N", "username": f"user{a}"}) for a in authors]
        return tweepy.Response(self.tweets, {"users": users}, [], {})

    def create_tweet(self, **_):  # pragma: no cover - must never be called
        raise AssertionError("the reply-ideas job must never post to X")


def _draft(reply="Tristan da Cunha has 245 people.", relevant=True, source=1) -> ReplyDraft:
    return ReplyDraft(relevant=relevant, topic="Tristan da Cunha", reply=reply, source=source)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("REPLY_IDEAS_MAX_READS", raising=False)
    monkeypatch.delenv("REPLY_IDEAS_QUERY", raising=False)
    monkeypatch.setenv("X_ACCESS_TOKEN", "999-secret")


def _patched(parse_replies, passages=_PASSAGES):
    search_mock = AsyncMock(return_value=passages)
    parse = AsyncMock(side_effect=parse_replies)
    return (
        patch.object(reply_finder.llm, "web_search_citations", new=search_mock),
        patch.object(reply_finder.llm, "parse", new=parse),
        parse,
    )


# The 50-read cap


def test_a_search_never_asks_for_more_than_fifty_posts():
    x = FakeX([_tweet(i) for i in range(80)])  # X returning more than asked
    posts = search(x, "q", 500)
    assert len(x.calls) == 1
    assert x.calls[0][1]["max_results"] == MAX_READS == 50
    assert len(posts) == 50


def test_the_setting_can_lower_the_cap_but_not_raise_it(monkeypatch):
    monkeypatch.setenv("REPLY_IDEAS_MAX_READS", "20")
    assert max_reads() == 20
    monkeypatch.setenv("REPLY_IDEAS_MAX_READS", "500")
    assert max_reads() == 50
    monkeypatch.setenv("REPLY_IDEAS_MAX_READS", "3")
    assert max_reads() == 10  # X's smallest page
    monkeypatch.setenv("REPLY_IDEAS_MAX_READS", "lots")
    assert max_reads() == 50


async def test_a_run_makes_one_search_within_the_cap(monkeypatch):
    monkeypatch.setenv("REPLY_IDEAS_MAX_READS", "500")
    x = FakeX([_tweet(i, likes=i) for i in range(70)])
    s, p, _ = _patched([_draft(), _CLEAN] * KEEP)
    with s, p:
        result = await find_reply_ideas(x, set())
    assert len(x.calls) == 1
    assert x.calls[0][1]["max_results"] == 50
    assert result.read == 50


# Filters and ranking


def test_search_marks_replies_and_reposts():
    x = FakeX(
        [
            _tweet(1),
            _tweet(2, kind="replied_to"),
            _tweet(3, reply_to=5),
            _tweet(4, kind="retweeted"),
            _tweet(5, text="RT @someone: a map"),
            _tweet(6, kind="quoted"),
        ]
    )
    posts = {p.id: p for p in search(x, "q", 50)}
    assert not posts["1"].is_reply and not posts["1"].is_repost
    assert posts["2"].is_reply and posts["3"].is_reply
    assert posts["4"].is_repost and posts["5"].is_repost
    assert not posts["6"].is_reply and not posts["6"].is_repost  # a quote post is kept
    assert posts["1"].url == "https://x.com/user100/status/1"


def test_rank_drops_replies_reposts_own_and_seen_posts_and_orders_by_engagement():
    posts = [
        Post("1", "a", "100", "u", likes=5),
        Post("2", "b", "100", "u", likes=50, is_reply=True),
        Post("3", "c", "100", "u", likes=50, is_repost=True),
        Post("4", "d", "999", "me", likes=90),  # the account's own
        Post("5", "e", "100", "u", likes=80),  # suggested before
        Post("6", "f", "100", "u", likes=1, replies=10, reposts=10),
        Post("7", "g", "100", "u", likes=30),
    ]
    ranked = rank(posts, own_id="999", seen={"5"})
    assert [p.id for p in ranked] == ["7", "6", "1"]


def test_own_user_id_comes_from_the_access_token(monkeypatch):
    assert reply_finder.own_user_id() == "999"
    monkeypatch.setenv("X_ACCESS_TOKEN", "garbled")
    assert reply_finder.own_user_id() is None


# Picking three, dropping failed drafts, skipping repeats


async def test_keeps_the_top_three_by_engagement():
    x = FakeX([_tweet(i, likes=i * 10) for i in range(1, 8)])
    s, p, parse = _patched([_draft(), _CLEAN] * KEEP)
    with s, p:
        result = await find_reply_ideas(x, set())
    assert [sug.post.id for sug in result.suggestions] == ["7", "6", "5"]
    assert parse.await_count == 2 * KEEP  # a draft and a fact check each, nothing more
    assert result.suggestions[0].source_url == "https://example.org/a"
    assert result.dropped == []


async def test_drafts_that_fail_are_dropped_and_the_next_post_is_tried():
    x = FakeX([_tweet(i, likes=i * 10) for i in range(1, 8)])
    replies = [
        _draft(), _FLAGGED,  # 7: fails the fact check
        _draft(reply="x" * 281),  # 6: too long, never fact-checked
        _draft(reply="See example.com for more"),  # 5: a link
        _draft(relevant=False),  # 4: not about geography
        _draft(), _CLEAN,  # 3
        _draft(), _CLEAN,  # 2
    ]
    s, p, _ = _patched(replies)
    with s, p:
        result = await find_reply_ideas(x, set())
    assert [sug.post.id for sug in result.suggestions] == ["3", "2"]
    assert [d.id for d in result.dropped] == ["7", "6", "5", "4"]  # six tries at most


async def test_a_post_with_no_sources_is_dropped_without_a_draft():
    x = FakeX([_tweet(1, likes=10)])
    s, p, parse = _patched([], passages=[])
    with s, p:
        result = await find_reply_ideas(x, set())
    assert result.suggestions == [] and [d.id for d in result.dropped] == ["1"]
    parse.assert_not_awaited()


async def test_posts_suggested_before_are_skipped():
    x = FakeX([_tweet(i, likes=i * 10) for i in range(1, 5)])
    s, p, _ = _patched([_draft(), _CLEAN] * KEEP)
    with s, p:
        result = await find_reply_ideas(x, seen={"4", "3"})
    assert [sug.post.id for sug in result.suggestions] == ["2", "1"]


async def test_a_refused_draft_drops_the_post_and_the_run_goes_on():
    x = FakeX([_tweet(1, likes=20), _tweet(2, likes=10)])
    s, p, _ = _patched([reply_finder.llm.LLMRefusalError("no"), _draft(), _CLEAN])
    with s, p:
        result = await find_reply_ideas(x, set())
    assert [sug.post.id for sug in result.suggestions] == ["2"]
    assert [d.id for d in result.dropped] == ["1"]


def test_the_search_excludes_replies_and_reposts_and_reads_the_last_day():
    x = FakeX([])
    search(x, reply_finder.DEFAULT_QUERY, 50)
    query, params = x.calls[0]
    assert "-is:reply" in query and "-is:retweet" in query
    assert len(query) <= 512  # X's limit for a search query
    age = datetime.now(UTC) - params["start_time"]
    assert timedelta(hours=11, minutes=59) <= age <= timedelta(hours=12, minutes=1)
