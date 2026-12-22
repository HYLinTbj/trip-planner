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

Public holidays, time zone, sunrise and sunset come from the place's coordinates.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from functools import lru_cache, reduce

from opening_hours import InvalidCoordinatesError, OpeningHours, ParserError, State
from pydantic import ValidationError

from .models import Hours

DAY = 1440                      # minutes
TYPICAL_DAYS = 364              # 52 whole weeks, so every weekday counts equally

Interval = tuple[int, int]
DayIntervals = tuple[Interval, ...] | None      # None = unknown, () = closed

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_OSM_DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")


def open_intervals(rule: str | None, dates: Sequence[date],
                   lat: float, lon: float) -> list[DayIntervals]:
    """The place's open intervals on each of `dates`, in the same order."""
    if not dates:
        return []
    first = min(dates)
    try:
        oh = OpeningHours(rule or "", coords=(lat, lon))
        # The same rule and holidays with the sun pinned to 07:00-19:00 (see _spans).
        fixed_sun = OpeningHours(rule or "", coords=(lat, lon), auto_timezone=False)
    except (ParserError, InvalidCoordinatesError):
        return [None] * len(dates)
    by_day = _split_days(oh, fixed_sun, first, (max(dates) - first).days + 1)
    return [by_day[(d - first).days] for d in dates]


@lru_cache(maxsize=1024)          # reads a whole year; a re-optimize asks again
def typical_intervals(rule: str | None, lat: float, lon: float, start: date) -> DayIntervals:
    """The place's most common open day over the year from `start`, for a trip with no dates.

    Closed days don't count, or a weekend market would never be open. Holidays don't either.
    A tie goes to the day with fewer open minutes. Sunrise and sunset move daily, so days
    are compared with the sun held still, and the answer is the time that is open on every
    one of the matching days."""
    try:
        fixed_sun = OpeningHours(rule or "")
        oh = OpeningHours(rule or "", coords=(lat, lon), auto_country=False)
    except (ParserError, InvalidCoordinatesError):
        return None
    patterns = _split_days(fixed_sun, fixed_sun, start, TYPICAL_DAYS)
    counts = Counter(p for p in patterns if p)
    if not counts:
        return None if None in patterns else ()
    usual = min(counts, key=lambda p: (-counts[p], sum(e - s for s, e in p), p))
    actual = _split_days(oh, fixed_sun, start, TYPICAL_DAYS)
    matching = [day or () for pattern, day in zip(patterns, actual) if pattern == usual]
    return reduce(_intersect, matching)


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
                span = f"{_clock(h.open)}-{_clock(h.close)}"
                days_by_span.setdefault(span, []).append(osm_day)
    except (ValidationError, ValueError):
        return None
    rule = "; ".join(
        f"{'Mo-Su' if len(days) == 7 else ','.join(days)} {span}"
        for span, days in days_by_span.items())
    try:
        OpeningHours(rule)
    except ParserError:
        return None
    return rule


def _clock(value: str) -> str:
    h, m = value.split(":")
    return f"{int(h):02d}:{int(m):02d}"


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
        if state == State.CLOSED or e <= s:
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


def _split_days(oh: OpeningHours, fixed_sun: OpeningHours, first: date,
                num_days: int) -> list[DayIntervals]:
    """Each day's intervals. `fixed_sun` is the same rule with the sun held still: when the
    sun sets before a "17:00-sunset" opening, the parser reads it as open all night until
    the next sunset. Such a night isn't in `fixed_sun`, and both its ends are dropped."""
    spans, unknown = _spans(oh, first, num_days)
    real_nights = None
    if oh is not fixed_sun:
        real_nights = _nights(_spans(fixed_sun, first, num_days)[0])
    days: list[DayIntervals] = []
    for d in range(num_days):
        midnight, next_midnight = d * DAY, (d + 1) * DAY
        day = []
        for s, e in spans:
            if e <= midnight or s >= next_midnight:
                continue
            all_day = s <= midnight and e >= next_midnight
            if real_nights is not None and not all_day and (
                    (s < midnight and midnight not in real_nights)
                    or (e > next_midnight and next_midnight not in real_nights)):
                continue
            close = e if e < next_midnight + DAY else next_midnight
            day.append((max(s, midnight) - midnight, close - midnight))
        no_hours = any(s < next_midnight and e > midnight for s, e in unknown)
        days.append(None if no_hours and not day else tuple(day))
    return days


def _nights(spans: list[Interval]) -> set[int]:
    """Every midnight that falls strictly inside an open span."""
    return {m for s, e in spans for m in range((s // DAY + 1) * DAY, e, DAY)}


def _intersect(a: tuple[Interval, ...], b: tuple[Interval, ...]) -> tuple[Interval, ...]:
    return tuple((max(s1, s2), min(e1, e2)) for s1, e1 in a for s2, e2 in b
                 if max(s1, s2) < min(e1, e2))
