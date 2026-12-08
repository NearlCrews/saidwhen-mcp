from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from saidwhen import config, search


def _dt(*args, **kwargs):
    return datetime(*args, **kwargs, tzinfo=config.TZ)


def test_today():
    fake_now = _dt(2026, 4, 15, 10, 30)
    with patch("saidwhen.search.datetime") as m:
        m.now.return_value = fake_now
        m.strptime = datetime.strptime
        assert search._parse_date("today") == _dt(2026, 4, 15).timestamp()


def test_yesterday():
    fake_now = _dt(2026, 4, 15)
    with patch("saidwhen.search.datetime") as m:
        m.now.return_value = fake_now
        m.strptime = datetime.strptime
        assert search._parse_date("yesterday") == _dt(2026, 4, 14).timestamp()


def test_last_month_normal_case():
    """On Apr 15 2026, 'last month' should be Mar 1 2026 00:00."""
    fake_now = _dt(2026, 4, 15)
    with patch("saidwhen.search.datetime") as m:
        m.now.return_value = fake_now
        m.strptime = datetime.strptime
        assert search._parse_date("last month") == _dt(2026, 3, 1).timestamp()


def test_last_month_from_first_of_month():
    """On Feb 1, 'last month' = Jan 1 (not Dec 31)."""
    fake_now = _dt(2026, 2, 1)
    with patch("saidwhen.search.datetime") as m:
        m.now.return_value = fake_now
        m.strptime = datetime.strptime
        assert search._parse_date("last month") == _dt(2026, 1, 1).timestamp()


def test_last_month_year_rollover():
    """On Jan 15, 'last month' = Dec 1 of the previous year."""
    fake_now = _dt(2026, 1, 15)
    with patch("saidwhen.search.datetime") as m:
        m.now.return_value = fake_now
        m.strptime = datetime.strptime
        assert search._parse_date("last month") == _dt(2025, 12, 1).timestamp()


def test_past_n_days():
    fake_now = _dt(2026, 4, 15, 10, 0)
    with patch("saidwhen.search.datetime") as m:
        m.now.return_value = fake_now
        m.strptime = datetime.strptime
        ts = search._parse_date("past 3 days")
        expected = (_dt(2026, 4, 15) - timedelta(days=3)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        assert ts == expected.timestamp()


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("past week", (2026, 4, 8)),
        ("past day", (2026, 4, 14)),
        ("past month", (2026, 3, 15)),
        ("Past Year", (2025, 4, 15)),
    ],
)
def test_past_unit_without_number_means_one_unit(phrase, expected):
    fake_now = _dt(2026, 4, 15, 10, 0)
    with patch("saidwhen.search.datetime") as m:
        m.now.return_value = fake_now
        m.strptime = datetime.strptime
        assert search._parse_date(phrase) == _dt(*expected).timestamp()


def test_last_week_remains_the_previous_calendar_week():
    fake_now = _dt(2026, 4, 15, 10, 0)  # Wednesday
    with patch("saidwhen.search.datetime") as m:
        m.now.return_value = fake_now
        m.strptime = datetime.strptime
        assert search._parse_date("last week") == _dt(2026, 4, 6).timestamp()


def test_absolute_date():
    ts = search._parse_date("2026-04-01")
    assert datetime.fromtimestamp(ts, tz=config.TZ).date().isoformat() == "2026-04-01"


def test_invalid_date_raises():
    private_value = "not a date private value"
    with pytest.raises(ValueError, match="Cannot parse date") as error:
        search._parse_date(private_value)
    assert private_value not in str(error.value)


def test_relative_date_rejects_trailing_garbage():
    with pytest.raises(ValueError, match="Cannot parse date"):
        search._parse_date("last 3 days please")


def test_absolute_date_ignores_surrounding_whitespace():
    assert search._parse_date("  2026-04-01  ") == search._parse_date("2026-04-01")


def test_huge_relative_date_fails_quickly():
    with pytest.raises(ValueError, match="Cannot parse date"):
        search._parse_date(f"last {'9' * 500} months")


def test_nonexistent_spring_wall_time_is_rejected():
    with pytest.raises(ValueError, match="not a real local time"):
        search._parse_date("2026-03-08 02:30")


def test_ambiguous_fall_wall_time_requires_an_offset():
    with pytest.raises(ValueError, match="explicit UTC offset"):
        search._parse_date("2026-11-01 01:30")

    first = search._parse_date("2026-11-01T01:30:00-04:00")
    second = search._parse_date("2026-11-01T01:30:00-05:00")
    assert second - first == 3600


def test_date_only_bound_uses_first_real_instant_after_midnight_gap(monkeypatch):
    timezone = ZoneInfo("America/Santiago")
    monkeypatch.setattr(config, "TIMEZONE", "America/Santiago")
    monkeypatch.setattr(config, "TZ", timezone)

    timestamp = search._parse_date("2026-09-06")
    localized = datetime.fromtimestamp(timestamp, tz=timezone)

    assert localized.isoformat() == "2026-09-06T01:00:00-03:00"
    with pytest.raises(ValueError, match="not a real local time"):
        search._parse_date("2026-09-06 00:00")


@pytest.mark.parametrize("spelling", ["2026-09-06", "2026-9-6", "2026-09-6", "20260906"])
def test_every_date_only_spelling_skips_a_midnight_gap(monkeypatch, spelling):
    """Chile springs forward at 00:00, so local midnight on 2026-09-06 never happens."""
    timezone = ZoneInfo("America/Santiago")
    monkeypatch.setattr(config, "TIMEZONE", "America/Santiago")
    monkeypatch.setattr(config, "TZ", timezone)

    localized = datetime.fromtimestamp(search._parse_date(spelling), tz=timezone)

    assert localized.isoformat() == "2026-09-06T01:00:00-03:00"


@pytest.mark.parametrize("spelling", ["2021-10-29", "20211029"])
def test_every_date_only_spelling_takes_the_first_of_a_repeated_midnight(monkeypatch, spelling):
    """Jordan fell back from 01:00 to 00:00 on 2021-10-29: that midnight happened twice."""
    timezone = ZoneInfo("Asia/Amman")
    monkeypatch.setattr(config, "TIMEZONE", "Asia/Amman")
    monkeypatch.setattr(config, "TZ", timezone)

    localized = datetime.fromtimestamp(search._parse_date(spelling), tz=timezone)

    assert localized.isoformat() == "2021-10-29T00:00:00+03:00"
    with pytest.raises(ValueError, match="explicit UTC offset"):
        search._parse_date("2021-10-29 00:00")
