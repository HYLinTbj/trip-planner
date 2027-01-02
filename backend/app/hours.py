"""Opening hours: one place's rule -> its open intervals on each calendar date (HYL-343).

A rule is a string in OpenStreetMap's `opening_hours` format, such as
"Tu-Su 10:00-17:00; PH off". This module is the only code that knows that syntax (parsed
by opening-hours-py, offline). Everything else works on the intervals it returns:

  - An interval is (open_min, close_min) in wall-clock minutes from its date's own midnight.
    A late night keeps its real close, so "Fr 18:00-02:00" gives (1080, 1560) on Friday, and
    Saturday also carries the tail, (0, 120), because the place is open then. Intervals of
    neighbouring dates can therefore overlap once they are laid on one trip-long line.
    An interval that stays open through the whole next date is cut at midnight. So is a
    late night followed by a day that another part of the rule covers (";" or "||"): there
    the parser lets the next day's part replace the tail, which only ever closes early.
  - An empty tuple means closed on that date.
  - None means the hours are unknown: no rule, a rule that won't parse, or a date the rule
    itself calls unknown. Unknown is never the same as closed.

Public holidays, time zone, sunrise and sunset come from the place's coordinates. An
open-ended "10:00+" doesn't say when the place closes; the parser reads it as open until
midnight.
"""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from functools import lru_cache

from typing import TYPE_CHECKING, NamedTuple

from opening_hours import InvalidCoordinatesError, OpeningHours, ParserError, State
from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:
    from .models import POI

DAY = 1440                      # minutes
MAX_RULE = 255                  # characters; OSM's own limit for a tag's value
TYPICAL_DAYS = 364              # 52 whole weeks, so every weekday counts equally

Interval = tuple[int, int]
DayIntervals = tuple[Interval, ...] | None      # None = unknown, () = closed

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_OSM_DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")

_EVENT = r"(?:sunrise|sunset|dawn|dusk)"
_TIME = rf"\(\s*{_EVENT}\s*[+-]\s*\d{{1,2}}:\d{{2}}\s*\)|{_EVENT}|\d{{1,2}}:\d{{2}}"
_TIME_RANGE = re.compile(rf"({_TIME})\s*-\s*({_TIME})", re.IGNORECASE)
_SUN_TIME = re.compile(rf"\(\s*{_EVENT}\s*[+-]\s*\d{{1,2}}:\d{{2}}\s*\)|{_EVENT}", re.IGNORECASE)
_OPEN_ENDED = re.compile(rf"({_SUN_TIME.pattern})\s*\+(?!\s*\d)", re.IGNORECASE)
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")
_NEVER = "03:33-03:34"          # stands in for a range the sun leaves empty; _spans drops it
# An empty range with its "+" or repeat ("/00:30", "/30").
_NEVER_RANGE = rf"{_NEVER}(?:\s*\+|\s*/\s*\d{{1,2}}(?::\d{{2}})?)?"
# The same with the state and note that belong to it.
_NEVER_CLAUSE = re.compile(rf'{_NEVER_RANGE}(?:\s*(?:open|unknown|off|closed))?(?:\s*"[^"]*")?', re.IGNORECASE)
# A start with no end: "10:00+", but not "10:00-17:00+".
_CLOCK_START = re.compile(r"(?<![\d:-])(?<!-\s)(\d{1,2}):(\d{2})\s*\+(?!\s*\d)")
# A quoted note, after the text of the same part of the rule.
_NOTE = re.compile(r'([^;|,"]*)("[^"]*")')
# A rule cut at its separators, leaving quoted notes and "Mo[1,3]" whole.
_PIECES = re.compile(r'("[^"]*"|;|\|\||,(?![^\[\]"]*\]))')
# What makes a piece of a rule more than a list of days: a time, a state or a note.
_SAYS_WHEN = re.compile(rf'{_CLOCK.pattern}|{_EVENT}|24/7|\b(?:open|off|closed|unknown)\b|"', re.IGNORECASE)
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
# Part of the year: "Oct-Mar", "Jun" or "Jun 15-Sep 15", but not one date.
_SEASON = re.compile(rf"{_MONTH}|{_MONTH}(?: \d+)?\s*-\s*(?:{_MONTH}(?: \d+)?|\d+)", re.IGNORECASE)
_WEEKDAY = re.compile(rf"(?:{'|'.join(_OSM_DAYS)})\b", re.IGNORECASE)
_MORNING = ("dawn", "sunrise")
_EVENING = ("sunset", "dusk")



class Hours(BaseModel):
    """One day's opening in the hours format places had before HYL-344."""
    open: str   # "HH:MM"
    close: str  # "HH:MM"


class _Day(NamedTuple):
    """One date as the rule has it."""
    open: DayIntervals
    note: str | None = None     # what the rule says instead of hours, when `open` is None


Sun = dict[str, int]            # one day's dawn, sunrise, sunset and dusk, in minutes


def open_intervals(rule: str | None, dates: Sequence[date],
                   lat: float, lon: float) -> list[DayIntervals]:
    """The place's open intervals on each of `dates`, in the same order."""
    if not dates:
        return []
    first = min(dates)
    try:
        by_day = _days(rule, first, (max(dates) - first).days + 1, (lat, lon))
    except (ParserError, InvalidCoordinatesError, OverflowError):   # the last: year 1 or 9999
        return [None] * len(dates)
    return [by_day[(d - first).days].open for d in dates]


@lru_cache(maxsize=1024)          # reads a whole year; a re-optimize asks again
def typical_intervals(rule: str | None, lat: float, lon: float, start: date) -> DayIntervals:
    """The place's most common open day over the year from `start`, for a trip with no dates.

    Closed days don't count, or a weekend market would never be open. Neither do holidays,
    nor the tail of the night before. Sunrise and sunset move daily, so days are the same
    kind when their hours start and end at the same clock or sun times, and the answer is
    the kind's middle day by open time. A tie goes to the kind with fewer open minutes."""
    try:
        days = [d.open for d in _days(rule, start, TYPICAL_DAYS, (lat, lon), typical=True)]
    except (ParserError, InvalidCoordinatesError):
        return None
    sun_ends = {m[0] for m in _SUN_TIME.finditer(rule)}
    sun = _sun_times(start, TYPICAL_DAYS, (lat, lon)) if sun_ends else [{}] * TYPICAL_DAYS
    kinds: dict[tuple, list[tuple[Interval, ...]]] = defaultdict(list)
    for day, day_sun in zip(days, sun):
        if day:
            names = {minute % DAY: text for text in sun_ends
                     if (minute := _minute(text, day_sun)) is not None}
            kinds[tuple(names.get(t % DAY, t) for span in day for t in span)].append(day)
    if not kinds:
        return None if None in days else ()

    def by_time(day: tuple[Interval, ...]):
        return sum(close - open_ for open_, close in day), day

    middles = [(-len(same), by_time(sorted(same, key=by_time)[len(same) // 2]))
               for same in kinds.values()]
    return min(middles)[1][1]


def trip_windows(pois: Sequence["POI"], dates: Sequence[date] | None,
                 num_days: int) -> dict[str, list[DayIntervals]]:
    """Every place's open intervals on each trip day, by place id: what the solver and
    re-timing plan on. `dates` is the trip's calendar dates; None = a trip with no start
    date, where each place uses its most common day."""
    windows = {}
    for p in pois:
        rule = p.hours_rule
        if rule is None:
            windows[p.id] = [None] * num_days
        elif dates is None:
            windows[p.id] = [typical_intervals(rule, p.lat, p.lon, _this_year())] * num_days
        else:
            windows[p.id] = open_intervals(rule, dates, p.lat, p.lon)
    return windows


def _this_year() -> date:
    """January 1, so that a typical day holds all year and stays cached."""
    return date(date.today().year, 1, 1)


def hours_card(rule: str | None, day: DayIntervals, when: date | None,
               lat: float, lon: float) -> dict:
    """What a stop card says about a place on one trip day. `day` is that day's entry from
    trip_windows, so the card shows the hours the solver and the checker read. `when` is its
    date, None for a trip with no dates.

    open: the intervals; [] = closed, None = hours unknown.
    no_close: the rule doesn't say when the last one ends ("10:00+"), so its end isn't real.
    note: what the rule says instead of hours ("by appointment")."""
    no_close, note = False, None
    if rule and (_CLOCK_START.search(rule) or _OPEN_ENDED.search(rule) or '"' in rule):
        no_close, note = _small_print(rule, day, when, _this_year(), lat, lon)
    return {"open": None if day is None else [list(span) for span in day],
            "no_close": no_close, "note": note}


@lru_cache(maxsize=1024)
def _small_print(rule: str, day: DayIntervals, when: date | None, year: date,
                 lat: float, lon: float) -> tuple[bool, str | None]:
    """hours_card's `no_close` and `note`. With no date, those of the year's first day that
    has the hours in `day`."""
    first, num_days = (when, 1) if when else (year, TYPICAL_DAYS)
    try:
        days = _days(rule, first, num_days, (lat, lon), typical=when is None)
        n = next((n for n, d in enumerate(days) if d.open == day), None)
        if n is None:
            return False, None
        if not day:
            return False, days[n].note
        # Close every open-ended start at once. If that changes the last opening, its end
        # came from the parser and not from the rule.
        [closed] = _days(rule, first + timedelta(days=n), 1, (lat, lon),
                         typical=when is None, close_at_once=True)
    except (ParserError, InvalidCoordinatesError, OverflowError):
        return False, None
    return day[-1][1] >= DAY and day[-1] not in (closed.open or ()), None


def visit_starts(day: DayIntervals, day_start: int, day_end: int, dwell_min: int) -> list[Interval]:
    """When a visit of `dwell_min` can start on one trip day: inclusive (first, last)
    minutes, in time order, one pair per opening that holds the whole visit within the
    trip's own hours that day. Unknown hours count as open."""
    openings = ((day_start, day_end),) if day is None else day
    starts = ((max(open_, day_start), min(close, day_end) - dwell_min) for open_, close in openings)
    return [(first, last) for first, last in starts if first <= last]


def readable_rule(text: str | None) -> str | None:
    """`text` (from OSM or typed) as a rule to store, or None when it is blank, too long or
    won't parse. Every rule goes through here before it is stored."""
    rule = _join_day_lists(" ".join((text or "").split()))      # the parser rejects two spaces in a row
    if not rule or len(rule) > MAX_RULE or not rule.isprintable():
        return None
    return rule if _parses(rule) else None


def _join_day_lists(rule: str) -> str:
    """"Mo, We 10:00-17:00" as "Mo,We 10:00-17:00". To the parser, a comma and a space start a
    new rule, so it reads the first as open all of Monday. Mappers mean a list. A comma after
    a piece that already has its hours does start a new rule, and stays as it is."""
    lists: list[tuple[str, list[str]]] = []     # each: the separator before it, its pieces
    sep, text = "", ""
    for part in (*_PIECES.split(rule), None):
        if part not in (",", ";", "||", None):
            text += part if part.startswith('"') else re.sub(r",\s+(?=[^\[\]]*\])", ",", part)
            continue
        pieces = lists[-1][1] if lists else [""]
        if sep != "," or not pieces[-1].strip() or not text.strip():
            lists.append((sep, [text]))
        elif _SAYS_WHEN.search(pieces[-1]):
            if re.match(_TIME, text.strip(), re.IGNORECASE):
                pieces[-1] += sep + text                    # "10:00-12:00, 14:00-17:00"
            else:
                lists.append((sep, [text]))
        elif re.match(r"\d{1,2}\b(?!:)", text.strip()):
            pieces[-1] = f"{pieces[-1].rstrip()},{text.strip()}"    # "week 9, 11"
        elif re.match(rf'{_TIME}|(?:open|off|closed|unknown)\b|"', text.strip(), re.IGNORECASE):
            pieces[-1] = f"{pieces[-1].rstrip()} {text.strip()}"    # "Mo-Fr, 10:00-17:00": a slip
        else:
            pieces.append(text)
        sep, text = part, ""
    return "".join(sep + _one_list(sep, pieces) for sep, pieces in lists)


def _one_list(sep: str, pieces: list[str]) -> str:
    """The pieces of one list of days as rule text. `sep` = what stands before the list."""
    if len(pieces) == 1:
        return pieces[0]
    lead = " " if pieces[0].startswith(" ") else ""
    days = [p.strip() for p in pieces]
    joined = ",".join(days)
    if _parses(joined):
        return lead + joined
    # The parser joins weekdays and holidays, or months and dates, but not the two together.
    when = _SAYS_WHEN.search(days[-1])
    last, hours = (days[-1][:when.start()], days[-1][when.start():]) if when else (days[-1], "")
    if last.endswith("("):         # "(sunset-01:00)" starts at its bracket
        last, hours = last[:-1], "(" + hours
    days[-1] = last.strip()
    if not re.match(r"off|closed", hours, re.IGNORECASE):
        # "Oct-Mar, Tu-Su 10:00-16:00" is Tuesday to Sunday in that season.
        seasons = next((n for n, d in enumerate(days) if not _SEASON.fullmatch(d)), len(days))
        if 0 < seasons < len(days) and all(_WEEKDAY.match(d) for d in days[seasons:]):
            return f"{lead}{','.join(days[:seasons])} {','.join(days[seasons:])} {hours}".rstrip()
    # "Dec 25, PH off" is each of them: "Dec 25 off; PH off".
    return lead + (", " if sep == "," else "; ").join(f"{d} {hours}".strip() for d in days)


def _parses(rule: str) -> bool:
    try:
        OpeningHours(rule)
    except ParserError:
        return False
    return True


def same_rule(a: str | None, b: str | None) -> bool:
    """Whether two rules say the same, however they are written: "Mo-Su 09:00-17:00" is
    "09:00-17:00". One that can't be read counts as none."""
    a, b = readable_rule(a), readable_rule(b)
    if a is None or b is None:
        return a is b
    return a == b or str(OpeningHours(a).normalize()) == str(OpeningHours(b).normalize())


def typed_rule(opens: str, closes: str) -> str:
    """The add form's Opens and Closes as a rule for every day. ValueError says what is wrong."""
    rule = rule_from_weekly_hours({"default": {"open": opens, "close": closes}})
    if rule is None:
        raise ValueError("Opens and Closes must be times like 09:00 and 17:00.")
    if rule == "off":
        raise ValueError("Opens and Closes are the same time. For a place that never closes, "
                         "use the rule 24/7.")
    return rule


def rule_from_weekly_hours(hours: Mapping[str, Hours | dict] | None) -> str | None:
    """The hours format from before HYL-344 ({"default" | "mon".."sun": {open, close}}) as a
    rule. The migration that added `pois.hours_rule` converts stored places with this.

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
    return rule if _parses(rule) else None


def _clock(value: str) -> str:
    h, m = value.split(":")
    return f"{int(h):02d}:{int(m):02d}"


def _has_sun(rule: str) -> bool:
    return _SUN_TIME.search(rule) is not None


def _days(rule: str | None, first: date, num_days: int, coords: tuple[float, float],
          typical: bool = False, close_at_once: bool = False) -> list[_Day]:
    """Each day's hours. `typical` leaves out holidays and the end of the night before.
    `close_at_once` ends an open-ended "10:00+" after two minutes instead of at midnight."""
    rule = (rule or "").strip()
    OpeningHours(rule, coords=coords)       # rejects a bad rule or place
    rule = _notes_as_unknown(rule)
    place = None if typical else coords     # the parser takes holidays from the coordinates
    if not _has_sun(rule):
        return _split_days(_closed_at_once(rule) if close_at_once else rule, first, num_days, place, not typical)
    overnight = _overnight_ranges(rule, _year_of_sun(first.year, coords))
    days = []
    for d, sun in enumerate(_sun_times(first, num_days, coords)):
        day_rule = _with_sun(rule, sun, overnight)
        if close_at_once:
            day_rule = _closed_at_once(day_rule)
        date_ = first + timedelta(days=d)
        [day] = _split_days(day_rule, date_, 1, place, not typical)
        if day.open == () and _NEVER in day_rule and "||" in rule:
            # The sun left this day no hours, so what follows "||" applies. The parser does
            # that for "off", not for a range that is merely empty.
            [day] = _split_days(_NEVER_CLAUSE.sub("off", day_rule), date_, 1, place, not typical)
        days.append(day)
    return days


def _closed_at_once(rule: str) -> str:
    def two_minutes(m: re.Match) -> str:        # one minute is _NEVER
        end = int(m[1]) * 60 + int(m[2]) + 2
        return f"{m[1]}:{m[2]}-{end // 60:02d}:{end % 60:02d}"

    return _CLOCK_START.sub(two_minutes, rule)


def _notes_as_unknown(rule: str) -> str:
    """A note without hours ("by appointment") says nothing about when the place is open, but
    the parser reads it as open all day. Say "unknown" there instead."""
    def mark(m: re.Match) -> str:
        said, note = m.groups()
        hours = re.sub(r"00:00\s*-\s*24:00", "", said)      # all day is no better than no hours
        if _CLOCK.search(hours) or _has_sun(hours) or re.search(r"\b(off|closed|unknown)\b", said,
                                                                re.IGNORECASE):
            return m[0]
        said = re.sub(r"\s*(\bopen)?\s*$", "", said, flags=re.IGNORECASE)
        return f"{said} unknown {note}"         # the parser rejects two spaces in a row

    return _NOTE.sub(mark, rule).strip()


def _sun_times(first: date, num_days: int, coords: tuple[float, float]) -> list[Sun]:
    """Each day's sun times. An evening event may fall after midnight (over 1440); under a
    midnight sun they sit at 0 and 1440. An event that doesn't happen (polar night) is left
    out."""
    sun: list[Sun] = [{} for _ in range(num_days)]
    begin = datetime.combine(first, time()) - timedelta(days=1)
    for event in (*_MORNING, *_EVENING):
        morning = event in _MORNING
        probe = OpeningHours(f"{event}-12:00" if morning else f"12:00-{event}", coords=coords)
        for start, stop, state, _ in probe.intervals(begin, begin + timedelta(days=num_days + 2)):
            s, e = _wall_minute(start, first), _wall_minute(stop, first)
            day = (e if morning else s) // DAY
            if state == State.OPEN and e - s > 1 and 0 <= day < num_days:
                sun[day][event] = (s if morning else e) - day * DAY
    return sun


@lru_cache(maxsize=256)
def _year_of_sun(year: int, coords: tuple[float, float]) -> list[Sun]:
    return _sun_times(date(year, 1, 1), 365, coords)


def _minute(text: str, sun: Sun) -> int | None:
    """A clock time, a sun time or "(sunset-00:30)" in minutes. None if the sun time doesn't
    happen that day."""
    event = re.search(_EVENT, text, re.IGNORECASE)
    clock = _CLOCK.search(text)
    minutes = int(clock[1]) * 60 + int(clock[2]) if clock else 0
    if event is None:
        return minutes
    name = event[0].lower()
    if name not in sun:
        return None
    return max(0, sun[name] + (-minutes if "-" in text else minutes))


def _overnight_ranges(rule: str, year: list[Sun]) -> set[str]:
    """The ranges with a sun time that end before they start on every day of the year, such
    as "sunrise-02:00": they run past midnight. One that is only sometimes back to front, such
    as "sunrise-07:00", is empty on those days instead."""
    def forward(m: re.Match) -> bool:
        ends = ((_minute(m[1], sun), _minute(m[2], sun)) for sun in year)
        return any(s is not None and e is not None and s < e for s, e in ends)

    return {m[0] for m in _TIME_RANGE.finditer(rule) if _has_sun(m[0]) and not forward(m)}


def _with_sun(rule: str, sun: Sun, overnight: set[str]) -> str:
    """The rule with one day's clock times in place of its sun times. Left to itself, the
    parser reads "17:00-sunset" as open all night when the sun sets before 17:00. Here a
    range like that is empty."""
    def clock_range(m: re.Match) -> str:
        if not _has_sun(m[0]):
            return m[0]
        start, end = _minute(m[1], sun), _minute(m[2], sun)
        if start is None or end is None or start >= DAY:
            return _NEVER
        ends_in_evening = end >= DAY // 2 or any(e in m[2].lower() for e in _EVENING)
        if end <= start and not ends_in_evening and (start >= DAY // 2 or m[0] in overnight):
            end += DAY
        if end <= start:
            return _NEVER
        return f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"

    def clock_start(m: re.Match) -> str:
        start = _minute(m[1], sun)
        if start is None or start >= DAY:
            return _NEVER
        return f"{start // 60:02d}:{start % 60:02d}+"

    # A quoted note is for the user to read, so it stays as written.
    rule = "".join(part if part.startswith('"') else
                   _OPEN_ENDED.sub(clock_start, _TIME_RANGE.sub(clock_range, part))
                   for part in re.split(r'("[^"]*")', rule))
    # Next to other hours an empty range adds nothing.
    return re.sub(rf"(?<=[\d+]),\s*{_NEVER_RANGE}|{_NEVER_RANGE}\s*,\s*(?=\d+:)", "", rule)


def _wall_minute(t: datetime, first: date) -> int:
    # Wall clock on purpose: 09:00 is minute 540 on a clock-change day too.
    return (t.date() - first).days * DAY + t.hour * 60 + t.minute


def _spans(rule: str, first: date, num_days: int,
           coords: tuple[float, float] | None) -> tuple[list[Interval], list[tuple[int, int, str]]]:
    """(open, unknown) spans in wall-clock minutes from `first`'s midnight, from the day
    before `first` to the day after the last one. Touching open spans are merged. An unknown
    span also has its note, "" if none.

    Asks the parser for its state at every time the rule names, and at midnight. Its own
    interval iterator loses hours, notes and closed days around "||"."""
    oh = OpeningHours(rule, coords=coords)
    marks = sorted({0} | {(int(h) * 60 + int(m)) % DAY for h, m in _CLOCK.findall(rule)})
    midnight = datetime.combine(first, time())
    runs: list[list] = []           # [start, end, (state, comment)]
    for day in range(-1, num_days + 1):
        for mark, next_mark in zip(marks, [*marks[1:], DAY]):
            said = oh.state(midnight + timedelta(days=day, minutes=mark))
            if runs and runs[-1][2] == said:
                runs[-1][1] = day * DAY + next_mark
            else:
                runs.append([day * DAY + mark, day * DAY + next_mark, said])

    is_open: list[Interval] = []
    unknown: list[tuple[int, int, str]] = []
    for s, e, (state, note) in runs:
        if state == State.CLOSED or e - s <= 1:       # 1 minute is _NEVER
            continue
        if state == State.UNKNOWN:
            unknown.append((s, e, note))
        elif is_open and is_open[-1][1] == s:
            is_open[-1] = (is_open[-1][0], e)
        else:
            is_open.append((s, e))
    return is_open, unknown


def _split_days(rule: str, first: date, num_days: int, coords: tuple[float, float] | None,
                tails: bool) -> list[_Day]:
    spans, unknown = _spans(rule, first, num_days, coords)
    days: list[_Day] = []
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
        notes = [note for s, e, note in unknown if s < next_midnight and e > midnight]
        if notes and not day:
            days.append(_Day(None, "; ".join(dict.fromkeys(filter(None, notes))) or None))
        else:
            days.append(_Day(tuple(day)))
    return days
