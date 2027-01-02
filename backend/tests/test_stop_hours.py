"""Opening hours on the stop card (HYL-347): what the server sends with each stop, and that
it is what the solver and the checker read."""

from datetime import date

import pytest

from app import main, store
from app.hours import hours_card, open_intervals, trip_windows
from tests.conftest import make_poi
from tests.test_check import _save_body
from tests.test_companion import _base_trip, _zero_matrix, db  # noqa: F401
from tests.test_plan_dates import _mcp_plan_route, _mcp_plan_trip, _plan_route, _replan, trip  # noqa: F401

DENVER = (39.75, -104.99)
MONDAY, TUESDAY, SATURDAY = date(2027, 3, 1), date(2027, 3, 2), date(2027, 3, 6)


def card(rule, when):
    """The card of a place with this rule, on a date or (None) on a trip without dates."""
    poi = make_poi("p", lat=DENVER[0], lon=DENVER[1]).model_copy(update={"hours_rule": rule})
    [day] = trip_windows([poi], [when] if when else None, 1)["p"]
    got = hours_card(rule, day, when, *DENVER)
    assert got["open"] == (None if day is None else [list(span) for span in day])
    return got["open"], got["no_close"], got["note"]


@pytest.mark.parametrize("rule, when, expected", [
    (None, MONDAY, (None, False, None)),
    ("not a rule", MONDAY, (None, False, None)),
    ("Tu-Su 10:00-17:00", MONDAY, ([], False, None)),
    ("Tu-Su 10:00-17:00", TUESDAY, ([[600, 1020]], False, None)),
    # No closing time: the parser says midnight, the rule doesn't.
    ("10:00+", MONDAY, ([[600, 1440]], True, None)),
    ("10:00+", None, ([[600, 1440]], True, None)),
    ("10:00-12:00,14:00+", MONDAY, ([[600, 720], [840, 1440]], True, None)),
    ("10:00+; 12:00-13:00 off", MONDAY, ([[600, 720], [780, 1440]], True, None)),
    ("Mo-Fr 10:00+; Sa 10:00-17:00", MONDAY, ([[600, 1440]], True, None)),
    ("Su[1] 10:00+", None, ([[600, 1440]], True, None)),
    # These do say when they close, midnight included.
    ("Mo-Fr 10:00+; Sa 10:00-17:00", SATURDAY, ([[600, 1020]], False, None)),
    ("Mo 10:00-24:00; Tu-Su 10:00+", MONDAY, ([[600, 1440]], False, None)),
    ("10:00-17:00+", MONDAY, ([[600, 1020]], False, None)),
    ("10:00+; 20:00-24:00 off", MONDAY, ([[600, 1200]], False, None)),
    ("24/7", MONDAY, ([[0, 1440]], False, None)),
    # A note instead of hours, only on the days it is about.
    ('"by appointment"', MONDAY, (None, False, "by appointment")),
    ('"by appointment"', None, (None, False, "by appointment")),
    ('Mo-Fr 10:00-17:00; Sa "by appointment"', SATURDAY, (None, False, "by appointment")),
    ('Mo-Fr 10:00-17:00; Sa "by appointment"', MONDAY, ([[600, 1020]], False, None)),
    ('20:00-sunset || "ask inside"', MONDAY, (None, False, "ask inside")),
    ('"by appointment, sunrise-sunset"', MONDAY, (None, False, "by appointment, sunrise-sunset")),
    ('10:00-17:00 "last entry 16:00"', MONDAY, ([[600, 1020]], False, None)),
])
def test_card_hours(rule, when, expected):
    assert card(rule, when) == expected


def test_an_open_end_after_sunset_is_marked_too():
    for when in (MONDAY, None):
        [[_, close]], no_close, _ = card("sunset+", when)
        assert (close, no_close) == (1440, True)


@pytest.mark.parametrize("day", [date.min, date.max])
def test_dates_at_the_ends_of_the_calendar_are_unknown_hours(day):
    assert open_intervals("10:00+", [day], *DENVER) == [None]
    assert hours_card("10:00+", None, day, *DENVER) == {"open": None, "no_close": False, "note": None}


# --- in the API ------------------------------------------------------------------------

def _set_rule(db, poi_id, rule):  # noqa: F811
    row = db.get(main.store.m.POI, ("denver", poi_id))
    row.hours_rule = rule
    db.commit()


def _cards(plan):
    return {s["poi_id"].split(":")[-1]: s["hours"] for d in plan["days"] for s in d["stops"]}


@pytest.mark.parametrize("make_plan", [_replan, _plan_route, _mcp_plan_trip, _mcp_plan_route])
def test_every_stop_carries_the_hours_the_checker_read(db, trip, monkeypatch, make_plan):  # noqa: F811
    _set_rule(db, "alpha", "10:00+")
    _set_rule(db, "charlie", '"by appointment"')
    read = []
    check = main.check_plan
    monkeypatch.setattr(main, "check_plan", lambda days, windows, openings, **kw: (
        read.append(openings), check(days, windows, openings, **kw))[1])
    plan = make_plan(db, 2, "2027-03-01")
    for d, day in enumerate(plan["days"]):
        for s in day["stops"]:
            opening = read[-1][s["poi_id"]][d]
            assert s["hours"]["open"] == (None if opening is None else [list(x) for x in opening])
    assert _cards(plan) == {
        "alpha": {"open": [[600, 1440]], "no_close": True, "note": None},
        "bravo": {"open": [[540, 1080]], "no_close": False, "note": None},      # on the Tuesday
        "charlie": {"open": None, "no_close": False, "note": "by appointment"}}


def test_a_saved_trip_shows_the_hours_of_its_dates_as_they_are_now(db, trip):  # noqa: F811
    tid = trip["id"]
    assert _cards(trip)["bravo"] == {"open": None, "no_close": False, "note": None}   # none yet then
    main.patch_trip(tid, main.TripPatch(start_date=TUESDAY), db=db)
    assert _cards(main.get_trip(tid, db=db))["bravo"]["open"] == [[540, 1080]]
    # Moved to a Monday, and then the hours change: the card follows both.
    moved = main.patch_trip(tid, main.TripPatch(start_date=MONDAY), db=db)
    assert _cards(moved)["bravo"]["open"] == []
    _set_rule(db, "bravo", "08:00-20:00")
    assert _cards(main.get_trip(tid, db=db))["bravo"]["open"] == [[480, 1200]]


def test_hours_sent_back_with_a_plan_are_not_believed(db, trip):  # noqa: F811
    body = _save_body(main.get_trip(trip["id"], db=db))
    for s in body.result["days"][0]["stops"]:
        s["hours"] = {"open": [[0, 1440]], "no_close": False, "note": "<b>"}
    assert _cards(main.update_trip(trip["id"], body, db))["bravo"]["open"] == [[540, 1080]]


def test_a_stop_whose_place_was_deleted_has_unknown_hours(db, trip):  # noqa: F811
    store.delete_poi("denver", "bravo", db)
    assert _cards(main.get_trip(trip["id"], db=db))["bravo"]["open"] is None


@pytest.mark.parametrize("start", [date.min, date.max])
def test_a_trip_with_an_absurd_date_still_loads(db, trip, start):  # noqa: F811
    assert main.patch_trip(trip["id"], main.TripPatch(start_date=start), db=db)
    assert _cards(main.get_trip(trip["id"], db=db))["bravo"]["open"] is None


def test_a_replanned_day_has_hours_on_its_done_and_new_stops(db, trip):  # noqa: F811
    tid = trip["id"]
    main.patch_trip(tid, main.TripPatch(start_date=TUESDAY), db=db)
    main.patch_stop(tid, 0, 0, main.StopStatusPatch(status="done"), db=db)
    out = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="10:30"), db=db)
    assert _cards(out)["bravo"]["open"] == [[540, 1080]]
    assert all("hours" in s for s in out["days"][0]["stops"])
