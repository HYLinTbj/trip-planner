"""HYL-73 phase 1: post-hoc re-timing of transit legs.

The travel-time matrix prices every transit leg at ONE representative departure
(valhalla._depart, weekday 10:00), but real transit varies by hour. After a feasible
solve we re-query each transit leg at its *actual* planned departure clock time and
report the honest drift — without touching the solver or the canonical schedule.
Planned numbers stay authoritative (they're what the solve guaranteed feasible);
the retimed ones surface as a parallel view plus warnings where drift breaks an
opening-hours window, a pinned arrival, or the day's end (HYL-92 spirit: never let
an approximation masquerade as the real number).

Shift rule: arrivals only ever move LATER (`max` with the planned arrival) — a
faster-than-planned leg must not pull a stop earlier, because the planned time may
be a reservation (pin) or sit at a window's opening. A stop pushed past one opening
waits for the place's next one that day, as the solver would plan it; with no later
opening it is a violation. The HYL-72 travel buffer absorbs drift naturally: each leg
leaves at its *planned* leave time (which excludes the buffer), so a retimed leg only
shows drift once it outgrows travel + buffer.
Legs the engine can't re-time (no route at that hour) silently keep their matrix
value: re-timing is best-effort.
"""

from .hours import DAY, DayIntervals, visit_starts
from .solver import hhmm_to_min, min_to_hhmm


def retime_plan(
    days: list[dict],
    day_windows: list[tuple[int, int]],
    poi_windows: dict[str, list[DayIntervals]],
    pins: dict[str, int] | None = None,
    *,
    stop_buffer_min: int = 0,
    leg_seconds=None,
    day_modes: list[str] | None = None,
) -> dict | None:
    """Re-time the transit legs of main._solve's shaped `days` at their planned
    departure times. Returns the retimed view, or None when the plan has no transit
    legs (nothing time-dependent to re-check).

    days: the shaped output days — each with "stops" (arrival/departure/dwell/
      travel_in/buffer_in, lat/lon, optionally mode_in), "start"/"end" anchor dicts,
      "travel_min" and "return_hhmm". A leg is re-queried when its mode is transit:
      `mode_in == "transit"` under the mixed profile, every leg under pure transit
      (no mode_in on the stops).
    poi_windows: poi id -> its open intervals per day, the same ones the solve used
      (hours.trip_windows).
    leg_seconds: (a, b, depart_min) -> float | None — travel seconds for one (lat,
      lon) pair departing at `depart_min` minutes from midnight. The engine seam;
      main supplies a closure over valhalla._route_time + the solve's base_url.
    stop_buffer_min: the HYL-72 per-stop pad. The solver reserves it AFTER each
      visit (between dwell and the next leg) without it appearing in `departure`,
      so each leg's true leave time is the retimed departure + stop_buffer_min.
    pins: poi_id -> pinned arrival (minutes); a pinned stop pushed past its pin is
      flagged even if its opening-hours window still holds.
    day_modes: per-day travel modes (HYL-74 tier 2). A day whose mode isn't transit or
      mixed is passed through untouched — zero engine calls, zero deltas (its stops carry
      no mode_in, which would otherwise default to transit) — while keeping the output
      days aligned 1:1 with the input. None = every day follows the trip profile's gate
      (the caller only invokes retiming for transit/mixed trips).
    """
    pins = pins or {}
    legs_retimed = 0
    violations = 0
    out_days = []

    def retimed_leg(a, b, leave_min, planned_min, is_transit):
        """Minutes for one leg, re-queried at `leave_min` when it's a real transit
        leg; the planned (matrix) minutes otherwise or when the query fails."""
        nonlocal legs_retimed
        if is_transit and planned_min > 0:
            secs = leg_seconds(a, b, leave_min)
            if secs is not None:
                legs_retimed += 1
                return round(secs / 60)
        return planned_min

    for di, (d, (day_start, day_end)) in enumerate(zip(days, day_windows)):
        stops = d["stops"]
        # HYL-74 tier 2: a car/foot/bicycle day has nothing time-dependent — pass it
        # through with zero drift so retiming.days stays index-aligned with the plan.
        day_transit = day_modes is None or day_modes[di] in ("transit", "mixed")
        out_stops = []
        prev_dep = None          # retimed departure of the previous stop (minutes)
        prev_pt = (d["start"]["lat"], d["start"]["lon"])
        day_violation = False

        for s in stops:
            # Leave time at the previous node. First leg: the planned leave — arrival
            # minus the leg's travel AND buffer (the buffer is schedule slack, not
            # road time, so leaving on plan means leaving before both). Later legs:
            # the retimed departure plus the reserved per-stop pad.
            if prev_dep is None:
                leave = s["arrival"] - s["travel_in"] - s.get("buffer_in", 0)
            else:
                leave = prev_dep + stop_buffer_min
            leg = retimed_leg(prev_pt, (s["lat"], s["lon"]), leave, s["travel_in"],
                              day_transit and s.get("mode_in", "transit") == "transit")
            arr = max(s["arrival"], leave + leg)

            opening = poi_windows[s["poi_id"]][di]
            starts = visit_starts(opening, day_start, day_end, s["dwell"])
            slot = next(((first, last) for first, last in starts if arr <= last), None)
            violation = None
            if slot is not None:
                arr = max(arr, slot[0])
            else:
                # "closes" only when the POI's own hours are the binding bound; an
                # hour-less POI (or one open past the day) really breaks the DAY end.
                day_binds = opening is None or (
                    starts and starts[-1][1] == day_end - s["dwell"])
                violation = "day_end" if day_binds else "closes"
            if violation is None and s["poi_id"] in pins and arr > pins[s["poi_id"]]:
                violation = "pin"
            if violation:
                violations += 1
                day_violation = True

            out_stops.append({
                "poi_id": s["poi_id"],
                "travel_min_retimed": leg,
                "arrival_min_retimed": arr,
                "arrival_retimed_hhmm": min_to_hhmm(arr),
                "delta_min": arr - s["arrival"],
                "violation": violation,
                # The end of the opening the visit overruns, for its warning (HYL-341).
                **({"closes_hhmm": min_to_hhmm(
                        ([c for o, c in opening if o <= arr] or [opening[0][1]])[-1] % DAY)}
                   if violation == "closes" and opening else {}),
            })
            prev_dep = arr + s["dwell"]
            prev_pt = (s["lat"], s["lon"])

        # The leg back to the day's end anchor. An empty day is one direct
        # start->end leg with no user-facing arrival to shift — skip it.
        planned_return = hhmm_to_min(d["return_hhmm"])
        ret, ret_delta = planned_return, 0
        day_out = {}
        if stops:
            leg_back = d["travel_min"] - sum(s["travel_in"] for s in stops)
            leave = prev_dep + stop_buffer_min
            leg = retimed_leg(prev_pt, (d["end"]["lat"], d["end"]["lon"]), leave, leg_back,
                              day_transit and d.get("return_mode", "transit") == "transit")
            ret = max(planned_return, leave + leg)
            ret_delta = ret - planned_return
            # The retimed return-leg minutes themselves — the drift-feedback loop
            # (HYL-73 phase 2) writes them back into the matrix.
            day_out["return_travel_min_retimed"] = leg
            if ret > day_end:
                violations += 1
                day_violation = True

        out_days.append({
            "stops": out_stops,
            "return_retimed_hhmm": min_to_hhmm(ret),
            "return_delta_min": ret_delta,
            "violation": day_violation,
            **day_out,
        })

    if legs_retimed == 0:
        return None
    return {
        "legs_retimed": legs_retimed,
        "violations": violations,
        "days": out_days,
    }


def apply_retimed_arcs(
    raw: list[list[int]],
    retiming_days: list[dict],
    days: list[dict],
    node_of: dict[str, int],
    day_anchor_nodes: list[tuple[int, int]],
    *,
    day_modes: list[str] | None = None,
    foot: list[list[int]] | None = None,
    mode_matrix: list[list[str]] | None = None,
) -> int:
    """HYL-73 phase 2: write a solve's retimed transit-leg minutes back into the RAW
    minute matrix, so the next solve prices those arcs at their real departure times.
    Pure and engine-free — the numbers come from `retime_plan`'s output. Returns the
    count of arcs whose value actually moved (the re-solve loop's fixed-point signal).

    Writes use the MAX rule (`raw[a][b] = max(raw[a][b], retimed)`) — arcs only ever
    get slower, mirroring retime's arrivals-only-shift-later rule, so values are
    monotone non-decreasing across iterations and can't oscillate. For a mixed
    matrix pass `foot` + `mode_matrix`: a re-timed transit arc that reaches the foot
    time is clamped to it and its mode flipped to "foot" (min-matrix invariant — a
    real traveler would walk).

    raw: the FULL-coords matrix to mutate (the caller picks the day's mode matrix
      under per-day modes and copies it first — `inflate_travel` may alias).
    days/retiming_days: main._solve's shaped days and retime_plan's aligned output.
    node_of: poi_id -> matrix node index; day_anchor_nodes: per-day (start, end).
    """
    changed = 0

    def write(a: int, b: int, retimed: int) -> None:
        nonlocal changed
        new = max(raw[a][b], retimed)
        if foot is not None and new >= foot[a][b]:
            new = foot[a][b]
            if mode_matrix is not None and mode_matrix[a][b] != "foot":
                mode_matrix[a][b] = "foot"
                changed += 1
        if new != raw[a][b]:
            raw[a][b] = new
            changed += 1

    for di, (d, rd) in enumerate(zip(days, retiming_days)):
        if day_modes is not None and day_modes[di] not in ("transit", "mixed"):
            continue
        prev = day_anchor_nodes[di][0]
        for s, rs in zip(d["stops"], rd["stops"]):
            node = node_of[s["poi_id"]]
            if s.get("mode_in", "transit") == "transit":
                write(prev, node, rs["travel_min_retimed"])
            prev = node
        if d["stops"] and "return_travel_min_retimed" in rd \
                and d.get("return_mode", "transit") == "transit":
            write(prev, day_anchor_nodes[di][1], rd["return_travel_min_retimed"])
    return changed
