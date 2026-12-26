"""The schedule file's order rules, and the real file checked against the seed lists."""

from datetime import date
from pathlib import Path

import yaml

from pipeline import schedule
from pipeline.candidate_selector import _load_seed_categories

_REAL = Path(__file__).parent.parent / "config" / "schedule.yaml"


def _write(text: str) -> None:
    schedule._SCHEDULE_PATH.write_text(text)


def test_todays_place_then_missed_days_then_spares():
    _write(
        "days:\n  2027-01-01: A\n  2027-01-02: B\n  2027-01-03: C\n  2027-01-04: D\n"
        "spares: [S, A]\n"
    )
    assert schedule.places_to_try(date(2027, 1, 3)) == ["C", "A", "B", "S"]
    assert schedule.saved_for_later(date(2027, 1, 3)) == {"D"}


def test_no_file_and_an_empty_file_mean_no_schedule():
    assert schedule.places_to_try(date(2027, 1, 1)) == []
    _write("")
    assert schedule.places_to_try(date(2027, 1, 1)) == []
    assert schedule.saved_for_later(date(2027, 1, 1)) == set()


def test_the_real_schedule_names_only_hand_picked_places_once_each():
    data = yaml.safe_load(_REAL.read_text())
    titles = [*data["days"].values(), *data["spares"]]
    known = {t for s in _load_seed_categories().values() for t in s.get("places") or []}
    assert [t for t in titles if t not in known] == []
    assert len(titles) == len(set(titles))
    assert all(isinstance(d, date) for d in data["days"])
