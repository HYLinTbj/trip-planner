"""Step 2–4: the scheduling core — Tourist Trip Design Problem via OR-Tools.

Each day is a vehicle with its own start and end *anchor* (HYL-68) and its own
*time window* (HYL-69): day i runs from anchor start_i to anchor end_i, between
day_windows[i] = (open_min, close_min), picking up POIs along the way. Opening
hours become time windows, dwell time becomes service time, and importance
becomes a drop-penalty so low-value POIs are shed when a day can't hold
everything. A single-base trip is the special case where every anchor shares the
base's coordinates; a same-hours-every-day trip is the special case where every
day repeats one window.

Step 4 adds *locks* — the user's edits become hard constraints, then we
re-solve around them:
  - exclude : drop the POI from the candidate pool entirely
  - include : the POI must be visited (any day); exempt from the drop-penalty
  - day     : the POI must be visited on a specific day
  - pin     : the POI must be visited on a specific day at a fixed arrival time

HYL-97 lifts the old MVP simplification (hours constant across days): a dated trip
passes `day_hour_keys` — one weekday key ("mon".."sun") per day — and each POI's hours
resolve per day: `hours[key]`, else `hours["default"]`, else *closed that day* when the
POI is curated per-weekday (that's how "closed Mondays" is expressed: omit the key).
An undated solve passes None and keeps the old default-entry behavior exactly.
"""

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from .models import POI, Lock

IMPORTANCE_SCALE = 100_000  # makes dropping a last resort vs. saving travel minutes


def hhmm_to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def min_to_hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _resolve_hours(hours: dict, key: str | None):
    """The Hours entry governing one day (HYL-97). With a weekday `key`: that key, else
    the "default" fallback, else None (= closed that day) when the dict is curated
    per-weekday — an omitted weekday means "closed", not "open as usual". Without a key
    (undated solve), the historical default-then-first behavior is unchanged."""
    if key is not None:
        if key in hours:
            return hours[key]
        if "default" in hours:
            return hours["default"]
        if any(k in hours for k in WEEKDAY_KEYS):
            return None                       # per-weekday curated, this day omitted
        return next(iter(hours.values()))     # legacy odd key set
    return hours.get("default") or next(iter(hours.values()))


def _window(poi: POI, day_start: int, day_end: int, key: str | None = None) -> tuple[int, int]:
    """Arrival-time window [low, high] so the visit fits within both the POI's
    opening hours (resolved for the day's weekday `key`, HYL-97) and the given day
    bounds. high < low means it can't fit at all (including "closed that day")."""
    if poi.hours:
        h = _resolve_hours(poi.hours, key)
        if h is None:                         # closed on this weekday
            return day_start + 1, day_start
        open_m, close_m = hhmm_to_min(h.open), hhmm_to_min(h.close)
    else:
        open_m, close_m = day_start, day_end
    low = max(open_m, day_start)
    high = min(close_m, day_end) - poi.dwell_min
    return low, high


def _infeasible(reason: str, auto_dropped: list[str]) -> dict:
    return {
        "feasible": False, "reason": reason,
        "days": [], "dropped": [], "auto_dropped": auto_dropped,
        "total_travel_min": 0, "total_buffer_min": 0,
    }


def plan_trip(
    pois: list[POI],
    matrix_min: list[list[int]] | None,
    day_anchors: list[tuple[int, int]],
    day_windows: list[tuple[int, int]],
    time_limit_s: int = 5,
    balance: int = 0,
    locks: list[Lock] | None = None,
    stop_buffer_min: int = 0,
    raw_matrix_min: list[list[int]] | None = None,
    mode_matrix: list[list[str]] | None = None,
    day_matrices: list[dict] | None = None,
    day_hour_keys: list[str] | None = None,
) -> dict:
    """Solve an itinerary over per-day (start, end) anchors with per-day time windows.

    matrix_min: square integer-minute matrix over [anchor nodes…, *pois] — anchor
      nodes occupy indices 0..A-1, POIs occupy A..A+len(pois)-1.
    raw_matrix_min: the same matrix *before* the HYL-72 travel buffer was folded in
      (`main.inflate_travel`). The solve still runs on the inflated `matrix_min` (so the
      objective and Time dimension reserve the slack), but reporting reads real travel
      from this raw matrix and surfaces the padding as a separate `buffer_min` per day /
      `total_buffer_min` per trip — so "travel" stays honest (HYL-92). Defaults to
      `matrix_min` (no buffer → zero everywhere).
    day_anchors: one (start_node, end_node) index pair per day (num_days =
      len(day_anchors)); every value indexes an anchor node. OR-Tools requires the
      start/end node indices to be distinct, so co-located anchors (a single base, or
      last night's hotel == this morning's start) are passed as distinct nodes that
      happen to share coordinates. A single-base trip = every anchor at the base.
    day_windows: one (open_min, close_min) pair per day, aligned 1:1 with day_anchors
      (minutes from midnight). Days may differ (HYL-69); a uniform trip just repeats one
      window. The Time dimension's horizon spans min(open)..max(close), and each day's
      own open/close is enforced on that day's start/end cumul — so a POI placed on a
      short day still can't overrun it.
    day_hour_keys (HYL-97): one weekday key ("mon".."sun") per day for a dated trip, so
      each POI's hours resolve per day (see _resolve_hours). None = undated: every day
      uses the "default" entry, exactly the pre-HYL-97 behavior. When set, per-day
      arrival windows are enforced with conditional (big-M) bounds tied to the day a
      POI lands on — a POI closed on one day is simply forbidden from that day.
    mode_matrix: HYL-74 mixed profile — a matrix parallel to matrix_min naming the
      travel mode ("foot" | "transit") of each arc. When given, every stop gains a
      `mode_in` and every day a `return_mode`; when None the response shape is
      unchanged (single-mode profiles).
    day_matrices: HYL-74 tier 2 (per-day travel modes) — one
      {"matrix_min", "raw_matrix_min", "mode_matrix"} per day, aligned 1:1 with
      day_anchors, overriding the three scalar matrix args (matrix_min may then be
      None). Days sharing a mode should share the *same* matrix objects — matrices
      are subset and their callbacks registered once per distinct object. Each day
      (vehicle) then travels on its own matrix; stops carry `mode_in` (and days
      `return_mode`) only where that day's mode_matrix is non-None (mixed days).
    """
    locks = locks or []
    if not day_anchors:
        return _infeasible("A trip needs at least one day.", [])
    num_days = len(day_anchors)
    if day_matrices is not None and len(day_matrices) != num_days:
        raise ValueError("day_matrices must align 1:1 with day_anchors")

    def key_for(d: int) -> str | None:
        return day_hour_keys[d] if day_hour_keys else None

    n_anchor = 1 + max(max(s, e) for s, e in day_anchors)   # anchors occupy 0..n_anchor-1
    min_start = min(ds for ds, _ in day_windows)
    max_end = max(de for _, de in day_windows)

    excluded = {lk.poi_id for lk in locks if lk.type == "exclude"}
    day_of = {lk.poi_id: lk.day for lk in locks if lk.type in ("day", "pin") and lk.day is not None}
    pin_of = {lk.poi_id: hhmm_to_min(lk.time) for lk in locks if lk.type == "pin" and lk.time}
    mandatory = {lk.poi_id for lk in locks if lk.type in ("day", "include", "pin")} - excluded

    def candidate_days(poi_id: str):
        """The day(s) a POI may land on: just its locked day (a day/pin lock with a valid
        index), otherwise any day."""
        d = day_of.get(poi_id)
        if d is not None and 0 <= d < num_days:
            return [d]
        return range(num_days)

    def fits_any(poi: POI) -> bool:
        """True if the POI's hours fit within at least one of its candidate days' windows."""
        for d in candidate_days(poi.id):
            low, high = _window(poi, *day_windows[d], key=key_for(d))
            if high >= low:
                return True
        return False

    # A POI is schedulable if it fits at least one day it's allowed on; a day-locked POI
    # that can't fit *its* day is reported (auto_dropped) and, if mandatory, fails below.
    active, auto_dropped = [], []
    for p in pois:
        if p.id in excluded:
            continue
        (active if fits_any(p) else auto_dropped).append(p)
    auto_dropped = [p.id for p in auto_dropped]
    active_ids = {p.id for p in active}

    missing = [pid for pid in mandatory if pid not in active_ids]
    if missing:
        return _infeasible(
            "Can't include locked stop(s) that are excluded or can't fit their hours: "
            + ", ".join(missing),
            auto_dropped,
        )

    # A pinned arrival time must land inside the POI's window *on its pinned day*, else
    # SetRange would throw on an out-of-domain value. Fail gracefully instead.
    active_by_id = {p.id: p for p in active}
    bad_pins = []
    for pid, t in pin_of.items():
        # A POI that's both pinned and excluded is in pin_of (which doesn't subtract excluded)
        # but absent from active_by_id — exclude wins, so there's no pin to enforce. Skip it
        # rather than KeyError-ing, keeping the graceful contract for contradictory locks.
        poi = active_by_id.get(pid)
        if poi is None:
            continue
        # The pin must land inside the POI's window on at least one day it's allowed on.
        # Checking each candidate day (rather than the union (min_start, max_end), which can
        # span a gap between two days' windows) means a day-less pin that falls in such a gap
        # surfaces this pin-specific reason instead of the generic "couldn't fit" one (HYL-85).
        fits = False
        for d in candidate_days(pid):
            low, high = _window(poi, *day_windows[d], key=key_for(d))
            if low <= t <= high:
                fits = True
                break
        if not fits:
            bad_pins.append(pid)
    if bad_pins:
        return _infeasible(
            "Pinned arrival time is outside the day or opening hours for: " + ", ".join(bad_pins),
            auto_dropped,
        )

    # Subset the matrices to [all anchor nodes] + [active POI nodes]; in the local views
    # anchors keep indices 0..n_anchor-1 and active POIs follow at n_anchor.. . A single-
    # matrix solve is the special case where every day shares one (inflated, raw, mode)
    # entry; per-day modes (HYL-74 tier 2) hand one entry per day, deduped by identity so
    # a matrix shared across days is subset (and its callbacks registered) exactly once.
    orig = {id(p): k for k, p in enumerate(pois)}
    idxs = list(range(n_anchor)) + [n_anchor + orig[id(p)] for p in active]
    per_day = day_matrices or [
        {"matrix_min": matrix_min, "raw_matrix_min": raw_matrix_min, "mode_matrix": mode_matrix}
    ] * num_days
    def entry_key(dm: dict) -> tuple:
        """Identity of the (inflated, raw, mode) triple — two days share a view (and
        later a callback pair) only when ALL THREE matrices are the same objects."""
        return (id(dm["matrix_min"]), id(dm.get("raw_matrix_min")), id(dm.get("mode_matrix")))

    views: dict[tuple, tuple] = {}        # entry_key -> (M, M_raw, Mode) subset views
    for dm in per_day:
        key = entry_key(dm)
        if key in views:
            continue
        mm = dm["matrix_min"]
        raw_src = dm.get("raw_matrix_min")
        raw_full = raw_src if raw_src is not None else mm   # HYL-92: default = no buffer
        mode_src = dm.get("mode_matrix")
        views[key] = (
            [[mm[i][j] for j in idxs] for i in idxs],
            [[raw_full[i][j] for j in idxs] for i in idxs],
            [[mode_src[i][j] for j in idxs] for i in idxs] if mode_src is not None else None,
        )
    day_views = [views[entry_key(dm)] for dm in per_day]
    n = len(active)

    # POI cumul domain. Undated: the union window across the whole horizon (each day's
    # tighter close is enforced by that day's end cumul below, so it can stay loose).
    # Dated (HYL-97): the union of the per-day windows across the POI's candidate days —
    # every fitting day contributes its own resolved hours; the per-day tightening
    # happens with conditional bounds in the POI loop below.
    def union_window(p: POI) -> tuple[int, int]:
        if not day_hour_keys:
            return _window(p, min_start, max_end)
        fit = [_window(p, *day_windows[d], key=key_for(d)) for d in candidate_days(p.id)]
        fit = [(lo, hi) for lo, hi in fit if hi >= lo]     # nonempty: p passed fits_any
        return min(lo for lo, _ in fit), max(hi for _, hi in fit)

    windows = {id(p): union_window(p) for p in active}

    starts = [s for s, _ in day_anchors]
    ends = [e for _, e in day_anchors]
    manager = pywrapcp.RoutingIndexManager(n_anchor + n, num_days, starts, ends)
    routing = pywrapcp.RoutingModel(manager)
    solver = routing.solver()

    def dwell(node):
        return 0 if node < n_anchor else active[node - n_anchor].dwell_min

    # One travel/time callback pair per distinct matrix, bound per vehicle so each day
    # travels on its own mode's matrix (a single-matrix solve registers exactly one pair).
    # Factories, not loop closures — a bare `def` in the loop would capture the variable.
    def make_travel(Mv):
        def travel(from_i, to_i):
            return Mv[manager.IndexToNode(from_i)][manager.IndexToNode(to_i)]
        return travel

    def make_time(Mv):
        def time_cb(from_i, to_i):
            # HYL-72: a per-stop contingency pad reserves real schedule time after each visit
            # (pushing the next arrival) WITHOUT shrinking opening-hours windows or the reported
            # visit duration — so it's distinct from bumping dwell. Anchors get no pad.
            f = manager.IndexToNode(from_i)
            pad = stop_buffer_min if f >= n_anchor else 0
            return dwell(f) + pad + Mv[f][manager.IndexToNode(to_i)]
        return time_cb

    cb_of = {key: (routing.RegisterTransitCallback(make_travel(Mv)),
                   routing.RegisterTransitCallback(make_time(Mv)))
             for key, (Mv, _, _) in views.items()}
    time_idxs = []
    for v, dm in enumerate(per_day):
        travel_idx, time_idx = cb_of[entry_key(dm)]
        routing.SetArcCostEvaluatorOfVehicle(travel_idx, v)   # objective: minimize travel
        time_idxs.append(time_idx)
    # Horizon spans the widest day; each day's own open/close is set on its start/end
    # cumul below (the single dimension capacity can't express per-day closes).
    routing.AddDimensionWithVehicleTransits(time_idxs, max_end - min_start, max_end, False, "Time")
    time_dim = routing.GetDimensionOrDie("Time")

    if balance and num_days > 1:
        # Balance the *number of stops* across days, so we don't get a marathon
        # day next to a free day. Done on a separate count dimension: putting a
        # span cost on the shared wall-clock Time dimension instead would just
        # squash every day into the same hours (huge idle waits).
        def unit(from_i):
            return 0 if manager.IndexToNode(from_i) < n_anchor else 1

        unit_idx = routing.RegisterUnaryTransitCallback(unit)
        routing.AddDimension(unit_idx, 0, n, True, "Count")
        routing.GetDimensionOrDie("Count").SetGlobalSpanCostCoefficient(balance)

    for v in range(num_days):
        ds_v, de_v = day_windows[v]
        # This day opens at ds_v and must be wrapped up by de_v — enforced on both its
        # start and end cumul (the end bound is what closes a short day).
        time_dim.CumulVar(routing.Start(v)).SetRange(ds_v, de_v)
        time_dim.CumulVar(routing.End(v)).SetRange(ds_v, de_v)

    for k, poi in enumerate(active):
        node = n_anchor + k
        index = manager.NodeToIndex(node)
        low, high = windows[id(poi)]
        time_dim.CumulVar(index).SetRange(low, high)

        if poi.id not in mandatory:  # locked-in POIs must be visited → no disjunction
            routing.AddDisjunction([index], int(poi.importance * IMPORTANCE_SCALE))
        if poi.id in pin_of:         # fixed arrival time (a reservation)
            time_dim.CumulVar(index).SetRange(pin_of[poi.id], pin_of[poi.id])
        day = day_of.get(poi.id)     # pin to a specific day
        if day is not None and 0 <= day < num_days:
            solver.Add(routing.VehicleVar(index) == day)

        if day_hour_keys:
            # HYL-97: tie the arrival window to the day the POI actually lands on. A day
            # it can't fit (closed that weekday / too-short window) is forbidden outright;
            # a day whose window is tighter than the union gets conditional big-M bounds
            # (relaxed when the POI is on another day or dropped: VehicleVar != d then,
            # including the drop case where VehicleVar is -1). Emitted only where the
            # per-day window differs from the union, so a uniform POI adds nothing.
            cumul = time_dim.CumulVar(index)
            vv = routing.VehicleVar(index)
            for d in candidate_days(poi.id):
                lo_d, hi_d = _window(poi, *day_windows[d], key=key_for(d))
                if hi_d < lo_d:
                    solver.Add(vv != d)
                elif (lo_d, hi_d) != (low, high):
                    solver.Add(cumul >= lo_d - max_end * (vv != d))
                    solver.Add(cumul <= hi_d + max_end * (vv != d))

    params = pywrapcp.DefaultRoutingSearchParameters()
    params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    params.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    params.time_limit.FromSeconds(time_limit_s)

    sol = routing.SolveWithParameters(params)
    if sol is None:
        return _infeasible(
            "Couldn't fit all locked stops within the day limits — relax a lock or add a day.",
            auto_dropped,
        )

    days = []
    visited = set()
    total_travel = 0
    total_buffer = 0
    for v in range(num_days):
        M, M_raw, Mode = day_views[v]          # this day travels on its own matrices
        idx = routing.Start(v)
        stops = []
        prev_node = manager.IndexToNode(idx)   # the day's start anchor
        day_travel = 0       # real road time (raw matrix)
        day_buffer = 0       # reserved HYL-72 travel padding (inflated − raw)
        while not routing.IsEnd(idx):
            node = manager.IndexToNode(idx)
            if node >= n_anchor:               # a POI (anchor depots are skipped)
                poi = active[node - n_anchor]
                visited.add(node)
                arr = sol.Value(time_dim.CumulVar(idx))
                leg = M_raw[prev_node][node]
                buf = M[prev_node][node] - leg
                day_travel += leg
                day_buffer += buf
                stop = {
                    "poi_id": poi.id, "name": poi.name, "arrival": arr,
                    "departure": arr + poi.dwell_min, "dwell": poi.dwell_min,
                    "travel_in": leg, "buffer_in": buf,
                }
                if Mode is not None:
                    stop["mode_in"] = Mode[prev_node][node]
                stops.append(stop)
                prev_node = node
            idx = sol.Value(routing.NextVar(idx))
        end_node = manager.IndexToNode(routing.End(v))
        day_travel += M_raw[prev_node][end_node]                  # leg to the day's end anchor
        day_buffer += M[prev_node][end_node] - M_raw[prev_node][end_node]
        total_travel += day_travel
        total_buffer += day_buffer
        day_out = {
            "stops": stops,
            "return_min": sol.Value(time_dim.CumulVar(routing.End(v))),
            "travel_min": day_travel,
            "buffer_min": day_buffer,
        }
        if Mode is not None:
            day_out["return_mode"] = Mode[prev_node][end_node]
        days.append(day_out)

    dropped = [active[node - n_anchor].id
               for node in range(n_anchor, n_anchor + n) if node not in visited]
    return {
        "feasible": True, "reason": None,
        "days": days, "dropped": dropped, "auto_dropped": auto_dropped,
        "total_travel_min": total_travel, "total_buffer_min": total_buffer,
    }
