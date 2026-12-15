"""Tests for scripts/close_posted_issues.py: only open "Posted:" + `posted` issues are closed."""

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).parent.parent / "scripts" / "close_posted_issues.py"
_spec = importlib.util.spec_from_file_location("close_posted_issues", _SCRIPT)
cpi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cpi)

REPO = "owner/why-do-people-live-here"


def issue(number, title, labels, state="open", pr=False):
    data = {
        "number": number,
        "title": title,
        "state": state,
        "labels": [{"name": name} for name in labels],
    }
    if pr:
        data["pull_request"] = {"url": "https://api.github.com/pulls/1"}
    return data


SAMPLE = [
    issue(1, "Posted: Tristan da Cunha", ["posted"]),
    issue(2, "Posted: Oymyakon", ["posted", "enhancement"]),
    issue(3, "Preview: Ittoqqortoormiit", ["preview"]),
    issue(4, "Preview: Coober Pedy", ["preview", "rejected"]),
    issue(5, "Map card cuts off the coast", ["bug"]),
    issue(6, "Posted: Supai", ["posted"], pr=True),
    issue(7, "Posted: Barrow", []),
    issue(8, "Fix Posted: label", ["posted"]),
    issue(9, "Posted: Longyearbyen", ["posted"], state="closed"),
    issue(10, "Posted: Mixed up", ["posted", "preview"]),
    issue(11, "Posted: Also rejected", ["posted", "rejected"]),
]


class FakeGitHub:
    """Serves issues page by page and records every write."""

    def __init__(self, issues, page_size=100):
        self.issues = issues
        self.page_size = page_size
        self.writes = []

    def __call__(self, method, path, body):
        if method == "GET":
            assert path.startswith(f"/repos/{REPO}/issues?")
            assert "state=open" in path and "labels=posted" in path
            page = int(path.rsplit("page=", 1)[1])
            start = (page - 1) * self.page_size
            return self.issues[start : start + self.page_size]
        self.writes.append((method, path, body))
        return {}


def test_only_open_posted_issues_match():
    matched = [i["number"] for i in SAMPLE if cpi.is_posted_issue(i)]
    assert matched == [1, 2]


def test_closes_matches_as_completed_with_a_comment():
    gh = FakeGitHub(SAMPLE)
    closed, _ = cpi.close_posted_issues(gh, REPO)

    assert [i["number"] for i in closed] == [1, 2]
    assert gh.writes == [
        ("POST", f"/repos/{REPO}/issues/1/comments", {"body": cpi.COMMENT}),
        ("PATCH", f"/repos/{REPO}/issues/1", {"state": "closed", "state_reason": "completed"}),
        ("POST", f"/repos/{REPO}/issues/2/comments", {"body": cpi.COMMENT}),
        ("PATCH", f"/repos/{REPO}/issues/2", {"state": "closed", "state_reason": "completed"}),
    ]


def test_never_writes_to_preview_rejected_or_pull_requests():
    gh = FakeGitHub(SAMPLE)
    cpi.close_posted_issues(gh, REPO)
    touched = {path.split("/issues/")[1].split("/")[0] for _, path, _ in gh.writes}
    assert touched == {"1", "2"}


def test_reads_every_page():
    many = [issue(n, f"Posted: Place {n}", ["posted"]) for n in range(1, 251)]
    gh = FakeGitHub(many, page_size=100)
    closed, _ = cpi.close_posted_issues(gh, REPO)
    assert len(closed) == 250
    assert len(gh.writes) == 500


def test_nothing_to_close():
    gh = FakeGitHub([issue(5, "Map card cuts off the coast", ["bug"])])
    assert cpi.close_posted_issues(gh, REPO) == ([], [])
    assert gh.writes == []
    assert "No open" in cpi.summary([])


def test_summary_counts_and_lists_closed_issues():
    text = cpi.summary(SAMPLE[:2])
    assert "Closed 2" in text
    assert "#1 Posted: Tristan da Cunha" in text
    assert "#2 Posted: Oymyakon" in text


def test_main_needs_token_and_repo(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert cpi.main() == 1


def test_main_writes_run_summary(monkeypatch, tmp_path):
    gh = FakeGitHub(SAMPLE)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.setattr(cpi, "github_request", lambda token: gh)
    monkeypatch.setattr(cpi, "x_poll_reader", lambda: None)
    assert cpi.main() == 0
    assert "Closed 2" in summary_file.read_text()


# Poll votes (issue #102)


def poll_issue(number, poll_id):
    data = issue(number, f"Posted: Place {number}", ["posted"])
    data["body"] = f"**Posted to X:** link\n\n<!-- poll-post-id: {poll_id} -->\n"
    return data


def _poll(status, votes=(3, 1, 0, 2)):
    labels = ["Yes, tomorrow", "Yes, for a year", "Only if paid", "Absolutely not"]
    return {
        "voting_status": status,
        "options": [{"label": label, "votes": n} for label, n in zip(labels, votes, strict=True)],
    }


def test_closed_polls_put_their_votes_in_the_comment_and_open_ones_wait():
    issues = [poll_issue(1, "p1"), poll_issue(2, "p2"), poll_issue(3, "gone"), issue(4, "Posted: Old", ["posted"])]
    gh = FakeGitHub(issues)
    asked = []

    def read(ids):
        asked.append(ids)
        return {"p1": _poll("closed"), "p2": _poll("open")}

    closed, kept = cpi.close_posted_issues(gh, REPO, read)

    assert asked == [["p1", "p2", "gone"]]  # one read for every poll
    assert [i["number"] for i in closed] == [1, 3, 4]
    assert [i["number"] for i in kept] == [2]  # still running: next week
    comments = {path.split("/")[-2]: body["body"] for method, path, body in gh.writes if method == "POST"}
    assert "Poll votes (6 in total):" in comments["1"] and "- Yes, tomorrow: 3" in comments["1"]
    assert "could not be read" in comments["3"]
    assert comments["4"] == cpi.COMMENT  # posted before polls: nothing to read
    assert "Kept open until next week" in cpi.summary(closed, kept)


def test_when_x_cannot_be_read_poll_issues_stay_open():
    gh = FakeGitHub([poll_issue(1, "p1"), issue(2, "Posted: Old", ["posted"])])
    closed, kept = cpi.close_posted_issues(gh, REPO, lambda ids: None)
    assert [i["number"] for i in closed] == [2]
    assert [i["number"] for i in kept] == [1]


def test_without_x_keys_poll_issues_are_closed_without_votes():
    gh = FakeGitHub([poll_issue(1, "p1")])
    closed, kept = cpi.close_posted_issues(gh, REPO, None)
    assert [i["number"] for i in closed] == [1] and kept == []
    assert gh.writes[0][2]["body"] == cpi.COMMENT


def test_no_reader_is_made_without_x_keys(monkeypatch):
    for key in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.delenv(key, raising=False)
    assert cpi.x_poll_reader() is None


def test_x_reader_matches_polls_to_posts(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    for key in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.setenv(key, "k")
    client = MagicMock()
    client.get_tweets.return_value = SimpleNamespace(
        data=[SimpleNamespace(id=11, attachments={"poll_ids": ["900"]}), SimpleNamespace(id=12, attachments=None)],
        includes={"polls": [SimpleNamespace(id="900", voting_status="closed", options=_poll("closed")["options"])]},
    )
    with patch("tweepy.Client", return_value=client):
        read = cpi.x_poll_reader()
        assert read(["11", "12"]) == {"11": _poll("closed")}
    assert client.get_tweets.call_args.kwargs["user_auth"] is True
