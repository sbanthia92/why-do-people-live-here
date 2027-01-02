"""Main entry point. Orchestrates one full pipeline run: select → research → assess → generate → publish."""

import argparse
import asyncio
import os

import anthropic
import httpx
from dotenv import load_dotenv
from rich.console import Console

from db.client import create_pool
from pipeline import costs, schedule
from pipeline.aerial import aerial_for_candidate
from pipeline.assessor import assess_candidate
from pipeline.candidate_selector import add_place, run_selector
from pipeline.content_generator import run_content_generation
from pipeline.llm import LLMRefusalError, usage_summary
from pipeline.publisher import NoImageError, run_publish
from pipeline.researcher import run_research

console = Console()

# Candidates prepared (researched and assessed) per post before giving up
MAX_ATTEMPTS = 5
# Statuses a previous run may have left a candidate in, before it was assessed
_UNPREPARED = ["pending", "researched"]


def _is_dry_run() -> bool:
    return os.getenv("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}


async def _last_post(db_pool, dry_run: bool) -> tuple[str | None, str | None]:
    """(region, story_category) of the most recent post, for the variety rule.

    Real runs ignore dry-run posts; dry runs count them, so a batch of previews
    shows the same variety a sequence of real posts would.
    """
    row = await db_pool.fetchrow(
        """
        SELECT c.region, c.story_category
        FROM posts p
        JOIN candidates c ON c.id = p.candidate_id
        WHERE $1 OR NOT p.dry_run
        ORDER BY p.posted_at DESC, p.id DESC
        LIMIT 1
        """,
        dry_run,
    )
    return (row["region"], row["story_category"]) if row else (None, None)


async def _next_unprepared(db_pool, tried: list[int], avoid_categories: list[str]) -> dict | None:
    """Pick up a candidate an earlier run left unassessed, otherwise select a new one.

    Candidates whose story type is not in `avoid_categories` are preferred.
    """
    row = await db_pool.fetchrow(
        """
        SELECT id, place_name, story_category, status
        FROM candidates
        WHERE layer1_passed AND status = ANY($1::text[]) AND id <> ALL($2::int[])
        ORDER BY (story_category = ANY($3::text[])), created_at
        LIMIT 1
        """,
        _UNPREPARED,
        tried,
        avoid_categories,
    )
    if row and row["story_category"] not in avoid_categories:
        return dict(row)
    # Only avoided story types are left unfinished: a new one from elsewhere is better
    return await run_selector(db_pool, avoid_categories=avoid_categories) or (
        dict(row) if row else None
    )


async def _skip(db_pool, candidate: dict, reason: object) -> None:
    """Mark a candidate that can't produce usable content, so later runs don't retry it."""
    console.log(f"[pipeline] Skipping {candidate['place_name']}: {reason}")
    await db_pool.execute(
        "UPDATE candidates SET status = 'skipped', updated_at = now() WHERE id = $1",
        candidate["id"],
    )


async def _prepare(db_pool, candidate: dict) -> None:
    """Research and assess one candidate, leaving it 'assessed' or 'skipped'.

    Safe to run for several candidates concurrently: each touches only its own rows.
    What it cost is saved even when the work fails.
    """
    with costs.tracking(candidate["id"]):
        try:
            await _research_and_assess(db_pool, candidate)
        finally:
            await costs.save(db_pool, candidate["id"])


async def _research_and_assess(db_pool, candidate: dict) -> None:
    try:
        if candidate["status"] == "pending":
            await run_research(db_pool, candidate["id"])
        status = await db_pool.fetchval(
            "SELECT status FROM candidates WHERE id = $1", candidate["id"]
        )
        if status == "researched":
            await assess_candidate(db_pool, candidate["id"])
    except (LLMRefusalError, ValueError) as exc:
        await _skip(db_pool, candidate, exc)
    except (anthropic.APIError, httpx.HTTPError) as exc:
        if _is_fatal(exc):
            raise
        if isinstance(exc, anthropic.BadRequestError):
            # This request is rejected outright, so retrying it would fail the same way
            await _skip(db_pool, candidate, exc)
        else:
            # A 5xx, rate limit, timeout or dropped connection: leave the candidate as it
            # was, so a later run picks it up, and move on to the next one
            console.log(
                f"[pipeline] {candidate['place_name']}: temporary error, left for a later run: {exc!r}"
            )


def _is_fatal(exc: Exception) -> bool:
    """Errors that would hit every later candidate too, so the run should stop."""
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return True
    return isinstance(exc, anthropic.BadRequestError) and "credit balance" in exc.message


async def _pick_ready(
    db_pool, dry_run: bool, last_region: str | None, last_category: str | None
) -> dict | None:
    """Choose the next candidate from the ready queue, or None if the queue is empty.

    The queue is every candidate already researched and assessed: 'assessed', plus
    'approved' in a real run (previewed by a dry run but never posted). The variety rule
    only orders the queue: a different continent than the last post first, then a
    different story type, then the oldest. A queued place is never passed over in favour
    of researching a new one.
    """
    row = await db_pool.fetchrow(
        """
        SELECT c.id, c.place_name, c.story_category, c.status
        FROM candidates c
        WHERE c.layer1_passed AND c.status = ANY($1::text[])
        ORDER BY (c.region IS NOT DISTINCT FROM $2),
                 (c.story_category IS NOT DISTINCT FROM $3),
                 c.created_at
        LIMIT 1
        """,
        ["assessed"] if dry_run else ["assessed", "approved"],
        last_region,
        last_category,
    )
    return dict(row) if row else None


async def _publish(db_pool, candidate: dict, dry_run: bool) -> bool:
    """Write and publish one ready candidate. Returns False if its content was unusable.

    An 'approved' candidate was previewed by a dry run: the text that was previewed is
    the text that gets posted, not a fresh draft nobody has seen.
    """
    with costs.tracking(candidate["id"]):
        try:
            return await _write_and_publish(db_pool, candidate, dry_run)
        finally:
            await costs.save(db_pool, candidate["id"])


async def _write_and_publish(db_pool, candidate: dict, dry_run: bool) -> bool:
    content = await _previewed_content(db_pool, candidate) if not dry_run else None
    if content is None:
        try:
            content = await run_content_generation(db_pool, candidate["id"])
        except (LLMRefusalError, ValueError) as exc:
            await _skip(db_pool, candidate, exc)
            return False
    # Made for every post and only saved for now: no part of the post uses it
    await aerial_for_candidate(db_pool, candidate["id"], candidate["place_name"])
    try:
        await run_publish(db_pool, candidate["id"], content, dry_run=dry_run)
    except NoImageError as exc:
        # No map, photo or facts card: a post without an image is not worth sending
        await _skip(db_pool, candidate, exc)
        return False
    console.log(
        f"[pipeline] {'Previewed' if dry_run else 'Posted'}: {candidate['place_name']}"
        f" (long post{' + reply' if content.get('reply_text') else ''})"
    )
    return True


async def _previewed_content(db_pool, candidate: dict) -> dict | None:
    """The content a dry run stored for an 'approved' candidate, if any.

    A preview from before the long-post format (a thread, with no reply) is not used: the
    place is written again in the new format.
    """
    if candidate["status"] != "approved":
        return None
    row = await db_pool.fetchrow(
        """
        SELECT post_text, thread_parts, reply_text, sources, facts, map_note FROM posts
        WHERE candidate_id = $1 AND dry_run AND reply_text IS NOT NULL
        ORDER BY posted_at DESC, id DESC
        LIMIT 1
        """,
        candidate["id"],
    )
    return dict(row) if row else None


async def _post_scheduled(db_pool, dry_run: bool) -> bool:
    """Post from config/schedule.yaml: today's place, then missed ones, then the spares.

    Places already posted, skipped or (in a dry run) previewed are passed over. One that fails
    research, a gate or the fact check gives way to the next, up to MAX_ATTEMPTS. Returns
    False when nothing on the schedule could be posted, or there is no schedule.
    """
    ready = {"assessed"} if dry_run else {"assessed", "approved"}
    attempts = 0
    for title in schedule.places_to_try(schedule.today()):
        if attempts == MAX_ATTEMPTS:
            break
        candidate = await add_place(title, db_pool)
        if candidate is None or candidate["status"] not in {*_UNPREPARED, *ready}:
            continue
        attempts += 1
        console.log(f"[pipeline] From the schedule: {title}")
        if candidate["status"] in _UNPREPARED:
            await _prepare(db_pool, candidate)
            candidate["status"] = await db_pool.fetchval(
                "SELECT status FROM candidates WHERE id = $1", candidate["id"]
            )
        if candidate["status"] in ready and await _publish(db_pool, candidate, dry_run):
            return True
    return False


async def _post_one(db_pool, dry_run: bool, parallel: int) -> bool:
    """Produce one post. Returns True on success.

    The schedule comes first, then the ready queue. Only when the queue is empty does it research and
    assess new candidates, `parallel` at a time, until one is ready or MAX_ATTEMPTS have
    been prepared. Candidates prepared but not used stay in the queue for the next post.
    """
    if await _post_scheduled(db_pool, dry_run):
        return True

    last_region, last_category = await _last_post(db_pool, dry_run)
    tried: list[int] = []

    while True:
        while ready := await _pick_ready(db_pool, dry_run, last_region, last_category):
            if ready["status"] == "assessed" and not tried:
                console.log(f"[pipeline] From the queue: {ready['place_name']}")
            if await _publish(db_pool, ready, dry_run):
                return True

        batch: list[dict] = []
        for _ in range(min(parallel, MAX_ATTEMPTS - len(tried))):
            # Spread a batch across story types, so the posts that follow can alternate.
            # The last post's type goes at the end of the list: it is avoided hardest.
            avoid = [c["story_category"] for c in batch]
            if last_category:
                avoid.append(last_category)
            candidate = await _next_unprepared(db_pool, tried, avoid)
            if candidate is None:
                break
            tried.append(candidate["id"])
            batch.append(candidate)
        if not batch:
            break
        await asyncio.gather(*(_prepare(db_pool, c) for c in batch))

    console.log(f"[pipeline] No post ({len(tried)} candidates prepared).")
    return False


async def run_once(posts: int = 1, parallel: int = 1) -> int:
    """Execute a pipeline run: pick a candidate, research it, assess it, generate content, publish.

    Reads DRY_RUN and DATABASE_URL from env. Creates and tears down the asyncpg pool
    per run. `posts` > 1 repeats the cycle, which is useful for previewing several
    posts in a dry run; `parallel` is how many candidates are researched and assessed at
    the same time. Returns the number of posts produced.
    """
    load_dotenv()
    dry_run = _is_dry_run()
    db_pool = await create_pool(os.environ["DATABASE_URL"])
    produced = 0
    try:
        for _ in range(posts):
            if not await _post_one(db_pool, dry_run, max(1, parallel)):
                break
            produced += 1
    finally:
        await db_pool.close()
        # Actions logs are public on a public repository, so keep dollars out of them
        console.print(usage_summary(show_cost=not os.getenv("GITHUB_ACTIONS")))
    return produced


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--posts", type=int, default=1, help="number of posts to produce")
    parser.add_argument(
        "--parallel", type=int, default=1, help="candidates to research and assess at once"
    )
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(run_once(args.posts, args.parallel)) else 1)
