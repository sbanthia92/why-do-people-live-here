"""End-to-end pipeline tests against a real Postgres.

Claude, Wikipedia and X are faked; the selector, scheduler and every SQL statement run
for real against an embedded Postgres (the `pgserver` dev dependency).
"""

import asyncio
import io
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import asyncpg
import httpx
import pytest
from PIL import Image

pgserver = pytest.importorskip("pgserver")

from db.client import _init_connection
from pipeline import costs, schedule
from pipeline.aerial import AerialDetails
from pipeline.assessor import Assessment
from pipeline.attribution import OutletNames
from pipeline.content_generator import Draft, FactCheck
from pipeline.facts_card import KeyFact, KeyFacts
from pipeline.researcher import ResearchSummary
from scheduler.run_pipeline import run_once

_SCHEMA = (Path(__file__).parent.parent / "db" / "schema.sql").read_text()
_TABLES = "costs, variety_log, posts, assessments, research, candidates"


@pytest.fixture(scope="module")
def database_url(tmp_path_factory) -> str:
    server = pgserver.get_server(tmp_path_factory.mktemp("pg"))
    yield server.get_uri()
    server.cleanup()


@pytest.fixture
async def db(database_url, monkeypatch):
    """A clean schema, DATABASE_URL pointed at it, and a connection for assertions."""
    conn = await asyncpg.connect(database_url)
    await _init_connection(conn)  # same JSONB decoding as the pipeline's pool
    await conn.execute(_SCHEMA)
    await conn.execute(f"TRUNCATE {_TABLES} RESTART IDENTITY CASCADE")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("DRY_RUN", "false")
    # Post at once, and reply without the 5-10 minute wait
    monkeypatch.setenv("POST_WINDOW", "off")
    monkeypatch.setenv("REPLY_DELAY_MINUTES", "0")
    yield conn
    await conn.close()


class FakeWorld:
    """Stand-ins for everything outside the database."""

    def __init__(self, seed: dict, regions: dict[str, str], no_angle: tuple[str, ...] = ()):
        self.seed = seed
        self.regions = regions
        self.no_angle = no_angle
        self.figures: tuple[str, ...] = ()  # figures the model offers for the facts card
        self.brief_figures = ""  # extra text in the brief, for those figures to be found in
        self.facts_asked = 0
        self.written: list[str] = []
        self.card_contexts: list[str] = []
        self.card_notes: list[str] = []
        self.researched: list[str] = []
        self.posted: list[dict] = []
        self._in_flight = 0
        self.max_in_flight = 0

    async def parse(self, *, system, user, output_format, effort="medium", model=None):
        place = user.split("\n", 1)[0].removeprefix("Place: ")
        if output_format is ResearchSummary:
            self.researched.append(place)
            costs.add(costs.current_candidate.get(), "brief", "fake-model", 0.01)
            # Hold the "request" open briefly so overlapping research is observable
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
            await asyncio.sleep(0.05)
            self._in_flight -= 1
            return ResearchSummary(
                region=self.regions[place], summary=f"{place} brief [W][1].{self.brief_figures}"
            )
        if output_format is Assessment:
            return Assessment(
                corroborated_reason="backed by [W][1]",
                corroborated=True,
                has_angle_reason="an ordinary town" if place in self.no_angle else "no road in",
                has_angle=place not in self.no_angle,
                writer_notes="Lead with the ferry.",
            )
        if output_format is AerialDetails:
            return AerialDetails(country="Testland", key_geographic_features="a lagoon")
        if output_format is FactCheck:
            return FactCheck(unsupported=[])
        if output_format is OutletNames:
            return OutletNames(names=["Example News"])
        if output_format is KeyFacts:
            self.facts_asked += 1
            return KeyFacts(facts=[KeyFact(figure=n, caption=f"things {n}") for n in self.figures])
        assert output_format is Draft
        self.written.append(place)
        return Draft(
            hook=f"Why do people live in {place}?",
            intro=f"{place}, a test place.",
            facts=[],
            history="Origin and economy.",
            question=f"Who keeps {place} going?",
            map_note="Cut off by sea",
            reply=f"One more fact about {place}.",
            sources=[1],
        )

    async def post_to_x(
        self, post_text, image_url, dry_run=False, alt_text=None, extra_images=None,
        require_image=False,
    ):
        self.posted.append(
            {
                "text": post_text,
                "reply": None,
                "dry_run": dry_run,
                "image": image_url,
                "extra": [Path(e["path"]).name for e in extra_images or []],
                "poll": None,
            }
        )
        return None if dry_run else f"x-{len(self.posted)}"

    async def post_reply(self, text, reply_to, dry_run=False, poll=None, result=None):
        if dry_run:
            return None
        assert reply_to == f"x-{len(self.posted)}"  # answers the post just made
        self.posted[-1].update(reply=text, poll=poll)
        if poll and result is not None:
            result.update(poll="attached", poll_post_id=f"reply-{len(self.posted)}")
        return f"reply-{len(self.posted)}"

    async def map_card(self, place_name, wikipedia_url, context, directory, note=""):
        self.card_contexts.append(context)
        self.card_notes.append(note)
        return {"path": f"/tmp/{place_name}.png", "alt_text": f"Map showing {place_name}."}

    def patches(self):
        source = [{"url": "https://example.org/a", "snippet": "s", "source_name": "Example"}]
        return [
            patch("pipeline.candidate_selector._load_seed_categories", return_value=self.seed),
            patch("pipeline.candidate_selector.layer1_filter", new=AsyncMock(return_value=(True, {}))),
            # Deterministic order: sources and members are tried as listed
            patch("pipeline.candidate_selector.random.shuffle", new=lambda seq: None),
            patch("pipeline.candidate_selector._weighted_order", new=lambda seq: seq),
            patch("pipeline.researcher.fetch_wikipedia_extract", new=AsyncMock(return_value="Text.")),
            patch("pipeline.researcher.fetch_web_sources", new=AsyncMock(return_value=source)),
            patch("pipeline.llm.parse", new=self.parse),
            patch("pipeline.publisher.photos_for_candidate", new=AsyncMock(return_value=[])),
            patch("pipeline.publisher.satellite_for_candidate", new=AsyncMock(return_value=None)),
            patch("pipeline.publisher.map_card_for_candidate", new=self.map_card),
            patch("pipeline.publisher.post_to_x", new=self.post_to_x),
            patch("pipeline.publisher.post_reply", new=self.post_reply),
        ]

    def __enter__(self):
        self._active = self.patches()
        for p in self._active:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._active:
            p.stop()


def _place(post: dict) -> str:
    """The place a faked post is about, from its first line."""
    return post["text"].split("\n")[0].removeprefix("Why do people live in ").rstrip("?")


async def _statuses(db) -> dict[str, str]:
    return {r["place_name"]: r["status"] for r in await db.fetch("SELECT * FROM candidates")}


async def test_dry_run_previews_then_real_run_posts_same_candidate(db, monkeypatch, tmp_path):
    world = FakeWorld({"island_community": {"places": ["Alpha Island"]}}, {"Alpha Island": "Oceania"})

    with world:
        monkeypatch.setenv("DRY_RUN", "true")
        monkeypatch.setenv("PREVIEW_DIR", str(tmp_path))
        assert await run_once() == 1

        preview = (tmp_path / "0001-alpha-island.md").read_text()
        assert preview.startswith("# Alpha Island — long post + reply\n")
        assert "island community · Oceania · [Wikipedia](https://en.wikipedia.org/wiki/Alpha_Island)" in preview
        assert "**Main post** · " in preview and "> Why do people live in Alpha Island?" in preview
        assert "> Sources: Wikipedia, “Alpha Island”; Example News" in preview
        assert "> Follow for a new impossible place every day, and why people stay." in preview
        assert "**Reply** · 83 characters\n\n> One more fact about Alpha Island.\n>\n> Sources:" in preview
        assert "**Images on the first post: 1** (map card)" in preview
        assert "**Image descriptions:** Map showing Alpha Island." in preview
        assert "- **Independently backed:** yes. backed by [W][1]" in preview
        assert "story:** yes. no road in" in preview
        assert "**Editor's notes to the writer:** Lead with the ferry." in preview
        assert "## Web sources (1)\n\n- [Example](https://example.org/a)" in preview
        assert "add the `rejected` label to this issue" in preview
        assert "**Poll on the reply:** Would you live here? (Yes, tomorrow / Yes, for a year" in preview
        assert "poll-post-id" not in preview  # nothing posted yet
        assert "<!-- candidate:https://en.wikipedia.org/wiki/Alpha_Island -->" in preview

        post = await db.fetchrow("SELECT * FROM posts")
        assert post["dry_run"] is True and post["x_post_id"] is None
        assert post["post_text"].startswith("Why do people live in Alpha Island?\n\nAlpha Island, a test")
        assert post["thread_parts"] is None
        assert post["reply_text"] == (
            "One more fact about Alpha Island.\n\nSources: Wikipedia, “Alpha Island”; Example News"
        )
        assert await _statuses(db) == {"Alpha Island": "approved"}
        assert await db.fetchval("SELECT count(*) FROM variety_log") == 0
        candidate = await db.fetchrow("SELECT region, layer1_passed FROM candidates")
        assert candidate["region"] == "Oceania" and candidate["layer1_passed"] is True
        research = await db.fetchrow("SELECT * FROM research")
        assert research["web_sources"][0]["source_name"] == "Example"
        assessment = await db.fetchrow("SELECT * FROM assessments")
        assert assessment["passed"] and assessment["writer_notes"] == "Lead with the ferry."

        # A second dry run has nothing new to preview
        assert await run_once() == 0

        monkeypatch.setenv("DRY_RUN", "false")
        assert await run_once() == 1

    # The real post overwrote the preview with a record that links to it on X
    assert len(list(tmp_path.iterdir())) == 1
    record = (tmp_path / "0001-alpha-island.md").read_text()
    assert "**Posted to X:** https://x.com/i/status/x-2" in record
    assert "Posted to X" not in preview
    assert "`rejected` label" not in record  # a published post can no longer be rejected
    assert await _statuses(db) == {"Alpha Island": "posted"}
    assert world.researched == ["Alpha Island"]  # the real run reused the stored research
    assert world.written == ["Alpha Island"]  # ...and posted the previewed text, not a new draft
    real = await db.fetchrow("SELECT * FROM posts WHERE NOT dry_run")
    assert real["x_post_id"] == "x-2"
    log = await db.fetchrow("SELECT region, story_category FROM variety_log")
    assert tuple(log) == ("Oceania", "island_community")
    # The real run reuses the previewed text, which ends on its own question
    assert world.posted[-1]["text"].endswith(
        "Who keeps Alpha Island going?\n\n"
        "Follow for a new impossible place every day, and why people stay."
    )
    # ...then the reply with the sources and the poll, recorded with the post and in its issue
    assert world.posted[-1]["reply"] == (
        "One more fact about Alpha Island.\n\nSources: Wikipedia, “Alpha Island”; Example News"
    )
    assert world.posted[-1]["poll"]["options"][0] == "Yes, tomorrow"
    assert real["reply_post_id"] == "reply-2" and real["poll_post_id"] == "reply-2"
    assert "**Reply:** https://x.com/i/status/reply-2" in record
    assert "<!-- poll-post-id: reply-2 -->" in record
    # The first post carries the map card, labelled with the story type and region
    assert world.posted[-1]["image"] == "/tmp/Alpha Island.png"
    assert world.card_contexts[-1] == "island community · Oceania"
    # The map label written with the post is saved with the preview and drawn on the real card
    assert world.card_notes == ["Cut off by sea", "Cut off by sea"]
    assert real["map_note"] == "Cut off by sea"
    assert await db.fetchval("SELECT image_url FROM posts WHERE NOT dry_run") == "Alpha Island.png"


async def test_a_failing_aerial_picture_does_not_stop_or_change_the_post(db, monkeypatch):
    world = FakeWorld({"island_community": {"places": ["Alpha Island"]}}, {"Alpha Island": "Oceania"})
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    draw = MagicMock(side_effect=RuntimeError("503 overloaded"))

    with world, patch("pipeline.aerial.generate_image", new=draw):
        assert await run_once() == 1

    draw.assert_called_once()
    assert [_place(p) for p in world.posted] == ["Alpha Island"]
    assert world.posted[0]["image"] == "/tmp/Alpha Island.png" and world.posted[0]["extra"] == []
    assert "AI" not in world.posted[0]["reply"]


async def test_the_aerial_picture_leads_the_post(db, monkeypatch, tmp_path):
    world = FakeWorld({"island_community": {"places": ["Alpha Island"]}}, {"Alpha Island": "Oceania"})
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("PREVIEW_DIR", str(tmp_path))
    out = io.BytesIO()
    Image.new("RGB", (1344, 756)).save(out, format="PNG")

    with world, patch("pipeline.aerial.generate_image", new=MagicMock(return_value=out.getvalue())):
        assert await run_once() == 1

    assert world.posted[0]["image"] == str(tmp_path / "alpha-island-aerial.jpg")
    assert world.posted[0]["extra"] == ["Alpha Island.png"]
    note = "\nAerial view imagined with AI, based on real facts about the place."
    assert world.posted[0]["reply"].endswith(note)
    assert (await db.fetchval("SELECT reply_text FROM posts")).endswith(note)
    record = (tmp_path / "0001-alpha-island.md").read_text()
    assert "**Images on the first post: 2** (AI aerial picture, map card)" in record
    credit = await db.fetchval("SELECT image_credit FROM posts")
    assert credit == "(AI-generated image: gemini-nano-banana-3)"


async def test_variety_rotates_story_category(db):
    seed = {
        "island_community": {"places": ["Alpha Island", "Beta Island"]},
        "exclave": {"places": ["Gamma Town"]},
    }
    regions = {"Alpha Island": "Oceania", "Beta Island": "Asia", "Gamma Town": "Europe"}

    with FakeWorld(seed, regions) as world:
        assert await run_once(posts=3) == 3

    order = [_place(p) for p in world.posted]
    # Never the same story type twice in a row while another is available
    assert order == ["Alpha Island", "Gamma Town", "Beta Island"]


async def test_parallel_prepares_candidates_together_and_keeps_variety(db):
    seed = {
        "island_community": {"places": ["Alpha Island", "Beta Island"]},
        "exclave": {"places": ["Gamma Town"]},
    }
    regions = {"Alpha Island": "Oceania", "Beta Island": "Asia", "Gamma Town": "Europe"}

    with FakeWorld(seed, regions) as world:
        assert await run_once(posts=3, parallel=3) == 3

    assert world.max_in_flight == 3  # all three were researched at the same time
    assert sorted(world.researched) == ["Alpha Island", "Beta Island", "Gamma Town"]
    order = [_place(p) for p in world.posted]
    # Prepared together, but still posted one at a time with story types alternating
    assert order == ["Alpha Island", "Gamma Town", "Beta Island"]


async def test_parallel_batch_spreads_across_story_types(db):
    seed = {
        "island_community": {"places": ["Alpha Island", "Beta Island", "Delta Island"]},
        "exclave": {"places": ["Gamma Town"]},
    }
    regions = dict.fromkeys(["Alpha Island", "Beta Island", "Delta Island"], "Oceania")
    regions["Gamma Town"] = "Europe"

    with FakeWorld(seed, regions) as world:
        assert await run_once(posts=1, parallel=2) == 1

    # With islands listed first, a batch of two would once have been two islands
    assert sorted(world.researched) == ["Alpha Island", "Gamma Town"]


async def test_sequential_run_prepares_one_candidate_at_a_time(db):
    seed = {"island_community": {"places": ["Alpha Island", "Beta Island"]}}
    regions = {"Alpha Island": "Oceania", "Beta Island": "Asia"}

    with FakeWorld(seed, regions) as world:
        assert await run_once() == 1

    # The daily run does no speculative work: one post, one candidate researched
    assert world.researched == ["Alpha Island"] and world.max_in_flight == 1
    assert await _statuses(db) == {"Alpha Island": "posted"}


async def test_region_rule_yields_when_nothing_else_is_left(db):
    seed = {"island_community": {"places": ["Alpha Island", "Beta Island"]}}
    regions = {"Alpha Island": "Oceania", "Beta Island": "Oceania"}

    with FakeWorld(seed, regions):
        assert await run_once(posts=2) == 2  # a repeat region beats no post

    assert await _statuses(db) == {"Alpha Island": "posted", "Beta Island": "posted"}


async def test_queue_is_posted_before_new_research_other_region_first(db):
    seed = {"island_community": {"places": ["Alpha Island", "Beta Island", "Gamma Island"]}}
    regions = {"Alpha Island": "Oceania", "Beta Island": "Oceania", "Gamma Island": "Europe"}

    with FakeWorld(seed, regions) as world:
        assert await run_once(parallel=3) == 1  # three prepared, Alpha posted
        assert await _statuses(db) == {
            "Alpha Island": "posted",
            "Beta Island": "assessed",
            "Gamma Island": "assessed",
        }
        assert await run_once() == 1
        assert await run_once() == 1

    # Nothing researched twice, and the queue ordered by region: Europe before Oceania
    assert sorted(world.researched) == ["Alpha Island", "Beta Island", "Gamma Island"]
    regions_logged = [r["region"] for r in await db.fetch("SELECT region FROM variety_log ORDER BY id")]
    assert regions_logged == ["Oceania", "Europe", "Oceania"]


async def test_same_region_queued_place_beats_researching_a_new_one(db):
    seed = {"island_community": {"places": ["Alpha Island", "Beta Island", "Delta Island"]}}
    regions = {"Alpha Island": "Oceania", "Beta Island": "Oceania", "Delta Island": "Asia"}

    with FakeWorld(seed, regions) as world:
        assert await run_once(parallel=2) == 1  # Alpha and Beta prepared, Alpha posted
        assert await run_once() == 1

    # Beta shares Alpha's continent but was already in the queue, so Delta was not needed
    assert sorted(world.researched) == ["Alpha Island", "Beta Island"]
    assert await _statuses(db) == {"Alpha Island": "posted", "Beta Island": "posted"}


async def test_candidate_failing_a_gate_is_skipped_and_next_one_posts(db):
    seed = {"island_community": {"places": ["Dull Island", "Alpha Island"]}}
    regions = {"Dull Island": "Asia", "Alpha Island": "Oceania"}

    with FakeWorld(seed, regions, no_angle=("Dull Island",)) as world:
        assert await run_once() == 1
        # Nothing left: the skipped candidate is never retried
        assert await run_once() == 0

    assert await _statuses(db) == {"Dull Island": "skipped", "Alpha Island": "posted"}
    assert len(world.posted) == 1
    assert await db.fetchval("SELECT passed FROM assessments ORDER BY id LIMIT 1") is False
    assert world.written == ["Alpha Island"]  # nothing was written for the skipped place


def _search_failing_for(place: str, error: Exception):
    """A web search that raises `error` for one place and works for the rest."""
    source = [{"url": "https://example.org/a", "snippet": "s", "source_name": "Example"}]

    async def search(place_name, story_category):
        if place_name == place:
            raise error
        return source

    return patch("pipeline.researcher.fetch_web_sources", new=search)


def _bad_request(message: str) -> anthropic.BadRequestError:
    return anthropic.BadRequestError(message, response=MagicMock(status_code=400), body=None)


async def test_temporary_api_error_leaves_candidate_for_a_later_run(db):
    seed = {"island_community": {"places": ["Flaky Island", "Alpha Island"]}}
    regions = {"Flaky Island": "Asia", "Alpha Island": "Oceania"}
    error = anthropic.APIConnectionError(request=httpx.Request("GET", "https://api.test"))

    with FakeWorld(seed, regions) as world:
        with _search_failing_for("Flaky Island", error):
            # The error does not end the run: the next candidate is posted instead
            assert await run_once() == 1
        assert await _statuses(db) == {"Flaky Island": "pending", "Alpha Island": "posted"}

        # Once the service is back, the next run finishes the candidate it left behind
        assert await run_once() == 1

    assert await _statuses(db) == {"Flaky Island": "posted", "Alpha Island": "posted"}
    assert world.written == ["Alpha Island", "Flaky Island"]


async def test_rejected_request_skips_the_candidate_and_next_one_posts(db):
    seed = {"island_community": {"places": ["Odd Island", "Alpha Island"]}}
    regions = {"Odd Island": "Asia", "Alpha Island": "Oceania"}

    with FakeWorld(seed, regions) as world:
        with _search_failing_for("Odd Island", _bad_request("prompt is too long")):
            assert await run_once() == 1
        assert await run_once() == 0  # the rejected place is not retried

    assert await _statuses(db) == {"Odd Island": "skipped", "Alpha Island": "posted"}
    assert world.written == ["Alpha Island"]


async def test_out_of_credits_still_stops_the_run(db):
    seed = {"island_community": {"places": ["Alpha Island"]}}
    out_of_credits = _bad_request("Your credit balance is too low to access the Anthropic API.")

    with (
        FakeWorld(seed, {"Alpha Island": "Oceania"}),
        _search_failing_for("Alpha Island", out_of_credits),
        pytest.raises(anthropic.BadRequestError),
    ):
        await run_once()

    assert await _statuses(db) == {"Alpha Island": "pending"}


async def test_costs_are_saved_per_place_with_x_posting_only_when_published(db, monkeypatch):
    seed = {"island_community": {"places": ["Alpha Island", "Beta Island"]}}
    regions = {"Alpha Island": "Oceania", "Beta Island": "Asia"}
    sql = """
        SELECT c.place_name, k.stage, k.requests, k.usd
        FROM costs k JOIN candidates c ON c.id = k.candidate_id ORDER BY k.id
    """

    monkeypatch.setenv("DRY_RUN", "true")
    with FakeWorld(seed, regions):
        # Both places are researched at once and kept apart; the preview costs nothing on X
        assert await run_once(posts=1, parallel=2) == 1
    rows = await db.fetch(sql)
    assert {(r["place_name"], r["stage"]) for r in rows} == {
        ("Alpha Island", "brief"),
        ("Beta Island", "brief"),
    }

    monkeypatch.setenv("DRY_RUN", "false")
    with FakeWorld(seed, regions):
        assert await run_once() == 1  # publishes the previewed place

    x_rows = [r for r in await db.fetch(sql) if r["stage"] == "x posting"]
    assert [r["place_name"] for r in x_rows] == ["Alpha Island"]
    # The long post and its reply, at $0.015 each
    assert x_rows[0]["requests"] == 2
    assert float(x_rows[0]["usd"]) == pytest.approx(0.030)


async def test_facts_card_goes_out_next_to_the_map_and_a_preview_is_reused(db, monkeypatch, tmp_path):
    world = FakeWorld({"island_community": {"places": ["Alpha Island"]}}, {"Alpha Island": "Oceania"})
    world.figures = ("12", "34", "56", "999")  # 999 is not in the brief, so it is dropped
    world.brief_figures = " It has 12 boats, 34 houses and 56 goats."
    monkeypatch.setenv("PREVIEW_DIR", str(tmp_path))
    monkeypatch.setenv("FACTS_CARD", "true")  # off by default

    with world:
        monkeypatch.setenv("DRY_RUN", "true")
        assert await run_once() == 1
        monkeypatch.setenv("DRY_RUN", "false")
        assert await run_once() == 1

    post = world.posted[-1]
    assert not post["dry_run"]
    assert post["image"].endswith("Alpha Island.png")  # the map stays first
    assert post["extra"] == ["alpha-island-facts.png"]
    assert (tmp_path / "alpha-island-facts.png").read_bytes().startswith(b"\x89PNG")
    # The real run drew the card from the facts the preview saved, without asking again
    assert world.facts_asked == 1
    saved = await db.fetchval("SELECT facts FROM posts WHERE NOT dry_run")
    assert [f["figure"] for f in saved] == ["12", "34", "56"]
    record = (tmp_path / "0001-alpha-island.md").read_text()
    assert "Key facts about Alpha Island: 12 things 12; 34 things 34; 56 things 56." in record


async def test_a_place_with_too_few_checked_facts_is_posted_without_the_card(db):
    world = FakeWorld({"island_community": {"places": ["Alpha Island"]}}, {"Alpha Island": "Oceania"})
    world.figures = ("12", "34")

    with world:
        assert await run_once() == 1

    assert world.posted[-1]["extra"] == []
    assert await db.fetchval("SELECT facts FROM posts") is None


async def test_with_no_photo_the_facts_card_goes_out_as_the_second_image(db, monkeypatch, tmp_path):
    """The facts card is off by default, but stands in when a place has no usable photo."""
    world = FakeWorld({"island_community": {"places": ["Alpha Island"]}}, {"Alpha Island": "Oceania"})
    world.figures = ("12", "34", "56")
    world.brief_figures = " It has 12 boats, 34 houses and 56 goats."
    monkeypatch.setenv("PREVIEW_DIR", str(tmp_path))

    with world:
        monkeypatch.setenv("DRY_RUN", "true")
        assert await run_once() == 1
        monkeypatch.setenv("DRY_RUN", "false")
        assert await run_once() == 1

    post = world.posted[-1]
    assert post["image"].endswith("Alpha Island.png") and post["extra"] == ["alpha-island-facts.png"]
    assert world.facts_asked == 1  # picked for the preview, reused for the real post
    record = (tmp_path / "0001-alpha-island.md").read_text()
    assert "**Images on the first post: 2** (map card, facts card)" in record


async def test_a_place_with_no_image_is_skipped_and_the_next_one_posted(db):
    world = FakeWorld(
        {"island_community": {"places": ["Alpha Island", "Beta Island"]}},
        {"Alpha Island": "Oceania", "Beta Island": "Europe"},
    )
    real_map_card = world.map_card

    async def map_card(place_name, *args, **kwargs):
        # Alpha Island has no coordinates; neither place has photos or enough facts
        if place_name == "Alpha Island":
            return None
        return await real_map_card(place_name, *args, **kwargs)

    world.map_card = map_card
    with world:
        assert await run_once() == 1

    statuses = await _statuses(db)
    assert statuses["Alpha Island"] == "skipped"
    assert statuses["Beta Island"] == "posted"
    assert [p["image"] for p in world.posted] == ["/tmp/Beta Island.png"]


async def test_a_preview_from_before_the_long_post_format_is_written_again(db, monkeypatch):
    """A queued thread preview has no reply: the real run writes the place in the new format."""
    world = FakeWorld({"island_community": {"places": ["Alpha Island"]}}, {"Alpha Island": "Oceania"})
    with world:
        monkeypatch.setenv("DRY_RUN", "true")
        assert await run_once() == 1
        await db.execute(
            "UPDATE posts SET post_text = 'Old hook.', thread_parts = '[\"Old reply.\"]',"
            " reply_text = NULL"
        )
        monkeypatch.setenv("DRY_RUN", "false")
        assert await run_once() == 1

    assert world.written == ["Alpha Island", "Alpha Island"]
    assert world.posted[-1]["text"].startswith("Why do people live in Alpha Island?")
    assert world.posted[-1]["reply"].startswith("One more fact about Alpha Island.\n\nSources:")


_SCHEDULE_SEED = {
    "island_community": {"places": ["Alpha Island", "Beta Island"]},
    "exclave": {"places": ["Gamma Town", "Delta Town"]},
}
_SCHEDULE_REGIONS = {
    "Alpha Island": "Oceania", "Beta Island": "Asia", "Gamma Town": "Europe", "Delta Town": "Asia",
}  # fmt: skip


def _schedule(monkeypatch, text: str) -> None:
    schedule._SCHEDULE_PATH.write_text(text)
    monkeypatch.setattr(schedule, "today", lambda: date(2027, 1, 2))


async def test_the_scheduled_place_is_posted_before_the_queue(db, monkeypatch):
    with FakeWorld(_SCHEDULE_SEED, _SCHEDULE_REGIONS) as world:
        assert await run_once(posts=1, parallel=2) == 1  # leaves Gamma Town in the queue
        assert (await _statuses(db))["Gamma Town"] == "assessed"
        _schedule(monkeypatch, "days:\n  2027-01-02: Beta Island\n")
        assert await run_once(posts=1) == 1

    assert [_place(p) for p in world.posted] == ["Alpha Island", "Beta Island"]


async def test_a_scheduled_place_that_fails_a_gate_gives_way_to_a_spare(db, monkeypatch):
    _schedule(monkeypatch, "days:\n  2027-01-02: Beta Island\nspares: [Delta Town, Gamma Town]\n")
    with FakeWorld(_SCHEDULE_SEED, _SCHEDULE_REGIONS, no_angle=("Beta Island",)) as world:
        assert await run_once(posts=2) == 2

    assert [_place(p) for p in world.posted] == ["Delta Town", "Gamma Town"]
    assert (await _statuses(db))["Beta Island"] == "skipped"


async def test_a_random_pick_leaves_later_scheduled_places_alone(db, monkeypatch):
    _schedule(monkeypatch, "days:\n  2027-01-03: Alpha Island\n")
    with FakeWorld(_SCHEDULE_SEED, _SCHEDULE_REGIONS) as world:
        assert await run_once(posts=1) == 1

    assert _place(world.posted[0]) == "Beta Island"
    assert "Alpha Island" not in await _statuses(db)


async def test_a_previewed_scheduled_place_is_posted_as_previewed(db, monkeypatch):
    _schedule(monkeypatch, "days:\n  2027-01-02: Beta Island\n")
    with FakeWorld(_SCHEDULE_SEED, _SCHEDULE_REGIONS) as world:
        monkeypatch.setenv("DRY_RUN", "true")
        assert await run_once(posts=1) == 1
        monkeypatch.setenv("DRY_RUN", "false")
        assert await run_once(posts=1) == 1

    assert [_place(p) for p in world.posted] == ["Beta Island", "Beta Island"]
    assert world.written == ["Beta Island"]  # not written a second time


async def test_a_scheduled_title_not_in_the_seed_lists_is_ignored(db, monkeypatch):
    _schedule(monkeypatch, "days:\n  2027-01-02: Nowhere\n")
    with FakeWorld(_SCHEDULE_SEED, _SCHEDULE_REGIONS) as world:
        assert await run_once(posts=1) == 1

    assert _place(world.posted[0]) == "Alpha Island"
