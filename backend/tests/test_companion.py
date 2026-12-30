"""Trip-companion (day-of execution) unit tests — HYL-93/94/97/98.

Same offline style as the rest of the suite: the store round-trips run on in-memory
SQLite, solve paths monkeypatch `main.get_matrix_min` (and route mode's region lookup),
and the solver tests build POIs/matrices by hand via conftest helpers.
"""

from datetime import date

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main, models_db, store
from app.db import Base
from app.hours import rule_from_weekly_hours, trip_windows
from app.models import Lock, POICreate
from app.solver import min_to_hhmm, plan_trip
from tests.conftest import base_line, make_poi


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _rec):          # SQLite needs FK enforcement turned on
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _zero_matrix(coords, **kw):
    n = len(coords)
    return [[0] * n for _ in range(n)]


def _stop(pid, arr, *, name=None, lat=39.7, lon=-104.9, dwell=60, travel_in=10):
    return {"poi_id": pid, "name": name or pid.upper(), "lat": lat, "lon": lon,
            "arrival": arr, "departure": arr + dwell, "dwell": dwell,
            "travel_in": travel_in, "buffer_in": 0,
            "arrival_hhmm": min_to_hhmm(arr), "departure_hhmm": min_to_hhmm(arr + dwell)}


def _canned(stops, extra_day=None):
    days = [{"stops": stops, "return_hhmm": "18:00",
             "travel_min": sum(s["travel_in"] for s in stops) or 0, "buffer_min": 0,
             "day_start": "09:00", "day_end": "19:00"}]
    if extra_day is not None:
        days.append(extra_day)
    return {"feasible": True, "dropped": [], "total_buffer_min": 0,
            "total_travel_min": sum(d["travel_min"] for d in days), "days": days}


def _base_trip(db, *, stops=None, locks=(), start_date=None, days=1):
    """A saved 1-day (default) base trip in Denver over library POIs alpha/bravo/charlie,
    with a canned result so no engine is touched at create time."""
    store.add_city("Denver", 39.75, -104.99, "west", db)
    for name, lat, lon in (("Alpha", 39.70, -104.90), ("Bravo", 39.71, -104.91),
                           ("Charlie", 39.72, -104.92)):
        store.add_poi("denver", POICreate(name=name, lat=lat, lon=lon), db)
    stops = stops if stops is not None else [
        _stop("alpha", 540, lat=39.70, lon=-104.90),
        _stop("bravo", 660, lat=39.71, lon=-104.91),
        _stop("charlie", 780, lat=39.72, lon=-104.92),
    ]
    req = main.TripCreate(city="denver", title="T", days=days, start_date=start_date,
                          base_lat=39.75, base_lon=-104.99, locks=list(locks),
                          result=_canned(stops))
    return main.create_trip(req, db)


# --- HYL-93: per-stop progress -------------------------------------------------

def test_set_stop_status_roundtrip(db):
    tid = _base_trip(db)["id"]
    out = main.patch_stop(tid, 0, 1, main.StopStatusPatch(status="done"), db=db)
    assert [s["status"] for s in out["days"][0]["stops"]] == ["planned", "done", "planned"]
    assert out["stops_done"] == 1
    # back to planned un-marks
    out = main.patch_stop(tid, 0, 1, main.StopStatusPatch(status="planned"), db=db)
    assert out["stops_done"] == 0
    with pytest.raises(main.HTTPException) as e:
        main.patch_stop(tid, 0, 99, main.StopStatusPatch(status="done"), db=db)
    assert e.value.status_code == 404


def test_reoptimize_preserves_stop_status(db):
    out = _base_trip(db)
    t = store.get_trip(out["id"], db)
    main.patch_stop(t.id, 0, 0, main.StopStatusPatch(status="done"), db=db)
    main.patch_stop(t.id, 0, 2, main.StopStatusPatch(status="skipped"), db=db)
    # a full re-solve (same canned result) must carry the day-of progress by poi_id
    store.replace_trip_result(t, t.result, db)
    assert {s.poi_id: s.status for s in store.trip_stops(t.id, db)} == {
        "alpha": "done", "bravo": "planned", "charlie": "skipped"}


# --- HYL-94: _tail_locks (pure) ------------------------------------------------

def test_tail_locks_mapping():
    remaining = {"a", "b", "c"}
    locks = [
        {"poi_id": "a", "type": "day", "day": 1},        # this day -> include
        {"poi_id": "b", "type": "pin", "day": 1, "time": "15:00"},   # -> pin on day 0
        {"poi_id": "c", "type": "include"},
        {"poi_id": "a", "type": "day", "day": 0},        # other day -> dropped
        {"poi_id": "gone", "type": "include"},           # not remaining -> dropped
    ]
    out = main._tail_locks(locks, remaining, day_index=1, now_min=720)
    assert [(lk.poi_id, lk.type, lk.day, lk.time) for lk in out] == [
        ("a", "include", None, None),
        ("b", "pin", 0, "15:00"),
        ("c", "include", None, None),
    ]


def test_tail_locks_passed_pin_is_422():
    with pytest.raises(main.HTTPException) as e:
        main._tail_locks([{"poi_id": "b", "type": "pin", "day": 0, "time": "11:00"}],
                         {"b"}, day_index=0, now_min=720)
    assert e.value.status_code == 422
    assert "already passed" in e.value.detail


# --- HYL-94: replan-day --------------------------------------------------------

def test_replan_day_keeps_done_and_resolves_rest(db, monkeypatch):
    tid = _base_trip(db)["id"]
    main.patch_stop(tid, 0, 0, main.StopStatusPatch(status="done"), db=db)
    captured = {}

    def fake_matrix(coords, **kw):
        captured["coords"] = coords
        return _zero_matrix(coords)

    monkeypatch.setattr(main, "get_matrix_min", fake_matrix)
    out = main.replan_day(tid, main.ReplanDayRequest(
        day_index=0, now="12:00", lat=39.741, lon=-104.988), db=db)

    # the tail solve started from the client's position, at 12:00
    assert captured["coords"][0] == (39.741, -104.988)
    assert out["replanned"] == {"day_index": 0, "now": "12:00",
                                "from": {"lat": 39.741, "lon": -104.988, "source": "client"}}
    day = out["days"][0]
    # done history first (original planned time kept), fresh tail after, re-sequenced
    assert day["stops"][0]["poi_id"] == "alpha"
    assert day["stops"][0]["status"] == "done"
    assert day["stops"][0]["arrival"] == 540
    tail = day["stops"][1:]
    assert {s["poi_id"] for s in tail} == {"bravo", "charlie"}
    assert all(s["status"] == "planned" and s["arrival"] >= 720 for s in tail)
    # merged totals: done leg (10) + zero-travel tail
    assert day["travel_min"] == 10
    assert out["total_travel_min"] == 10


def test_replan_day_uses_the_days_stored_mode(db, monkeypatch):
    """HYL-74 x HYL-94: a trip with per-day modes replans the tail on THAT day's mode,
    not the scalar trip profile."""
    tid = _base_trip(db, days=2)["id"]
    t = store.get_trip(tid, db)
    t.day_modes = ["foot", "car"]
    db.commit()
    profiles = []

    def fake_matrix(coords, **kw):
        profiles.append(kw.get("profile"))
        return _zero_matrix(coords)

    monkeypatch.setattr(main, "get_matrix_min", fake_matrix)
    main.replan_day(tid, main.ReplanDayRequest(day_index=1, now="12:00"), db=db)
    assert profiles == ["car"]


def test_replan_day_position_fallbacks(db, monkeypatch):
    tid = _base_trip(db)["id"]
    captured = {}

    def fake_matrix(coords, **kw):
        captured["coords"] = coords
        return _zero_matrix(coords)

    monkeypatch.setattr(main, "get_matrix_min", fake_matrix)
    # no coords, no done stop -> the day's start anchor (the base)
    out = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="12:00"), db=db)
    assert out["replanned"]["from"]["source"] == "day_start"
    assert captured["coords"][0] == (39.75, -104.99)
    # with a done stop -> its snapshot position
    main.patch_stop(tid, 0, 1, main.StopStatusPatch(status="done"), db=db)
    out = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="13:00"), db=db)
    assert out["replanned"]["from"]["source"] == "last_done"
    assert captured["coords"][0] == (39.71, -104.91)


def test_replan_day_skip_appends_exclude_lock_once(db, monkeypatch):
    tid = _base_trip(db)["id"]
    main.patch_stop(tid, 0, 2, main.StopStatusPatch(status="skipped"), db=db)
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    out = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="12:00"), db=db)
    # the skipped stop is gone from the day and persisted as an exclude lock
    assert "charlie" not in {s["poi_id"] for s in out["days"][0]["stops"]}
    excludes = [lk for lk in out["locks"] if lk["type"] == "exclude"]
    assert [lk["poi_id"] for lk in excludes] == ["charlie"]
    # replanning again doesn't duplicate it
    out = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="13:00"), db=db)
    assert len([lk for lk in out["locks"] if lk["type"] == "exclude"]) == 1


def test_second_replan_preserves_first_replans_done_history(db, monkeypatch):
    # A stop marked done AFTER a replan must keep the FIRST replan's solved time through a
    # second replan — exercising old_by_id reconstruction from a previously merged result.
    tid = _base_trip(db)["id"]
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    out = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="12:00"), db=db)
    first = {s["poi_id"]: s["arrival"] for s in out["days"][0]["stops"]}
    done_id = out["days"][0]["stops"][0]["poi_id"]
    main.patch_stop(tid, 0, 0, main.StopStatusPatch(status="done"), db=db)

    out2 = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="14:00"), db=db)
    day = out2["days"][0]
    assert day["stops"][0]["poi_id"] == done_id
    assert day["stops"][0]["status"] == "done"
    assert day["stops"][0]["arrival"] == first[done_id]   # history kept from replan #1
    assert all(s["arrival"] >= 840 for s in day["stops"][1:])   # tail re-solved from 14:00


def test_replan_day_validation_422s(db):
    tid = _base_trip(db)["id"]
    for req in (main.ReplanDayRequest(day_index=0, now="20:00"),      # day is over
                main.ReplanDayRequest(day_index=0, now="25:00"),      # not a clock value
                main.ReplanDayRequest(day_index=5, now="12:00"),      # no such day
                main.ReplanDayRequest(day_index=0, now="12:00", lat=39.7)):  # lat sans lon
        with pytest.raises(main.HTTPException) as e:
            main.replan_day(tid, req, db=db)
        assert e.value.status_code == 422


def test_replan_day_infeasible_leaves_trip_unchanged(db, monkeypatch):
    # bravo pinned at 18:30 can't fit (dwell 60, day ends 19:00) -> graceful 422
    tid = _base_trip(db)["id"]
    store.get_trip(tid, db).locks = [{"poi_id": "bravo", "type": "pin", "day": 0, "time": "18:30"}]
    db.commit()
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    with pytest.raises(main.HTTPException) as e:
        main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="12:00"), db=db)
    assert e.value.status_code == 422
    rows = store.trip_stops(tid, db)
    assert len(rows) == 3 and all(s.status == "planned" for s in rows)
    assert len(store.get_trip(tid, db).locks) == 1


def test_replan_day_route_mode(db, monkeypatch):
    store.add_city("Denver", 39.75, -104.99, "west", db)
    store.add_city("Boulder", 40.01, -105.27, "west", db)
    store.add_poi("denver", POICreate(name="Museum", lat=39.70, lon=-104.90), db)
    store.add_poi("boulder", POICreate(name="Trail", lat=40.00, lon=-105.20), db)
    stops = [_stop("denver:museum", 600, name="Museum", lat=39.70, lon=-104.90),
             _stop("boulder:trail", 780, name="Trail", lat=40.00, lon=-105.20)]
    req = main.TripCreate(
        city="denver", title="RT", mode="route",
        day_anchors=[main.DayAnchor(start_lat=39.75, start_lon=-104.99, start_name="Denver",
                                    end_lat=40.01, end_lon=-105.27, end_name="Boulder")],
        poi_refs=[main.POIRef(city="denver", id="museum"),
                  main.POIRef(city="boulder", id="trail")],
        result=_canned(stops))
    tid = main.create_trip(req, db)["id"]
    main.patch_stop(tid, 0, 0, main.StopStatusPatch(status="done"), db=db)
    captured = {}

    def fake_matrix(coords, **kw):
        captured["coords"] = coords
        return _zero_matrix(coords)

    monkeypatch.setattr(main, "get_matrix_min", fake_matrix)
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    out = main.replan_day(tid, main.ReplanDayRequest(day_index=0, now="12:00"), db=db)

    # tail runs from the done stop to the route day's own end anchor
    assert captured["coords"][0] == (39.70, -104.90)
    assert captured["coords"][1] == (40.01, -105.27)
    day = out["days"][0]
    assert [s["poi_id"] for s in day["stops"]] == ["denver:museum", "boulder:trail"]
    assert [s["status"] for s in day["stops"]] == ["done", "planned"]


# --- HYL-97: per-weekday opening hours -----------------------------------------

MON_TUE = [date(2027, 3, 1), date(2027, 3, 2)]


def test_weekday_closed_day_shifts_poi_to_open_day():
    # Curated per-weekday with no "mon" and no "default" = closed Monday.
    pois = [make_poi("m", hours={"tue": {"open": "09:00", "close": "17:00"}})]
    day_anchors, windows, matrix = base_line(2, [1.0])
    res = plan_trip(pois, matrix, day_anchors, windows, 1, poi_windows=trip_windows(pois, MON_TUE, 2))
    assert res["feasible"] is True
    assert [len(d["stops"]) for d in res["days"]] == [0, 1]


def test_weekday_day_lock_on_closed_day_is_infeasible():
    pois = [make_poi("m", hours={"tue": {"open": "09:00", "close": "17:00"}})]
    day_anchors, windows, matrix = base_line(2, [1.0])
    res = plan_trip(pois, matrix, day_anchors, windows, 1,
                    locks=[Lock(poi_id="m", type="day", day=0)],
                    poi_windows=trip_windows(pois, MON_TUE, 2))
    assert res["feasible"] is False
    assert "m" in res["reason"]


def test_weekday_specific_hours_bound_arrival_per_day():
    # mon 09:00-11:00 vs sat 15:00-17:00: wherever the solver puts it, the arrival must
    # respect THAT day's window (the union alone would allow a 09:00 Saturday arrival).
    pois = [make_poi("m", hours={"mon": {"open": "09:00", "close": "11:00"},
                                 "sat": {"open": "15:00", "close": "17:00"}})]
    day_anchors, windows, matrix = base_line(2, [1.0])
    res = plan_trip(pois, matrix, day_anchors, windows, 1,
                    poi_windows=trip_windows(pois, [date(2027, 3, 1), date(2027, 3, 6)], 2))
    assert res["feasible"] is True
    placed = [(d_i, s) for d_i, d in enumerate(res["days"]) for s in d["stops"]]
    assert len(placed) == 1
    d_i, s = placed[0]
    lo, hi = ((540, 600), (900, 960))[d_i]   # close - dwell(60)
    assert lo <= s["arrival"] <= hi


def test_undated_trip_uses_the_most_common_day():
    # Undated solve: "default" covers six days a week, so it governs every trip day.
    pois = [make_poi("m", hours={"default": {"open": "09:00", "close": "17:00"},
                                 "sun": {"open": "12:00", "close": "13:00"}})]
    day_anchors, windows, matrix = base_line(1, [1.0])
    openings = trip_windows(pois, None, 1)
    assert openings == {"m": [((540, 1020),)]}
    res = plan_trip(pois, matrix, day_anchors, windows, 1, poi_windows=openings)
    assert res["feasible"] is True and len(res["days"][0]["stops"]) == 1


def _set_hours(db, poi_id, hours):
    row = db.get(models_db.POI, ("denver", poi_id))
    row.hours_rule = rule_from_weekly_hours(
        {k: {"open": o, "close": c} for k, (o, c) in hours.items()})
    db.commit()


def test_replan_on_day_three_uses_day_threes_hours(db, monkeypatch):
    # Mon Mar 1 to Wed Mar 3. Alpha opens 16:00 on Wednesdays, bravo is closed then: a
    # replan of day 3 must read Wednesday, not the trip's first day.
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    empty = {"stops": [], "return_hhmm": "09:00", "travel_min": 0, "buffer_min": 0}
    tid = _base_trip(db, days=3, start_date=date(2027, 3, 1), stops=[])["id"]
    t = store.get_trip(tid, db)
    day3 = {**empty, "stops": [_stop("alpha", 600), _stop("bravo", 700)]}
    store.replace_trip_result(t, {**t.result, "days": [empty, empty, day3]}, db)
    _set_hours(db, "alpha", {"default": ("09:00", "18:00"), "wed": ("16:00", "18:00")})
    _set_hours(db, "bravo", {"mon": ("09:00", "18:00"), "tue": ("09:00", "18:00")})
    out = main.replan_day(tid, main.ReplanDayRequest(day_index=2, now="12:00"), db=db)
    assert [(s["poi_id"], s["arrival"]) for s in out["days"][2]["stops"]] == [("alpha", 960)]
    assert [d["poi_id"] for d in out["dropped"]] == ["bravo"]


def test_reoptimize_follows_the_trips_dates(db, monkeypatch):
    # Thu Dec 24 to Sat Dec 26: alpha opens on Saturdays only, so it can only be day 3.
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    tid = _base_trip(db, days=3, start_date=date(2026, 12, 24))["id"]
    _set_hours(db, "alpha", {"sat": ("10:00", "17:00")})
    out = main.reoptimize_trip(tid, time_limit=1, db=db)
    day_of = {s["poi_id"]: i for i, d in enumerate(out["days"]) for s in d["stops"]}
    assert day_of["alpha"] == 2


# --- HYL-98: ICS export ---------------------------------------------------------

def test_trip_ics_events_and_skips(db):
    tid = _base_trip(db, start_date=date(2026, 7, 7))["id"]
    main.patch_stop(tid, 0, 2, main.StopStatusPatch(status="skipped"), db=db)
    res = main.trip_ics(tid, db=db)
    body = res.body.decode()
    assert res.media_type == "text/calendar"
    assert body.count("BEGIN:VEVENT") == 2            # the skipped stop is omitted
    assert "DTSTART:20260707T090000" in body          # alpha arrives 09:00 on day 1
    assert "DTEND:20260707T100000" in body            # + dwell 60
    assert "SUMMARY:ALPHA" in body
    assert "LOCATION:ALPHA" in body                   # the place name; coordinates in GEO
    assert f"UID:trip-{tid}-alpha@trip-planner" in body   # poi_id-based: stable across re-solves
    assert "CHARLIE" not in body
    # RFC 5545 §3.1: every physical line ≤ 75 octets
    assert all(len(line.encode()) <= 75 for line in body.split("\r\n"))


def test_trip_ics_folds_long_lines(db):
    long_name = "The Extraordinarily Long Museum of Very Specific Things " * 3
    stops = [_stop("alpha", 540, name=long_name)]
    tid = _base_trip(db, stops=stops, start_date=date(2026, 7, 7))["id"]
    body = main.trip_ics(tid, db=db).body.decode()
    lines = body.split("\r\n")
    assert all(len(line.encode()) <= 75 for line in lines)
    # unfolding (strip CRLF + one leading space) reconstructs the full SUMMARY
    unfolded = body.replace("\r\n ", "")
    assert f"SUMMARY:{long_name}" in unfolded


def test_trip_ics_requires_start_date(db):
    tid = _base_trip(db)["id"]
    with pytest.raises(main.HTTPException) as e:
        main.trip_ics(tid, db=db)
    assert e.value.status_code == 422
