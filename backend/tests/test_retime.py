"""Unit tests for HYL-73 phase 1: post-hoc re-timing of transit legs (app.retime).

Pure logic — the engine seam is the injected `leg_seconds(a, b, depart_min)` callable,
so no network is touched. Days are hand-built in the shape main._solve emits.
"""

from app.retime import retime_plan

WIN = [(540, 1140)]  # 09:00 - 19:00


def _day(stops, *, travel_min, return_hhmm, return_mode=None,
         start=(0.0, 0.0), end=(0.0, 0.0)):
    d = {
        "stops": stops,
        "travel_min": travel_min,
        "return_hhmm": return_hhmm,
        "start": {"lat": start[0], "lon": start[1], "name": "base"},
        "end": {"lat": end[0], "lon": end[1], "name": "base"},
    }
    if return_mode is not None:
        d["return_mode"] = return_mode
    return d


def _stop(poi_id, arrival, dwell, travel_in, *, buffer_in=0, mode_in=None,
          lat=1.0, lon=1.0):
    s = {
        "poi_id": poi_id, "arrival": arrival, "departure": arrival + dwell,
        "dwell": dwell, "travel_in": travel_in, "buffer_in": buffer_in,
        "lat": lat, "lon": lon,
    }
    if mode_in is not None:
        s["mode_in"] = mode_in
    return s


def _two_stop_day():
    """base -> a (60min, arr 10:00, dwell 60) -> b (60min, arr 12:00, dwell 30) -> base
    (30min): travel_min 150, planned return 13:00."""
    return _day(
        [_stop("a", 600, 60, 60, lat=1.0), _stop("b", 720, 30, 60, lat=2.0)],
        travel_min=150, return_hhmm="13:00",
    )


def _windows(*ids, days=1, **openings):
    """poi_windows for `ids`: unknown hours unless given as id=(intervals of each day)."""
    return {i: [openings.get(i)] * days for i in ids}


def const_minutes(m):
    return lambda a, b, depart: m * 60.0


def test_slower_legs_cascade_and_push_the_return():
    # Every transit leg actually takes 90 min instead of the planned 60/60/30.
    res = retime_plan([_two_stop_day()], WIN, _windows("a", "b"),
                      leg_seconds=const_minutes(90))
    assert res["legs_retimed"] == 3
    d = res["days"][0]
    # a: leave 09:00, arrive 10:30 (+30); b: leave 11:30, arrive 13:00 (+60)
    assert [s["delta_min"] for s in d["stops"]] == [30, 60]
    assert d["stops"][0]["arrival_retimed_hhmm"] == "10:30"
    assert d["stops"][1]["arrival_retimed_hhmm"] == "13:00"
    # return: leave 13:30 + 90 -> 15:00 vs planned 13:00
    assert d["return_retimed_hhmm"] == "15:00" and d["return_delta_min"] == 120
    assert res["violations"] == 0 and d["violation"] is False


def test_faster_legs_never_pull_arrivals_earlier():
    res = retime_plan([_two_stop_day()], WIN, _windows("a", "b"),
                      leg_seconds=const_minutes(1))
    d = res["days"][0]
    assert [s["delta_min"] for s in d["stops"]] == [0, 0]
    assert d["return_delta_min"] == 0
    assert res["legs_retimed"] == 3          # queried, but the plan holds


def test_failed_queries_keep_matrix_values_and_yield_none():
    # Best-effort: if nothing can be re-timed there is no retimed view at all.
    res = retime_plan([_two_stop_day()], WIN, _windows("a", "b"),
                      leg_seconds=lambda a, b, depart: None)
    assert res is None


def test_mixed_requeries_only_transit_legs_but_shifts_foot_ones():
    day = _day(
        [_stop("a", 600, 60, 60, mode_in="transit", lat=1.0),
         _stop("b", 720, 30, 60, mode_in="foot", lat=2.0)],
        travel_min=150, return_hhmm="13:00", return_mode="foot",
    )
    calls = []

    def leg_seconds(a, b, depart):
        calls.append((a, b, depart))
        return 120 * 60.0

    res = retime_plan([day], WIN, _windows("a", "b"), leg_seconds=leg_seconds)
    assert len(calls) == 1                    # only base->a is transit
    d = res["days"][0]
    assert d["stops"][0]["delta_min"] == 60   # 09:00 + 120min = 11:00 vs planned 10:00
    # b's foot leg keeps its 60min figure but leaves late: 12:00 + 60 = 13:00 (+60)
    assert d["stops"][1]["travel_min_retimed"] == 60
    assert d["stops"][1]["delta_min"] == 60
    assert res["legs_retimed"] == 1


def test_all_foot_mixed_returns_none():
    day = _day([_stop("a", 600, 60, 60, mode_in="foot")],
               travel_min=120, return_hhmm="11:00", return_mode="foot")
    assert retime_plan([day], WIN, _windows("a"), leg_seconds=const_minutes(99)) is None


def test_closes_violation_flagged():
    # b closes at 12:30 (dwell 30 -> latest arrival 12:00); pushed to 13:00 -> "closes".
    windows = _windows("a", "b", b=((540, 750),))
    res = retime_plan([_two_stop_day()], WIN, windows, leg_seconds=const_minutes(90))
    d = res["days"][0]
    assert d["stops"][1]["violation"] == "closes"
    assert d["violation"] is True and res["violations"] >= 1


def test_pin_violation_flagged():
    res = retime_plan([_two_stop_day()], WIN, _windows("a", "b"), pins={"a": 600},
                      leg_seconds=const_minutes(90))
    assert res["days"][0]["stops"][0]["violation"] == "pin"


def test_return_past_day_end_flags_the_day():
    win = [(540, 840)]                        # day ends 14:00; retimed return is 15:00
    res = retime_plan([_two_stop_day()], win, _windows("a", "b"),
                      leg_seconds=const_minutes(90))
    assert res["days"][0]["violation"] is True
    assert res["violations"] >= 1


def test_leg_zero_leaves_at_planned_leave_excluding_buffer():
    # arr 10:00 with travel_in 60 and buffer_in 10 -> planned leave 08:50; the HYL-72
    # travel buffer is schedule slack, so a retimed 70-min leg lands exactly on plan.
    day = _day([_stop("a", 600, 60, 60, buffer_in=10)],
               travel_min=120, return_hhmm="11:00")
    seen = []

    def leg_seconds(a, b, depart):
        seen.append(depart)
        return 70 * 60.0

    res = retime_plan([day], WIN, _windows("a"), leg_seconds=leg_seconds)
    assert seen[0] == 530                     # 08:50, not 09:00
    assert res["days"][0]["stops"][0]["delta_min"] == 0


def test_stop_buffer_delays_the_next_leave():
    seen = []

    def leg_seconds(a, b, depart):
        seen.append(depart)
        return 60 * 60.0

    retime_plan([_two_stop_day()], WIN, _windows("a", "b"), stop_buffer_min=15,
                leg_seconds=leg_seconds)
    # b's leave = a's retimed departure 11:00 + 15min pad = 11:15 (675)
    assert seen[1] == 675
    # return leave = b's retimed departure + pad
    assert seen[2] == seen[1] + 60 + 30 + 15


def test_empty_day_passes_through():
    day = _day([], travel_min=30, return_hhmm="09:30")
    # a lone direct leg has no user-facing arrivals to shift -> nothing retimed
    assert retime_plan([day], WIN, {}, leg_seconds=const_minutes(99)) is None


# --- HYL-74 tier 2: per-day mode gating ---------------------------------------

def test_day_modes_gate_skips_non_transit_days():
    # Two identical days; day 0 is by car (its stops carry no mode_in, which must NOT
    # default to transit), day 1 by transit. Alignment with the plan's days must hold.
    days = [_two_stop_day(), _two_stop_day()]
    calls = []

    def leg_seconds(a, b, depart):
        calls.append(depart)
        return 90 * 60.0

    res = retime_plan(days, WIN * 2, _windows("a", "b", days=2), leg_seconds=leg_seconds,
                      day_modes=["car", "transit"])
    assert len(calls) == 3                                  # only day 1's three legs
    d0, d1 = res["days"]
    assert [s["delta_min"] for s in d0["stops"]] == [0, 0]  # car day passes through
    assert d0["return_delta_min"] == 0 and d0["violation"] is False
    assert [s["delta_min"] for s in d1["stops"]] == [30, 60]


def test_day_modes_all_non_transit_returns_none():
    assert retime_plan([_two_stop_day()], WIN, _windows("a", "b"),
                       leg_seconds=const_minutes(99), day_modes=["car"]) is None


def test_return_travel_min_retimed_emitted():
    res = retime_plan([_two_stop_day()], WIN, _windows("a", "b"),
                      leg_seconds=const_minutes(90))
    assert res["days"][0]["return_travel_min_retimed"] == 90
    # an empty day carries no return leg figure
    empty = _day([], travel_min=30, return_hhmm="09:30")
    res2 = retime_plan([empty, _two_stop_day()], WIN * 2, _windows("a", "b", days=2),
                       leg_seconds=const_minutes(90))
    assert "return_travel_min_retimed" not in res2["days"][0]
    assert res2["days"][1]["return_travel_min_retimed"] == 90


# --- HYL-73 phase 2: apply_retimed_arcs (pure matrix write-back) ----------------

from app.retime import apply_retimed_arcs

# Node layout for one day: anchors (0, 1), POIs a=2, b=3.
_ANCHORS = [(0, 1)]
_NODE_OF = {"a": 2, "b": 3}


def _raw4(v=60):
    return [[0 if i == j else v for j in range(4)] for i in range(4)]


def _plan_day(**over):
    d = _two_stop_day()
    d.update(over)
    return d


def _rt_day(leg_a, leg_b, leg_back=None):
    rd = {"stops": [{"poi_id": "a", "travel_min_retimed": leg_a},
                    {"poi_id": "b", "travel_min_retimed": leg_b}]}
    if leg_back is not None:
        rd["return_travel_min_retimed"] = leg_back
    return rd


def test_apply_writes_slower_arcs_with_max_rule():
    raw = _raw4(60)
    changed = apply_retimed_arcs(raw, [_rt_day(90, 45, leg_back=75)], [_plan_day()],
                                 _NODE_OF, _ANCHORS)
    assert raw[0][2] == 90            # start anchor -> a: slower, written
    assert raw[2][3] == 60            # a -> b: retimed 45 is FASTER -> max rule keeps 60
    assert raw[3][1] == 75            # b -> end anchor: written
    assert changed == 2


def test_apply_counts_only_real_changes_and_reaches_fixed_point():
    raw = _raw4(60)
    rt = [_rt_day(90, 45, leg_back=75)]
    days = [_plan_day()]
    assert apply_retimed_arcs(raw, rt, days, _NODE_OF, _ANCHORS) == 2
    # applying the same numbers again changes nothing — the loop's fixed-point signal
    assert apply_retimed_arcs(raw, rt, days, _NODE_OF, _ANCHORS) == 0


def test_apply_gates_non_transit_days_and_foot_legs():
    raw = _raw4(60)
    # day gated to "foot" -> nothing written even though numbers differ
    assert apply_retimed_arcs(raw, [_rt_day(90, 90, leg_back=90)], [_plan_day()],
                              _NODE_OF, _ANCHORS, day_modes=["foot"]) == 0
    assert raw == _raw4(60)
    # a mixed day's foot leg is skipped; its transit leg is written
    day = _plan_day()
    day["stops"][0]["mode_in"] = "transit"
    day["stops"][1]["mode_in"] = "foot"
    day["return_mode"] = "foot"
    changed = apply_retimed_arcs(raw, [_rt_day(90, 90, leg_back=90)], [day],
                                 _NODE_OF, _ANCHORS, day_modes=["mixed"])
    assert changed == 1
    assert raw[0][2] == 90 and raw[2][3] == 60 and raw[3][1] == 60


def test_apply_mixed_clamps_at_foot_time_and_flips_mode():
    raw = _raw4(60)
    foot = _raw4(80)                   # walking every arc takes 80
    mode = [["transit"] * 4 for _ in range(4)]
    day = _plan_day()
    day["stops"][0]["mode_in"] = "transit"
    day["stops"][1]["mode_in"] = "transit"
    day["return_mode"] = "transit"
    # retimed transit slower than walking -> clamp to foot time + flip the arc's mode
    changed = apply_retimed_arcs(raw, [_rt_day(120, 70, leg_back=60)], [day],
                                 _NODE_OF, _ANCHORS, foot=foot, mode_matrix=mode)
    assert raw[0][2] == 80 and mode[0][2] == "foot"      # clamped + flipped
    assert raw[2][3] == 70 and mode[2][3] == "transit"   # still faster than walking
    assert raw[3][1] == 60                               # unchanged (same value)
    assert changed >= 2


def test_apply_skips_empty_days_and_missing_return():
    raw = _raw4(60)
    empty = _day([], travel_min=30, return_hhmm="09:30")
    rd = {"stops": []}                # retime emits no return_travel_min_retimed here
    assert apply_retimed_arcs(raw, [rd], [empty], {}, _ANCHORS) == 0
    assert raw == _raw4(60)


def test_apply_maps_city_qualified_ids():
    # Route-mode pools use "city:id" ids — node_of speaks the same qualified ids.
    raw = _raw4(60)
    day = _plan_day()
    for s in day["stops"]:
        s["poi_id"] = f"denver:{s['poi_id']}"
    rt = [_rt_day(90, 90, leg_back=90)]
    node_of = {"denver:a": 2, "denver:b": 3}
    assert apply_retimed_arcs(raw, rt, [day], node_of, _ANCHORS) == 3


# --- review follow-ups: honest violation labels --------------------------------

def test_hourless_poi_past_day_end_labeled_day_end():
    # No opening hours -> the binding bound is the day's end, not a closing time.
    win = [(540, 780)]                    # day ends 13:00 -> b (dwell 30) must arrive by 12:30;
    res = retime_plan([_two_stop_day()], win, _windows("a", "b"),   # retimed arrival is 13:00
                      leg_seconds=const_minutes(90))
    assert res["days"][0]["stops"][1]["violation"] == "day_end"


def test_hours_open_past_day_end_labeled_day_end():
    # POI open until 18:00 but the day ends 13:00 -> the day end binds, not the hours.
    windows = _windows("a", "b", b=((540, 1080),))
    res = retime_plan([_two_stop_day()], [(540, 780)], windows,
                      leg_seconds=const_minutes(90))
    assert res["days"][0]["stops"][1]["violation"] == "day_end"


def test_hours_binding_still_labeled_closes():
    # b closes 12:30 with the day running to 19:00 -> the hours bind -> "closes".
    windows = _windows("a", "b", b=((540, 750),))
    res = retime_plan([_two_stop_day()], WIN, windows, leg_seconds=const_minutes(90))
    assert res["days"][0]["stops"][1]["violation"] == "closes"


def test_stop_pushed_into_a_lunch_closure_waits_for_the_reopening():
    # b opens 09:00-12:45 and 14:00-18:00. Retimed to 13:00 it can't be visited until 14:00,
    # and everything after it counts from there.
    windows = _windows("a", "b", b=((540, 765), (840, 1080)))
    res = retime_plan([_two_stop_day()], WIN, windows, leg_seconds=const_minutes(90))
    b = res["days"][0]["stops"][1]
    assert b["arrival_retimed_hhmm"] == "14:00" and b["delta_min"] == 120
    assert b["violation"] is None and res["violations"] == 0
    assert res["days"][0]["return_retimed_hhmm"] == "16:00"    # 14:00 + 30 visit + 90 leg


def test_stop_past_its_last_opening_is_a_closes_violation():
    windows = _windows("a", "b", b=((540, 660), (690, 765)))
    res = retime_plan([_two_stop_day()], WIN, windows, leg_seconds=const_minutes(90))
    b = res["days"][0]["stops"][1]
    assert b["arrival_retimed_hhmm"] == "13:00" and b["violation"] == "closes"


def test_each_day_is_held_to_its_own_openings():
    # The same place and drift on two days: b closes 12:30 on the second day only.
    windows = {"a": [None, None], "b": [((540, 1080),), ((540, 750),)]}
    res = retime_plan([_two_stop_day(), _two_stop_day()], WIN * 2, windows,
                      leg_seconds=const_minutes(90))
    assert [d["stops"][1]["violation"] for d in res["days"]] == [None, "closes"]


def test_a_closes_warning_names_the_opening_the_visit_overruns():
    # b, 75 minutes, is open 11:00-14:00 and 18:00-22:00 and the day ends 19:00.
    day = _day([_stop("a", 600, 60, 60, lat=1.0), _stop("b", 720, 75, 60, lat=2.0)],
               travel_min=150, return_hhmm="13:45")
    split = _windows("a", "b", b=((660, 840), (1080, 1320)))
    for late, arrival, closes in ((90, "13:00", "14:00"), (180, "16:00", "14:00")):
        b = retime_plan([day], WIN, split, leg_seconds=const_minutes(late))["days"][0]["stops"][1]
        assert (b["arrival_retimed_hhmm"], b["violation"], b["closes_hhmm"]) == (
            arrival, "closes", closes)
