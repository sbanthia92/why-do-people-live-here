"""Email the owner a few popular geography posts on X, each with a drafted reply to post by hand.

Nothing here writes to X: automated replies break X's rules, so the owner reads the email and
decides. The X keys are used only to search. The run:

  1. loads the pipeline's state (the `data` branch checkout in --state-dir) into a throwaway
     embedded Postgres, to know which posts were suggested before;
  2. reads at most 50 recent posts from one X search, and drafts and fact-checks replies for
     the best of them (pipeline/reply_finder.py);
  3. emails the suggestions with scripts/send_report.py, and only then records them in the
     `suggested_posts` table and saves the state back to --state-dir.

The Actions log is public, so this prints counts only: never a post, a reply or a cost.

Needs ANTHROPIC_API_KEY, the four X_* keys and the SMTP settings send_report.py lists.

Usage:  python scripts/reply_ideas.py --state-dir DIR [--out FILE]
        --out writes the email to FILE instead of sending it (and records nothing).
"""

import argparse
import asyncio
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Run as a plain script from anywhere without relying on the package being installed
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import anthropic
import asyncpg
import send_report
from dotenv import load_dotenv

from db.state import export_state, import_state
from pipeline import costs, llm
from pipeline.reply_finder import KEEP, Result, find_reply_ideas

X_KEYS = ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET")


def build_email(result: Result, today: str) -> str:
    """The email as Markdown (send_report turns it into plain text; the first line is the
    subject)."""
    cost = llm.estimated_cost_usd() + result.read * costs.X_READ_USD
    lines = [f"# Reply ideas for {today}", ""]
    if not result.suggestions:
        lines += ["No post passed every check today.", ""]
    for i, s in enumerate(result.suggestions, start=1):
        engagement = f"{s.post.likes} likes, {s.post.replies} replies, {s.post.reposts} reposts"
        lines += [
            f"## {i}. @{s.post.username} ({engagement})",
            s.post.url,
            "",
            "Post:",
            s.post.text,
            "",
            "Draft reply:",
            s.reply,
            "",
            f"Fact from: {s.source_url}",
            "",
        ]
    lines += [
        "---",
        f"Posts read on X: {result.read}. Drafts dropped: {len(result.dropped)}.",
        f"Estimated cost of this run: ${cost:.2f} (Claude and X reads).",
        "Nothing was posted to X. Reply by hand if a draft is worth it.",
    ]
    return "\n".join(lines) + "\n"


async def _apply_schema(conn: asyncpg.Connection) -> None:
    await conn.execute((ROOT / "db" / "schema.sql").read_text())


async def _seen(database_url: str) -> set[str]:
    conn = await asyncpg.connect(database_url)
    try:
        return {r["x_post_id"] for r in await conn.fetch("SELECT x_post_id FROM suggested_posts")}
    finally:
        await conn.close()


async def record(database_url: str, result: Result) -> None:
    """Remember the posts suggested or dropped, so neither comes back."""
    rows = [(s.post.id, "suggested") for s in result.suggestions]
    rows += [(p.id, "dropped") for p in result.dropped]
    conn = await asyncpg.connect(database_url)
    try:
        await conn.executemany(
            "INSERT INTO suggested_posts (x_post_id, status) VALUES ($1, $2)"
            " ON CONFLICT (x_post_id) DO NOTHING",
            rows,
        )
    finally:
        await conn.close()


async def _prepare(database_url: str, state_dir: Path) -> None:
    conn = await asyncpg.connect(database_url)
    try:
        await _apply_schema(conn)
    finally:
        await conn.close()
    await import_state(database_url, state_dir)
    conn = await asyncpg.connect(database_url)
    try:
        # Again, so the schema's migrations also apply to the rows just loaded
        await _apply_schema(conn)
    finally:
        await conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--state-dir", type=Path, required=True, help="load and save state here")
    parser.add_argument("--out", type=Path, help="write the email here instead of sending it")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    missing = [k for k in ("ANTHROPIC_API_KEY", *X_KEYS) if not os.getenv(k)]
    if missing:
        print(f"Not run: {', '.join(missing)} not set.")
        return 2

    import pgserver

    from pipeline.publisher import _x_client

    scratch = tempfile.TemporaryDirectory()
    server = pgserver.get_server(scratch.name)
    database_url = server.get_uri()
    try:
        asyncio.run(_prepare(database_url, args.state_dir))
        seen = asyncio.run(_seen(database_url))
        try:
            result = asyncio.run(find_reply_ideas(_x_client(), seen))
        except anthropic.APIStatusError as exc:
            print(f"Not run: Anthropic API error ({exc.status_code}).")
            return 3
        except Exception as exc:  # noqa: BLE001
            # The kind of error only: a message could quote a post, and the log is public
            print(f"Not run: the search or a draft failed ({type(exc).__name__}).")
            return 3
        print(f"Read {result.read} posts on X; {len(result.suggestions)} of {KEEP} suggestions kept.")

        email = build_email(result, datetime.now(UTC).strftime("%-d %b %Y"))
        if args.out:
            args.out.write_text(email)
            print(f"Email written to {args.out}; nothing recorded.")
            return 0
        try:
            send_report.send(email, dict(os.environ))
        except ValueError as exc:
            print(f"Not sent. {exc}")
            return 2
        except Exception as exc:  # noqa: BLE001
            print(f"Not sent ({type(exc).__name__}).")
            return 3
        print("Reply ideas emailed.")
        # Recorded only once the email is out, so a failed send does not lose suggestions
        asyncio.run(record(database_url, result))
        asyncio.run(export_state(database_url, args.state_dir))
        return 0
    finally:
        server.cleanup()
        scratch.cleanup()


if __name__ == "__main__":
    sys.exit(main())
