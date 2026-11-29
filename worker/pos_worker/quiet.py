"""Quiet hours: times of day the node fetches nothing (spec: local controls win).

Whoever owns the machine and the internet connection decides: during quiet hours the
worker leases no fetch jobs (running ones finish; other jobs, such as embeddings, go
on). Set on the node, never by the coordinator:

    POS_WORKER_QUIET_HOURS=18:00-23:00             one window
    POS_WORKER_QUIET_HOURS=22:30-06:00,12:00-13:00 several; a window may pass midnight
    POS_WORKER_TIMEZONE=Europe/Vienna              default: the machine's local time
"""

import re
from datetime import datetime, time, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_WINDOW = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
DAY = 24 * 60


def parse(spec: str | None) -> list[tuple[int, int]]:
    """'HH:MM-HH:MM[,...]' -> [(start, end)] in minutes after midnight. Raises
    ValueError on anything else, so a typo stops the worker at start, not silently."""
    if spec is None or not spec.strip():
        return []
    windows = []
    for part in spec.split(","):
        m = _WINDOW.match(part)
        if not m:
            raise ValueError(f"quiet hours: {part.strip()!r} is not HH:MM-HH:MM")
        h1, m1, h2, m2 = map(int, m.groups())
        start, end = h1 * 60 + m1, h2 * 60 + m2
        start = 0 if start == DAY else start  # 24:00-06:00 means 00:00-06:00
        if m1 > 59 or m2 > 59 or start >= DAY or end > DAY:
            raise ValueError(f"quiet hours: {part.strip()!r} is not a time of day")
        if start == end:
            raise ValueError(f"quiet hours: {part.strip()!r} is empty")
        windows.append((start, end))
    return windows


def zone(name: str | None) -> tzinfo | None:
    """The configured time zone; None = the machine's local time."""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"unknown time zone {name!r}") from e


def _minutes(now: datetime) -> int:
    return now.hour * 60 + now.minute


def _inside(window: tuple[int, int], m: int) -> bool:
    start, end = window
    return start <= m < end if start < end else (m >= start or m < end)


def quiet_until(windows: list[tuple[int, int]], now: datetime) -> time | None:
    """The end of the quiet window `now` falls in (local time), or None when not quiet.
    Windows that overlap or adjoin count as one."""
    m = _minutes(now)
    pos = m
    for _ in range(len(windows) + 1):
        p = pos % DAY
        here = [w[1] for w in windows if _inside(w, p)]
        if not here:
            break
        pos += max((end - p) % DAY or DAY for end in here)
        if pos - m >= DAY:  # quiet all day
            break
    if pos == m:
        return None
    return time((pos % DAY) // 60, pos % 60)


def now_in(tz: tzinfo | None) -> datetime:
    return datetime.now(tz) if tz is not None else datetime.now().astimezone()
