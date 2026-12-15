"""Close the open "Posted:" issues, so the issue list shows only real issues.

Every post the daily workflow publishes to X is filed as an issue titled "Posted: <place>" with
the `posted` label. They are a record, not work to do, and they bury real issues. On Sundays the
daily post workflow (`.github/workflows/post.yml`) runs this script to close them as completed,
each with a short comment. Closed issues stay searchable, and nothing in the pipeline reads them.

An issue is closed only if it is open, its title starts with "Posted:", it has the `posted`
label, and it is not a pull request and has no `preview` or `rejected` label. Preview issues are
never touched: their `rejected` label is how the owner vetoes a place.

Poll votes (issue #102): a "Posted:" issue whose post carried the "Would you live here?" poll
has a hidden `<!-- poll-post-id: ... -->` line. Before closing such an issue the script reads the
poll's votes from X (one request for up to 100 posts, billed per post read) and puts them in the
closing comment, so the next audit can count votes per post. An issue whose poll is still open
is left for the following week. If X can't be read at all, poll issues are left open too.

Settings come from the environment (both are set by GitHub Actions):

  GITHUB_TOKEN        a token allowed to write issues
  GITHUB_REPOSITORY   owner/name
  X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_SECRET
                      to read poll votes (needs tweepy); without them poll issues are closed
                      without their votes, with a warning

The number closed is printed and, when `GITHUB_STEP_SUMMARY` is set, written to the run summary.

Usage:  python scripts/close_posted_issues.py
"""

import json
import os
import re
import sys
import urllib.request
from collections.abc import Callable

TITLE_PREFIX = "Posted:"
LABEL = "posted"
NEVER_CLOSE_LABELS = {"preview", "rejected"}
COMMENT = (
    "Closed automatically by the weekly clean-up of posted records. "
    "The post is still on X; this issue stays searchable for reference."
)

POLL_ID = re.compile(r"<!-- poll-post-id: (\S+) -->")
# X's GET /2/tweets takes at most 100 ids
MAX_IDS = 100

# (method, path, body) -> parsed JSON response
Request = Callable[[str, str, dict | None], object]
# post ids -> {post id: {"voting_status", "options": [{"label", "votes"}]}} for the posts
# found with a poll, or None if X could not be read
PollReader = Callable[[list[str]], dict[str, dict] | None]


def is_posted_issue(issue: dict) -> bool:
    """True for an open "Posted:" issue with the `posted` label, and nothing else."""
    if "pull_request" in issue or issue.get("state") != "open":
        return False
    labels = {label["name"] for label in issue.get("labels", [])}
    return (
        issue.get("title", "").startswith(TITLE_PREFIX)
        and LABEL in labels
        and not labels & NEVER_CLOSE_LABELS
    )


def open_posted_issues(request: Request, repo: str) -> list[dict]:
    """Every open issue with the `posted` label that `is_posted_issue` accepts, all pages."""
    found: list[dict] = []
    page = 1
    while True:
        batch = request(
            "GET",
            f"/repos/{repo}/issues?state=open&labels={LABEL}&per_page=100&page={page}",
            None,
        )
        if not batch:
            return found
        found.extend(issue for issue in batch if is_posted_issue(issue))
        page += 1


def poll_post_id(issue: dict) -> str | None:
    """The post carrying the issue's poll, from its hidden marker line, or None."""
    match = POLL_ID.search(issue.get("body") or "")
    return match.group(1) if match else None


def votes_comment(poll: dict | None) -> str:
    """The closing comment with the poll's results, or a note that they couldn't be read."""
    if poll is None:
        return COMMENT + "\n\nPoll votes: could not be read from X."
    options = poll.get("options") or []
    total = sum(o.get("votes", 0) for o in options)
    lines = [f"- {o['label']}: {o.get('votes', 0)}" for o in options]
    return "\n".join([COMMENT, "", f"Poll votes ({total} in total):", *lines])


def close_issue(request: Request, repo: str, number: int, comment: str = COMMENT) -> None:
    request("POST", f"/repos/{repo}/issues/{number}/comments", {"body": comment})
    request(
        "PATCH",
        f"/repos/{repo}/issues/{number}",
        {"state": "closed", "state_reason": "completed"},
    )


def close_posted_issues(
    request: Request, repo: str, read_polls: PollReader | None = None
) -> tuple[list[dict], list[dict]]:
    """Close every matching issue, with its poll's votes; returns (closed, kept open).

    An issue is kept open when its poll is still running, or when X could not be read.
    Without `read_polls` every matching issue is closed and none gets votes.
    """
    issues = open_posted_issues(request, repo)
    ids = [pid for pid in map(poll_post_id, issues) if pid]
    polls: dict[str, dict] | None = {}
    if read_polls and ids:
        polls = read_polls(ids)
    elif ids:
        print("::warning::No X keys: closing poll issues without their votes.", file=sys.stderr)
    closed: list[dict] = []
    kept: list[dict] = []
    for issue in issues:
        pid = poll_post_id(issue)
        comment = COMMENT
        if pid and read_polls:
            if polls is None:
                kept.append(issue)
                continue
            poll = polls.get(pid)
            if poll and poll.get("voting_status") != "closed":
                kept.append(issue)
                continue
            comment = votes_comment(poll)
        close_issue(request, repo, issue["number"], comment)
        closed.append(issue)
    return closed, kept


def summary(closed: list[dict], kept: list[dict] | None = None) -> str:
    kept = kept or []
    if not closed and not kept:
        return "## Posted issues\n\nNo open \"Posted:\" issues to close.\n"
    lines = [f"## Posted issues\n\nClosed {len(closed)} \"Posted:\" issue(s):\n"]
    lines += [f"- #{issue['number']} {issue['title']}" for issue in closed]
    if kept:
        lines += [f"\nKept open until next week, poll still running or unread ({len(kept)}):\n"]
        lines += [f"- #{issue['number']} {issue['title']}" for issue in kept]
    return "\n".join(lines) + "\n"


def x_poll_reader() -> PollReader | None:
    """Reads poll results with the account's X keys, or None when they aren't set."""
    keys = [os.environ.get(k) for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET")]
    if not all(keys):
        return None
    import tweepy  # only this step needs it

    client = tweepy.Client(
        consumer_key=keys[0], consumer_secret=keys[1], access_token=keys[2], access_token_secret=keys[3]
    )

    def read(ids: list[str]) -> dict[str, dict] | None:
        found: dict[str, dict] = {}
        try:
            for start in range(0, len(ids), MAX_IDS):
                response = client.get_tweets(
                    ids[start : start + MAX_IDS],
                    expansions=["attachments.poll_ids"],
                    poll_fields=["options", "voting_status"],
                    user_auth=True,
                )
                polls = {str(p.id): p for p in (response.includes or {}).get("polls", [])}
                for post in response.data or []:
                    for poll_id in (post.attachments or {}).get("poll_ids", []):
                        if poll := polls.get(str(poll_id)):
                            found[str(post.id)] = {
                                "voting_status": poll.voting_status,
                                "options": list(poll.options),
                            }
        except tweepy.TweepyException as exc:
            print(f"::warning::Could not read poll votes from X: {exc!r}", file=sys.stderr)
            return None
        return found

    return read


def github_request(token: str) -> Request:
    def request(method: str, path: str, body: dict | None) -> object:
        req = urllib.request.Request(
            f"https://api.github.com{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"null")

    return request


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("GITHUB_TOKEN and GITHUB_REPOSITORY must be set.", file=sys.stderr)
        return 1
    closed, kept = close_posted_issues(github_request(token), repo, x_poll_reader())
    text = summary(closed, kept)
    print(text)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
