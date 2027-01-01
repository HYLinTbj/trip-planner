"""The independent checker (HYL-346): what it catches, and what happens to a plan it rejects."""

import ast
import json
import random
from datetime import date
from pathlib import Path

import pytest

from app import check, main, solver, store
from app.check import Travel, check_plan, describe
from app.matrix import UNREACHABLE, _key
from app.models import Lock, POICreate
from tests.conftest import checked, make_poi, matrix_from_positions, uniform_windows
from tests.test_companion import _base_trip, _set_hours, _stop, _zero_matrix, db  # noqa: F401

WIN = [(540, 1140)]                                     # 09:00-19:00
MINUTES = matrix_from_positions([0, 0, 3, 5], gap=10)   # base twice, a at 30 min, b at 50


def _visit(pid, arrival, departure, **extra):
    return {"poi_id": pid, "name": pid.upper(), "arrival": arrival, "departure": departure, **extra}


def _day(*stops, back=None, **extra):
    return {"stops": list(stops), "return_min": back, **extra}


def _travel(engine=None, **buffers):
    return Travel([engine or {"car": MINUTES}], {"a": 2, "b": 3}, [(0, 1)], **buffers)


def _texts(days, openings=None, windows=WIN, **kw):
    return [p.text for p in check_plan(days, windows, openings or {}, **kw)]


# A tight, correct day: base -30-> a 09:30-10:30 -20-> b 10:50-11:50 -50-> base 12:40.
GOOD = _day(_visit("a", 570, 630), _visit("b", 650, 710), back=760)


def test_a_correct_plan_has_no_problems():
    assert _texts([GOOD], {"a": [((570, 630),)], "b": [None]}, travel=_travel(),
                  dwell={"a": 60, "b": 60},
                  locks=[Lock(poi_id="b", type="pin", day=0, time="10:50")]) == []


@pytest.mark.parametrize("opening, text", [
    ((), "A is closed that day"),
    (((600, 1000),), "A is planned for 09:30, but opens at 10:00"),
    (((540, 629),), "A is planned until 10:30, but closes at 10:29"),
    (((480, 560),), "A is planned for 09:30, but closes at 09:20"),
    (((540, 600), (660, 900)), "A is planned until 10:30, but closes at 10:00"),
    (((500, 560), (600, 900)), "A is planned for 09:30, but opens at 10:00"),
])
def test_visits_outside_the_hours(opening, text):
    assert _texts([GOOD], {"a": [opening]}) == [text]


def test_each_day_is_held_to_its_own_hours():
    days = [_day(_visit("a", 570, 630)), _day(_visit("b", 570, 630))]
    [p] = check_plan(days, WIN * 2, {"a": [None, ()], "b": [None, ()]})
    assert (p.day, p.poi_id) == (1, "b")
    assert describe([p], 2) == "day 2: B is closed that day."
    assert describe([p, p, p], 1) == "B is closed that day (and 2 more problems)."


def test_past_the_days_end():
    assert _texts([GOOD], windows=[(540, 700)]) == [
        "B ends at 11:50, after the day's end at 11:40",
        "the day runs until 12:40, past its end at 11:40"]
    # A plan that doesn't say when it gets back is held to the leg home.
    assert _texts([{**GOOD, "return_min": None}], windows=[(540, 750)], travel=_travel()) == [
        "the day runs until 12:40, past its end at 12:30"]


@pytest.mark.parametrize("buffers, stop_buffer, text", [
    ({"buffer_min": 1}, 0, "A is planned for 09:30, but can't be reached before 09:31"),
    ({"buffer_pct": 1}, 0, "A is planned for 09:30, but can't be reached before 09:31"),
    ({}, 1, "B is planned for 10:50, but can't be reached before 10:51"),
])
def test_legs_take_the_engines_minutes_plus_the_buffers(buffers, stop_buffer, text):
    assert _texts([GOOD], travel=_travel(**buffers), stop_buffer_min=stop_buffer)[0] == text


def test_the_leg_back_and_dead_ends():
    assert _texts([{**GOOD, "return_min": 759}], travel=_travel()) == [
        "the day is planned to end at 12:39, but can't end before 12:40"]
    dead = [[UNREACHABLE if i != j else 0 for j in range(4)] for i in range(4)]
    assert _texts([_day(_visit("a", 570, 630), back=700)], travel=_travel({"car": dead})) == [
        "A can't be reached: there is no route to it", "there is no route to the day's end point"]


def test_a_mixed_leg_is_timed_by_the_mode_it_names():
    slow = [[3 * v for v in row] for row in MINUTES]
    travel = _travel({"foot": slow, "transit": MINUTES})
    day = _day(_visit("a", 570, 630, mode_in="transit"), back=660, return_mode="transit")
    assert _texts([day], travel=travel) == []
    day["stops"][0]["mode_in"] = "foot"
    assert _texts([day], travel=travel) == [
        "A is planned for 09:30, but can't be reached before 10:30"]


@pytest.mark.parametrize("lock, text", [
    (Lock(poi_id="a", type="pin", time="09:31"), "A is pinned at 09:31, but planned for 09:30"),
    (Lock(poi_id="a", type="day", day=1), "A is locked to day 2"),
    (Lock(poi_id="a", type="exclude"), "A was left out, but is in the plan"),
    (Lock(poi_id="c", type="include"), "c is locked in, but isn't in the plan"),
])
def test_locks_are_honored(lock, text):
    assert _texts([GOOD, _day()], windows=WIN * 2, locks=[lock]) == [text]


def test_locks_the_solver_may_ignore():
    gone_day = Lock(poi_id="a", type="day", day=5)          # the trip got shorter
    left_out = [Lock(poi_id="c", type="exclude"), Lock(poi_id="c", type="pin", time="10:00")]
    changed_mind = [Lock(poi_id="b", type="pin", time=t) for t in ("12:00", "10:50")]
    assert _texts([GOOD], locks=[gone_day, *left_out, *changed_mind]) == []


def test_malformed_visits():
    assert _texts([GOOD], dwell={"a": 60, "b": 45}) == ["B gets 60 minutes instead of 45"]
    assert _texts([_day(_visit("a", 600, 590))]) == ["A ends before it starts"]
    assert _texts([_day(_visit("a", 600, 660), _visit("a", 700, 760))]) == [
        "A is in the plan twice"]


def test_checker_shares_no_code_with_what_it_checks():
    tree = ast.parse(Path(check.__file__).read_text())
    imported = {n.module if isinstance(n, ast.ImportFrom) else a.name
                for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in n.names}
    assert imported == {"collections.abc", "dataclasses"}


# --- behind every solve -------------------------------------------------------------------

def _shift(res, minutes):
    """The same plan with every visit moved: what a solver that misreads hours returns."""
    for d in res["days"]:
        for s in d["stops"]:
            s["arrival"] += minutes
            s["departure"] += minutes
    return res


def _lying(*a, **kw):
    return _shift(solver.plan_trip(*a, **kw), -30)


def test_a_wrong_plan_fails_the_suite():
    pois = [make_poi("a"), make_poi("b")]
    checked(solver.plan_trip)(pois, MINUTES, [(0, 1)], WIN, 1)
    with pytest.raises(AssertionError):
        checked(_lying)(pois, MINUTES, [(0, 1)], WIN, 1)


def _solve(monkeypatch, profile="car", minutes=MINUTES, **kw):
    monkeypatch.setattr(main, "get_matrix_min", lambda coords, **_: minutes)
    monkeypatch.setattr(main, "engine_depart_date", lambda: "2027-03-01")
    args = {"locks": [], "base": None, **kw}
    pois = args.pop("pois", [make_poi("a"), make_poi("b")])
    return main._solve(pois, [((0, 0, None), (0, 0, None))], WIN, 0, 1, profile, "http://t", **args)


def _assert_blocked(res, *words):
    assert res["feasible"] is False and res["days"] == [] and "retiming" not in res
    assert all(w in res["reason"] for w in ("The planner made a mistake", *words))


def test_a_live_plan_the_checker_rejects_is_blocked(monkeypatch):
    assert _solve(monkeypatch)["feasible"] is True
    monkeypatch.setattr(main, "plan_trip", _lying)
    _assert_blocked(_solve(monkeypatch), "can't be reached before")


def test_a_lost_travel_buffer_is_caught(monkeypatch):
    assert _solve(monkeypatch, travel_buffer_min=5)["feasible"] is True
    monkeypatch.setattr(main, "inflate_travel", lambda m, *a: m)
    _assert_blocked(_solve(monkeypatch, travel_buffer_min=5), "can't be reached before")


def test_a_wrong_travel_mode_is_caught(monkeypatch):
    slow = [[3 * v for v in row] for row in MINUTES]
    halves = {"foot": slow, "transit": MINUTES}
    for named, ok in (("transit", True), ("foot", False)):
        monkeypatch.setattr(main, "get_mixed_matrix_min", lambda coords, **_: (
            MINUTES, [[named] * 4 for _ in range(4)], halves))
        monkeypatch.setattr(main, "retime_plan", lambda *a, **k: None)
        assert _solve(monkeypatch, "mixed")["feasible"] is ok


def test_a_re_solve_on_too_fast_legs_is_caught(monkeypatch):
    # Re-timing may only slow a leg down. Here it writes 1-minute legs, and pass 2 wins.
    def too_fast(raw, *a, **kw):
        for row in raw:
            row[:] = [min(v, 1) for v in row]
        return 1

    script = [1, 0]
    monkeypatch.setattr(main, "retime_plan", lambda *a, **k: {
        "legs_retimed": 1, "violations": script.pop(0), "days": []})
    monkeypatch.setattr(main, "apply_retimed_arcs", too_fast)
    _assert_blocked(_solve(monkeypatch, "transit"), "can't be reached before")


def test_a_stop_only_retiming_makes_late_keeps_its_warning(monkeypatch):
    # Every ride takes 5 hours more than the matrix says, and the place closes at 11:00.
    monkeypatch.setattr(main, "engine_transit_route_seconds", lambda *a: 330 * 60.0)
    monkeypatch.setattr(main, "RETIME_MAX_RESOLVES", 0)
    pois = [make_poi("a", hours={"default": {"open": "09:00", "close": "11:00"}})]
    res = _solve(monkeypatch, "transit", pois=pois, minutes=matrix_from_positions([0, 0, 3], 10))
    assert res["feasible"] is True and len(res["days"][0]["stops"]) == 1
    [late] = res["retiming"]["days"][0]["stops"]
    assert late["violation"] == "closes" and late["closes_hhmm"] == "11:00"
    assert late["arrival_retimed_hhmm"] == "14:30"


def test_a_plan_re_solved_on_real_transit_times_passes(monkeypatch):
    # Rides run 15 min late, so walking wins some legs back: the loop re-prices and flips
    # legs to foot, and the checker still agrees from the engine's own times.
    foot = [[int(1.2 * v) for v in row] for row in MINUTES]
    monkeypatch.setattr(main, "get_mixed_matrix_min", lambda coords, **_: (
        MINUTES, [["transit"] * 4 for _ in range(4)], {"foot": foot, "transit": MINUTES}))
    monkeypatch.setattr(main, "engine_transit_route_seconds", lambda *a: 65 * 60.0)
    res = _solve(monkeypatch, "mixed", minutes=foot, travel_buffer_pct=10, stop_buffer_min=5)
    assert res["feasible"] is True
    assert "foot" in {s["mode_in"] for s in res["days"][0]["stops"]}


@pytest.mark.parametrize("seed", range(6))
def test_random_small_trips_pass(monkeypatch, seed):
    rnd = random.Random(seed)
    n_days, n_pois = rnd.randint(1, 3), rnd.randint(3, 8)
    hours = [None, {"default": {"open": "10:00", "close": "16:00"}},
             {d: {"open": "09:00", "close": "17:00"} for d in ("tue", "thu", "sat")},
             {"mon": {"open": "18:00", "close": "02:00"}, "wed": {"open": "08:00", "close": "12:00"}}]
    pois = [make_poi(f"p{i}", dwell_min=rnd.choice([30, 60, 90]), importance=rnd.random(),
                     hours=rnd.choice(hours)) for i in range(n_pois)]
    size = 2 * n_days + n_pois
    minutes = {m: [[0 if i == j else rnd.randint(1, 60) for j in range(size)] for i in range(size)]
               for m in ("foot", "transit", "car")}

    def mixed(coords, **_):
        f, t = minutes["foot"], minutes["transit"]
        return ([[min(p) for p in zip(*r)] for r in zip(f, t)],
                [["transit" if b < a else "foot" for a, b in zip(*r)] for r in zip(f, t)],
                {"foot": f, "transit": t})

    monkeypatch.setattr(main, "get_matrix_min", lambda coords, profile, **_: minutes[profile])
    monkeypatch.setattr(main, "get_mixed_matrix_min", mixed)
    monkeypatch.setattr(main, "engine_depart_date", lambda: "2027-03-01")
    monkeypatch.setattr(main, "engine_transit_route_seconds",
                        lambda *a: 60.0 * rnd.randint(1, 90))
    monkeypatch.setattr(main, "RETIME_MAX_RESOLVES", 1)
    res = main._solve(
        pois, [((0, 0, None), (0, 0, None))] * n_days, uniform_windows(n_days), 5, 1, "car",
        "http://t", [], None, travel_buffer_pct=rnd.choice([0, 7, 33]),
        travel_buffer_min=rnd.choice([0, 3]), stop_buffer_min=rnd.choice([0, 10]),
        day_modes=[rnd.choice(["car", "transit", "mixed"]) for _ in range(n_days)],
        dates=main._trip_dates(date(2027, 3, 1), n_days))
    assert res["feasible"] is True, res["reason"]
    assert any(d["stops"] for d in res["days"])


def test_a_rejected_mid_day_replan_leaves_the_trip_alone(db, monkeypatch):  # noqa: F811
    tid = _base_trip(db)["id"]
    before = main.get_trip(tid, db=db)
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    monkeypatch.setattr(main, "plan_trip", _lying)
    with pytest.raises(main.HTTPException) as e:
        main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="12:00"), db=db)
    assert e.value.status_code == 422
    assert "trip unchanged" in e.value.detail and "is planned for 11:30" in e.value.detail
    assert main.get_trip(tid, db=db) == before


# --- before every save --------------------------------------------------------------------

MONDAY = date(2027, 3, 1)
CLOSED_MONDAYS = {"tue": ("09:00", "18:00"), "wed": ("09:00", "18:00")}


def _save_body(trip, **changes):
    """What the page sends to save a loaded trip: its controls, and the plan on screen."""
    body = {"city": "denver", "title": "T", "days": trip["num_days"], "base_lat": 39.75,
            "base_lon": -104.99, "start_date": trip["start_date"], "locks": trip["locks"],
            "result": json.loads(json.dumps(trip)), **changes}
    return main.TripCreate(**body)


def _refused(call):
    with pytest.raises(main.HTTPException) as e:
        call()
    assert e.value.status_code == 422 and e.value.detail.startswith("Not saved: ")
    return e.value.detail


def test_saving_a_stop_on_a_closed_day_is_refused(db):  # noqa: F811
    trip = _base_trip(db)
    _set_hours(db, "bravo", CLOSED_MONDAYS)
    trip = main.get_trip(trip["id"], db=db)         # its cards show the new hours
    body = _save_body(trip, start_date=MONDAY)
    for call in (lambda: main.create_trip(body, db), lambda: main.update_trip(trip["id"], body, db)):
        assert "BRAVO is closed that day" in _refused(call)
    assert [t.id for t in store.list_trips("denver", db)] == [trip["id"]]
    assert main.get_trip(trip["id"], db=db) == trip
    # The same plan on a Tuesday is fine.
    assert main.update_trip(trip["id"], _save_body(trip, start_date=date(2027, 3, 2)), db)


def test_saving_a_route_trip_reads_the_hours_of_every_town(db):  # noqa: F811
    store.add_city("Denver", 39.75, -104.99, "west", db)
    store.add_city("Boulder", 40.01, -105.27, "west", db)
    store.add_poi("boulder", POICreate(name="Trail", lat=40, lon=-105.2, open="09:00", close="10:00"), db)
    anchor = main.DayAnchor(start_lat=39.75, start_lon=-104.99, end_lat=40.01, end_lon=-105.27)
    result = {"days": [{"stops": [_stop("boulder:trail", 600)], "return_hhmm": "12:00"}]}
    for pool in ([main.POIRef(city="boulder", id="trail")], []):    # in the pool or not
        assert "closes at 10:00" in _refused(lambda: main.create_trip(main.TripCreate(
            city="denver", title="R", mode="route", day_anchors=[anchor], poi_refs=pool,
            result=result), db))


@pytest.mark.parametrize("changes, text", [
    ({"end": "13:30"}, "CHARLIE ends at 14:00, after the day's end at 13:30"),
    ({"result": {"days": [{"stops": []}, {"stops": [_stop("alpha", 600)]}]}},
     "the trip has only 1 day"),
    ({"stop_buffer_min": 61}, "BRAVO is planned for 11:00, but can't be reached before 11:01"),
    ({"result": {"days": [{"stops": [{**_stop("alpha", 600), "arrival": "ten"}]}]}},
     "the plan can't be read"),
    ({"result": {"days": None}}, "the plan can't be read"),
])
def test_saving_a_plan_that_no_longer_fits_the_trip_is_refused(db, changes, text):  # noqa: F811
    trip = _base_trip(db)
    assert text in _refused(lambda: main.update_trip(trip["id"], _save_body(trip, **changes), db))
    assert main.get_trip(trip["id"], db=db) == trip


def _pin(pid, time):
    return Lock(poi_id=pid, type="pin", day=0, time=time)


def test_a_new_pin_is_saved_with_a_warning_and_reaches_the_days_replan(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    trip = _base_trip(db)                   # bravo is planned for 11:00
    assert "warnings" not in trip
    for _ in range(2):                      # and it stays a warning, not a refusal
        trip = main.update_trip(trip["id"], _save_body(trip, locks=[_pin("bravo", "12:30")]), db)
        [warning] = trip["warnings"]
        assert warning == ("Not in the plan yet: BRAVO is pinned at 12:30, but planned for 11:00. "
                           "Re-optimize, or replan the day.")
        assert main.get_trip(trip["id"], db=db)["warnings"] == [warning]
    trip = main.replan_day(trip["id"], main.ReplanDayRequest(day_index=0, now="08:30"), db=db)
    assert {s["poi_id"]: s["arrival_hhmm"] for s in trip["days"][0]["stops"]}["bravo"] == "12:30"
    assert "warnings" not in trip
    # Now the plan was solved with it, so a plan that misses it is refused.
    _assert_pin_counts(db, trip)


def _assert_pin_counts(db, trip):  # noqa: F811
    assert main.update_trip(trip["id"], _save_body(trip), db)
    broken = json.loads(json.dumps(trip))
    for s in broken["days"][0]["stops"]:        # the whole day 5 minutes late
        s["arrival"], s["departure"] = s["arrival"] + 5, s["departure"] + 5
    assert "Bravo is pinned at 12:30, but planned for 12:35" in _refused(
        lambda: main.update_trip(trip["id"], _save_body(trip, result=broken), db))
    # Moving the pin makes it a new one again: saved, with a warning.
    moved = main.update_trip(trip["id"], _save_body(trip, locks=[_pin("bravo", "15:00")]), db)
    assert "Bravo is pinned at 15:00, but planned for 12:30" in moved["warnings"][0]


def test_pins_a_plan_was_solved_with_still_count_on_save(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    trip = _base_trip(db)
    req = {"days": 1, "base_lat": 39.75, "base_lon": -104.99, "locks": [_pin("bravo", "12:30")]}
    plan = main.replan(main.ReplanRequest(city="denver", time_limit=1, **req), db)
    # The page's plan, and a server-side solve of the stored trip, both carry their pins.
    saved = main.create_trip(main.TripCreate(city="denver", title="T", result=plan, **req), db)
    assert "warnings" not in saved
    _assert_pin_counts(db, saved)
    main.update_trip(trip["id"], _save_body(trip, locks=[_pin("bravo", "12:30")]), db)
    trip = main.reoptimize_trip(trip["id"], time_limit=1, db=db)
    assert "warnings" not in trip and trip["solved_pins"]


def test_a_finished_or_unreadable_pin_gives_no_warning(db):  # noqa: F811
    trip = _base_trip(db)
    main.patch_stop(trip["id"], 0, 1, main.StopStatusPatch(status="done"), db=db)
    t = store.get_trip(trip["id"], db)
    t.locks = [_pin("bravo", "12:30").model_dump(), _pin("alpha", "noon").model_dump()]
    db.commit()
    assert "warnings" not in main.get_trip(trip["id"], db=db)


def test_a_pin_the_day_left_out_does_not_stop_a_save(db):  # noqa: F811
    trip = _base_trip(db)
    locks = [Lock(poi_id="zulu", type=t, time="12:00") for t in ("pin", "exclude")]
    assert main.update_trip(trip["id"], _save_body(trip, locks=locks), db)


def test_saving_checks_legs_when_the_solves_travel_times_are_cached(db, monkeypatch, tmp_path):  # noqa: F811
    cache = tmp_path / "matrix_cache.json"
    monkeypatch.setattr(main, "CACHE_PATH", cache)
    trip = _base_trip(db)               # alpha 09:00-10:00, bravo 11:00, charlie 13:00
    base = (39.75, -104.99)
    coords = [base, base, (39.70, -104.90), (39.71, -104.91), (39.72, -104.92)]
    minutes = [[0 if i == j else 60 for j in range(5)] for i in range(5)]

    def save(leg):
        minutes[2][3] = leg
        cache.write_text(json.dumps({_key(coords, "foot", main._engine_url("denver", db)): minutes}))
        return main.update_trip(trip["id"], _save_body(trip), db)

    assert save(60)
    assert "BRAVO is planned for 11:00, but can't be reached before 11:01" in _refused(lambda: save(61))
    cache.write_text("{half a fi")      # an unreadable cache is a miss, not a failed save
    assert main.update_trip(trip["id"], _save_body(trip), db)


def test_a_day_replanned_on_the_go_can_be_saved_again(db, monkeypatch, tmp_path):  # noqa: F811
    # At 08:30, before the day's planned start, then at 09:40 while alpha was planned until
    # 10:00: neither tail can be explained from the stop before it, and both are fine.
    cache = tmp_path / "matrix_cache.json"
    monkeypatch.setattr(main, "CACHE_PATH", cache)
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    tid = _base_trip(db)["id"]
    trip = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="08:30"), db=db)
    assert trip["days"][0]["stops"][0]["arrival"] == 510
    assert main.create_trip(_save_body(trip), db)

    tid = _base_trip_again(db)
    main.patch_stop(tid, 0, 0, main.StopStatusPatch(status="done"), db=db)
    trip = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="09:40"), db=db)
    assert trip["days"][0]["stops"][1]["arrival"] < 600
    _set_hours(db, "alpha", {"default": ("15:00", "18:00")})    # history isn't held to hours
    for _ in range(2):      # saving keeps the done mark, so the next save knows it is history
        trip = main.update_trip(tid, _save_body(trip), db)
        assert [s["status"] for s in trip["days"][0]["stops"]] == ["done", "planned", "planned"]
    assert "ALPHA is planned for 09:00, but opens at 15:00" in _refused(
        lambda: main.create_trip(_save_body(trip), db))         # a copy is all still to come
    _set_hours(db, "alpha", {"default": ("09:00", "18:00")})
    copy = main.create_trip(_save_body(trip), db)
    assert copy["stops_done"] == 0                  # a copy is a new trip, and still saves
    assert main.create_trip(_save_body(copy), db)


@pytest.mark.parametrize("sent_date", ["the plan's own", "moved by PATCH first"])
def test_marks_do_not_follow_a_plan_to_new_dates(db, sent_date):  # noqa: F811
    trip = _base_trip(db, start_date=date(2027, 3, 2))
    for seq in range(3):
        trip = main.patch_stop(trip["id"], 0, seq, main.StopStatusPatch(status="done"), db=db)
    # The same trip on the same date keeps them, whatever the hours are now.
    _set_hours(db, "bravo", {"wed": ("09:00", "18:00")})
    assert main.update_trip(trip["id"], _save_body(trip), db)["stops_done"] == 3
    if sent_date != "the plan's own":               # what the page's date box does
        main.patch_trip(trip["id"], main.TripPatch(start_date=MONDAY), db=db)
    moved = _save_body(trip, start_date=MONDAY)
    assert "BRAVO is closed that day" in _refused(lambda: main.update_trip(trip["id"], moved, db))
    assert "BRAVO is closed that day" in _refused(lambda: main.create_trip(moved, db))
    wednesday = _save_body(trip, start_date=date(2027, 3, 3))
    assert main.create_trip(wednesday, db)["stops_done"] == 0
    assert main.update_trip(trip["id"], wednesday, db)["stops_done"] == 0


@pytest.mark.parametrize("profile", ["foot", "transit", "mixed"])
def test_a_replanned_day_is_not_held_to_older_travel_times(db, monkeypatch, tmp_path, profile):  # noqa: F811
    # The replan rode on 10-minute legs. The cache still says 12 for the whole trip.
    cache = tmp_path / "matrix_cache.json"
    monkeypatch.setattr(main, "CACHE_PATH", cache)

    def legs(n, minutes):
        return [[0 if i == j else minutes for j in range(n)] for i in range(n)]

    monkeypatch.setattr(main, "get_matrix_min", lambda coords, **_: legs(len(coords), 10))
    monkeypatch.setattr(main, "get_mixed_matrix_min", lambda coords, **_: (
        legs(len(coords), 10), [["transit"] * len(coords) for _ in coords],
        {"foot": legs(len(coords), 30), "transit": legs(len(coords), 10)}))
    monkeypatch.setattr(main, "retime_plan", lambda *a, **k: None)
    tid = _base_trip(db)["id"]
    store.get_trip(tid, db).profile = profile
    db.commit()
    trip = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="08:30"), db=db)
    base = (39.75, -104.99)
    coords = [base, base, (39.70, -104.90), (39.71, -104.91), (39.72, -104.92)]
    url = main._engine_url("denver", db)
    cache.write_text(json.dumps({_key(coords, p, url): legs(5, 12) for p in ("foot", "transit")}))
    for _ in range(2):
        trip = main.update_trip(tid, _save_body(trip, profile=profile), db)
    # Not replanned: a walk is still held to the cache, a ride never is.
    del trip["days"][0]["replanned"]
    if profile == "foot":
        assert "can't be reached before" in _refused(
            lambda: main.update_trip(tid, _save_body(trip, profile=profile), db))
    else:
        assert main.update_trip(tid, _save_body(trip, profile=profile), db)


def test_an_unknown_mark_is_saved_as_planned(db):  # noqa: F811
    trip = _base_trip(db)
    trip["days"][0]["stops"][0]["status"] = "lost"
    trip = main.update_trip(trip["id"], _save_body(trip), db)
    assert trip["days"][0]["stops"][0]["status"] == "planned"


def _base_trip_again(db):  # noqa: F811
    stops = [_stop("alpha", 540), _stop("bravo", 660), _stop("charlie", 780)]
    return main.create_trip(main.TripCreate(
        city="denver", title="T2", days=1, base_lat=39.75, base_lon=-104.99,
        result={"days": [{"stops": stops, "return_hhmm": "18:00"}]}), db)["id"]
