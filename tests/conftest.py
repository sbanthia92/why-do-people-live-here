import pytest

from pipeline import schedule


@pytest.fixture(autouse=True)
def no_schedule(monkeypatch, tmp_path):
    """Tests start without a schedule, so the real config/schedule.yaml never steers them."""
    monkeypatch.setattr(schedule, "_SCHEDULE_PATH", tmp_path / "schedule.yaml")
