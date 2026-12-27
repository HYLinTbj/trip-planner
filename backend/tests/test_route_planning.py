"""Unit tests for the route-mode solve path (main._run_route).

The routing engine + region lookup are monkeypatched, so no network/DB is touched — this
exercises the within-region guard and the per-day-leg response shaping (HYL-68).
"""

import pytest

from app import main
from app.models import DayWindow, Lock
from tests.conftest import make_poi, matrix_from_positions


def test_run_route_shapes_per_day_anchors(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    # coords = [start(0,0), end(10,0), p1(3,0), p2(7,0)] -> positions on a line
    monkeypatch.setattr(main, "get_matrix_min",
                        lambda coords, **kw: matrix_from_positions([0, 10, 3, 7], gap=10))

    pois = [make_poi("p1", lat=3, lon=0), make_poi("p2", lat=7, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "car", [])

    assert res["feasible"] is True
    assert res["profile"] == "car"                 # solved costing surfaced (HYL-70: /route-geometry matches it)
    assert "base" not in res                       # a route trip has no single base
    assert "day_start" not in res and "day_end" not in res   # HYL-69: no top-level envelope
    day = res["days"][0]
    assert day["start"] == {"lat": 0, "lon": 0, "name": "A"}
    assert day["end"] == {"lat": 10, "lon": 0, "name": "B"}
    assert (day["day_start"], day["day_end"]) == ("09:00", "19:00")   # each day carries its window
    assert {s["poi_id"] for s in day["stops"]} == {"p1", "p2"}   # both on the A→B leg


def test_run_route_honors_per_day_windows(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min",
                        lambda coords, **kw: matrix_from_positions([0, 10, 10, 30, 5, 20], gap=10))
    # Two days (A→B, B→C) with distinct windows — each day's window must surface in the output.
    pois = [make_poi("p1", lat=5, lon=0), make_poi("p2", lat=20, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B")), ((10, 0, "B"), (30, 0, "C"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "car", [],
                          [(420, 660), (660, 1080)])
    assert res["feasible"] is True
    assert [(d["day_start"], d["day_end"]) for d in res["days"]] == \
        [("07:00", "11:00"), ("11:00", "18:00")]


def test_day_windows_min_validates_count_and_order():
    # Wrong count -> 422; start >= end -> 422; empty -> the scalar default for every day.
    with pytest.raises(main.HTTPException) as e1:
        main._day_windows_min([DayWindow(start="09:00", end="19:00")], "09:00", "19:00", 2)
    assert e1.value.status_code == 422
    with pytest.raises(main.HTTPException) as e2:
        main._day_windows_min([DayWindow(start="19:00", end="09:00")], "09:00", "19:00", 1)
    assert e2.value.status_code == 422
    assert main._day_windows_min([], "09:00", "19:00", 2) == [(540, 1140), (540, 1140)]


def test_day_windows_min_rejects_out_of_range_clock_values():
    # A syntactically HH:MM-looking value that isn't a real clock time (HYL-85) -> 422,
    # not a silently malformed >24h window (e.g. 25:00 -> 1500 min with start < end).
    for bad in ("25:00", "99:99", "12:70"):
        with pytest.raises(main.HTTPException) as e:
            main._day_windows_min([DayWindow(start=bad, end="19:00")], "09:00", "19:00", 1)
        assert e.value.status_code == 422
    # the end side is validated too
    with pytest.raises(main.HTTPException) as e2:
        main._day_windows_min([DayWindow(start="09:00", end="24:00")], "09:00", "19:00", 1)
    assert e2.value.status_code == 422


def test_day_windows_min_scalar_fallback_validates_clock():
    # The empty-day_windows fallback (taken by /plan always, and /replan//plan-route when no
    # per-day hours are set) must reject a bad scalar start/end too — not just the loop (HYL-85).
    with pytest.raises(main.HTTPException) as e1:
        main._day_windows_min([], "25:00", "19:00", 2)
    assert e1.value.status_code == 422
    with pytest.raises(main.HTTPException) as e2:
        main._day_windows_min([], "09:00", "12:70", 2)
    assert e2.value.status_code == 422


def test_run_route_rejects_malformed_scalar_start(monkeypatch):
    # A bad scalar start reaches the solve via _run_route's window fallback — must 422, not
    # become a silently >24h window (HYL-85). Region is in-bounds so the window build is reached.
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    with pytest.raises(main.HTTPException) as e:
        main._run_route([make_poi("p1", lat=3, lon=0)],
                        [((0, 0, "A"), (10, 0, "B"))], "25:00", "19:00", 5, 1, "car", [])
    assert e.value.status_code == 422


def test_run_route_rejects_malformed_pin_time(monkeypatch):
    # A pin lock's "HH:MM" is otherwise parsed by the solver's bare hhmm_to_min, where "12:70"
    # would silently become 13:10. _solve validates every pin time first -> 422 (HYL-85).
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min",
                        lambda coords, **kw: matrix_from_positions([0, 10, 3], gap=10))
    with pytest.raises(main.HTTPException) as e:
        main._run_route([make_poi("p1", lat=3, lon=0)],
                        [((0, 0, "A"), (10, 0, "B"))], "09:00", "19:00", 5, 1, "car",
                        [Lock(poi_id="p1", type="pin", time="12:70")])
    assert e.value.status_code == 422


def test_run_route_travel_buffer_reported_separately_from_travel(monkeypatch):
    # HYL-92: a travel buffer still reserves real schedule time, but reporting keeps it
    # distinct — `total_travel_min` stays the honest road time (unchanged by the buffer)
    # while the padding surfaces as `total_buffer_min` (per day + per stop too).
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min",
                        lambda coords, **kw: matrix_from_positions([0, 10, 3, 7], gap=10))
    pois = [make_poi("p1", lat=3, lon=0), make_poi("p2", lat=7, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]

    plain = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "car", [])
    padded = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "car", [],
                             buffers=(50, 0, 0))   # +50% on every leg

    # Real travel is identical — the buffer no longer inflates the reported road time.
    assert padded["total_travel_min"] == plain["total_travel_min"]
    assert plain["total_buffer_min"] == 0          # no buffer requested -> no padding
    assert padded["total_buffer_min"] > 0          # the reserved cushion is visible on its own
    # Per-day and per-stop breakdowns mirror the totals.
    assert sum(d["buffer_min"] for d in padded["days"]) == padded["total_buffer_min"]
    assert all(s["buffer_in"] == 0 for d in plain["days"] for s in d["stops"])
    assert any(s["buffer_in"] > 0 for d in padded["days"] for s in d["stops"])


def test_run_route_rejects_cross_region(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: None)
    with pytest.raises(main.HTTPException) as exc:
        main._run_route([make_poi("p1", lat=1, lon=1)],
                        [((0, 0, "A"), (1, 1, "B"))], "09:00", "19:00", 5, 1, "car", [])
    assert exc.value.status_code == 422


def test_run_route_keeps_same_name_pois_from_different_cities_distinct(monkeypatch):
    # A cross-city pool gives two POIs the same NAME but distinct city-qualified ids
    # (store.pool_poi_id). The output must keep them separate — before the fix, _solve's
    # by_id collapsed equal ids and cross-wired one stop's coordinates onto the other.
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    # coords = [start(0), end(30), denver "Museum"(10), boulder "Museum"(20)] on a line
    monkeypatch.setattr(main, "get_matrix_min",
                        lambda coords, **kw: matrix_from_positions([0, 30, 10, 20], gap=10))

    pois = [make_poi("denver:museum", name="Museum", lat=10, lon=0),
            make_poi("boulder:museum", name="Museum", lat=20, lon=0)]
    res = main._run_route(pois, [((0, 0, "A"), (30, 0, "B"))], "09:00", "19:00", 5, 1, "car", [])

    assert res["feasible"] is True
    stops = {s["poi_id"]: s for s in res["days"][0]["stops"]}
    assert set(stops) == {"denver:museum", "boulder:museum"}
    assert stops["denver:museum"]["lat"] == 10      # coordinates not cross-wired
    assert stops["boulder:museum"]["lat"] == 20


# --- HYL-74 mixed profile wiring + HYL-73 retiming wiring (main._solve) --------

def _line_matrix(coords, **kw):
    return matrix_from_positions([0, 10, 3, 7], gap=10)


def _uniform_modes(n, mode):
    return [[mode] * n for _ in range(n)]


def _mixed_line(positions, mode):
    """What get_mixed_matrix_min returns when `mode` wins every leg."""
    m = matrix_from_positions(positions, gap=10)
    slower = [[2 * v for v in row] for row in m]
    other = "foot" if mode == "transit" else "transit"
    return m, _uniform_modes(len(m), mode), {mode: m, other: slower}


def test_mixed_profile_uses_min_matrix_and_annotates_modes(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("wrong builder")))
    monkeypatch.setattr(main, "get_mixed_matrix_min",
                        lambda coords, **kw: _mixed_line([0, 10, 3, 7], "transit"))
    monkeypatch.setattr(main, "retime_plan", lambda *a, **k: None)

    pois = [make_poi("p1", lat=3, lon=0), make_poi("p2", lat=7, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "mixed", [])

    assert res["feasible"] is True
    assert res["profile"] == "mixed"
    day = res["days"][0]
    assert all(s["mode_in"] == "transit" for s in day["stops"])
    assert day["return_mode"] == "transit"


def test_single_mode_profiles_have_no_mode_keys(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min", _line_matrix)

    pois = [make_poi("p1", lat=3, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "car", [])
    assert "mode_in" not in res["days"][0]["stops"][0]
    assert "return_mode" not in res["days"][0]


def test_mixed_profile_rejected_under_osrm(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "ROUTING_ENGINE", "osrm")
    pois = [make_poi("p1", lat=3, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    with pytest.raises(main.HTTPException) as exc:
        main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "mixed", [])
    assert exc.value.status_code == 422


def test_retiming_attached_for_transit_profile(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min", _line_matrix)
    captured = {}

    def fake_retime(days, day_windows, by_id, pins, *, stop_buffer_min, leg_seconds,
                    day_modes=None):
        captured["days"] = days
        captured["stop_buffer_min"] = stop_buffer_min
        return {"legs_retimed": 1, "violations": 0, "days": []}

    monkeypatch.setattr(main, "retime_plan", fake_retime)
    pois = [make_poi("p1", lat=3, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "transit", [],
                          buffers=(0, 0, 7))
    # clean retiming -> no re-solve; the block gains the HYL-73 phase-2 iteration count
    assert res["retiming"] == {"legs_retimed": 1, "violations": 0, "days": [], "iterations": 1}
    assert captured["stop_buffer_min"] == 7
    assert captured["days"] is res["days"]


def test_retiming_skipped_for_foot_and_under_osrm(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min", _line_matrix)
    monkeypatch.setattr(main, "retime_plan",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run")))

    pois = [make_poi("p1", lat=3, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "foot", [])
    assert "retiming" not in res

    monkeypatch.setattr(main, "ROUTING_ENGINE", "osrm")
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "transit", [])
    assert "retiming" not in res


def test_retiming_none_result_leaves_response_unchanged(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min", _line_matrix)
    monkeypatch.setattr(main, "retime_plan", lambda *a, **k: None)
    pois = [make_poi("p1", lat=3, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "transit", [])
    assert "retiming" not in res


# --- HYL-74 tier 2: per-day travel modes ---------------------------------------

def test_day_modes_validator():
    assert main._day_modes(None, 2) is None
    assert main._day_modes([], 2) is None
    assert main._day_modes(["car", "transit"], 2) == ["car", "transit"]
    with pytest.raises(main.HTTPException) as e1:            # wrong count
        main._day_modes(["car"], 2)
    assert e1.value.status_code == 422
    with pytest.raises(main.HTTPException) as e2:            # unknown profile
        main._day_modes(["car", "plane"], 2)
    assert e2.value.status_code == 422


def test_day_modes_builds_one_matrix_per_distinct_mode(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    fetched = []

    positions = [0, 10] * 3 + [3, 7]      # 3 days x 2 anchor nodes, then the two POIs

    def fake_get(coords, profile=None, **kw):
        fetched.append(profile)
        return matrix_from_positions(positions, gap=10)

    monkeypatch.setattr(main, "get_matrix_min", fake_get)
    monkeypatch.setattr(main, "get_mixed_matrix_min",
                        lambda coords, **kw: _mixed_line(positions, "transit"))
    monkeypatch.setattr(main, "retime_plan", lambda *a, **k: None)

    pois = [make_poi("p1", lat=3, lon=0), make_poi("p2", lat=7, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))] * 3
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "foot", [],
                          day_modes=["car", "mixed", "car"])
    assert fetched == ["car"]                    # one build per distinct single mode
    assert res["feasible"] is True
    assert [d["mode"] for d in res["days"]] == ["car", "mixed", "car"]
    # only the mixed day carries per-leg mode keys
    for d in res["days"]:
        has_modes = all("mode_in" in s for s in d["stops"]) if d["stops"] else "return_mode" in d
        assert has_modes == (d["mode"] == "mixed") or not d["stops"]


def test_day_modes_none_keeps_scalar_shape(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min", _line_matrix)
    pois = [make_poi("p1", lat=3, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "car", [])
    assert "mode" not in res["days"][0]


def test_mixed_day_mode_rejected_under_osrm(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "ROUTING_ENGINE", "osrm")
    pois = [make_poi("p1", lat=3, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))] * 2
    with pytest.raises(main.HTTPException) as exc:
        main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "foot", [],
                        day_modes=["foot", "mixed"])
    assert exc.value.status_code == 422


def test_retiming_gate_fires_when_any_day_is_transit(monkeypatch):
    # profile is foot, but one day rides transit -> retiming runs and receives the modes
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min",
                        lambda coords, **kw: matrix_from_positions([0, 10, 0, 10, 3, 7], gap=10))
    captured = {}

    def fake_retime(days, day_windows, by_id, pins, *, stop_buffer_min, leg_seconds,
                    day_modes=None):
        captured["day_modes"] = day_modes
        return None

    monkeypatch.setattr(main, "retime_plan", fake_retime)
    pois = [make_poi("p1", lat=3, lon=0), make_poi("p2", lat=7, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))] * 2
    main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "foot", [],
                    day_modes=["foot", "transit"])
    assert captured["day_modes"] == ["foot", "transit"]


# --- HYL-73 phase 2: the time-aware re-solve loop ------------------------------

def _rt(violations, delta):
    """A minimal retiming dict the loop's max_delta/score can read."""
    return {"legs_retimed": 1, "violations": violations,
            "days": [{"stops": [{"delta_min": delta}], "return_delta_min": 0}]}


def _loop_harness(monkeypatch, retime_script, apply_changed=1, second_infeasible=False):
    """Wire _run_route for a transit solve with scripted retime_plan outputs and a fake
    apply_retimed_arcs. Returns (result, counters)."""
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    fake_matrix = matrix_from_positions([0, 10, 3, 7], gap=10)
    monkeypatch.setattr(main, "get_matrix_min", lambda coords, **kw: fake_matrix)

    counters = {"solves": 0, "applies": 0, "raw_seen": []}
    real_plan_trip = main.plan_trip

    def counting_plan_trip(*a, **kw):
        counters["solves"] += 1
        if second_infeasible and counters["solves"] >= 2:
            return {"feasible": False, "reason": "boom", "days": [],
                    "dropped": [], "auto_dropped": [],
                    "total_travel_min": 0, "total_buffer_min": 0}
        return real_plan_trip(*a, **kw)

    monkeypatch.setattr(main, "plan_trip", counting_plan_trip)

    script = list(retime_script)

    def fake_retime(days, day_windows, by_id, pins, *, stop_buffer_min, leg_seconds,
                    day_modes=None):
        return script.pop(0) if script else _rt(0, 0)

    monkeypatch.setattr(main, "retime_plan", fake_retime)

    def fake_apply(raw, rt_days, days, node_of, day_anchor_nodes, *, day_modes=None,
                   foot=None, mode_matrix=None):
        counters["applies"] += 1
        counters["raw_seen"].append(raw)
        return apply_changed

    monkeypatch.setattr(main, "apply_retimed_arcs", fake_apply)

    pois = [make_poi("p1", lat=3, lon=0), make_poi("p2", lat=7, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "transit", [])
    counters["fake_matrix"] = fake_matrix
    return res, counters


def test_loop_converges_on_second_solve(monkeypatch):
    res, c = _loop_harness(monkeypatch, [_rt(1, 30), _rt(0, 0)])
    assert c["solves"] == 2
    assert res["retiming"]["violations"] == 0
    assert res["retiming"]["iterations"] == 2


def test_loop_keeps_best_when_resolve_infeasible(monkeypatch):
    res, c = _loop_harness(monkeypatch, [_rt(1, 30)], second_infeasible=True)
    assert res["feasible"] is True                      # solve 1's plan survives
    assert res["retiming"]["violations"] == 1           # with its honest phase-1 view
    assert c["solves"] == 2


def test_loop_keeps_best_when_iterations_get_worse(monkeypatch):
    res, c = _loop_harness(monkeypatch, [_rt(1, 30), _rt(2, 30), _rt(3, 30)])
    assert c["solves"] == 1 + main.RETIME_MAX_RESOLVES  # ran to the cap
    assert res["retiming"]["violations"] == 1           # solve 1 stayed the best


def test_loop_fixed_point_stops_after_one_solve(monkeypatch):
    res, c = _loop_harness(monkeypatch, [_rt(1, 30)], apply_changed=0)
    assert c["solves"] == 1 and c["applies"] == 1
    assert res["retiming"]["iterations"] == 1


def test_loop_not_entered_when_drift_is_small(monkeypatch):
    res, c = _loop_harness(monkeypatch, [_rt(0, main.RETIME_DELTA_OK_MIN - 1)])
    assert c["solves"] == 1 and c["applies"] == 0
    assert res["retiming"]["iterations"] == 1


def test_loop_copies_raw_matrix_before_writing(monkeypatch):
    # With zero buffers inflate_travel aliases the raw matrix; the loop must hand
    # apply_retimed_arcs a COPY, never the object the cache/engine returned.
    res, c = _loop_harness(monkeypatch, [_rt(1, 30), _rt(0, 0)])
    assert c["raw_seen"] and all(r is not c["fake_matrix"] for r in c["raw_seen"])


# --- review follow-ups: past-midnight retiming guard + mixed honesty -----------

def test_retime_depart_iso_skips_past_midnight(monkeypatch):
    monkeypatch.setattr(main, "engine_depart_date", lambda: "2026-07-13")
    assert main._retime_depart_iso(600) == "2026-07-13T10:00"
    assert main._retime_depart_iso(1439) == "2026-07-13T23:59"
    # a leave time drifted past midnight must NOT wrap to the same date's morning
    assert main._retime_depart_iso(1440) is None
    assert main._retime_depart_iso(1500) is None
    assert main._retime_depart_iso(-1) is None


def _mixed_harness(monkeypatch, mode_matrix_value):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_mixed_matrix_min",
                        lambda coords, **kw: _mixed_line([0, 10, 3, 7], mode_matrix_value))
    monkeypatch.setattr(main, "retime_plan", lambda *a, **k: None)
    pois = [make_poi("p1", lat=3, lon=0), make_poi("p2", lat=7, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    return main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "mixed", [])


def test_mixed_with_no_transit_arcs_carries_a_warning(monkeypatch):
    res = _mixed_harness(monkeypatch, "foot")     # min-matrix == foot matrix everywhere
    assert res["warnings"] and "walking" in res["warnings"][0]


def test_mixed_with_transit_arcs_has_no_warning(monkeypatch):
    res = _mixed_harness(monkeypatch, "transit")
    assert "warnings" not in res


# --- HYL-342: the stages, and each plan keeping its own matrices ---------------

def _route_minutes(matrix, day, node_of, start_node, end_node):
    nodes = [start_node, *(node_of[s["poi_id"]] for s in day["stops"]), end_node]
    return sum(matrix[a][b] for a, b in zip(nodes, nodes[1:]))


@pytest.mark.parametrize("buffers", [(0, 0, 0), (0, 5, 0)])
@pytest.mark.parametrize("violations, winner", [([1, 2], 1), ([1, 0], 2)])
def test_returned_plan_keeps_the_matrices_it_was_solved_on(
        monkeypatch, violations, winner, buffers):
    # Pass 1's legs all re-time 20 min slower, so pass 2 solves on slower arcs. Whichever
    # pass is returned, the check and explain stages must see the minutes THAT plan used:
    # if the passes shared a matrix, pass 1's plan would come back with pass 2's minutes.
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "RETIME_MAX_RESOLVES", 1)
    engine_matrix = matrix_from_positions([0, 10, 3, 7], gap=10)
    monkeypatch.setattr(main, "get_matrix_min", lambda coords, **kw: engine_matrix)
    script = list(violations)

    def slower_legs(days, day_windows, by_id, pins, **kw):
        out = []
        for d in days:
            leg_back = d["travel_min"] - sum(s["travel_in"] for s in d["stops"])
            out.append({"stops": [{"travel_min_retimed": s["travel_in"] + 20, "delta_min": 20}
                                  for s in d["stops"]],
                        "return_travel_min_retimed": leg_back + 20, "return_delta_min": 20})
        return {"legs_retimed": 1, "violations": script.pop(0), "days": out}

    monkeypatch.setattr(main, "retime_plan", slower_legs)
    seen = []
    monkeypatch.setattr(main, "_check", lambda req, solved: seen.append(("check", req, solved)))
    monkeypatch.setattr(main, "_explain",
                        lambda req, solved: seen.append(("explain", req, solved)))

    pois = [make_poi("p1", lat=3, lon=0), make_poi("p2", lat=7, lon=0)]
    anchors = [((0, 0, "A"), (10, 0, "B"))]
    res = main._run_route(pois, anchors, "09:00", "19:00", 5, 1, "transit", [],
                          buffers=buffers)

    assert not script                                      # both passes ran
    assert [stage for stage, _, _ in seen] == ["check", "explain"]
    _, req, solved = seen[0]
    assert seen[1][2] is solved
    assert solved.days is res["days"]                      # the plan being returned
    day, mats = res["days"][0], solved.mats["transit"]
    assert len(day["stops"]) == 2
    raw = _route_minutes(mats.raw, day, req.node_of, *req.day_anchors[0])
    inflated = _route_minutes(mats.inflated, day, req.node_of, *req.day_anchors[0])
    assert raw == day["travel_min"]
    assert inflated - raw == day["buffer_min"] == 3 * buffers[1]
    assert (mats.raw == engine_matrix) == (winner == 1)
    assert engine_matrix == matrix_from_positions([0, 10, 3, 7], gap=10)   # never written to


def test_infeasible_plan_still_goes_through_every_stage(monkeypatch):
    monkeypatch.setattr(main.places, "region_for_points", lambda pts: "west")
    monkeypatch.setattr(main, "get_matrix_min", _line_matrix)
    seen = []
    monkeypatch.setattr(main, "_check", lambda req, solved: seen.append(solved.feasible))
    monkeypatch.setattr(main, "_explain", lambda req, solved: seen.append(solved.feasible))
    pois = [make_poi("p1", lat=3, lon=0,
                     hours={"default": {"open": "05:00", "close": "06:00"}})]
    res = main._run_route(pois, [((0, 0, "A"), (10, 0, "B"))], "09:00", "19:00", 5, 1,
                          "transit", [Lock(poi_id="p1", type="include")])
    assert res["feasible"] is False and res["reason"]
    assert res["days"] == [] and "retiming" not in res
    assert seen == [False, False]
