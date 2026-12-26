"""The planned order of posts: which place goes out on which day, and the spares after it.

config/schedule.yaml is written by hand. `days` maps a date to a Wikipedia article title from
seed_categories.yaml; `spares` is an ordered list used when a day has no place, or when its
place cannot be posted. Dates are in POST_TIMEZONE, the same zone as the posting window.
"""

import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

_SCHEDULE_PATH = Path(__file__).parent.parent / "config" / "schedule.yaml"
_DEFAULT_TIMEZONE = "America/Los_Angeles"


def _load() -> tuple[dict[date, str], list[str]]:
    """(day → title, spares). A missing or empty file means there is no schedule."""
    if not _SCHEDULE_PATH.exists():
        return {}, []
    with open(_SCHEDULE_PATH) as f:
        data = yaml.safe_load(f) or {}
    return data.get("days") or {}, data.get("spares") or []


def today() -> date:
    """Today's date where the posts go out."""
    return datetime.now(ZoneInfo(os.getenv("POST_TIMEZONE") or _DEFAULT_TIMEZONE)).date()


def places_to_try(day: date) -> list[str]:
    """Titles to try on `day`, in order: that day's, then missed earlier days, then the spares."""
    days, spares = _load()
    planned = [days[day]] if day in days else []
    missed = [days[d] for d in sorted(days) if d < day]
    return list(dict.fromkeys(planned + missed + spares))


def saved_for_later(day: date) -> set[str]:
    """Titles planned for a day after `day`, which a random pick must not use up."""
    days, _ = _load()
    return {title for d, title in days.items() if d > day}
