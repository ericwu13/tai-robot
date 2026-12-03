"""Issue #209: TAIFEX-only Lunar New Year days the holidays package misses.

2026-02-12, 2026-02-13, 2027-02-02 and 2027-02-03 are closed. The night
that opened on Mon 2027-02-01 stays open through 2027-02-02 05:00, and
the next trading day after 2027-02-02 is Thu 2027-02-11
(台期交字第1150003597號).

Each case runs twice, with those four dates forced out of the package
result and forced in. The answer comes from OVERRIDE_HOLIDAYS, so it
does not depend on which holidays release is installed.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.evolution.pipeline import taifex_trading_date
from src.live.live_runner import session_for
from src.market_data.holidays import is_taifex_holiday, next_trading_day
from src.regime.switch_logic import current_session

_TZ = timezone(timedelta(hours=8))

# Dates the `holidays` package has reported as open. TAIFEX is closed.
_GAP_DATES = (
    date(2026, 2, 12),
    date(2026, 2, 13),
    date(2027, 2, 2),
    date(2027, 2, 3),
)
_GAP = frozenset(_GAP_DATES)


def _taipei(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=_TZ)


def _requested_years(years) -> set[int] | None:
    if years is None:
        return None
    if isinstance(years, int):
        return {years}
    return {int(year) for year in years}


@pytest.fixture
def package_lists_gap(request, monkeypatch):
    """Force the four gap dates into, or out of, the package calendar."""
    lists_gap = request.param
    import src.market_data.holidays as hol

    real = hol._holidays.country_holidays

    def wrapped(code, years=None, **kwargs):
        days = set(real(code, years=years, **kwargs))
        wanted_years = _requested_years(years)
        wanted = {
            day for day in _GAP
            if wanted_years is None or day.year in wanted_years
        }
        if lists_gap:
            days |= wanted
        else:
            days -= wanted
        return days

    monkeypatch.setattr(hol._holidays, "country_holidays", wrapped)
    hol._tw_holiday_cache.clear()
    missing = Path("/tmp/tai-robot-no-closures-209")
    monkeypatch.setattr(hol, "closures_override_path", lambda: missing)
    hol._closures_cache = None
    hol._closures_checked_mono = None
    yield lists_gap
    hol._tw_holiday_cache.clear()
    hol._closures_cache = None
    hol._closures_checked_mono = None


pytestmark = pytest.mark.parametrize(
    "package_lists_gap",
    [False, True],
    indirect=True,
    ids=["package_omits_gap", "package_lists_gap"],
)


@pytest.mark.parametrize("day", _GAP_DATES, ids=lambda day: day.isoformat())
def test_gap_dates_are_taifex_holidays(day, package_lists_gap):
    assert is_taifex_holiday(day) is True


def test_feb1_night_tail_stays_open_and_feb2_sessions_closed(package_lists_gap):
    """03:00 keeps the 02-01 night key. 10:00 and 15:30 are closed."""
    tail = _taipei(2027, 2, 2, 3, 0)
    morning = _taipei(2027, 2, 2, 10, 0)
    evening = _taipei(2027, 2, 2, 15, 30)

    assert session_for(tail) == "2027-02-01|NIGHT"
    tail_session = current_session(tail)
    assert tail_session is not None
    assert tail_session.key == "2027-02-01|NIGHT"

    assert session_for(morning) is None
    assert current_session(morning) is None
    assert session_for(evening) is None
    assert current_session(evening) is None


def test_next_trading_day_reopens_on_feb_11(package_lists_gap):
    assert next_trading_day(date(2027, 2, 2)) == date(2027, 2, 11)


@pytest.mark.parametrize(
    ("when", "key"),
    [
        ((2027, 2, 1, 20, 0), "2027-02-01|NIGHT"),
        ((2026, 2, 12, 3, 0), "2026-02-11|NIGHT"),
        ((2026, 2, 12, 10, 0), None),
        ((2026, 2, 12, 15, 30), None),
        ((2026, 2, 13, 10, 0), None),
        ((2026, 2, 13, 15, 30), None),
    ],
    ids=[
        "2027-02-01T20:00",
        "2026-02-12T03:00",
        "2026-02-12T10:00",
        "2026-02-12T15:30",
        "2026-02-13T10:00",
        "2026-02-13T15:30",
    ],
)
def test_remaining_lny_session_keys(when, key, package_lists_gap):
    """Night opens and the 2026 gap, under both package calendars."""
    dt = _taipei(*when)
    found = current_session(dt)
    if key is None:
        assert session_for(dt) is None
        assert found is None
    else:
        assert session_for(dt) == key
        assert found is not None
        assert found.key == key


def test_feb1_night_trading_date_is_feb_11(package_lists_gap):
    assert taifex_trading_date(_taipei(2027, 2, 1, 20, 0)) == date(2027, 2, 11)
