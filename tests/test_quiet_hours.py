"""Quiet hours: a node owner's times of day without fetching."""

from datetime import datetime, time

import pytest
from pydantic import ValidationError

from pos_worker import quiet
from pos_worker.config import WorkerSettings
from pos_worker.runtime import Worker


def at(h, m=0):
    return datetime(2026, 11, 29, h, m)


def test_windows_and_their_ends():
    w = quiet.parse("22:30-06:00, 06:00-07:15,12:00-13:00")
    assert w == [(1350, 360), (360, 435), (720, 780)]
    assert quiet.quiet_until(w, at(23)) == time(7, 15)  # past midnight, adjoining window
    assert quiet.quiet_until(w, at(6, 30)) == time(7, 15)
    assert quiet.quiet_until(w, at(12, 59)) == time(13, 0)
    for free in (at(7, 15), at(13), at(22, 29)):
        assert quiet.quiet_until(w, free) is None
    assert quiet.quiet_until(quiet.parse("00:00-24:00"), at(3)) is not None  # all day
    assert quiet.parse("24:00-06:00") == [(0, 360)]
    assert quiet.parse("") == [] and quiet.parse(None) == []


@pytest.mark.parametrize("bad", ["18-23", "18:00", "25:00-26:00", "10:60-11:00", "9:00-9:00"])
def test_a_typo_stops_the_worker_at_start(bad):
    with pytest.raises(ValidationError):
        WorkerSettings(quiet_hours=bad)


def test_unknown_time_zone_is_refused():
    with pytest.raises(ValidationError):
        WorkerSettings(timezone="Mars/Olympus")
    assert WorkerSettings(timezone="Europe/Vienna").timezone == "Europe/Vienna"


def test_no_fetch_jobs_during_quiet_hours(tmp_path, monkeypatch):
    w = Worker(
        WorkerSettings(state_dir=tmp_path, quiet_hours="18:00-23:00", timezone="Europe/Vienna"),
        open_spool=False,
    )
    monkeypatch.setattr(quiet, "now_in", lambda tz: at(12))
    daytime = w._job_types()
    assert "fetch_http" in daytime
    monkeypatch.setattr(quiet, "now_in", lambda tz: at(19, 30))
    assert w.quiet_until() == "23:00"
    evening = w._job_types()
    assert evening and not any(t.startswith("fetch_") for t in evening)
    assert set(evening) == {t for t in daytime if not t.startswith("fetch_")}
