"""Generate the daily post from the research and the editor's notes.

The account has X Premium, so a place is one post, laid out as a short hook, the place, up to
two numbered figures, a short story, a question about the place and a follow line, plus one short
reply with an extra fact and the sources, posted a few minutes later.
"""

import os
import re
import urllib.parse
from datetime import UTC, datetime

import anthropic
from pydantic import BaseModel, Field
from rich.console import Console

from pipeline import facts_card, llm
from pipeline.attribution import MAX_OUTLETS, name_outlets
from pipeline.map_card import MAX_MAP_NOTE
from pipeline.xtext import weighted_length

# The main post aims for this many characters, as X counts them. X shows about the first
# 280 before "Show more", so the hook has to work alone. Short posts get more reactions on X
# than long, list-heavy ones, so the sources go in the reply.
TARGET_POST_LENGTH = 700
# A draft over the target is sent back to be cut; on the last try it may run to this
MAX_LONG_POST_LENGTH = 900
# The hook is a punch line: a stranger reads it in a second. The writer aims for 70.
MAX_HOOK_LENGTH = 100
# The question that closes the main post
MAX_QUESTION_LENGTH = 140
# The reply's written fact, posted a few minutes after the main post
MAX_REPLY_LENGTH = 240
# The reply with its sources line; outlets are dropped from the end to stay under it
MAX_REPLY_WITH_SOURCES = 400
# How many times a draft that fails the format or fact check is sent back to the writer
MAX_REWRITES = 2
# Numbered figures in the main post
MAX_FACT_LINES = 2
# "Would you live here?" is the poll on the reply, so the main post ends on its own question
CLOSING = "Follow for a new impossible place every day, and why people stay."
# No hashtags, mentions or links: links cost many times more on X, and the tone is not promotional
# ("#2" for a number is fine: a hashtag starts with a letter)
_FORBIDDEN = re.compile(r"(?<!\w)(#[^\W\d]|@\w)|https?://", re.IGNORECASE)

console = Console()


class Draft(BaseModel):
    hook_options: list[str] = Field(
        default_factory=list,
        description=(
            "Three different candidate hooks, each a punch line built on a different"
            " surprising fact or angle. The best one goes in hook."
        ),
    )
    hook: str = Field(
        description=(
            f"The best of hook_options: a punch line of one or two very short sentences, under"
            f" {MAX_HOOK_LENGTH} characters (aim for 70), that sets up what a reader expects and"
            " then breaks it with one true fact, the surprise last. It must make sense to a"
            " stranger with no context. No place name needed."
        )
    )
    intro: str = Field(
        description='"[Place name], [one-line description]." One sentence: what and where it is.'
    )
    facts: list[str] = Field(
        description=(
            f"Up to {MAX_FACT_LINES} figures from the brief, each with what it counts, in a few"
            ' words, without numbering: "9,300 mm of rain in July 1861".'
        )
    )
    history: str = Field(
        description=(
            "2 or 3 sentences: why people stay, and why the place began if that explains it, as a"
            " small story with one vivid human or historical detail, not a list of dates."
        )
    )
    question: str = Field(
        description=(
            f"One question about this place's story, at most {MAX_QUESTION_LENGTH} characters,"
            " that gives a reader something to answer or argue about. Not 'Would you live"
            " here?'."
        )
    )
    map_note: str = Field(
        default="",
        description=(
            f"A label for the map card, at most {MAX_MAP_NOTE} characters, that says what a map"
            " of the place shows that is odd: 'Cut off from Angola by a strip of DR Congo'."
            " Empty when a map shows nothing odd."
        ),
    )
    reply: str = Field(
        description=(
            f"The follow-up reply, at most {MAX_REPLY_LENGTH} characters: one extra"
            " fact from the brief that is not in the main post."
        )
    )
    sources: list[int] = Field(
        default_factory=list,
        description=(
            "The numbers of the web sources ([1], [2], ...) whose facts appear in the post or"
            " the reply. Leave out sources you did not use."
        ),
    )

    def body(self) -> str:
        """The written part of the main post: everything before the sources line."""
        lines = [f"{i}. {f.strip()}" for i, f in enumerate(self.facts, start=1)]
        intro = "\n".join([self.intro.strip(), *lines])
        parts = [self.hook.strip(), intro, self.history.strip(), self.question.strip()]
        return "\n\n".join(p for p in parts if p)


_SYSTEM = f"""\
You write for "Why Do People Live Here?", an X account that explains, one place at a \
time, why people stay in a place that seems impossible to live in. Readers are curious \
generalists scrolling a feed: the first line has to make them stop, then the post leaves them \
knowing the real reason people are there.

Voice: factual, curious, plain and a little dry. Prefer a concrete number, name or object to an \
adjective. No hype, no hashtags, no @mentions, no links, no emojis, no tourism-brochure \
language, and no engagement bait ("like if...", "you won't believe").

Accuracy: use only facts stated in the research brief. The brief's source tags ([W], \
[1], ...) are for your reference — never reproduce them. If the brief marks a claim as \
disputed, either leave it out or say it is disputed. The editor's notes tell you what \
is strongest in the brief; build on those. Also list the numbers of the web sources whose \
facts you used: the post names them, so readers can check the right place.

Scope: a figure is only true for the place and time it was measured. When the brief gives a \
count or statistic with its area or year, keep both ("the 2011 census counted 27,458 vacant \
houses in Bhilai Nagar"), and do not stretch what a source saw: "some blocks in Sector 6" must \
not become "whole blocks" or "the city".

The post is one short post, laid out like this:

It is one of the wettest towns on Earth. In winter, it buys water by the truck.

Sohra (Cherrapunji), a town on a plateau in Meghalaya, India.
1. 9,300 mm of rain in a single month (July 1861)
2. 3,500 steps down to the living root bridges

[2-3 sentences: the story of why people live there]

So why do 14,000 people stay on a plateau that floods in July and dries out by January?

Code adds a follow line after it, and puts the sources in the reply. You write the parts:
- hook_options: three different candidate hooks, each built on a different fact or angle.
- hook: the best of the three. A punch line: one or two very short sentences, under \
{MAX_HOOK_LENGTH} characters in all (aim for 70), built on the single most surprising, counterintuitive fact \
about the place. X shows only about the first 280 characters before "Show more", so it must stop a \
stranger who has never heard of the place, with no context. How to make it land:
  - Set up what the reader expects, then break it: "This town has a jet service every day. It \
has no road."
  - Put the surprise in the last few words, and stop there. Do not explain it; the story does that.
  - Use short, everyday words and one fact. No sub-clauses, no list, no date unless the date is \
the surprise, and at most one number.
  - Say it out loud: if you would need a breath in the middle, it is too long.
  - The punch comes from the fact, never from exaggeration. Keep a qualifier the brief gives \
("about", "one of the"); if a line only works without it, use another fact. No teasing ("here's \
why", "you'd never guess") and no question.
  When the oddity can be seen on a map (a border, an exclave, a cut-off strip of land), you \
may open with "Look at a map of ..." and point at it, but not by habit.
- intro: "[Place name], [one-line description]": what it is and where, in a few words. Not \
coordinates.
- facts: up to {MAX_FACT_LINES}, each a figure from the brief and what it counts, in a few words. \
Pick the figures a stranger would repeat: a count, a price, a distance, a temperature, a \
population. Not a founding or incorporation date. Copy each figure exactly as the brief gives \
it; do not calculate, convert or round, and keep its qualifier ("up to", "about") and its area \
and year. Skip a figure the brief marks as disputed or gives conflicting values for, and a \
prediction or deadline whose date has passed. Do not repeat the hook's figure. With fewer good \
figures, write fewer; never pad.
- history: 2 or 3 sentences answering why people stay: the work, family, land or belief that \
keeps them there today, and why the place began when that explains it. Say what people there do, \
not only what happened to them. Tell it as a small story with one vivid human or \
historical detail (a person, an object, a decision), not a list of dates. End on the strongest \
fact, not a summary.
- question: one question about this place's story that a reader could answer, argue about or \
quote, at most {MAX_QUESTION_LENGTH} characters. It may use a fact from the post, and any fact \
in it must be in the brief. Not "Would you live here?" (the reply carries that as a poll), and \
no "like if" or "follow if".
- map_note: only when the place's oddity can be seen on a map (an exclave, an enclave, a \
border, a cut-off strip of land, an island far from anything), a label of at most \
{MAX_MAP_NOTE} characters that points at it: "Cut off from Angola by a strip of DR Congo", "A \
Spanish town surrounded by France". The card shades the place's country and shows a \
close-up of a small exclave or island. Every fact in it must be in the brief. Leave it empty \
otherwise; most places have none.
- reply: one extra detail from the brief that is not in the main post, at most \
{MAX_REPLY_LENGTH} characters. One or two sentences, no question, no call to follow. The reply \
gets far fewer views than the post: put the strongest material in the post, never save it for \
the reply.

Keep the whole post, with the follow line, under about {TARGET_POST_LENGTH} characters. The \
brief will hold far more good material than fits: choosing what to leave out is the job."""


class UnsupportedClaim(BaseModel):
    post: int = Field(description="Which post the claim is in, counting from 1.")
    claim: str = Field(description="The claim, quoted from the post.")
    problem: str = Field(description="What the brief says instead, or that it says nothing.")


class FactCheck(BaseModel):
    unsupported: list[UnsupportedClaim] = Field(
        description="Every claim the brief does not support. Empty if the draft is clean."
    )


_FACT_CHECK_SYSTEM = """\
You are fact-checking a draft post (with its short reply, and a map label when there is one) against the research brief it was written from. The \
brief is the only permitted source: a claim counts as supported only if the brief \
states it. Your own knowledge of the place does not count, in either direction.

Go through the draft one claim at a time — every number, date, name, place, quotation \
and statement of cause. Report a claim when:
- the brief does not state it;
- it differs from the brief: a different figure, date, name or spelling, or a quotation \
that is not word for word;
- it is stronger than the brief: "about" or "up to" dropped, a range narrowed to one \
number, "is said to" turned into fact;
- the brief marks it as disputed or uncertain and the draft states it flatly;
- it widens the scope: "whole", "all", "most" or "every" where the brief says some or one; a \
figure given for one area or year presented as if it covered another; or a count or statistic \
stripped of the area or year the brief gives for it.

Do not report: rounding the brief itself would accept (1,412 km as "about 1,400 km"), \
plain rewording, the framing of the post's closing question (check only the facts in it), \
or the absence of source tags, which the writer is told to leave out.

For each problem give the post number, the claim as written, and what the brief says \
instead. If the draft is clean, return an empty list."""


def _source_link_enabled() -> bool:
    """Whether the sources line links to the Wikipedia article (SOURCE_LINK=true).

    Off by default: X charges many times more for a post containing a link than for
    a plain one, so the source is named in text instead.
    """
    return os.getenv("SOURCE_LINK", "false").strip().lower() in {"1", "true", "yes"}


def sources_line(wikipedia_url: str, outlets: list[str] | None = None) -> str:
    """The sources line: the Wikipedia article, then at most MAX_OUTLETS other outlets.

    "Sources: Wikipedia, “Title”; Outlet; Outlet", or "Source: ..." with the article alone.
    """
    if _source_link_enabled():
        article = wikipedia_url
    else:
        title = urllib.parse.unquote(wikipedia_url.rstrip("/").split("/wiki/")[-1])
        article = f"Wikipedia, “{title.replace('_', ' ')}”"
    names = list(outlets or [])[:MAX_OUTLETS]
    return f"Sources: {'; '.join([article, *names])}" if names else f"Source: {article}"


def assemble(body: str) -> str:
    """The main post: the written body, then the follow line."""
    return f"{body}\n\n{CLOSING}"


def reply_with_sources(reply: str, wikipedia_url: str, outlets: list[str] | None = None) -> str:
    """The reply: its written fact, then the sources line.

    Outlets are dropped from the end of the sources line while the reply is over
    MAX_REPLY_WITH_SOURCES; the Wikipedia article always stays.
    """
    names = list(outlets or [])[:MAX_OUTLETS]
    while True:
        text = f"{reply.strip()}\n\n{sources_line(wikipedia_url, names)}"
        if not names or weighted_length(text) <= MAX_REPLY_WITH_SOURCES:
            return text
        names.pop()


def _format_problem(
    draft: Draft, raw_research: str | None = None, max_length: int = TARGET_POST_LENGTH
) -> str | None:
    """Why this draft can't be posted as written, or None if it can.

    With the brief, each numbered figure must also appear in it as a whole number, exactly
    as written. The fact check reads the same lines afterwards; this is the check that does
    not depend on a model.
    """
    length = weighted_length(assemble(draft.body()))
    if length > max_length:
        return f"the main post was {length} characters (the limit is {max_length}); cut it"
    if (hook := weighted_length(draft.hook.strip())) > MAX_HOOK_LENGTH:
        return (
            f"the hook was {hook} characters (the limit is {MAX_HOOK_LENGTH}); use one clean"
            " fact in a shorter sentence"
        )
    question = draft.question.strip()
    if not question.endswith("?"):
        return "the post must end on one question about the place"
    if (asked := weighted_length(question)) > MAX_QUESTION_LENGTH:
        return f"the question was {asked} characters (the limit is {MAX_QUESTION_LENGTH})"
    if "would you live here" in question.lower():
        return 'the question was "Would you live here?"; ask one about this place\'s story'
    if not draft.reply.strip():
        return "the reply was empty"
    if (reply := weighted_length(draft.reply)) > MAX_REPLY_LENGTH:
        return f"the reply was {reply} characters (the limit is {MAX_REPLY_LENGTH})"
    if len(draft.facts) > MAX_FACT_LINES:
        return f"it had {len(draft.facts)} numbered facts (the limit is {MAX_FACT_LINES})"
    if (note := len(draft.map_note.strip())) > MAX_MAP_NOTE:
        return f"the map label was {note} characters (the limit is {MAX_MAP_NOTE})"
    if any(_FORBIDDEN.search(t) for t in (draft.body(), draft.reply, draft.map_note)):
        return "it had a hashtag, an @mention or a link; remove it"
    if raw_research is not None:
        for line in draft.facts:
            if not facts_card._digits_in_brief(line, raw_research):
                return (
                    f'the numbered fact "{line}" has no figure, or a figure the brief does not'
                    " give in those digits. Copy it exactly from the brief, or drop the line"
                )
    return None


async def check_facts(place_name: str, raw_research: str, posts: list[str]) -> list[UnsupportedClaim]:
    """Compare a draft with its research brief; returns the claims the brief does not support."""
    draft = "\n\n".join(f"Post {i}: {post}" for i, post in enumerate(posts, start=1))
    user = (
        f"Place: {place_name}\n\n"
        f"<research_brief>\n{raw_research}\n</research_brief>\n\n"
        f"<draft>\n{draft}\n</draft>"
    )
    result = await llm.parse(system=_FACT_CHECK_SYSTEM, user=user, output_format=FactCheck)
    return result.unsupported


async def write(place_name: str, raw_research: str, writer_notes: str | None) -> Draft:
    """Write the main post's body and the reply for a place, and the sources used.

    A draft has to pass two checks before it is returned: the format limits, checked
    in code, and a fact check of every claim (main post and reply) against the research
    brief. A draft that fails is sent back with the reasons, up to MAX_REWRITES times; if it
    still fails, ValueError is raised and the place is not posted. A main post over
    TARGET_POST_LENGTH is sent back to be cut, but on the last try is accepted up to
    MAX_LONG_POST_LENGTH.
    """
    user = (
        f"Place: {place_name}\nToday's date: {datetime.now(UTC):%-d %B %Y}\n\n"
        f"<research_brief>\n{raw_research}\n</research_brief>\n\n"
        f"<editor_notes>\n{writer_notes or '(none)'}\n</editor_notes>"
    )
    prompt = user
    for attempt in range(MAX_REWRITES + 1):
        draft = await llm.parse(system=_SYSTEM, user=prompt, output_format=Draft)
        limit = MAX_LONG_POST_LENGTH if attempt == MAX_REWRITES else TARGET_POST_LENGTH

        if issue := _format_problem(draft, raw_research, limit):
            feedback = f"Your previous draft broke the format: {issue}. Fix it."
        else:
            posts = [draft.body(), draft.reply]
            if draft.map_note.strip():
                posts.append(draft.map_note.strip())
            unsupported = await check_facts(place_name, raw_research, posts)
            if not unsupported:
                if attempt:
                    console.log(f"[writer] {place_name}: passed after {attempt} rewrite(s)")
                return draft
            issue = "; ".join(f'post {c.post}: "{c.claim}" ({c.problem})' for c in unsupported)
            console.log(f"[writer] {place_name}: fact check found {len(unsupported)} problem(s)")
            feedback = (
                "A fact-checker compared your previous draft with the research brief and found"
                " claims the brief does not support (post 1 is the main post, post 2 the reply,"
                " post 3 the map label)."
                " Correct each one to match the brief, or cut it. Do not add new claims while"
                " fixing these.\n"
                + "\n".join(
                    f'- Post {c.post}: "{c.claim}" — {c.problem}' for c in unsupported
                )
            )
        previous = f"{draft.body()}\n\nReply: {draft.reply}"
        if draft.map_note.strip():
            previous += f"\n\nMap label: {draft.map_note.strip()}"
        prompt = f"{user}\n\n{feedback}\n\n<previous_draft>\n{previous}\n</previous_draft>"

    raise ValueError(f"Post for {place_name} still failing after {MAX_REWRITES} rewrites: {issue}")


async def run_content_generation(db_pool, candidate_id: int) -> dict:
    """Write the content for a candidate.

    Returns {"post_text": the whole main post, "thread_parts": None (kept for posts from
    before the long-post format), "reply_text": the short reply with the sources line, "sources": names of the
    outlets whose facts were used, "facts": the figures for the key-facts card, or None}.
    """
    row = await db_pool.fetchrow(
        """
        SELECT c.place_name, c.wikipedia_url,
               (SELECT raw_research FROM research WHERE candidate_id = c.id
                 ORDER BY researched_at DESC LIMIT 1) AS raw_research,
               (SELECT web_sources FROM research WHERE candidate_id = c.id
                 ORDER BY researched_at DESC LIMIT 1) AS web_sources,
               (SELECT writer_notes FROM assessments WHERE candidate_id = c.id
                 ORDER BY assessed_at DESC LIMIT 1) AS writer_notes
        FROM candidates c
        WHERE c.id = $1
        """,
        candidate_id,
    )
    draft = await write(row["place_name"], row["raw_research"], row["writer_notes"])
    sources = await name_outlets(draft.sources, row["web_sources"] or [])
    return {
        "post_text": assemble(draft.body()),
        "thread_parts": None,
        "reply_text": reply_with_sources(draft.reply, row["wikipedia_url"], sources),
        "sources": sources,
        "facts": await card_facts(row["place_name"], row["raw_research"]),
        "map_note": draft.map_note.strip() or None,
    }


async def card_facts(place_name: str, raw_research: str, force: bool = False) -> list[dict] | None:
    """Facts for the key-facts card. The post is already written, so a failure here only
    costs the card, never the post.

    Skipped while the card is switched off, unless `force`: the publisher asks for the card
    as the second image when a place has no photo that passes.
    """
    if not (force or facts_card.enabled()):
        return None
    try:
        return await facts_card.select_facts(place_name, raw_research)
    except (llm.LLMRefusalError, anthropic.APIError, RuntimeError, ValueError) as exc:
        console.log(f"[facts_card] {place_name}: no card ({type(exc).__name__})")
        return None
