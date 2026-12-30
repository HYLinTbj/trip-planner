"""The solver on real travel times (HYL-345): every file scripts/record_trip.py has written
to fixtures/recorded/. With no recording yet, the recorded cases are skipped."""

import importlib.util
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.hours import rule_from_weekly_hours, trip_windows
from app.models import POI
from app.solver import plan_trip
from tests.conftest import matrix_from_positions

RECORDED = Path(__file__).parent / "fixtures" / "recorded"
RECORDER = Path(__file__).resolve().parents[2] / "scripts" / "record_trip.py"

TRIPS = [pytest.param(rec, trip, id=f"{path.stem}-{trip['profile']}-{trip['name']}")
         for path in sorted(RECORDED.glob("*.json"))
         for rec in [json.loads(path.read_text())] for trip in rec["trips"]]


def _plan(rec, trip, poi_windows=None):
    """Plan a recorded trip and walk the result: every visit inside an opening, every leg
    given its full recorded time, every day back in time."""
    n_days, window = trip["days"], tuple(trip["window"])
    # Recordings hold the hours format from before HYL-344, which the solver before could read.
    pois = [POI(**p, hours_rule=rule_from_weekly_hours(p["hours"])) for p in trip["places"]]
    dates = None
    if trip["start_date"]:
        dates = [date.fromisoformat(trip["start_date"]) + timedelta(days=i) for i in range(n_days)]
    openings = poi_windows or trip_windows(pois, dates, n_days)
    minutes = rec["minutes"][trip["profile"]]
    order = [0] * (2 * n_days) + list(range(1, len(minutes)))      # two base nodes a day
    res = plan_trip(pois, [[minutes[i][j] for j in order] for i in order],
                    [(2 * i, 2 * i + 1) for i in range(n_days)], [window] * n_days,
                    time_limit_s=3, balance=5, poi_windows=openings)
    assert res["feasible"] is True
    node = {p.id: k for k, p in enumerate(pois, start=1)}
    for d, day in enumerate(res["days"]):
        here, clock = 0, window[0]
        for s in day["stops"]:
            clock += minutes[here][node[s["poi_id"]]]
            assert s["arrival"] >= clock
            opening = openings[s["poi_id"]][d]
            assert opening is None or any(o <= s["arrival"] and s["departure"] <= c
                                          for o, c in opening)
            here, clock = node[s["poi_id"]], s["departure"]
        assert clock + minutes[here][0] <= day["return_min"] <= window[1]
    return res


def _stops(res):
    return [s for d in res["days"] for s in d["stops"]]


def _check_keeps_as_many_stops(rec, trip):
    assert len(_stops(_plan(rec, trip))) >= trip["before"]["stops"]


def _check_lunch_closure(rec, trip):
    lunch = {p["id"]: [((540, 720), (840, 1140))] * trip["days"] for p in trip["places"]}
    stops = _stops(_plan(rec, trip, lunch))       # _plan checks no visit overlaps 12:00-14:00
    assert stops


@pytest.mark.parametrize("rec, trip", TRIPS)
def test_keeps_as_many_stops_as_the_solver_before(rec, trip):
    _check_keeps_as_many_stops(rec, trip)


@pytest.mark.parametrize("rec, trip", TRIPS)
def test_no_visit_overlaps_a_lunch_closure(rec, trip):
    _check_lunch_closure(rec, trip)


@pytest.mark.skipif(not RECORDER.exists(), reason="scripts/ is not in the Docker test image")
def test_a_new_recording_runs_through_these_checks():
    # Hand-made minutes, one place out of reach, to prove the recorder's output is usable
    # before a real one exists.
    spec = importlib.util.spec_from_file_location("record_trip", RECORDER)
    recorder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recorder)
    hours = {"default": {"open": "09:00", "close": "17:00"}}
    places = [{"id": x, "name": x, "lat": 39.7, "lon": -104.9, "dwell_min": 60,
               "importance": 0.5, "hours": hours if x != "c" else None} for x in "abcd"]
    minutes = matrix_from_positions([0, 1, 2, 3, 100_000])
    seen = []

    def plan_before(pois, matrix, anchors, windows, day_hour_keys, **kw):
        seen.append((day_hour_keys, [sorted(p.hours or {}) for p in pois]))
        return {"days": [{"stops": [1, 2, 3]}], "total_travel_min": 0}

    rec = recorder.record({"name": "base"}, places, {"foot": minutes}, plan_before)
    rec = json.loads(json.dumps(rec))
    assert seen == [(None, [["default"], ["default"], [], ["default"]]),
                    (["mon", "tue", "wed"], [["tue", "wed"], ["mon", "wed"], [], ["mon", "tue"]])]
    assert len(rec["trips"]) == 2
    for trip in rec["trips"]:
        _check_keeps_as_many_stops(rec, trip)
        _check_lunch_closure(rec, trip)
