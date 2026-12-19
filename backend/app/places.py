"""US census-region + Canada resolution for free-base trips.

Regional Valhalla engines (data/regions.json) each cover a slice of the map; to let a user
base a trip at *any* place we must pick the engine for that place — which is deterministic
from its state/province. STATE_REGION below is aligned to the **Geofabrik tile footprints**
those engines are built from (scripts/build_engine.py), not just census theory: the four US
engines partition the contiguous USA by census region, and Geofabrik's `us-west` PBF
excludes Alaska and Hawaii (they ship as separate extracts), so AK/HI map to None
("unsupported") rather than `west`. Canada is a single whole-country engine, so every
Canadian province *and* territory maps to the one `canada` region (the territories are
inside the country-wide extract, unlike US AK/HI). Anything outside the table — a country we
don't host, or a point with no resolvable state/province — is None too, and the caller
surfaces a clear "outside coverage" error instead of mis-routing.

The region keys here MUST match the keys in data/regions.json.
"""

from . import geocode

# USPS state code -> regional engine key (data/regions.json). AK/HI omitted on purpose
# (not in the us-west extract); they resolve to None and read as "outside coverage".
_NORTHEAST = {"CT", "ME", "MA", "NH", "NJ", "NY", "PA", "RI", "VT"}
_MIDWEST = {"IA", "IL", "IN", "KS", "MI", "MN", "MO", "ND", "NE", "OH", "SD", "WI"}
_SOUTH = {"AL", "AR", "DC", "DE", "FL", "GA", "KY", "LA", "MD", "MS",
          "NC", "OK", "SC", "TN", "TX", "VA", "WV"}
_WEST = {"AZ", "CA", "CO", "ID", "MT", "NM", "NV", "OR", "UT", "WA", "WY"}

# Canada is served by ONE whole-country engine, so every province AND territory maps to the
# single `canada` region. No Canadian ISO 3166-2 code collides with a USPS state code, so
# they share STATE_REGION safely. Territories are inside the country-wide extract (unlike
# US AK/HI), so they resolve rather than coming back None.
_CANADA = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}

STATE_REGION: dict[str, str] = {
    **{s: "northeast" for s in _NORTHEAST},
    **{s: "midwest" for s in _MIDWEST},
    **{s: "south" for s in _SOUTH},
    **{s: "west" for s in _WEST},
    **{s: "canada" for s in _CANADA},
}

# Lower-cased full state/province name -> 2-letter code, so a Nominatim `state`
# ("Colorado", "Ontario") resolves even when the structured ISO code is absent. Includes US
# AK/HI (they map to a code deliberately absent from STATE_REGION, so they still come back
# None); Canadian provinces + territories map to codes that ARE in STATE_REGION (-> canada).
STATE_NAMES: dict[str, str] = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY",
    # Canadian provinces + territories (all resolve to the single `canada` region via their
    # 2-letter code above). Québec appears accented and unaccented — Nominatim may return
    # either in `state` depending on locale.
    "alberta": "AB", "british columbia": "BC", "manitoba": "MB", "new brunswick": "NB",
    "newfoundland and labrador": "NL", "nova scotia": "NS", "northwest territories": "NT",
    "nunavut": "NU", "ontario": "ON", "prince edward island": "PE",
    "quebec": "QC", "québec": "QC", "saskatchewan": "SK", "yukon": "YT",
}


def region_for_state(value: str | None) -> str | None:
    """A 2-letter code ('CO', 'ON'), ISO 3166-2 ('US-CO', 'CA-ON'), or full state/province
    name ('Colorado', 'Ontario') → regional engine key, or None when it isn't a supported
    US state or Canadian province."""
    if not value:
        return None
    code = value.strip().upper()
    if code.startswith(("US-", "CA-")):
        code = code[3:]
    if code in STATE_REGION:
        return STATE_REGION[code]
    return STATE_REGION.get(STATE_NAMES.get(value.strip().lower(), ""))


def region_for_point(lat: float, lon: float) -> str | None:
    """Reverse-geocode a base coordinate to its US state / Canadian province, then its
    regional engine key. None when the point isn't in supported coverage (a country we
    don't host, or US AK/HI)."""
    info = geocode.reverse(lat, lon, detail=True)
    addr = info.get("address") or {}
    return region_for_state(addr.get("ISO3166-2-lvl4")) or region_for_state(addr.get("state"))


def region_for_points(points: list[tuple[float, float]]) -> str | None:
    """The single region covering every point, or None when they fall outside coverage or
    span more than one region — the within-region constraint for route trips (HYL-68). A
    route whose anchors cross regions can't be matrixed by one regional engine yet (e.g. a
    US↔Canada drive: the two sides resolve to different engines)."""
    # Dedupe first: consecutive days share an anchor (yesterday's end == today's start), so
    # `points` repeats coordinates — reverse-geocoding each repeat hits rate-limited Nominatim
    # for nothing. Round to ~1 m; region is state/province-level, so that can't change the answer.
    uniq = {(round(lat, 5), round(lon, 5)) for lat, lon in points}
    regions = {region_for_point(lat, lon) for lat, lon in uniq}
    return regions.pop() if len(regions) == 1 else None
