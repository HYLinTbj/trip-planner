"""hours.py: opening-hours rules to open intervals per date (HYL-343). Fixed dates, offline."""

from datetime import date, timedelta

import pytest

from app.hours import open_intervals, rule_from_weekly_hours, typical_intervals
from app.models import Hours

DENVER = (39.7372, -104.9893)
TROMSO = (69.6492, 18.9553)
MON = date(2026, 12, 7)
START = date(2026, 12, 1)


def days(rule, first, n=1, at=DENVER):
    return open_intervals(rule, [first + timedelta(days=i) for i in range(n)], *at)


@pytest.mark.parametrize("rule, first, expected", [
    # closed day: Monday, both omitted and written out
    ("Tu-Su 10:00-17:00", MON, [(), ((600, 1020),)]),
    ("Mo-Su 10:00-17:00; Mo off", MON, [(), ((600, 1020),)]),
    # late night: Friday keeps its real close, Saturday carries the tail, Sunday is shut
    ("Fr 18:00-02:00", date(2026, 12, 11), [((1080, 1560),), ((0, 120),), ()]),
    # the next day's own hours replace the tail: closed early, never open wrongly
    ("Fr 18:00-02:00; Sa 10:00-17:00", date(2026, 12, 11), [((1080, 1440),), ((600, 1020),)]),
    # a late night that began the day before the trip
    ("Su 18:00-02:00", MON, [((0, 120),), ()]),
    # lunch closure
    ("Mo-Fr 11:00-14:00,17:00-21:00", MON, [((660, 840), (1020, 1260))]),
    # US holidays: Thanksgiving and Christmas, with the day after open
    ("Mo-Su 09:00-17:00; PH off", date(2026, 11, 26), [(), ((540, 1020),)]),
    ("Mo-Su 09:00-17:00; PH off", date(2026, 12, 25), [(), ((540, 1020),)]),
    # seasonal range
    ("Apr-Oct 09:00-18:00", date(2026, 10, 31), [((540, 1080),), ()]),
    # never closes: one full day per date
    ("24/7", MON, [((0, 1440),), ((0, 1440),)]),
    # touching ranges are one interval
    ("Mo 10:00-12:00,12:00-15:00", MON, [((600, 900),)]),
    # clock-change days keep wall-clock minutes
    ("09:00-17:00", date(2026, 3, 8), [((540, 1020),)]),
    ("09:00-17:00", date(2026, 11, 1), [((540, 1020),)]),
])
def test_rule_table(rule, first, expected):
    assert days(rule, first, len(expected)) == expected


@pytest.mark.parametrize("rule", [None, "", "10-5 most days", "Mo-Fr 9am-5pm"])
def test_unreadable_rule_is_unknown_not_closed(rule):
    assert days(rule, MON, 2) == [None, None]
    assert typical_intervals(rule, *DENVER, START) is None


def test_bad_coordinates_are_unknown():
    assert days("Mo-Su 10:00-17:00", MON, at=(999.0, 0.0)) == [None]
    assert typical_intervals("Mo-Su 10:00-17:00", 999.0, 0.0, START) is None


@pytest.mark.parametrize("rule", ["Fr 10:00-17:00; Sa unknown",
                                  'Fr 10:00-17:00; Sa "by appointment"'])
def test_only_the_date_the_rule_calls_unknown_is_unknown(rule):
    assert days(rule, date(2026, 12, 11), 3) == [((600, 1020),), None, ()]


def test_dates_keep_their_order_and_may_have_gaps():
    dates = [date(2026, 12, 9), MON, MON]
    assert open_intervals("Mo 10:00-12:00; We 13:00-15:00", dates, *DENVER) == [
        ((780, 900),), ((600, 720),), ((600, 720),)]
    assert open_intervals("24/7", [], *DENVER) == []


def test_sun_times_use_the_places_own_time_zone():
    (denver,), (kyoto,) = (days("sunrise-sunset", MON, at=at)[0]
                           for at in (DENVER, (35.0116, 135.7681)))
    # Published sun times: Denver 07:07-16:35 MST, Kyoto 06:51-16:46 JST.
    assert denver == pytest.approx((427, 995), abs=3)
    assert kyoto == pytest.approx((411, 1006), abs=3)


def test_sunset_before_opening_is_closed_not_open_all_night():
    # In December the sun sets at 16:35, so "17:00-sunset" has no open time at all.
    assert days("17:00-sunset", MON, 3) == [(), (), ()]
    ((june_open, june_close),) = days("17:00-sunset", date(2026, 6, 15))[0]
    assert june_open == 1020 and 1220 < june_close < 1240
    # Real late nights that start at the sun still run past midnight.
    assert days("Mo sunset-02:00", MON)[0][0][1] == 1560


def test_midnight_sun_is_open_all_day():
    assert days("sunrise-sunset", date(2026, 6, 15), at=TROMSO) == [((0, 1440),)]


def test_late_night_on_a_holiday_keeps_its_night():
    assert days("PH 18:00-02:00", date(2026, 12, 25)) == [((1080, 1560),)]


@pytest.mark.parametrize("rule, expected", [
    ("Mo-Th 10:00-17:00; Fr-Su 10:00-20:00", ((600, 1020),)),
    ("Tu-Su 10:00-17:00; PH off", ((600, 1020),)),
    ("Sa,Su 08:00-13:00", ((480, 780),)),                          # mostly closed: an open day
    ("Mo-We 10:00-20:00; Th-Sa 10:00-17:00", ((600, 1020),)),      # tie: the shorter day
    ("off", ()),
    ("unknown", None),
])
def test_undated_trip_uses_the_most_common_open_day(rule, expected):
    assert typical_intervals(rule, *DENVER, START) == expected


def test_undated_sun_hours_are_open_on_every_day_of_the_year():
    ((lo, hi),) = typical_intervals("sunrise-sunset", *DENVER, START)
    for (s, e), in days("sunrise-sunset", START, 364):
        assert s <= lo < hi <= e


@pytest.mark.parametrize("hours, rule", [
    ({"default": {"open": "09:00", "close": "17:00"}}, "Mo-Su 09:00-17:00"),
    ({"default": Hours(open="9:00", close="17:00")}, "Mo-Su 09:00-17:00"),
    ({"default": {"open": "09:00", "close": "17:00"}, "fri": {"open": "09:00", "close": "21:00"}},
     "Mo,Tu,We,Th,Sa,Su 09:00-17:00; Fr 09:00-21:00"),
    ({"tue": {"open": "10:00", "close": "17:00"}}, "Tu 10:00-17:00"),   # other days closed
    ({"summer": {"open": "10:00", "close": "17:00"}}, "Mo-Su 10:00-17:00"),
    (None, None),
    ({}, None),
    ({"default": {"open": "nine", "close": "17:00"}}, None),
    ({"default": {"open": "09:00", "close": "99:00"}}, None),
    ({"default": {"open": "09:00"}}, None),
])
def test_stored_weekly_hours_become_a_rule(hours, rule):
    assert rule_from_weekly_hours(hours) == rule


def test_stored_weekly_hours_keep_their_closed_days():
    rule = rule_from_weekly_hours(
        {k: {"open": "10:00", "close": "17:00"} for k in ("tue", "wed", "thu", "fri")})
    assert days(rule, MON, 7) == [()] + [((600, 1020),)] * 4 + [(), ()]
