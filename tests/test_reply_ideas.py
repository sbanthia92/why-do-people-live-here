"""Tests for scripts/reply_ideas.py: the email, and remembering suggested posts between runs.

X, Claude and SMTP are faked. State goes through a real embedded Postgres and real files.
"""

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("pgserver")

from pipeline.reply_finder import Post, Result, Suggestion

_SCRIPT = Path(__file__).parent.parent / "scripts" / "reply_ideas.py"
_spec = importlib.util.spec_from_file_location("reply_ideas", _SCRIPT)
reply_ideas = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reply_ideas)

_SECRET_TEXT = "The village of Oymyakon reached minus 67.7"


def _result() -> Result:
    post = Post("123", _SECRET_TEXT, "100", "geomaps", likes=900, replies=40, reposts=120)
    return Result(
        read=50,
        suggestions=[Suggestion(post, "It has a school that closes only below -52 C.", "https://e.org")],
        dropped=[Post("456", "dropped post", "100", "geomaps")],
    )


def test_the_email_has_link_post_and_draft():
    email = reply_ideas.build_email(_result(), "9 Dec 2026")
    assert email.startswith("# Reply ideas for 9 Dec 2026\n")
    assert "https://x.com/geomaps/status/123" in email
    assert _SECRET_TEXT in email
    assert "It has a school that closes only below -52 C." in email
    assert "Posts read on X: 50" in email
    assert "Estimated cost of this run: $" in email


def test_an_empty_day_still_says_so():
    email = reply_ideas.build_email(Result(read=12), "9 Dec 2026")
    assert "No post passed every check today." in email
    assert "Posts read on X: 12" in email


@pytest.fixture
def env(monkeypatch):
    for key in ("ANTHROPIC_API_KEY", *reply_ideas.X_KEYS):
        monkeypatch.setenv(key, "x")
    monkeypatch.setattr(reply_ideas, "load_dotenv", lambda *_: None)


def _run(monkeypatch, state_dir: Path, *extra: str) -> int:
    monkeypatch.setattr(sys, "argv", ["reply_ideas.py", "--state-dir", str(state_dir), *extra])
    return reply_ideas.main()


def test_suggestions_are_emailed_then_saved_and_never_repeated(env, monkeypatch, tmp_path, capsys):
    find = AsyncMock(return_value=_result())
    send = MagicMock()
    with (
        patch.object(reply_ideas, "find_reply_ideas", new=find),
        patch.object(reply_ideas.send_report, "send", new=send),
        patch("pipeline.publisher._x_client", return_value=object()),
    ):
        assert _run(monkeypatch, tmp_path) == 0
        send.assert_called_once()
        assert _SECRET_TEXT in send.call_args.args[0]

        rows = [json.loads(line) for line in (tmp_path / "suggested_posts.jsonl").read_text().splitlines()]
        assert {(r["x_post_id"], r["status"]) for r in rows} == {("123", "suggested"), ("456", "dropped")}

        # The next day's run starts from the saved files and is told to skip both posts
        assert _run(monkeypatch, tmp_path) == 0
        assert find.await_args_list[1].args[1] == {"123", "456"}

    out = capsys.readouterr().out
    assert _SECRET_TEXT not in out and "school" not in out and "$" not in out
    assert "Read 50 posts on X" in out


def test_nothing_is_recorded_when_the_email_fails(env, monkeypatch, tmp_path, capsys):
    with (
        patch.object(reply_ideas, "find_reply_ideas", new=AsyncMock(return_value=_result())),
        patch.object(reply_ideas.send_report, "send", side_effect=OSError("smtp.host refused")),
        patch("pipeline.publisher._x_client", return_value=object()),
    ):
        assert _run(monkeypatch, tmp_path) == 3
    assert not (tmp_path / "suggested_posts.jsonl").exists()
    assert "smtp.host" not in capsys.readouterr().out


def test_out_writes_the_email_and_sends_nothing(env, monkeypatch, tmp_path):
    out = tmp_path / "email.md"
    send = MagicMock()
    with (
        patch.object(reply_ideas, "find_reply_ideas", new=AsyncMock(return_value=_result())),
        patch.object(reply_ideas.send_report, "send", new=send),
        patch("pipeline.publisher._x_client", return_value=object()),
    ):
        assert _run(monkeypatch, tmp_path / "state", "--out", str(out)) == 0
    send.assert_not_called()
    assert _SECRET_TEXT in out.read_text()
