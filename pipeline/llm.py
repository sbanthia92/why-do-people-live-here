"""Shared Claude client and request helpers for the pipeline's LLM steps."""

import asyncio
import weakref
from typing import TypeVar

import anthropic
from pydantic import BaseModel
from rich.console import Console

from pipeline import costs

console = Console()

MODEL = "claude-opus-5-5"
# Web search is most of what a place costs: each search call reads tens of thousands
# of tokens of web pages. Finding and quoting sources needs less judgement than the
# brief, the editor's gates or the writing, so it runs on the cheaper model.
SEARCH_MODEL = "claude-sonnet-5-5"
# Looking at a photo and saying what it shows is simple work, so it runs on the cheapest model.
# The stronger model is the reference the photo check can be compared against.
# The cheapest model, for small jobs that need little judgement
CHEAP_MODEL = "claude-haiku-5-5"
PHOTO_MODEL = CHEAP_MODEL
PHOTO_REFERENCE_MODEL = SEARCH_MODEL
# Choosing a lead picture is a matter of taste, which the cheapest model is weak at. A place
# sends at most six small pictures, so the stronger one still costs about a cent.
SATELLITE_MODEL = SEARCH_MODEL
# Models that have no server-side fallback after a safety refusal: sending `fallbacks` to them
# either changes nothing or is rejected, so it is left off.
_NO_FALLBACK = {CHEAP_MODEL}
# US dollars per million tokens (input, output), from Anthropic's price list on
# 2026-09-25. Only used to print an estimate; update when prices change.
# Haiku's price is for prompts of up to 100,000 tokens, which every request here is.
_PRICES = {MODEL: (4.00, 20.00), SEARCH_MODEL: (2.00, 10.00), PHOTO_MODEL: (0.10, 0.50)}
# US dollars per web search, from Anthropic's price list. Charged on top of the tokens the
# search reads. Update when prices change.
_SEARCH_FEE_USD = 0.01
# What each structured request is for, named in the cost report
_STAGES = {
    "ResearchSummary": "brief",
    "Assessment": "gates",
    "Posts": "writing",
    "FactCheck": "fact check",
    "PhotoVerdict": "photo check",
    "SatelliteVerdict": "satellite check",
    "AerialDetails": "aerial details",
    "KeyFacts": "facts card",
    "OutletNames": "source names",
}
# Lets the API re-run a safety-declined request on Anthropic's recommended fallback
# model inside the same call, instead of handing us a refusal.
_BETAS = ["server-side-fallback-2026-07-01"]
_MAX_TOKENS = 16000
# A server-tool turn can pause after ~10 internal iterations; resume at most this often
_MAX_PAUSE_RESUMES = 3

# Candidates are researched in parallel and each fans out into several searches;
# this caps how many Claude requests are in flight at once.
_MAX_CONCURRENT_REQUESTS = 6
# The basic search tool, deliberately. The newer web_search_20260209 runs searches from
# inside a code sandbox: failed sandbox attempts used up the search budget, and the text
# came back with empty citation lists, so no sources could be extracted from it.
_WEB_SEARCH_TOOL = {
    "type": "web_search_20250305",
    "name": "web_search",
    # The Wikipedia article is already in hand, and these sources have to be independent
    # of it. That rules out Wikipedia and the sites that copy or rewrite it: citing a
    # mirror would let a claim "corroborate" itself.
    "blocked_domains": [
        "wikipedia.org",
        "wikimedia.org",
        "wikidata.org",
        "wikiwand.com",
        "kiddle.co",
        "grokipedia.com",
        "wikimili.com",
        "alchetron.com",
        "dbpedia.org",
        "everybodywiki.com",
    ],
}

T = TypeVar("T", bound=BaseModel)

# Tokens used so far in this process, per model: [input, output, requests]
_usage: dict[str, list[int]] = {}
# Web searches run so far in this process, each charged _SEARCH_FEE_USD on top of tokens
_searches = 0


def _record_usage(response, stage: str = "other") -> None:
    global _searches
    usage = response.usage
    tokens_in = (
        (usage.input_tokens or 0)
        + (getattr(usage, "cache_creation_input_tokens", None) or 0)
        + (getattr(usage, "cache_read_input_tokens", None) or 0)
    )
    # response.model is the model that actually answered (a fallback, if one stepped in)
    totals = _usage.setdefault(response.model, [0, 0, 0])
    totals[0] += tokens_in
    totals[1] += usage.output_tokens or 0
    totals[2] += 1
    searches = getattr(getattr(usage, "server_tool_use", None), "web_search_requests", 0)
    if isinstance(searches, int):
        _searches += searches

    candidate = costs.current_candidate.get()
    if candidate is None:
        return
    # A fallback model not in the table is priced as the main model
    price_in, price_out = _PRICES.get(response.model, _PRICES[MODEL])
    tokens_out = usage.output_tokens or 0
    costs.add(
        candidate,
        stage,
        response.model,
        tokens_in / 1e6 * price_in + tokens_out / 1e6 * price_out,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
    )
    if isinstance(searches, int) and searches:
        costs.add(candidate, "search fee", "web_search", searches * _SEARCH_FEE_USD, requests=searches)


def usage_summary(show_cost: bool = True) -> str:
    """What this process has spent on Claude so far, as a few printable lines.

    The dollar figure is an estimate from token counts. It leaves out the per-search
    fee Anthropic charges for web search, and any model not in the price table.
    `show_cost=False` leaves dollars out, for logs that other people can read.
    """
    if not _usage:
        return "Claude usage: no requests made."
    lines, total = [], 0.0
    for model, (tokens_in, tokens_out, requests) in sorted(_usage.items()):
        line = f"  {model}: {requests} requests, {tokens_in:,} tokens in, {tokens_out:,} out"
        if model in _PRICES:
            price_in, price_out = _PRICES[model]
            cost = tokens_in / 1e6 * price_in + tokens_out / 1e6 * price_out
            total += cost
            if show_cost:
                line += f", about ${cost:.2f}"
        lines.append(line)
    if not show_cost:
        return "\n".join(["Claude usage:", *lines])
    return "\n".join([f"Claude usage (estimated ${total:.2f}, before web search fees):", *lines])


def estimated_cost_usd() -> float:
    """What this process has spent on Claude so far, in US dollars, search fees included.

    An estimate from token counts and the price table; a model not in the table is priced
    as the main model.
    """
    total = _searches * _SEARCH_FEE_USD
    for model, (tokens_in, tokens_out, _) in _usage.items():
        price_in, price_out = _PRICES.get(model, _PRICES[MODEL])
        total += tokens_in / 1e6 * price_in + tokens_out / 1e6 * price_out
    return total


_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)


def _request_slot() -> asyncio.Semaphore:
    """One semaphore per event loop (a semaphore can't be shared across loops)."""
    loop = asyncio.get_running_loop()
    if loop not in _semaphores:
        _semaphores[loop] = asyncio.Semaphore(_MAX_CONCURRENT_REQUESTS)
    return _semaphores[loop]

_client: anthropic.AsyncAnthropic | None = None


class LLMRefusalError(RuntimeError):
    """Claude (and its fallback) declined the request."""


def get_client() -> anthropic.AsyncAnthropic:
    """Lazily build the client so importing the pipeline needs no credentials."""
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic()
    return _client


async def parse(
    *,
    system: str,
    user: str | list[dict],
    output_format: type[T],
    effort: str = "medium",
    model: str = MODEL,
) -> T:
    """Ask Claude for a response validated against the `output_format` Pydantic model.

    `user` is text, or a list of content blocks (for example an image and a question).
    """
    # A safety refusal is re-run on a fallback model, except where there is none
    fallback = {} if model in _NO_FALLBACK else {"betas": _BETAS, "fallbacks": "default"}
    async with _request_slot():
        response = await get_client().beta.messages.parse(
            model=model,
            max_tokens=_MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_format=output_format,
            output_config={"effort": effort},
            **fallback,
        )
    _record_usage(response, _STAGES.get(output_format.__name__, output_format.__name__.lower()))
    if response.stop_reason == "refusal":
        raise LLMRefusalError(f"Claude declined a {output_format.__name__} request")
    if response.parsed_output is None:
        raise RuntimeError(
            f"No parseable {output_format.__name__} in response"
            f" (stop_reason={response.stop_reason})"
        )
    return response.parsed_output


async def web_search_citations(*, system: str, user: str, max_searches: int = 3) -> list[dict]:
    """Have Claude search the web and return the passages it cited.

    Returns a list of {url, snippet, source_name} — one per distinct cited passage.
    """
    messages: list[dict] = [{"role": "user", "content": user}]
    sources: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for _ in range(_MAX_PAUSE_RESUMES + 1):
        async with _request_slot():
            response = await get_client().beta.messages.create(
                model=SEARCH_MODEL,
                max_tokens=_MAX_TOKENS,
                system=system,
                messages=messages,
                tools=[{**_WEB_SEARCH_TOOL, "max_uses": max_searches}],
                output_config={"effort": "medium"},
                betas=_BETAS,
                fallbacks="default",
            )
        _record_usage(response, "web search")
        if response.stop_reason == "refusal":
            raise LLMRefusalError("Claude declined a web research request")

        for block in response.content:
            if block.type != "text":
                continue
            for citation in block.citations or []:
                url = getattr(citation, "url", None)
                snippet = getattr(citation, "cited_text", "") or ""
                if not url or (url, snippet) in seen:
                    continue
                seen.add((url, snippet))
                sources.append(
                    {
                        "url": url,
                        "snippet": snippet,
                        "source_name": getattr(citation, "title", None) or url,
                    }
                )

        if response.stop_reason != "pause_turn":
            break
        # Resume the paused server-side loop: re-send with the assistant turn appended
        messages = [messages[0], {"role": "assistant", "content": response.content}]

    return sources
