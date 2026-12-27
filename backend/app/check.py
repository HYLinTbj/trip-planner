"""The independent checker (HYL-346): reads a finished plan and says what is wrong with it.

It walks each day stop by stop and reports every visit that starts before the place opens,
ends after it closes, misses a pinned time, can't be reached in time, or runs past the day's
end. It is a second, simple reader of the plan, so a mistake in the solver, the buffers, the
choice of travel mode or the re-timing shows up as a disagreement.

That only works while it shares nothing with the code it checks. This module imports nothing
from the solver, retime.py or explain.py, and it works out every leg itself: the routing
engine's own minutes for the leg's travel mode, plus the trip's buffers. It never sees the
matrices the solver planned on. What it can't catch is a routing engine, or an opening-hours
rule, that is itself wrong.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

DAY = 1440          # minutes; a leg this long means there is no route
HISTORY = ("done", "skipped")

Matrix = Sequence[Sequence[int]]


@dataclass(frozen=True)
class Problem:
    day: int                # 0-based trip day
    poi_id: str | None      # None = the day itself
    text: str               # a clause that starts with the place's name


@dataclass(frozen=True)
class Travel:
    """What it takes to work out a leg. `engine` has one entry per day: the engine's minutes
    by travel mode. A day on the walk + transit mix has two modes, and each of its legs names
    its own. A mode's minutes are None when they aren't known. Nodes index those matrices."""
    engine: Sequence[Mapping[str, Matrix | None]]
    node_of: Mapping[str, int]                  # place id -> node
    day_anchors: Sequence[tuple[int, int]]      # each day's (start, end) nodes
    buffer_pct: int = 0
    buffer_min: int = 0

    def minutes(self, day: int, a: int | None, b: int | None, mode: str | None) -> int | None:
        """The leg's minutes with the travel buffer, or None when an end or the
        minutes aren't known."""
        if a is None or b is None:
            return None
        by_mode = self.engine[day]
        # A leg that doesn't say (one mode all day, say) gets the fastest it could be.
        matrices = [by_mode[mode]] if mode in by_mode else list(by_mode.values())
        if any(m is None for m in matrices):
            return None
        raw = min(m[a][b] for m in matrices)
        if raw == 0:            # the same spot: nothing to pad
            return 0
        return -(-raw * (100 + self.buffer_pct) // 100) + self.buffer_min


def check_plan(
    days: Sequence[Mapping],
    day_windows: Sequence[tuple[int, int]],
    openings: Mapping[str, Sequence],
    *,
    travel: Travel | None = None,
    stop_buffer_min: int = 0,
    dwell: Mapping[str, int] | None = None,
    locks: Sequence = (),
    fresh: bool = True,
) -> list[Problem]:
    """Every problem in the plan, in trip order. An empty list means it holds up.

    days: per day {"stops": [...], "return_min": minute back at the day's end, or None}. A
      stop has poi_id, name, arrival and departure (minutes from its day's midnight), and
      mode_in where legs of the day differ in mode. The day may have return_mode, and
      replanned when it was replanned mid-day.
    openings: place id -> its open intervals on each day. () = closed, None = hours unknown,
      which is no reason to reject. A place that isn't in it counts as unknown.
    travel: None = travel times aren't known; visits still may not overlap.
    dwell: place id -> how long its visit should take. None = take the plan's word.
    locks: the user's locks the plan has to honor.
    fresh: True for a plan straight from the solver. False for one that comes back to be
      saved. Its days may have started from wherever the traveler was, so the first leg isn't
      checked. A stop already done or skipped is history and isn't checked at all. On a
      replanned day the finished stops keep their planned times and the rest starts from the
      traveler's position, so its stops aren't checked against each other.
    """
    problems: list[Problem] = []
    seen: set[str] = set()

    for d, day in enumerate(days):
        stops = day["stops"]
        if d >= len(day_windows):
            if stops:
                problems.append(Problem(d, None, f"the trip has only {len(day_windows)} "
                                                 f"day{'s' if len(day_windows) != 1 else ''}"))
            continue
        day_start, day_end = day_windows[d]
        start_node, end_node = travel.day_anchors[d] if travel else (None, None)
        # Where the traveler is, and the earliest they can leave. None = not known.
        here = start_node if fresh else None
        free_at = day_start if fresh else None

        for s in stops:
            if not fresh and day.get("replanned"):
                here = free_at = None
            pid, name, arrival, departure = s["poi_id"], s["name"], s["arrival"], s["departure"]

            def report(text: str) -> None:
                problems.append(Problem(d, pid, f"{name} {text}"))

            if pid is not None:
                if pid in seen:
                    report("is in the plan twice")
                seen.add(pid)
            if not fresh and s.get("status") in HISTORY:
                here = free_at = None
                continue

            node = travel.node_of.get(pid) if travel else None
            leg = travel.minutes(d, here, node, s.get("mode_in")) if travel else None
            if leg is not None and leg >= DAY:
                report("can't be reached: there is no route to it")
            elif free_at is not None and arrival < free_at + (leg or 0):
                report(f"is planned for {_clock(arrival)}, but can't be reached "
                       f"before {_clock(free_at + (leg or 0))}")

            if departure < arrival:
                report("ends before it starts")
            elif dwell is not None and departure - arrival != dwell[pid]:
                report(f"gets {departure - arrival} minutes instead of {dwell[pid]}")
            wrong = _against_hours(openings.get(pid), d, arrival, departure)
            if wrong:
                report(wrong)
            if departure > day_end:
                report(f"ends at {_clock(departure)}, after the day's end at {_clock(day_end)}")
            here, free_at = node, departure + stop_buffer_min

        if not fresh and not stops:
            continue
        if not fresh and day.get("replanned"):
            here = free_at = None
        back = day.get("return_min")
        leg = travel.minutes(d, here, end_node, day.get("return_mode")) if travel else None
        if leg is not None and leg >= DAY:
            problems.append(Problem(d, None, "there is no route to the day's end point"))
            continue
        earliest = free_at + leg if free_at is not None and leg is not None else None
        if back is not None and earliest is not None and back < earliest:
            problems.append(Problem(d, None, f"the day is planned to end at {_clock(back)}, "
                                             f"but can't end before {_clock(earliest)}"))
        latest = max((t for t in (back, earliest) if t is not None), default=None)
        if latest is not None and latest > day_end:
            problems.append(Problem(d, None, f"the day runs until {_clock(latest)}, "
                                             f"past its end at {_clock(day_end)}"))

    problems += check_locks(days, locks, len(day_windows), fresh=fresh)
    return sorted(problems, key=lambda p: p.day)


def describe(problems: Sequence[Problem], num_days: int) -> str:
    """The first problem as a sentence, and how many more there are."""
    first = problems[0]
    text = f"day {first.day + 1}: {first.text}" if num_days > 1 else first.text
    more = len(problems) - 1
    return text + (f" (and {more} more problem{'s' if more != 1 else ''})" if more else "") + "."


def _against_hours(days, d: int, arrival: int, departure: int) -> str | None:
    """What is wrong with a visit at these minutes, or None."""
    opening = days[d] if days is not None else None
    if opening is None:                     # hours unknown
        return None
    if not opening:
        return "is closed that day"
    if any(opens <= arrival and departure <= closes for opens, closes in opening):
        return None
    # The opening the visit starts in, else the next one.
    for opens, closes in opening:
        if arrival < opens:
            return f"is planned for {_clock(arrival)}, but opens at {_clock(opens)}"
        if arrival < closes:
            return f"is planned until {_clock(departure)}, but closes at {_clock(closes)}"
    return f"is planned for {_clock(arrival)}, but closes at {_clock(opening[-1][1])}"


def check_locks(days: Sequence[Mapping], locks: Sequence, num_days: int,
                *, fresh: bool = True) -> list[Problem]:
    """What each locked place asks for, against where the plan put it. Of two locks that
    contradict each other, the later one holds. `days` and `fresh` as in check_plan."""
    stops = [(d, s) for d, day in enumerate(days) for s in day["stops"]]
    placed = {s["poi_id"]: (d, s["arrival"]) for d, s in stops}
    names = {s["poi_id"]: s["name"] for _, s in stops}
    settled = {s["poi_id"] for _, s in stops if not fresh and s.get("status") in HISTORY}
    excluded, wanted, days, pins = set(), {}, {}, {}
    for lk in locks:
        if lk.type == "exclude":
            excluded.add(lk.poi_id)
            continue
        wanted[lk.poi_id] = True
        if lk.type in ("day", "pin") and lk.day is not None:
            days[lk.poi_id] = lk.day
        if lk.type == "pin" and lk.time:
            pins[lk.poi_id] = lk.time

    problems = [Problem(placed[pid][0], pid, f"{names[pid]} was left out, but is in the plan")
                for pid in sorted(excluded & placed.keys() - settled)]
    for pid in wanted:
        if pid in excluded or pid in settled:       # leaving a place out wins over its other locks
            continue
        name, day = names.get(pid, pid), days.get(pid)
        if day is not None and not 0 <= day < num_days:
            day = None                              # the trip got shorter: any day will do
        if pid not in placed:
            problems.append(Problem(day or 0, pid, f"{name} is locked in, but isn't in the plan"))
            continue
        on_day, arrival = placed[pid]
        if day is not None and on_day != day:
            problems.append(Problem(on_day, pid, f"{name} is locked to day {day + 1}"))
        if pid in pins:
            h, m = pins[pid].split(":")
            if arrival != int(h) * 60 + int(m):
                problems.append(Problem(on_day, pid, f"{name} is pinned at {pins[pid]}, "
                                                     f"but planned for {_clock(arrival)}"))
    return problems


def _clock(minute: int) -> str:
    return f"{minute // 60 % 24:02d}:{minute % 60:02d}"
