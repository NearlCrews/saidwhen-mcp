"""``search._relative_time`` — human-readable deltas."""

from datetime import UTC, datetime, timedelta

from freezegun import freeze_time

from saidwhen import search


@freeze_time("2026-04-15 12:00:00", tz_offset=0)
def test_just_now():
    now = datetime.now(tz=UTC).timestamp()
    assert search._relative_time(now) == "just now"


@freeze_time("2026-04-15 12:00:00", tz_offset=0)
def test_minutes_ago():
    ts = (datetime.now(tz=UTC) - timedelta(minutes=5)).timestamp()
    assert search._relative_time(ts) == "5m ago"


@freeze_time("2026-04-15 12:00:00", tz_offset=0)
def test_hours_ago():
    ts = (datetime.now(tz=UTC) - timedelta(hours=3)).timestamp()
    assert search._relative_time(ts) == "3h ago"


@freeze_time("2026-04-15 12:00:00", tz_offset=0)
def test_days_ago():
    ts = (datetime.now(tz=UTC) - timedelta(days=4)).timestamp()
    assert search._relative_time(ts) == "4d ago"


@freeze_time("2026-04-15 12:00:00", tz_offset=0)
def test_months_ago():
    ts = (datetime.now(tz=UTC) - timedelta(days=90)).timestamp()
    assert search._relative_time(ts) == "3mo ago"


@freeze_time("2026-04-15 12:00:00", tz_offset=0)
def test_years_ago():
    ts = (datetime.now(tz=UTC) - timedelta(days=400)).timestamp()
    assert search._relative_time(ts) == "1y ago"


@freeze_time("2026-04-15 12:00:00", tz_offset=0)
def test_future_time():
    ts = (datetime.now(tz=UTC) + timedelta(hours=3)).timestamp()
    assert search._relative_time(ts) == "in 3h"
