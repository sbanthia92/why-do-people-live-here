"""Tests for pipeline.content_generator and X post length."""

from unittest.mock import AsyncMock, patch

import pytest

from pipeline.content_generator import (
    CLOSING,
    MAX_HOOK_LENGTH,
    MAX_LONG_POST_LENGTH,
    MAX_REPLY_WITH_SOURCES,
    MAX_REWRITES,
    TARGET_POST_LENGTH,
    Draft,
    FactCheck,
    UnsupportedClaim,
    _format_problem,
    assemble,
    reply_with_sources,
    run_content_generation,
    sources_line,
    write,
)
from pipeline.xtext import weighted_length

_URL = "https://en.wikipedia.org/wiki/Testville"
_BRIEF = "The 2011 census counted 280 people [W]. Milk cost $12.69 a gallon in 2019 [3]. It is 1,412 km away [W]."
_ARGS = ("Testville", _BRIEF, "Lead with the ferry.")
_CLEAN = FactCheck(unsupported=[])


def _draft(**changes) -> Draft:
    fields = {
        "hook": "An island with no harbour still gets its milk by boat.",
        "intro": "Testville, a village on a rock in the South Atlantic.",
        "facts": ["280 people (2011 census)", "1,412 km away"],
        "history": "Whalers settled it. Their families stayed for the fishing.",
        "question": "Would you pay $12.69 for milk to stay?",
        "reply": "Milk cost $12.69 a gallon there in 2019.",
        "sources": [],
    }
    return Draft(**{**fields, **changes})


def _flagged(post: int = 1, claim: str = "founded in 1850") -> FactCheck:
    return FactCheck(
        unsupported=[UnsupportedClaim(post=post, claim=claim, problem="the brief says 1858")]
    )


def _parse(*replies) -> AsyncMock:
    return AsyncMock(side_effect=list(replies))


def _calls(parse: AsyncMock) -> list[str]:
    return [c.kwargs["output_format"].__name__ for c in parse.call_args_list]


def test_the_main_post_is_laid_out_like_the_example():
    post = assemble(_draft().body())
    assert post == (
        "An island with no harbour still gets its milk by boat.\n\n"
        "Testville, a village on a rock in the South Atlantic.\n"
        "1. 280 people (2011 census)\n"
        "2. 1,412 km away\n\n"
        "Whalers settled it. Their families stayed for the fishing.\n\n"
        "Would you pay $12.69 for milk to stay?\n\n"
        "Follow for a new impossible place every day, and why people stay."
    )
    assert post.endswith(CLOSING)
    assert "Sources" not in post  # the sources go in the reply


def test_the_reply_carries_the_sources(monkeypatch):
    monkeypatch.delenv("SOURCE_LINK", raising=False)
    assert reply_with_sources(" Milk is $12.69. ", _URL, ["Example News"]) == (
        "Milk is $12.69.\n\nSources: Wikipedia, “Testville”; Example News"
    )


def test_sources_line_names_without_a_link_by_default(monkeypatch):
    """A post containing a link costs far more on X, so the link is opt-in."""
    monkeypatch.delenv("SOURCE_LINK", raising=False)
    encoded = "https://en.wikipedia.org/wiki/Shell%2C_Ecuador"
    assert sources_line(encoded) == "Source: Wikipedia, “Shell, Ecuador”"
    assert sources_line(_URL, ["One", "Two", "Three", "Four"]) == (
        "Sources: Wikipedia, “Testville”; One; Two; Three"
    )
    monkeypatch.setenv("SOURCE_LINK", "true")
    assert sources_line(_URL) == f"Source: {_URL}"


def test_outlets_are_dropped_from_the_end_to_keep_the_reply_short(monkeypatch):
    monkeypatch.delenv("SOURCE_LINK", raising=False)
    reply = "x" * 280
    text = reply_with_sources(reply, _URL, ["A" * 40, "B" * 40, "C" * 40])
    assert weighted_length(text) <= MAX_REPLY_WITH_SOURCES
    assert "A" * 40 in text and "C" * 40 not in text
    # The article itself always stays
    assert "Wikipedia, “Testville”" in reply_with_sources("x" * 2000, _URL, ["A"])


async def test_every_draft_is_fact_checked_against_the_brief_with_its_reply() -> None:
    parse = _parse(_draft(), _CLEAN)
    with patch("pipeline.content_generator.llm.parse", new=parse):
        assert await write(*_ARGS) == _draft()

    assert _calls(parse) == ["Draft", "FactCheck"]
    check = parse.call_args_list[1].kwargs["user"]
    assert f"<research_brief>\n{_BRIEF}\n</research_brief>" in check
    assert "Post 1: An island with no harbour" in check
    assert "Post 2: Milk cost $12.69 a gallon there in 2019." in check


async def test_unsupported_claim_is_sent_back_with_the_reason() -> None:
    fixed = _draft(history="Founded in 1858.")
    parse = _parse(_draft(), _flagged(), fixed, _CLEAN)
    with patch("pipeline.content_generator.llm.parse", new=parse):
        assert await write(*_ARGS) == fixed

    assert _calls(parse) == ["Draft", "FactCheck", "Draft", "FactCheck"]
    rewrite = parse.call_args_list[2].kwargs["user"]
    assert '- Post 1: "founded in 1850" — the brief says 1858' in rewrite
    assert "<previous_draft>\nAn island with no harbour" in rewrite
    assert "Reply: Milk cost" in rewrite


async def test_draft_that_keeps_failing_the_fact_check_is_not_posted() -> None:
    replies = [r for _ in range(MAX_REWRITES + 1) for r in (_draft(), _flagged())]
    parse = _parse(*replies)
    with (
        patch("pipeline.content_generator.llm.parse", new=parse),
        pytest.raises(ValueError, match="still failing after 2 rewrites.*founded in 1850"),
    ):
        await write(*_ARGS)
    assert parse.await_count == 2 * (MAX_REWRITES + 1)


async def test_over_long_post_is_sent_back_and_allowed_a_little_over_on_the_last_try() -> None:
    long = _draft(history="word " * 100)  # about 800 characters in all
    assert TARGET_POST_LENGTH < weighted_length(assemble(long.body())) < MAX_LONG_POST_LENGTH
    parse = _parse(long, long, long, _CLEAN)
    with patch("pipeline.content_generator.llm.parse", new=parse):
        assert await write(*_ARGS) == long

    # Two sent back without a fact check, then accepted at the last try
    assert _calls(parse) == ["Draft", "Draft", "Draft", "FactCheck"]
    assert f"(the limit is {TARGET_POST_LENGTH}); cut it" in parse.call_args_list[1].kwargs["user"]


def test_the_reply_must_fit_240_characters_and_exist():
    assert "the reply was 241 characters" in _format_problem(_draft(reply="x" * 241), _BRIEF)
    assert "the reply was empty" in _format_problem(_draft(reply=" "), _BRIEF)
    assert _format_problem(_draft(reply="x" * 240), _BRIEF) is None


@pytest.mark.parametrize(
    "text", ["Visit #Testville", "Thanks @someone", "More at https://example.org"]
)
def test_no_hashtags_mentions_or_links(text):
    assert "hashtag" in _format_problem(_draft(history=text), _BRIEF)
    assert "hashtag" in _format_problem(_draft(reply=text), _BRIEF)


def test_a_number_sign_before_a_digit_is_not_a_hashtag():
    assert _format_problem(_draft(history="Plot #2 is the church; the shop opens at 9."), _BRIEF) is None


async def test_run_content_generation_assembles_the_post_and_keeps_the_reply(monkeypatch) -> None:
    monkeypatch.setenv("FACTS_CARD", "true")
    monkeypatch.delenv("SOURCE_LINK", raising=False)
    pool = AsyncMock()
    pool.fetchrow.return_value = {
        "place_name": "Testville",
        "wikipedia_url": _URL,
        "raw_research": "Brief [W].",
        "writer_notes": "Lead with the ferry.",
        "web_sources": [],
    }
    facts = [{"figure": "96", "caption": "villages"}] * 3
    draft = _draft(sources=[2, 1, 9])
    with (
        patch("pipeline.content_generator.write", new=AsyncMock(return_value=draft)) as gen,
        patch(
            "pipeline.content_generator.name_outlets",
            new=AsyncMock(return_value=["Example News", "Britannica"]),
        ) as name,
        patch("pipeline.facts_card.select_facts", new=AsyncMock(return_value=facts)),
    ):
        content = await run_content_generation(pool, 1)

    assert content == {
        "post_text": assemble(draft.body()),
        "thread_parts": None,
        "reply_text": (
            "Milk cost $12.69 a gallon there in 2019.\n\n"
            "Sources: Wikipedia, “Testville”; Example News; Britannica"
        ),
        "sources": ["Example News", "Britannica"],
        "facts": facts,
        "map_note": None,
    }
    assert "Sources" not in content["post_text"]
    assert name.call_args.args[0] == [2, 1, 9]  # the numbers the writer said it used
    assert gen.call_args.args == ("Testville", "Brief [W].", "Lead with the ferry.")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hello", 5),
        ("−13.5 °C in Oymyakon", 21),  # the true minus sign (U+2212) counts double
        ("“quoted” — dash", 15),  # curly quotes and em dash count once each
        ("🙂", 2),  # emoji count double
        ("東京", 4),  # CJK counts double
        ("See https://en.wikipedia.org/wiki/A_very_long_article_title_indeed now", 31),
    ],
)
def test_weighted_length_counts_like_x(text: str, expected: int) -> None:
    assert weighted_length(text) == expected


def test_the_prompts_ask_for_scope_and_the_check_rejects_widened_claims() -> None:
    from pipeline.content_generator import _FACT_CHECK_SYSTEM, _SYSTEM

    assert "area or year" in _SYSTEM and "web sources whose" in _SYSTEM.replace("\n", " ")
    assert "No hype, no hashtags, no @mentions" in _SYSTEM
    assert "counterintuitive" in _SYSTEM
    assert "widens the scope" in _FACT_CHECK_SYSTEM
    assert "stripped of the area or year" in _FACT_CHECK_SYSTEM.replace("\n", " ")


async def test_a_failing_facts_step_costs_the_card_not_the_post(monkeypatch) -> None:
    from pipeline.content_generator import card_facts
    from pipeline.llm import LLMRefusalError

    with patch("pipeline.facts_card.select_facts", new=AsyncMock(side_effect=LLMRefusalError("no"))):
        assert await card_facts("Testville", "Brief.") is None

    monkeypatch.setenv("FACTS_CARD", "false")
    select = AsyncMock()
    with patch("pipeline.facts_card.select_facts", new=select):
        assert await card_facts("Testville", "Brief.") is None
    select.assert_not_called()  # switched off: no model call, no cost

    # Asked for as the fallback second image, it is picked even while switched off
    select = AsyncMock(return_value=[{"figure": "1", "caption": "c"}] * 3)
    with patch("pipeline.facts_card.select_facts", new=select):
        assert await card_facts("Testville", "Brief.", force=True)
    select.assert_awaited_once()


def test_numbered_figures_must_be_in_the_brief_digit_for_digit():
    assert _format_problem(_draft(), _BRIEF) is None

    # "80" is only inside "280", and 1,400 is a rounding the brief does not give
    assert '"80% of homes lack water"' in _format_problem(_draft(facts=["80% of homes lack water"]), _BRIEF)
    assert '"1,400 km away"' in _format_problem(_draft(facts=["1,400 km away"]), _BRIEF)
    # A numbered line has to carry a figure
    assert "has no figure" in _format_problem(_draft(facts=["Very far from anywhere"]), _BRIEF)


def test_at_most_two_numbered_facts_and_none_is_fine():
    three = _draft(facts=["280 people", "$12.69 milk", "1,412 km away"])
    assert "3 numbered facts" in _format_problem(three, _BRIEF)
    assert _format_problem(_draft(facts=[]), _BRIEF) is None


async def test_a_figure_not_in_the_brief_is_sent_back_before_the_fact_check():
    bad = _draft(facts=["1,400 km away"])
    good = _draft(facts=["1,412 km away"])
    parse = _parse(bad, good, _CLEAN)
    with patch("pipeline.llm.parse", new=parse):
        assert await write("Testville", _BRIEF, None) == good

    # Draft, rewrite, then one fact check: the bad draft never reached the fact checker
    assert parse.await_count == 3
    assert "Copy it exactly from the brief" in parse.await_args_list[1].kwargs["user"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("About 6.0 km southwest of Edson", "About 6 km southwest of Edson"),
        ("1,200.00 people", "1,200 people"),
        ("-40.0 °C", "-40 °C"),
        ("6.05 km and 0.5 m", "6.05 km and 0.5 m"),  # real decimals stay
        ("6.50 km", "6.50 km"),
        ("version 1.0.2 and 10.01.2020", "version 1.0.2 and 10.01.2020"),
        ("It ended in 1918.0 was", "It ended in 1918 was"),
        ("Done in 2010. Then", "Done in 2010. Then"),
    ],
)
def test_tidy_numbers_drops_only_zero_decimals(text, expected):
    from pipeline.xtext import tidy_numbers

    assert tidy_numbers(text) == expected


def test_the_hook_must_be_short():
    assert "the hook was" in _format_problem(_draft(hook="x" * (MAX_HOOK_LENGTH + 1)), _BRIEF)
    assert _format_problem(_draft(hook="x" * MAX_HOOK_LENGTH), _BRIEF) is None


@pytest.mark.parametrize(
    ("question", "problem"),
    [
        ("A statement, not a question.", "end on one question"),
        ("Would you live here?", "Would you live here"),
        ("Why " + "x" * 140 + "?", "the question was 145 characters"),
    ],
)
def test_the_post_ends_on_its_own_short_question(question, problem):
    assert problem in _format_problem(_draft(question=question), _BRIEF)


def test_the_prompt_asks_for_three_hooks_and_the_best_material_in_the_post():
    from pipeline.content_generator import _SYSTEM

    text = _SYSTEM.replace("\n", " ")
    assert "three different candidate hooks" in text
    assert "never save it for the reply" in text
    assert "Look at a map of" in text and "not by habit" in text


def test_the_hook_is_a_short_true_punch_line():
    from pipeline.content_generator import _SYSTEM

    text = _SYSTEM.replace("\n", " ")
    assert MAX_HOOK_LENGTH == 100
    assert "Set up what the reader expects, then break it" in text
    assert "never from exaggeration" in text


def test_the_map_label_is_short_and_checked_with_the_post():
    from pipeline.map_card import MAX_MAP_NOTE

    assert _format_problem(_draft(map_note="x" * MAX_MAP_NOTE), _BRIEF) is None
    assert "the map label was" in _format_problem(_draft(map_note="x" * (MAX_MAP_NOTE + 1)), _BRIEF)
    assert "hashtag" in _format_problem(_draft(map_note="#Testville"), _BRIEF)


async def test_a_map_label_goes_to_the_fact_check_as_post_3() -> None:
    labelled = _draft(map_note="1,412 km from anywhere")
    parse = _parse(labelled, _CLEAN)
    with patch("pipeline.content_generator.llm.parse", new=parse):
        assert await write(*_ARGS) == labelled
    assert "Post 3: 1,412 km from anywhere" in parse.call_args_list[1].kwargs["user"]

    # Without one, only the post and the reply are checked
    parse = _parse(_draft(), _CLEAN)
    with patch("pipeline.content_generator.llm.parse", new=parse):
        await write(*_ARGS)
    assert "Post 3" not in parse.call_args_list[1].kwargs["user"]
