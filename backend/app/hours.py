"""Opening hours: one place's rule -> its open intervals on each calendar date (HYL-343).

A rule is a string in OpenStreetMap's `opening_hours` format, such as
"Tu-Su 10:00-17:00; PH off". This module is the only code that knows that syntax (parsed
by opening-hours-py, offline). Everything else works on the intervals it returns:

  - An interval is (open_min, close_min) in wall-clock minutes from its date's own midnight.
    A late night keeps its real close, so "Fr 18:00-02:00" gives (1080, 1560) on Friday, and
    Saturday also carries the tail, (0, 120), because the place is open then. Intervals of
    neighbouring dates can therefore overlap once they are laid on one trip-long line.
    An interval that stays open through the whole next date is cut at midnight. So is a
    late night followed by a day with its own hours in a separate part of the rule: there
    the parser lets the next day's hours replace the tail, which only ever closes early.
  - An empty tuple means closed on that date.
  - None means the hours are unknown: no rule, a rule that won't parse, or a date the rule
    itself calls unknown. Unknown is never the same as closed.

Public holidays, time zone, sunrise and sunset come from the place's coordinates. An
open-ended "10:00+" doesn't say when the place closes; the parser reads it as open until
midnight.
"""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from functools import lru_cache

from opening_hours import InvalidCoordinatesError, OpeningHours, ParserError, State
from pydantic import ValidationError

from .models import Hours

DAY = 1440                      # minutes
TYPICAL_DAYS = 364              # 52 whole weeks, so every weekday counts equally

Interval = tuple[int, int]
DayIntervals = tuple[Interval, ...] | None      # None = unknown, () = closed

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_OSM_DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")

# "A || B": B applies on the days A leaves closed. Split outside quoted notes.
_FALLBACK = re.compile(r'\|\|(?=(?:[^"]*"[^"]*")*[^"]*$)')
_EVENT = r"(?:sunrise|sunset|dawn|dusk)"
_TIME = rf"\(\s*{_EVENT}\s*[+-]\s*\d{{1,2}}:\d{{2}}\s*\)|{_EVENT}|\d{{1,2}}:\d{{2}}"
_TIME_RANGE = re.compile(rf"({_TIME})\s*-\s*({_TIME})", re.IGNORECASE)
_NEVER = "03:33-03:34"          # stands in for a range the sun leaves empty; _spans drops it
_MORNING = ("sunrise", "dawn")
# A plain long day, for comparing days with the sun held still.
_STILL_SUN = {"dawn": 270, "sunrise": 300, "sunset": 1260, "dusk": 1290}


def open_intervals(rule: str | None, dates: Sequence[date],
                   lat: float, lon: float) -> list[DayIntervals]:
    """The place's open intervals on each of `dates`, in the same order."""
    if not dates:
        return []
    first = min(dates)
    try:
        OpeningHours(rule or "", coords=(lat, lon))     # rejects a bad rule or place
        by_day = _days(rule, first, (max(dates) - first).days + 1, (lat, lon))
    except (ParserError, InvalidCoordinatesError):
        return [None] * len(dates)
    return [by_day[(d - first).days] for d in dates]


@lru_cache(maxsize=1024)          # reads a whole year; a re-optimize asks again
def typical_intervals(rule: str | None, lat: float, lon: float, start: date) -> DayIntervals:
    """The place's most common open day over the year from `start`, for a trip with no dates.

    Closed days don't count, or a weekend market would never be open. Neither do holidays,
    nor the tail of the night before. A tie goes to the day with fewer open minutes. Sunrise
    and sunset move daily, so days are compared with the sun held still, and the answer is
    the middle one of the matching days by open time."""
    try:
        OpeningHours(rule or "", coords=(lat, lon))
        patterns = _days(rule, start, TYPICAL_DAYS, sun=[_STILL_SUN] * TYPICAL_DAYS, tails=False)
        counts = Counter(p for p in patterns if p)
        if not counts:
            return None if None in patterns else ()
        usual = min(counts, key=lambda p: (-counts[p], _open_minutes(p), p))
        if not _has_sun(rule):
            return usual
        actual = _days(rule, start, TYPICAL_DAYS, tails=False,
                       sun=_sun_times(start, TYPICAL_DAYS, (lat, lon)))
    except (ParserError, InvalidCoordinatesError):
        return None
    matching = sorted((day for pattern, day in zip(patterns, actual) if pattern == usual and day),
                      key=lambda day: (_open_minutes(day), day))
    return matching[len(matching) // 2] if matching else ()


def rule_from_weekly_hours(hours: Mapping[str, Hours | dict] | None) -> str | None:
    """Today's stored hours ({"default" | "mon".."sun": {open, close}}) as a rule.

    Keeps HYL-97's meaning: a weekday's own entry, else "default", else closed that day.
    A dict with neither uses its first entry every day. None when there are no hours or a
    time isn't readable."""
    if not hours:
        return None
    if not any(k in hours for k in ("default", *_WEEKDAYS)):
        hours = {"default": next(iter(hours.values()))}
    days_by_span: dict[str, list[str]] = {}
    try:
        for key, osm_day in zip(_WEEKDAYS, _OSM_DAYS):
            entry = hours.get(key, hours.get("default"))
            if entry is not None:
                h = Hours.model_validate(entry)
                opens, closes = _clock(h.open), _clock(h.close)
                if opens != closes:       # no time at all; as a rule it would mean 24 hours
                    days_by_span.setdefault(f"{opens}-{closes}", []).append(osm_day)
    except (ValidationError, ValueError):
        return None
    rule = "; ".join(
        f"{'Mo-Su' if len(days) == 7 else ','.join(days)} {span}"
        for span, days in days_by_span.items()) or "off"
    try:
        OpeningHours(rule)
    except ParserError:
        return None
    return rule


def _clock(value: str) -> str:
    h, m = value.split(":")
    return f"{int(h):02d}:{int(m):02d}"


def _open_minutes(day: tuple[Interval, ...]) -> int:
    return sum(close - open_ for open_, close in day)


def _has_sun(rule: str) -> bool:
    return re.search(_EVENT, rule, re.IGNORECASE) is not None


def _days(rule: str, first: date, num_days: int, coords: tuple[float, float] | None = None,
          sun: list[dict[str, int]] | None = None, tails: bool = True) -> list[DayIntervals]:
    """Each day's intervals. No `coords` means no holidays. `sun` overrides the sun times
    worked out from `coords`. `tails=False` leaves out the end of the night before."""
    if sun is None and _has_sun(rule):
        sun = _sun_times(first, num_days, coords)
    days: list[DayIntervals] = [()] * num_days
    # The parser's interval iterator loses hours around "||", so each side is read alone.
    for part in _FALLBACK.split(rule):
        if _has_sun(part):
            read = [_split_days(_with_sun(part, sun[d]), first + timedelta(days=d), 1,
                                coords, tails)[0] for d in range(num_days)]
        else:
            read = _split_days(part, first, num_days, coords, tails)
        days = [new if day == () else day for day, new in zip(days, read)]
    return days


def _sun_times(first: date, num_days: int, coords: tuple[float, float]) -> list[dict[str, int]]:
    """Each day's dawn, sunrise, sunset and dusk in minutes. An evening event may fall after
    midnight (over 1440); under a midnight sun they sit at 0 and 1440. An event that doesn't
    happen (polar night) is left out."""
    sun: list[dict[str, int]] = [{} for _ in range(num_days)]
    for event in _STILL_SUN:
        morning = event in _MORNING
        probe = f"{event}-12:00" if morning else f"12:00-{event}"
        for s, e in _spans(OpeningHours(probe, coords=coords), first, num_days)[0]:
            day = (s if not morning else e) // DAY
            if 0 <= day < num_days:
                sun[day][event] = (s if morning else e) - day * DAY
    return sun


def _with_sun(rule: str, sun: dict[str, int]) -> str:
    """The rule with one day's clock times in place of its sun times. Left to itself, the
    parser reads "17:00-sunset" as open all night when the sun sets before 17:00. Here a
    range like that is empty."""
    def minute(text: str) -> tuple[int | None, str | None]:
        event = re.search(_EVENT, text, re.IGNORECASE)
        offset = re.search(r"([+-]?)\s*(\d{1,2}):(\d{2})", text)
        minutes = 0
        if offset:
            minutes = int(offset[2]) * 60 + int(offset[3])
            minutes = -minutes if offset[1] == "-" else minutes
        if event is None:
            return minutes, None
        name = event[0].lower()
        return (max(0, sun[name] + minutes) if name in sun else None), name

    def clock_range(m: re.Match) -> str:
        (start, start_event), (end, end_event) = minute(m[1]), minute(m[2])
        if start_event is None and end_event is None:
            return m[0]
        if start is None or end is None or start >= DAY:
            return _NEVER
        # Only an evening start can run on to the next morning.
        if end <= start and end < DAY // 2 <= start and end_event not in ("sunset", "dusk"):
            end += DAY
        if end <= start:
            return _NEVER
        return f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"

    return _TIME_RANGE.sub(clock_range, rule)


def _spans(oh: OpeningHours, first: date, num_days: int) -> tuple[list[Interval], list[Interval]]:
    """(open, unknown) spans in wall-clock minutes from `first`'s midnight, from the day
    before `first` to the day after the last one. Touching open spans are merged."""
    begin = datetime.combine(first, time()) - timedelta(days=1)
    end = begin + timedelta(days=num_days + 2)

    def minute(t: datetime) -> int:
        # Wall clock on purpose: 09:00 is minute 540 on a clock-change day too.
        return (t.date() - first).days * DAY + t.hour * 60 + t.minute

    is_open: list[Interval] = []
    unknown: list[Interval] = []
    for start, stop, state, comment in oh.intervals(begin, end):
        s, e = minute(start), minute(stop)
        if state == State.CLOSED or e - s <= 1:       # 1 minute is _NEVER
            continue
        # A rule that is only a note ("by appointment") parses as open all day. That says
        # nothing about the hours.
        if state == State.UNKNOWN or (comment and e - s >= DAY):
            unknown.append((s, e))
        elif is_open and is_open[-1][1] == s:
            is_open[-1] = (is_open[-1][0], e)
        else:
            is_open.append((s, e))
    return is_open, unknown


def _split_days(rule: str, first: date, num_days: int, coords: tuple[float, float] | None,
                tails: bool) -> list[DayIntervals]:
    spans, unknown = _spans(OpeningHours(rule, coords=coords), first, num_days)
    days: list[DayIntervals] = []
    for d in range(num_days):
        midnight, next_midnight = d * DAY, (d + 1) * DAY
        day = []
        for s, e in spans:
            if e <= midnight or s >= next_midnight:
                continue
            if not tails and s < midnight and e < next_midnight:
                continue
            close = e if e < next_midnight + DAY else next_midnight
            day.append((max(s, midnight) - midnight, close - midnight))
        no_hours = any(s < next_midnight and e > midnight for s, e in unknown)
        days.append(None if no_hours and not day else tuple(day))
    return days
