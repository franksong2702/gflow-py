"""Local daily ceiling for credits requested through the Chrome extension."""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path

from ._batch import Row
from ._batch_lock import exclusive
from .exceptions import CreditCapExceededError, ValidationError
from .paths import _atomic_write_json, get_home_dir


def _path() -> Path:
    # One home can hold several profiles of one account. They share one ceiling.
    return get_home_dir().resolve() / "daily-credits.json"


def _load() -> Row:
    path = _path()
    if not path.exists() and not path.is_symlink():
        return dict(cap=None, days={})
    try:
        if path.is_symlink():
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        cap, days = data["cap"], data["days"]
        if (not (cap is None or type(cap) is int and cap >= 0) or not isinstance(days, dict)
                or any(type(v) is not int or v < 0 for v in days.values())):
            raise ValueError
        return dict(cap=cap, days=days)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValidationError("Unreadable daily credit record. Restore it before spending.") from exc


def _view(data: Row) -> Row:
    spent = data["days"].get(date.today().isoformat(), 0)
    cap = data["cap"]
    return dict(daily_cap=cap, spent_today=spent, remaining_today=None if cap is None else max(0, cap - spent))


def status() -> Row:
    return _view(_load())


def update(cap: int | None = None, add: int = 0) -> Row:
    """Set the ceiling, or record credits spent outside this tool."""
    with exclusive(_path()):
        data = _load()
        if cap is not None:
            data["cap"] = cap
        _add(data, add)
        return _view(data)


def _add(data: Row, credits: int) -> None:
    today = date.today().isoformat()
    data["days"][today] = data["days"].get(today, 0) + credits
    _atomic_write_json(_path(), data, durable=True)


def check(credits: int) -> None:
    left = status()["remaining_today"]
    if left is not None and credits > left:
        raise CreditCapExceededError(f"Daily limit reached: {credits} credits needed, {left} left today.")


def reserve(credits: int) -> None:
    """Count before the click. An unclear submission stays counted."""
    with exclusive(_path()):
        check(credits)
        _add(_load(), credits)
