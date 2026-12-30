"""Core data models.

Design note: a POI is a *persistent, user-owned* entity, not trip-scoped
scratch data. Trips will reference POIs by id (added in step 2), so the
`tags` field below is the seam that grows into the personal POI library
(stash + tag + filter). It is unused by the spike, but present from day one
so the library feature is purely additive later — not a migration.
"""

from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

from .hours import Hours, readable_rule, typed_rule  # noqa: F401  (Hours: re-exported)

OSM_REF = r"^[NWR][0-9]{1,19}$"     # an OSM node, way or relation, such as "W123"


class POI(BaseModel):
    id: str
    name: str
    lat: float
    lon: float
    dwell_min: int = 60
    # Baseline desire to visit (0..1). Used by the solver as the drop-penalty,
    # so low-importance POIs are shed first when a day can't hold everything.
    # A trip may override this per its candidate pool later.
    importance: float = 0.5
    # Opening hours (HYL-344) as one rule in OSM's opening_hours format; None = unknown.
    # Only hours.py reads the syntax.
    hours_rule: Optional[str] = None
    # Who said so: "osm" or "manual" (typed by the user, which always wins). "manual" with no
    # rule means the user cleared OSM's hours.
    hours_source: Optional[str] = None
    hours_checked_at: Optional[datetime] = None     # when typed, or last compared with OSM
    osm_ref: Optional[str] = None                   # such as "W123"
    # User-authored, free-form. Foundation for the library's tag filtering.
    tags: list[str] = Field(default_factory=list)
    notes: Optional[str] = None
    status: Literal["idea", "visited"] = "idea"


class Lock(BaseModel):
    """A user edit the solver must honor — the 'you dispose' half of the app."""
    poi_id: str
    type: Literal["day", "exclude", "include", "pin"]
    day: Optional[int] = None    # 0-based day index, for "day" / "pin"
    time: Optional[str] = None   # "HH:MM" arrival, for "pin" (a reservation)


class DayAnchor(BaseModel):
    """HYL-68: a day's start and end location for a route trip (day i: start → end, POIs
    picked up along the way). A single-base trip has every day's start == end == the base."""
    start_lat: float
    start_lon: float
    start_name: Optional[str] = None
    end_lat: float
    end_lon: float
    end_name: Optional[str] = None


class DayWindow(BaseModel):
    """HYL-69: one day's own active hours (start/end, "HH:MM"). A trip carries one per day;
    a same-hours-every-day trip just repeats the global default. Validated where it enters
    the solve (the API checks count + start < end)."""
    start: str   # "HH:MM"
    end: str     # "HH:MM"


class POICreate(BaseModel):
    """Inbound payload for adding a POI to the library (the id is server-assigned).

    Hours come from the user or from OSM, never from a model. Typed ones win: `open` and
    `close` (both, for the same hours every day) or `hours_rule` with any source but "osm".
    With `hours_source="osm"`, `hours_rule` is what the geocoder returned. No hours = unknown,
    which the solver plans as open.
    """
    name: str
    lat: float
    lon: float
    dwell_min: int = 60
    importance: float = 0.5
    open: Optional[str] = None    # "HH:MM"
    close: Optional[str] = None   # "HH:MM"
    hours_rule: Optional[str] = None
    hours_source: Optional[Literal["osm", "manual"]] = None
    osm_ref: Optional[str] = Field(None, pattern=OSM_REF)
    tags: list[str] = Field(default_factory=list)
    notes: Optional[str] = None

    @model_validator(mode="after")
    def _one_readable_rule(self):
        """Settle the fields above into one rule and its source."""
        from_osm = self.hours_source == "osm"
        given = (self.hours_rule or "").strip()
        rule = readable_rule(given)
        if bool(self.open) != bool(self.close):
            raise ValueError("Fill in both Opens and Closes, or neither.")
        if self.open and self.close:
            if given and not from_osm:
                raise ValueError("Fill in either Opens and Closes or the opening-hours rule, not both.")
            rule, self.hours_source = typed_rule(self.open, self.close), "manual"
        elif given and not from_osm:
            if rule is None:
                raise ValueError(f"Can't read the opening-hours rule {given[:80]!r}. "
                                 "Try one like Tu-Su 10:00-17:00.")
            self.hours_source = "manual"
        elif from_osm and rule is None:     # OSM text that won't parse is no hours at all
            self.hours_source = None
        self.hours_rule = rule
        self.open = self.close = None
        return self

    def to_poi(self, poi_id: str) -> POI:
        return POI(
            id=poi_id, name=self.name, lat=self.lat, lon=self.lon,
            dwell_min=self.dwell_min, importance=self.importance,
            hours_rule=self.hours_rule, hours_source=self.hours_source,
            hours_checked_at=datetime.now(timezone.utc) if self.hours_source else None,
            osm_ref=self.osm_ref, tags=self.tags, notes=self.notes,
        )


class ProposedPOI(BaseModel):
    """One raw idea from the LLM — names + soft metadata only.

    Deliberately carries NO opening hours and treats any coordinates as untrusted:
    location is established downstream by geocoding (see `candidates.ground`), and
    hours come only from OSM/curation. The model is an idea generator, never a
    source of truth — this schema is how that rule is enforced.
    """
    name: str
    area: Optional[str] = None        # city/region hint to disambiguate geocoding
    query: Optional[str] = None       # explicit geocoding query, if the name is ambiguous
    importance: float = 0.5
    dwell_min: Optional[int] = None
    tags: list[str] = Field(default_factory=list)
    rationale: Optional[str] = None   # one-line "why this fits the brief"


class Candidate(BaseModel):
    """A `ProposedPOI` after grounding: geocoded (or flagged) and staged for the
    user to accept. `hours_rule` and `osm_ref` come from the geocoder, never the model."""
    name: str
    lat: Optional[float] = None
    lon: Optional[float] = None
    display_name: Optional[str] = None
    importance: float = 0.5
    dwell_min: int = 60
    tags: list[str] = Field(default_factory=list)
    rationale: Optional[str] = None
    hours_rule: Optional[str] = None
    osm_ref: Optional[str] = None
    status: Literal["resolved", "unresolved"] = "resolved"
    duplicate: bool = False


class SuggestRequest(BaseModel):
    """A natural-language trip brief, plus an optional area hint for geocoding."""
    prompt: str
    area: Optional[str] = None
    count: int = 8
