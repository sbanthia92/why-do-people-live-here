"""Close the open "Posted:" issues, so the issue list shows only real issues.

Every post the daily workflow publishes to X is filed as an issue titled "Posted: <place>" with
the `posted` label. They are a record, not work to do, and they bury real issues. The weekly
workflow `.github/workflows/close-posted-issues.yml` runs this script to close them as completed,
each with a short comment. Closed issues stay searchable, and nothing in the pipeline reads them.

An issue is closed only if it is open, its title starts with "Posted:", it has the `posted`
label, and it is not a pull request and has no `preview` or `rejected` label. Preview issues are
never touched: their `rejected` label is how the owner vetoes a place.

Settings come from the environment (both are set by GitHub Actions):

  GITHUB_TOKEN        a token allowed to write issues
  GITHUB_REPOSITORY   owner/name

The number closed is printed and, when `GITHUB_STEP_SUMMARY` is set, written to the run summary.

Usage:  python scripts/close_posted_issues.py
"""

import json
import os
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

# (method, path, body) -> parsed JSON response
Request = Callable[[str, str, dict | None], object]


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


def close_issue(request: Request, repo: str, number: int) -> None:
    request("POST", f"/repos/{repo}/issues/{number}/comments", {"body": COMMENT})
    request(
        "PATCH",
        f"/repos/{repo}/issues/{number}",
        {"state": "closed", "state_reason": "completed"},
    )


def close_posted_issues(request: Request, repo: str) -> list[dict]:
    """Close every matching issue; returns the issues closed."""
    issues = open_posted_issues(request, repo)
    for issue in issues:
        close_issue(request, repo, issue["number"])
    return issues


def summary(closed: list[dict]) -> str:
    if not closed:
        return "## Posted issues\n\nNo open \"Posted:\" issues to close.\n"
    lines = [f"## Posted issues\n\nClosed {len(closed)} \"Posted:\" issue(s):\n"]
    lines += [f"- #{issue['number']} {issue['title']}" for issue in closed]
    return "\n".join(lines) + "\n"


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
    closed = close_posted_issues(github_request(token), repo)
    text = summary(closed)
    print(text)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
