"""Write a dry-run post to a Markdown file, for review before anything is published."""

import re
from pathlib import Path

from pipeline import review
from pipeline.xtext import weighted_length


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "post"


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


POLL_MARKER = "<!-- poll-post-id: {} -->"


def poll_marker(poll_post_id: str) -> str:
    """Hidden line in a "Posted:" issue naming the post that carries the poll."""
    return POLL_MARKER.format(poll_post_id)


def _poll_lines(poll: dict | None, outcome: dict, posted: bool) -> list[str]:
    if not poll:
        return []
    options = " / ".join(poll["options"])
    line = f"**Poll on the reply:** {poll['question']} ({options}; {poll['minutes'] // 60} hours)"
    if outcome.get("poll") == "refused":
        return ["**Poll:** X refused the poll, so the reply went out without it.", ""]
    if posted and outcome.get("poll_post_id"):
        pid = outcome["poll_post_id"]
        return [f"{line} · https://x.com/i/status/{pid}", "", poll_marker(pid), ""]
    if posted:
        # The reply was not posted
        return ["**Poll:** not posted (the reply did not go out).", ""]
    return [line, ""]


async def write_preview(
    db_pool,
    candidate_id: int,
    parts: list[str],
    directory: str,
    x_post_id: str | None = None,
    reply_post_id: str | None = None,
    image_note: str | None = None,
    images: list[str] | None = None,
    poll: dict | None = None,
    poll_outcome: dict | None = None,
) -> Path:
    """Render one post, with the editor's verdict and sources, to `directory`.

    `parts` is the main post, then its short reply when it has one. The first line of the
    file is a `# ` heading that doubles as a notification title. Pass `x_post_id` (and
    `reply_post_id`) for a post that has gone out, and the file links to it on X.
    `image_note` describes the images attached to the first post, and `images` says what
    each one is ("map card", "facts card", "photo"), so the count can be audited later.
    `poll` is the poll on the reply and `poll_outcome` what X did with it (see
    `publisher.post_to_x`); a posted poll is marked with `poll_marker` so the weekly job that
    closes "Posted:" issues can add its votes.
    """
    row = await db_pool.fetchrow(
        """
        SELECT c.place_name, c.story_category, c.region, c.wikipedia_url,
               a.corroborated, a.corroborated_reason, a.has_angle, a.has_angle_reason,
               a.writer_notes,
               (SELECT web_sources FROM research WHERE candidate_id = c.id
                 ORDER BY researched_at DESC LIMIT 1) AS web_sources
        FROM candidates c
        LEFT JOIN LATERAL (
            SELECT * FROM assessments WHERE candidate_id = c.id
            ORDER BY assessed_at DESC LIMIT 1
        ) a ON true
        WHERE c.id = $1
        """,
        candidate_id,
    )
    shape = "long post + reply" if len(parts) > 1 else "long post"
    category = (row["story_category"] or "").replace("_", " ")
    lines = [
        f"# {row['place_name']} — {shape}",
        "",
        f"{category} · {row['region'] or 'region unknown'} · [Wikipedia]({row['wikipedia_url']})",
        "",
        *([f"**Posted to X:** https://x.com/i/status/{x_post_id}", ""] if x_post_id else []),
        *([f"**Reply:** https://x.com/i/status/{reply_post_id}", ""] if reply_post_id else []),
        *(
            [f"**Images on the first post: {len(images)}**" + (f" ({', '.join(images)})" if images else ""), ""]
            if images is not None
            else []
        ),
        *([f"**Image descriptions:** {image_note}", ""] if image_note else []),
        *_poll_lines(poll, poll_outcome or {}, posted=bool(x_post_id)),
        "## Post",
        "",
    ]
    for label, part in zip(["Main post", "Reply"], parts, strict=False):
        quoted = "\n".join(f"> {line}" if line else ">" for line in part.splitlines())
        lines += [f"**{label}** · {weighted_length(part)} characters", "", quoted, ""]

    if row["corroborated"] is not None:
        lines += [
            "## Why it was chosen",
            "",
            f"- **Independently backed:** {_yes_no(row['corroborated'])}."
            f" {row['corroborated_reason'] or ''}".rstrip(),
            f"- **A real \"why would anyone live there?\" story:** {_yes_no(row['has_angle'])}."
            f" {row['has_angle_reason'] or ''}".rstrip(),
            "",
        ]
        if row["writer_notes"]:
            lines += ["**Editor's notes to the writer:** " + row["writer_notes"], ""]

    # One line per site: the passages themselves stay in the database
    sources: dict[str, str] = {}
    for source in row["web_sources"] or []:
        sources.setdefault(source["url"], source["source_name"])
    lines += [f"## Web sources ({len(sources)})", ""]
    lines += [f"- [{name}]({url})" for url, name in sources.items()] or ["None found."]

    if not x_post_id:
        lines += ["", "To stop this place being posted, add the `rejected` label to this issue."]
    lines += ["", review.marker(row["wikipedia_url"])]

    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    file = path / f"{candidate_id:04d}-{_slug(row['place_name'])}.md"
    file.write_text("\n".join(lines) + "\n")
    return file
