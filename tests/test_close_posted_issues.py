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
    closed = cpi.close_posted_issues(gh, REPO)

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
    closed = cpi.close_posted_issues(gh, REPO)
    assert len(closed) == 250
    assert len(gh.writes) == 500


def test_nothing_to_close():
    gh = FakeGitHub([issue(5, "Map card cuts off the coast", ["bug"])])
    assert cpi.close_posted_issues(gh, REPO) == []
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
    assert cpi.main() == 0
    assert "Closed 2" in summary_file.read_text()
