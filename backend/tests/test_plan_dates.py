"""Plans made before a trip is saved follow its real dates (HYL-436): /replan, /plan-route and
the MCP plan tools take a start date, and a plan remembers which one it was made for."""

from contextlib import nullcontext
from datetime import date

import pytest

from app import main, mcp_server, store
from tests.test_check import _save_body
from tests.test_companion import _base_trip, _set_hours, _zero_matrix, db  # noqa: F401

MONDAY, TUESDAY = "2027-03-01", "2027-03-02"
BASE = {"base_lat": 39.75, "base_lon": -104.99}
ANCHOR = {"start_lat": 39.75, "start_lon": -104.99, "end_lat": 39.75, "end_lon": -104.99}
REFS = [{"city": "denver", "id": i} for i in ("alpha", "bravo", "charlie")]


def _replan(db, days, start_date):  # noqa: F811
    return main.replan(main.ReplanRequest(
        city="denver", days=days, time_limit=1, start_date=start_date, **BASE), db)


def _plan_route(db, days, start_date):  # noqa: F811
    return main.plan_route(main.RoutePlanRequest(
        day_anchors=[ANCHOR] * days, poi_refs=REFS, time_limit=1, start_date=start_date), db)


def _mcp_plan_trip(db, days, start_date):  # noqa: F811
    return mcp_server.plan_trip(days=days, city="denver", start_date=start_date)


def _mcp_plan_route(db, days, start_date):  # noqa: F811
    return mcp_server.plan_route([ANCHOR] * days, REFS, start_date=start_date)


@pytest.fixture
def trip(db, monkeypatch):  # noqa: F811
    """A saved, undated Denver trip. Bravo is closed on Mondays."""
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(mcp_server, "SessionLocal", lambda: nullcontext(db))
    trip = _base_trip(db)
    _set_hours(db, "bravo", {d: ("09:00", "18:00") for d in ("tue", "wed", "thu", "fri", "sat", "sun")})
    return trip


def _day_of(plan):
    assert plan.get("feasible"), plan
    return {s["poi_id"].split(":")[-1]: i for i, d in enumerate(plan["days"]) for s in d["stops"]}


@pytest.mark.parametrize("make_plan", [_replan, _plan_route, _mcp_plan_trip, _mcp_plan_route])
def test_a_place_closed_on_mondays_is_not_planned_on_the_monday(db, trip, make_plan):  # noqa: F811
    monday = make_plan(db, 1, MONDAY)
    assert set(_day_of(monday)) == {"alpha", "charlie"}
    assert [d["poi_id"].split(":")[-1] for d in monday["dropped"]] == ["bravo"]
    assert _day_of(make_plan(db, 2, MONDAY))["bravo"] == 1          # so it goes on the Tuesday
    assert "bravo" in _day_of(make_plan(db, 1, TUESDAY))
    # Without a date a place still uses its most common day.
    undated = make_plan(db, 1, None)
    assert "bravo" in _day_of(undated)
    assert (monday["solved_start_date"], undated["solved_start_date"]) == (MONDAY, None)


def test_mcp_plan_tools_report_an_unreadable_date(db, trip):  # noqa: F811
    for tool in (_mcp_plan_trip, _mcp_plan_route):
        assert set(tool(db, 1, "next Monday")) == {"error"}


def test_a_plan_made_with_the_trips_dates_can_be_saved_with_them(db, trip):  # noqa: F811
    def save(plan):
        return main.create_trip(main.TripCreate(
            city="denver", title="T", days=1, start_date=MONDAY, result=plan, **BASE), db)

    with pytest.raises(main.HTTPException, match="Bravo is closed that day"):
        save(_replan(db, 1, None))              # what the page used to send
    assert save(_replan(db, 1, MONDAY))["solved_start_date"] == MONDAY


def test_a_trip_remembers_the_date_its_plan_was_made_for(db, trip):  # noqa: F811
    tid = trip["id"]
    assert main.reoptimize_trip(tid, time_limit=1, db=db)["solved_start_date"] is None
    # Moving the trip leaves the plan as it was, and that still shows after a reload.
    main.patch_trip(tid, main.TripPatch(start_date=MONDAY), db=db)
    moved = main.get_trip(tid, db=db)
    assert (moved["start_date"], moved["solved_start_date"]) == (MONDAY, None)
    # A mid-day replan of one day doesn't re-plan the others.
    replanned = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="08:30"), db=db)
    assert replanned["solved_start_date"] is None
    assert main.reoptimize_trip(tid, time_limit=1, db=db)["solved_start_date"] == MONDAY
    # Saving it on another day keeps that too: bravo, left out on Monday, still is.
    body = _save_body(main.get_trip(tid, db=db), start_date=date(2027, 3, 2))
    saved = main.update_trip(tid, body, db)
    assert (saved["start_date"], saved["solved_start_date"]) == (TUESDAY, MONDAY)
    assert [d["poi_id"] for d in saved["dropped"]] == ["bravo"]
    assert "bravo" in _day_of(main.reoptimize_trip(tid, time_limit=1, db=db))


@pytest.mark.parametrize("made_for", ["soon", 7, [MONDAY]])
def test_an_unreadable_plan_date_is_not_saved(db, trip, made_for):  # noqa: F811
    body = _save_body({**trip, "solved_start_date": made_for})
    with pytest.raises(main.HTTPException, match="the plan can't be read"):
        main.update_trip(trip["id"], body, db)


def test_a_trip_saved_before_plans_carried_their_date_still_loads(db, trip):  # noqa: F811
    t = store.get_trip(trip["id"], db)
    t.result = {k: v for k, v in t.result.items() if k != "solved_start_date"}
    db.commit()
    old = main.get_trip(trip["id"], db=db)
    assert "solved_start_date" not in old
    assert "solved_start_date" not in main.update_trip(trip["id"], _save_body(old), db)
