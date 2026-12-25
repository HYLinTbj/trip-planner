"""hours.py: opening-hours rules to open intervals per date (HYL-343). Fixed dates, offline."""

from datetime import date, timedelta

import pytest

from app.hours import open_intervals, rule_from_weekly_hours, trip_windows, typical_intervals
from app.models import Hours
from tests.conftest import make_poi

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


@pytest.mark.parametrize("rule, first, expected", [
    # hours added with "," don't turn the rest of the note's days into open time
    ('Mo-Su "by appointment", Sa,Su 10:00-14:00', date(2026, 12, 11),
     [None, ((600, 840),), ((600, 840),), None]),
    ('"by appointment", Mo-Fr 10:00-17:00', date(2026, 12, 11), [((600, 1020),), None]),
    ('Mo-Su open "by appointment", Sa 10:00-14:00', date(2026, 12, 11), [None, ((600, 840),)]),
    ('24/7 "by appointment", Sa 10:00-14:00', date(2026, 12, 11), [None, ((600, 840),)]),
    ('00:00-24:00 "by appointment", Sa 10:00-14:00', date(2026, 12, 11), [None, ((600, 840),)]),
    # a note beside real hours, or on a closed day, changes nothing
    ('Fr 10:00-17:00 "ring; or call, please"; Sa off "private"', date(2026, 12, 11),
     [((600, 1020),), ()]),
    ('Fr 12:00-24:00 "ring", Sa 00:00-24:00', date(2026, 12, 11), [((720, 1440),), ((0, 1440),)]),
])
def test_a_note_without_hours_is_unknown(rule, first, expected):
    assert days(rule, first, len(expected)) == expected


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


@pytest.mark.parametrize("rule, day, at", [
    ("17:00-sunset", MON, DENVER),
    ("19:30-sunset", MON, DENVER),
    ("sunrise-07:00", MON, DENVER),
    ("18:00-sunset", date(2026, 10, 31), DENVER),      # sunset crosses 18:00 around here
    ("17:00-sunset", date(2026, 11, 27), (48.85, 2.35)),
    ("sunrise-sunset", date(2026, 12, 15), TROMSO),    # polar night
])
def test_a_range_the_sun_leaves_empty_is_closed_not_open_all_night(rule, day, at):
    for shut in days(rule, day - timedelta(days=1), 3, at=at):
        # The day before the crossing may be open for its last minutes, never overnight.
        assert sum(e - s for s, e in shut) <= 5


def test_an_empty_sun_range_keeps_the_rest_of_the_day():
    assert days("10:00-16:00,17:00-sunset", MON, 2) == [((600, 960),)] * 2


def test_sun_ranges_that_do_cross_midnight():
    assert days("Mo sunset-02:00", MON)[0][0][1] == 1560
    ((opens, closes),) = days("Mo 20:00-sunrise", MON)[0]
    assert opens == 1200 and closes == pytest.approx(1440 + 427, abs=3)
    # Reykjavik's June sunset is just after midnight.
    ((opens, closes),) = days("We 08:00-sunset", date(2026, 6, 17), at=(64.147, -21.94))[0]
    assert opens == 480 and 1440 <= closes < 1450


def test_sun_offsets():
    ((lo, hi),) = days("sunrise-sunset", MON)[0]
    assert days("(sunrise+01:00)-(sunset-00:30)", MON) == [((lo + 60, hi - 30),)]


def test_open_ended_from_a_sun_time():
    ((_, sunset),) = days("12:00-sunset", MON)[0]
    assert days("Mo sunset+; Tu 09:00-11:00", MON, 2) == [((sunset, 1440),), ((540, 660),)]
    assert days("10:00-12:00,(sunset+01:00)+", MON) == [((600, 720), (sunset + 60, 1440))]


@pytest.mark.parametrize("first", [MON + timedelta(days=i) for i in range(7)])
def test_fallback_rule_reads_the_same_from_any_first_date(first):
    # "|| by appointment" covers only the days the main hours leave closed.
    for i, day in enumerate(days('Mo-Fr 10:00-17:00 || "by appointment"', first, 7)):
        weekday = (first + timedelta(days=i)).weekday()
        assert day == (((600, 1020),) if weekday < 5 else None)


@pytest.mark.parametrize("rule, first, expected", [
    # a holiday and a weekday closure written after the fallback still close the day
    ('Mo-Fr 10:00-17:00 || "by appointment"; PH off', date(2026, 12, 24),
     [((600, 1020),), (), None]),
    ("Mo-Su 10:00-17:00 || unknown; Tu off", MON, [((600, 1020),), (), ((600, 1020),)]),
    # "off", "unknown" or a note just before the fallback
    ('Mo-Su 10:00-17:00; Tu off || "call us"', MON, [((600, 1020),), None, ((600, 1020),)]),
    ("Mo 10:00-17:00; Tu unknown || We 09:00-12:00", MON, [((600, 1020),), None, ((540, 720),)]),
    ('Mo 10:00-17:00 "ring" || Tu 09:00-12:00', MON, [((600, 1020),), ((540, 720),)]),
    # the night before doesn't use up the next day's fallback
    ("Fr,Sa 18:00-02:00 || Su 10:00-16:00", date(2026, 12, 11),
     [((1080, 1560),), ((0, 120), (1080, 1440)), ((600, 960),)]),
    ('Fr,Sa 18:00-02:00 || "by appointment"', date(2026, 12, 13), [None]),
    # the sun leaves the main hours empty, so the fallback applies
    ("17:00-sunset || 10:00-12:00", MON, [((600, 720),)]),
    ("Mo 17:00-sunset; Tu 09:00-11:00 || 10:00-12:00", MON, [((600, 720),), ((540, 660),)]),
    ("Mo-Fr 17:00-sunset open || Sa 10:00-12:00", MON, [()]),
    ('Mo-Fr 17:00-sunset "gate" || Mo 10:00-12:00', MON, [((600, 720),)]),
    ('Mo-Fr 17:00-sunset open "gate" || Mo 10:00-12:00', MON, [((600, 720),)]),
    ("Mo-Fr 17:00-sunset off || Mo 10:00-12:00", MON, [((600, 720),)]),
    ("Mo-Fr 17:00-sunset unknown || Mo 10:00-12:00", MON, [((600, 720),)]),
    ("Mo-Su 10:00-12:00, Mo 17:00-sunset || unknown", MON, [((600, 720),)] * 2),
    # the same with a "+" or a repeat after the empty range
    ('Mo-Fr 17:00-sunset+; Sa 10:00-12:00 || "x"', MON, [None] * 5 + [((600, 720),), None]),
    ('Mo-Fr 17:00-sunset/00:30; Sa 10:00-12:00 || "x"', MON, [None] * 5 + [((600, 720),), None]),
    ("Mo-Fr 17:00-sunset/30 || Mo 10:00-12:00", MON, [((600, 720),), ()]),
    ('Mo-Fr 17:00-sunset+ open "gate" || Mo 10:00-12:00', MON, [((600, 720),), ()]),
    ("Mo 17:00-sunset+,10:00-12:00 || Tu 13:00-14:00", MON, [((600, 720),), ((780, 840),), ()]),
])
def test_fallback_rules_read_as_a_whole(rule, first, expected):
    assert days(rule, first, len(expected)) == expected


@pytest.mark.parametrize("day", [MON, date(2026, 6, 15)])
def test_a_morning_sun_time_can_start_or_end_a_night(day):
    ((sunrise, _),) = days("sunrise-12:00", day)[0]
    assert days("Mo sunrise-00:00", day) == [((sunrise, 1440),)]
    assert days("Mo sunrise-02:00", day) == [((sunrise, 1560),)]
    assert days("Mo 10:00-sunrise", day) == [((600, 1440 + sunrise),)]


def test_midnight_sun_is_open_all_day():
    assert days("sunrise-sunset", date(2026, 6, 15), at=TROMSO) == [((0, 1440),)]


def test_late_night_on_a_holiday_keeps_its_night():
    assert days("PH 18:00-02:00", date(2026, 12, 25)) == [((1080, 1560),)]


@pytest.mark.parametrize("rule, expected", [
    ("Mo-Th 10:00-17:00; Fr-Su 10:00-20:00", ((600, 1020),)),
    ("Tu-Su 10:00-17:00; PH off", ((600, 1020),)),
    ("Sa,Su 08:00-13:00", ((480, 780),)),                          # mostly closed: an open day
    ("Mo-We 10:00-20:00; Th-Sa 10:00-17:00", ((600, 1020),)),      # tie: the shorter day
    ("Fr,Sa 20:00-02:00", ((1200, 1560),)),                        # not the 00:00-02:00 tail
    ('Mo-Fr 10:00-17:00 || "by appointment"', ((600, 1020),)),
    ("off", ()),
    ("unknown", None),
])
def test_undated_trip_uses_the_most_common_open_day(rule, expected):
    assert typical_intervals(rule, *DENVER, START) == expected


def test_undated_sun_hours_are_a_middling_day():
    ((lo, hi),) = typical_intervals("sunrise-sunset", *DENVER, START)
    assert hi - lo == pytest.approx(12 * 60, abs=20)
    # Shut for part of the year by the sun, but still a place you can visit.
    assert typical_intervals("17:00-sunset", *DENVER, START)[0][0] == 1020


@pytest.mark.parametrize("rule, inside", [
    ("sunset-21:00", 1255), ("(sunset+01:00)-22:00", 1315), ("05:00-sunrise", 305),
    ("19:30-sunset", 1175),                                 # only in summer
])
def test_undated_trip_keeps_places_open_around_the_sun(rule, inside):
    ((opens, closes),) = typical_intervals(rule, *DENVER, START)
    assert opens <= inside < closes


def test_undated_trip_reads_a_fallback_rule_whole():
    assert typical_intervals('"by appointment", Mo-Fr 10:00-17:00', *DENVER, START) == (
        (600, 1020),)
    assert typical_intervals("Mo-Fr 17:00-sunset open || Sa 10:00-12:00", *DENVER, START) == (
        typical_intervals("Mo-Fr 17:00-sunset || Sa 10:00-12:00", *DENVER, START))
    assert typical_intervals('Mo-Fr 17:00-sunset+; Sa 10:00-12:00 || "x"', *DENVER, START) == (
        typical_intervals('Mo-Fr 17:00-sunset; Sa 10:00-12:00 || "x"', *DENVER, START))
    assert typical_intervals('Mo-Su 10:00-17:00; Tu off || "call us"', *DENVER, START) == (
        (600, 1020),)


@pytest.mark.parametrize("hours, rule", [
    ({"default": {"open": "09:00", "close": "17:00"}}, "Mo-Su 09:00-17:00"),
    ({"default": Hours(open="9:00", close="17:00")}, "Mo-Su 09:00-17:00"),
    ({"default": {"open": "09:00", "close": "17:00"}, "fri": {"open": "09:00", "close": "21:00"}},
     "Mo,Tu,We,Th,Sa,Su 09:00-17:00; Fr 09:00-21:00"),
    ({"tue": {"open": "10:00", "close": "17:00"}}, "Tu 10:00-17:00"),   # other days closed
    ({"summer": {"open": "10:00", "close": "17:00"}}, "Mo-Su 10:00-17:00"),
    ({"default": {"open": "09:00", "close": "09:00"}}, "off"),          # no time, not 24 h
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


# --- trip_windows: every place on every trip day (HYL-345) ----------------------------

def test_trip_windows_follow_each_date():
    pois = [make_poi("known", lat=DENVER[0], lon=DENVER[1],
                     hours={"tue": {"open": "10:00", "close": "17:00"}}),
            make_poi("unknown")]
    assert trip_windows(pois, [date(2026, 12, 7), date(2026, 12, 8)], 2) == {
        "known": [(), ((600, 1020),)], "unknown": [None, None]}


def test_trip_windows_without_dates_repeat_the_most_common_day():
    pois = [make_poi("m", lat=DENVER[0], lon=DENVER[1],
                     hours={"default": {"open": "10:00", "close": "17:00"},
                            "fri": {"open": "10:00", "close": "20:00"}})]
    assert trip_windows(pois, None, 2) == {"m": [((600, 1020),)] * 2}
