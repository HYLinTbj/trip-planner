"""Reading opening hours from OpenStreetMap for places the user already has (HYL-344).

This module asks OSM (through geocode.py) and decides what its answer means for each place.
It never touches the database: main.py loads the places and stores what comes back.

The user's own hours always win. For a place whose hours were typed, a difference is only
reported. And hours are never lost: when OSM stops giving readable ones, the last ones stay.
"""

import math
import re
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from . import geocode
from .hours import same_rule
from .models import POI

Key = tuple[str, str]           # (city slug, place id)

FIND_MAX = 10                   # searches by name in one refresh; each takes PAUSE_S
PAUSE_S = 1.0                   # Nominatim allows one request a second
RECENT_S = 3600                 # asked this recently: not waiting for another refresh
SAME_PLACE_M = 2000             # an OSM id further from the place than this isn't it
SAME_SPOT_M = 100               # OSM's records of one place, such as its building and its entrance
_FILLER = {"the", "of", "and", "at", "in", "a"}


@dataclass
class Refresh:
    """What OSM says about a set of places. `updates` holds the fields to store, by place."""
    updates: dict[Key, dict] = field(default_factory=dict)
    checked: list[Key] = field(default_factory=list)
    changed: list[dict] = field(default_factory=list)       # hours that are new or different
    differs: list[dict] = field(default_factory=list)       # typed hours OSM disagrees with
    kept: list[dict] = field(default_factory=list)          # OSM has none any more
    no_hours: list[str] = field(default_factory=list)       # hours unknown, OSM has none
    not_found: list[str] = field(default_factory=list)      # not on OSM under this name
    not_checked: int = 0                                    # over FIND_MAX and not asked lately: refresh again


def for_new_place(name: str, lat: float, lon: float, osm_ref: str | None,
                  area: str | None = None) -> dict:
    """The POICreate hours fields for a place being added without hours: OSM's rule and id, by
    `osm_ref` when that is a place at these coordinates, else by name. Empty when OSM can't be
    reached or doesn't have it, since a missing rule shouldn't stop the add."""
    try:
        hit = geocode.lookup([osm_ref]).get(osm_ref) if osm_ref else None
        if hit is None or _meters(lat, lon, hit) > SAME_PLACE_M:
            hit = _find(name, lat, lon, area)
    except (httpx.HTTPError, ValueError):
        return {}
    if hit is None:
        return {}
    return {"osm_ref": hit["osm_ref"], "hours_rule": hit["hours_rule"], "hours_source": "osm"}


def refresh(places: Mapping[Key, POI], areas: Mapping[str, str]) -> Refresh:
    """Ask OSM again about `places`: by OSM id, 50 a call, and by name for those without one.
    `areas` = each city's name. Raises httpx.HTTPError or ValueError when OSM can't be read,
    and then nothing should be stored."""
    out = Refresh()
    by_ref: dict[str, list[Key]] = {}
    for key, p in places.items():
        if p.osm_ref:
            by_ref.setdefault(p.osm_ref, []).append(key)
    refs, hits = list(by_ref), {}
    calls = 0
    for i in range(0, len(refs), geocode.LOOKUP_MAX):
        calls = _wait(calls)
        found = geocode.lookup(refs[i:i + geocode.LOOKUP_MAX])
        hits |= {key: found[ref] for ref in refs[i:i + geocode.LOOKUP_MAX] if ref in found
                 for key in by_ref[ref]}

    # Not asked yet first, then the longest ago, so repeated refreshes reach every place.
    unknown = sorted((k for k in places if k not in hits), key=lambda k: _asked(places[k]))
    recent = time.time() - RECENT_S
    out.not_checked = sum(_asked(places[k]) < recent for k in unknown[FIND_MAX:])
    for key in unknown[:FIND_MAX]:
        p = places[key]
        calls = _wait(calls)
        hits[key] = _find(p.name, p.lat, p.lon, areas.get(key[0]))

    now = datetime.now(timezone.utc)
    for key in places:
        if key in hits:
            out.checked.append(key)
            _compare(out, key, places[key], hits[key], now)
    return out


def _compare(out: Refresh, key: Key, p: POI, hit: dict | None, now: datetime) -> None:
    """Sort one place into the refresh. `hit` = its OSM record, None = not found."""
    update = out.updates[key] = {"hours_checked_at": now}
    rule = hit["hours_rule"] if hit else None
    if hit:
        update["osm_ref"] = hit["osm_ref"]
    entry = {"city": key[0], "poi_id": key[1], "name": p.name, "was": p.hours_rule, "now": rule,
             "osm_name": hit["name"] if hit else None}
    if rule is None:
        if p.hours_rule and p.hours_source == "osm":
            out.kept.append(entry)
        elif hit is None:
            out.not_found.append(p.name)
        elif not p.hours_rule:
            out.no_hours.append(p.name)
    elif p.hours_source == "manual":
        if not same_rule(rule, p.hours_rule):
            out.differs.append(entry)
    else:
        update |= {"hours_rule": rule, "hours_source": "osm"}
        if not same_rule(rule, p.hours_rule):
            out.changed.append(entry)


def _find(name: str, lat: float, lon: float, area: str | None) -> dict | None:
    """The place on OSM near these coordinates with the same name. The name has to match,
    or "Union Station" would take the hours of a café inside it. Of several, the nearest is the
    place: a further one is another branch, unless it is on the same spot and has the hours."""
    name = _without_brackets(name) or name      # "Kinkaku-ji (Golden Pavilion)"
    wanted = _words(name, area)
    hits = geocode.search(name, limit=5, near=(lat, lon))
    same = [h for h in hits if h["osm_ref"] and wanted
            and any(_words(n, area) == wanted for n in (h["name"], *h.get("names", ())))]
    if not same:
        return None
    same.sort(key=lambda h: _meters(lat, lon, h))
    nearest = same[0]
    return next((h for h in same if h["hours_rule"]
                 and _meters(nearest["lat"], nearest["lon"], h) <= SAME_SPOT_M), nearest)


def _without_brackets(text: str) -> str:
    return re.sub(r"\s*\(.*?\)", "", text).strip()


def _words(name: str, area: str | None) -> set[str]:
    """What identifies a place by name: "Denver Union Station" in Denver is "Union Station".
    `area` is the city's label, whose brackets say something else: "Boston, USA (MBTA subway)"."""
    def split(text: str) -> set[str]:
        plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
        return set(re.findall(r"\w+", plain.lower()))      # "Café" is "cafe"

    return split(name) - split(_without_brackets(area or "")) - _FILLER


def _meters(lat: float, lon: float, hit: dict) -> float:
    return math.hypot(hit["lat"] - lat,
                      (hit["lon"] - lon) * math.cos(math.radians(lat))) * 111_320


def _asked(p: POI) -> float:
    at = p.hours_checked_at
    if at is None:
        return 0.0
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def _wait(calls: int) -> int:
    if calls:
        time.sleep(PAUSE_S)
    return calls + 1
