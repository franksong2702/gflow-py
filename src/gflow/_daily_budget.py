"""Local daily ceiling for credits requested through the Chrome extension."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path

from ._batch import Row
from ._batch_lock import exclusive
from .exceptions import CreditCapExceededError, ValidationError
from .paths import _atomic_write_json, get_home_dir

# A click follows its reservation within the page's 18 s deadline. Reserving nothing
# this close to midnight keeps both on the same day.
QUIET_SECONDS = 60
BUSY_MESSAGE = "Another local gflow command is updating the daily credit record. Nothing was counted. Try again."


def _now() -> datetime:
    return datetime.now()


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


def _view(data: Row, now: datetime) -> Row:
    spent = data["days"].get(now.date().isoformat(), 0)
    cap = data["cap"]
    return dict(daily_cap=cap, spent_today=spent, remaining_today=None if cap is None else max(0, cap - spent))


def status() -> Row:
    return _view(_load(), _now())


def update(cap: int | None = None, add: int = 0, *, raise_cap: bool = False) -> Row:
    """Set the ceiling, or record credits spent outside this tool."""
    with exclusive(_path(), message=BUSY_MESSAGE):
        data, now = _load(), _now()
        if cap is not None:
            if data["cap"] is not None and cap > data["cap"] and not raise_cap:
                raise ValidationError("Only the operator can raise the daily limit, with --operator-raise.")
            data["cap"] = cap
        _add(data, add, now)
        return _view(data, now)


def _add(data: Row, credits: int, now: datetime) -> None:
    today = now.date().isoformat()
    data["days"][today] = data["days"].get(today, 0) + credits
    _atomic_write_json(_path(), data, durable=True)


def _check(data: Row, credits: int, now: datetime) -> None:
    if not credits:
        return
    left = _view(data, now)["remaining_today"]
    if left is None:
        raise ValidationError("Set the daily limit first with gflow web budget --set N.")
    if credits > left:
        raise CreditCapExceededError(f"Daily limit reached: {credits} credits needed, {left} left today.")
    if now.hour == 23 and now.minute == 59 and now.second >= 60 - QUIET_SECONDS:
        raise ValidationError("Too close to midnight to count this on one day. Try again in a minute.")


def check(credits: int) -> None:
    _check(_load(), credits, _now())


def reserve(credits: int) -> None:
    """Count before the click. An unclear submission stays counted. No limit, no paid click."""
    with exclusive(_path(), message=BUSY_MESSAGE):
        data, now = _load(), _now()
        _check(data, credits, now)
        _add(data, credits, now)
