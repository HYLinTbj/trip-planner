"""FastAPI app: travel-time matrix, itinerary planning, lock-aware re-planning,
and the static web UI.

Scale-up phase 1: POIs/plans live in Postgres (see store.py), scoped by `city`.
Endpoints take a `city` query param (defaulting to DEFAULT_CITY) so the same
process serves every city — the phase 3 picker will pass it explicitly.

Run:  bash scripts/serve.sh   (→ http://localhost:8000)
"""

import os
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import places, store
from .candidates import ground
from .db import get_session
from .engine import (DEFAULT_PROFILE, base_url as engine_base_url,
                     route_geometry as engine_route_geometry, table_durations, to_minutes)
from .geocode import reverse as geocode_reverse, search as geocode_search
from .llm import LLMNotConfigured, propose_candidates
from .matrix import get_matrix_min, inflate_travel
from .models import POI, DayAnchor, DayWindow, Lock, POICreate, SuggestRequest
from .solver import hhmm_to_min, min_to_hhmm, plan_trip

app = FastAPI(title="Trip Planner")

ROOT = Path(__file__).resolve().parents[2]
CACHE_PATH = ROOT / "data" / "matrix_cache.json"
FRONTEND = ROOT / "frontend"

# Active-city base — kept (env, set by serve-city.sh) for the frontend bootstrap
# until the phase-3 city picker reads it from the cities registry instead.
BASE_LAT = float(os.environ.get("BASE_LAT", 34.9858))
BASE_LON = float(os.environ.get("BASE_LON", 135.7588))
BASE_NAME = os.environ.get("BASE_NAME", "Kyoto Station")
CITY_LABEL = os.environ.get("CITY_LABEL", "")
# City the un-parameterized endpoints fall back to (phase-3 UI passes ?city=).
DEFAULT_CITY = os.environ.get("DEFAULT_CITY", "denver")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/config")
def config() -> dict:
    """UI bootstrap: the served city's base, so the sidebar + map default to the
    right place instead of the Kyoto fallback."""
    return {"base": {"lat": BASE_LAT, "lon": BASE_LON, "name": BASE_NAME},
            "city": CITY_LABEL, "default_city": DEFAULT_CITY}


def _city_out(c) -> dict:
    """A city/place as the picker consumes it (base + transit + region/origin flags)."""
    return {
        "slug": c.slug, "label": c.label,
        "base": {"lat": c.base_lat, "lon": c.base_lon, "name": c.base_name},
        "has_transit": c.has_transit, "transit_operator": c.transit_operator,
        "default_depart": c.default_depart,
        "region": c.region, "user_created": c.user_created,
    }


@app.get("/cities")
def cities(db: Session = Depends(get_session)) -> dict:
    """The place registry the picker lists — curated catalog cities plus the user's
    own free-base places (user_created)."""
    return {"cities": [_city_out(c) for c in store.list_cities(db)]}


class PlaceCreate(BaseModel):
    """A geocoded place (from /geocode) to set as a trip base."""
    name: str
    lat: float
    lon: float


@app.post("/cities", status_code=201)
def create_city(body: PlaceCreate, db: Session = Depends(get_session)) -> dict:
    """Set any place as a trip base: resolve its US region from the coordinates, then
    create (or reuse) a lightweight place with its own POI library + trips. 422 when
    the point isn't in supported US coverage (the engines cover the contiguous US)."""
    try:
        region = places.region_for_point(body.lat, body.lon)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Geocoder unreachable: {exc}") from exc
    if region is None:
        raise HTTPException(
            status_code=422,
            detail=("Outside supported coverage — routing covers the contiguous US "
                    "only (Alaska, Hawaii, and non-US places aren't routable yet)."),
        )
    return _city_out(store.add_city(body.name, body.lat, body.lon, region, db))


@app.delete("/cities/{slug}")
def remove_city(slug: str, db: Session = Depends(get_session)) -> dict:
    """Delete a user-created place (its POIs/trips cascade). Catalog cities are
    protected so the seed registry can't be deleted from the UI."""
    c = store.get_city(slug, db)
    if c is None:
        raise HTTPException(status_code=404, detail=f"Unknown place '{slug}'")
    if not c.user_created:
        raise HTTPException(status_code=403, detail=f"'{slug}' is a catalog city — not removable")
    store.delete_city(slug, db)
    return {"ok": True, "deleted": slug}


def _engine_url(city: str, db: Session) -> str:
    """The regional Valhalla engine URL for a city, resolved from its census region."""
    c = store.get_city(city, db)
    return engine_base_url(region=getattr(c, "region", None))


@app.get("/matrix")
def matrix(city: str = DEFAULT_CITY, profile: str | None = None,
           db: Session = Depends(get_session)) -> dict:
    """Travel-time matrix (minutes) between a city's POIs."""
    pois = store.load_pois(city, db)
    ids = list(pois.keys())
    coords = [(pois[i].lat, pois[i].lon) for i in ids]
    try:
        kwargs = {"profile": profile} if profile else {}
        durations = table_durations(coords, base_url=_engine_url(city, db), **kwargs)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not reach the routing engine: {exc}. Start it with "
                "`docker compose up -d` (see README)."
            ),
        ) from exc
    return {
        "ids": ids,
        "names": [pois[i].name for i in ids],
        "durations_min": to_minutes(durations),
    }


_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")   # a real clock value, 00:00–23:59


def _parse_hhmm(value, field: str = "time") -> int:
    """Validate a user-supplied HH:MM clock value and convert it to minutes-from-midnight,
    raising 422 on anything that isn't a real time (e.g. 25:00, 12:70). Every user time goes
    through here — scalar start/end, per-day windows, and pin arrival — so a malformed value
    can never reach `hhmm_to_min` and become a silently wrong/oversized minute (HYL-85)."""
    if not isinstance(value, str) or not _HHMM_RE.match(value):
        raise HTTPException(
            status_code=422,
            detail=f"{field} '{value}' is not a valid HH:MM time (00:00–23:59).")
    return hhmm_to_min(value)


def _day_windows_min(day_windows, start: str, end: str, num_days: int) -> list[tuple[int, int]]:
    """Per-day (start_min, end_min) windows for the solver (HYL-69). An empty `day_windows`
    expands the scalar `start`/`end` default to every day; otherwise there must be exactly
    one entry per day, each a valid HH:MM clock value with start < end (422 on a bad shape).
    Both the scalar fallback and the per-day entries are validated via `_parse_hhmm`, so a
    malformed input like `25:00` is rejected on every path, not just when day_windows is set."""
    if not day_windows:
        return [(_parse_hhmm(start, "start"), _parse_hhmm(end, "end"))] * num_days
    if len(day_windows) != num_days:
        raise HTTPException(
            status_code=422,
            detail=f"day_windows needs exactly {num_days} "
                   f"entr{'y' if num_days == 1 else 'ies'} (one per day); got {len(day_windows)}.")
    out = []
    for w in day_windows:
        ds, de = _parse_hhmm(w.start, "Day window start"), _parse_hhmm(w.end, "Day window end")
        if ds >= de:
            raise HTTPException(
                status_code=422,
                detail=f"Each day window needs start before end (got {w.start}–{w.end}).")
        out.append((ds, de))
    return out


_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _day_keys(start_date: date | None, num_days: int) -> list[str] | None:
    """HYL-97: the weekday key for each trip day, so the solver resolves per-weekday
    opening hours against the actual calendar. None (undated trip) keeps the
    default-hours behavior."""
    if start_date is None:
        return None
    return [_WEEKDAYS[(start_date + timedelta(days=i)).weekday()] for i in range(num_days)]


def _solve(pois, anchors, day_windows, balance, time_limit, profile, base_url, locks, base,
           travel_buffer_pct=0, travel_buffer_min=0, stop_buffer_min=0,
           day_hour_keys=None) -> dict:
    """Core solve + map-shaping over per-day (start, end) anchors and per-day time windows.

    `anchors`: list of ((start_lat, start_lon, start_name), (end_lat, end_lon, end_name)),
    one per day. `day_windows`: per-day (start_min, end_min), aligned with `anchors`. `pois`:
    the candidate pool. `base`: (lat, lon) for a single-base trip, else None. OR-Tools needs
    distinct start/end node indices, so each day's two anchors are separate (possibly
    co-located) nodes 0..2*num_days-1, then the POIs.

    HYL-72 contingency buffers (all reserve real schedule time): `travel_buffer_pct`/
    `travel_buffer_min` pad every leg of the matrix before the solve (so objective, Time
    dimension, and reported travel stay consistent); `stop_buffer_min` adds a per-stop pad
    inside the solver's Time callback without shrinking opening-hours windows.
    """
    # Validate every pin's arrival time before it reaches the solver's bare hhmm_to_min
    # (where "12:70" would silently become 13:10). This is the shared choke for all solve
    # paths — /plan, /replan, /plan-route, trips, reoptimize, and the MCP tools (HYL-85).
    for lk in locks:
        if lk.type == "pin" and lk.time is not None:
            _parse_hhmm(lk.time, "Pinned arrival time")
    by_id = {p.id: p for p in pois}
    anchor_coords = [(a[k][0], a[k][1]) for a in anchors for k in (0, 1)]
    day_anchors = [(2 * i, 2 * i + 1) for i in range(len(anchors))]
    coords = anchor_coords + [(p.lat, p.lon) for p in pois]
    try:
        matrix = get_matrix_min(coords, profile=profile or DEFAULT_PROFILE,
                                cache_path=str(CACHE_PATH), base_url=base_url)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Routing engine unreachable: {exc}") from exc

    # Pad every leg for contingency (kept out of the on-disk cache so it stays buffer-agnostic).
    # The solve runs on the inflated matrix, but the raw one is handed alongside so reporting
    # can split real travel from the reserved buffer (HYL-92).
    inflated = inflate_travel(matrix, travel_buffer_pct, travel_buffer_min)
    res = plan_trip(pois, inflated, day_anchors, day_windows, time_limit, balance=balance,
                    locks=locks, stop_buffer_min=stop_buffer_min, raw_matrix_min=matrix,
                    day_hour_keys=day_hour_keys)

    def stop_out(s: dict) -> dict:
        p = by_id[s["poi_id"]]
        return {
            **s, "lat": p.lat, "lon": p.lon,
            "arrival_hhmm": min_to_hhmm(s["arrival"]),
            "departure_hhmm": min_to_hhmm(s["departure"]),
        }

    out = {
        "feasible": res.get("feasible", True),
        "reason": res.get("reason"),
        "days": [
            {
                "stops": [stop_out(s) for s in d["stops"]],
                "return_hhmm": min_to_hhmm(d["return_min"]),
                "travel_min": d["travel_min"],
                "buffer_min": d["buffer_min"],   # HYL-92: reserved travel padding, kept distinct from travel
                "day_start": min_to_hhmm(day_windows[i][0]),
                "day_end": min_to_hhmm(day_windows[i][1]),
                "start": {"lat": anchors[i][0][0], "lon": anchors[i][0][1], "name": anchors[i][0][2]},
                "end": {"lat": anchors[i][1][0], "lon": anchors[i][1][1], "name": anchors[i][1][2]},
            }
            for i, d in enumerate(res["days"])
        ],
        "dropped": [
            {"poi_id": pid, "name": by_id[pid].name, "lat": by_id[pid].lat,
             "lon": by_id[pid].lon, "importance": by_id[pid].importance}
            for pid in (res["dropped"] + res["auto_dropped"])
        ],
        "total_travel_min": res["total_travel_min"],
        "total_buffer_min": res["total_buffer_min"],   # HYL-92: total reserved travel padding
        "profile": profile or DEFAULT_PROFILE,   # the solved costing, so /route-geometry matches it
    }
    if base is not None:                      # base trips still expose a single "base"
        out["base"] = {"lat": base[0], "lon": base[1]}
    return out


def _run(city, db, days, start, end, base_lat, base_lon, balance, time_limit, profile, locks,
         day_windows=None, buffers=(0, 0, 0), day_hour_keys=None) -> dict:
    """Base-mode solve: one hotel — every day starts and ends at the base. `day_windows`
    (per-day (start_min, end_min)) defaults to the scalar start/end repeated for every day.
    `buffers` is the HYL-72 (travel_pct, travel_min, stop_min) contingency triple;
    `day_hour_keys` the HYL-97 per-day weekday keys (None = undated)."""
    pois = list(store.load_pois(city, db).values())
    anchors = [((base_lat, base_lon, None), (base_lat, base_lon, None)) for _ in range(days)]
    win = day_windows or _day_windows_min([], start, end, days)   # validates scalar start/end
    return _solve(pois, anchors, win, balance, time_limit,
                  profile, _engine_url(city, db), locks, base=(base_lat, base_lon),
                  travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1],
                  stop_buffer_min=buffers[2], day_hour_keys=day_hour_keys)


def _run_route(pois, anchors, start, end, balance, time_limit, profile, locks,
               day_windows=None, buffers=(0, 0, 0), day_hour_keys=None) -> dict:
    """Route-mode solve (HYL-68): per-day (start, end) anchors over a candidate `pois` pool,
    with per-day time windows (HYL-69; defaults to the scalar start/end for every day) and
    HYL-72 `buffers` = (travel_pct, travel_min, stop_min) contingency padding.
    Rejects a trip whose anchors/POIs cross regions — one regional engine can't route it yet."""
    # Region comes from the anchors (where the trip goes). We deliberately don't reverse-
    # geocode every POI too (it'd be many Nominatim calls) — a POI outside the region simply
    # routes as unreachable against the regional engine and gets dropped.
    anchor_pts = [(a[k][0], a[k][1]) for a in anchors for k in (0, 1)]
    region = places.region_for_points(anchor_pts)
    if region is None:
        raise HTTPException(
            status_code=422,
            detail=("Route must lie within one supported US region — its anchors span "
                    "regions or fall outside coverage (cross-region routing isn't supported yet)."),
        )
    win = day_windows or _day_windows_min([], start, end, len(anchors))   # validates scalar start/end
    return _solve(pois, anchors, win, balance, time_limit,
                  profile, engine_base_url(region=region), locks, base=None,
                  travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1],
                  stop_buffer_min=buffers[2], day_hour_keys=day_hour_keys)


@app.get("/plan")
def plan(
    city: str = DEFAULT_CITY,
    days: int = 2, start: str = "09:00", end: str = "19:00",
    base_lat: float = BASE_LAT, base_lon: float = BASE_LON,
    balance: int = 5, time_limit: int = 3, profile: str | None = None,
    db: Session = Depends(get_session),
) -> dict:
    """A fresh itinerary, no locks."""
    return _run(city, db, days, start, end, base_lat, base_lon, balance, time_limit, profile, [])


class ReplanRequest(BaseModel):
    city: str = DEFAULT_CITY
    days: int = 2
    start: str = "09:00"
    end: str = "19:00"
    base_lat: float = BASE_LAT
    base_lon: float = BASE_LON
    balance: int = 5
    time_limit: int = 3
    profile: str | None = None
    locks: list[Lock] = []
    day_windows: list[DayWindow] = []   # HYL-69: per-day overrides; empty = uniform start/end
    # HYL-72 contingency buffers (all default to no-op): pad every leg by a % and/or a flat
    # floor, and reserve a flat per-stop cushion. All reserve real time.
    travel_buffer_pct: int = Field(0, ge=0, le=300)
    travel_buffer_min: int = Field(0, ge=0)
    stop_buffer_min: int = Field(0, ge=0)


@app.post("/replan")
def replan(req: ReplanRequest, db: Session = Depends(get_session)) -> dict:
    """Re-optimize honoring the user's locks — the 'you dispose' step."""
    win = _day_windows_min(req.day_windows, req.start, req.end, req.days)
    buffers = (req.travel_buffer_pct, req.travel_buffer_min, req.stop_buffer_min)
    return _run(req.city, db, req.days, req.start, req.end, req.base_lat, req.base_lon,
                req.balance, req.time_limit, req.profile, req.locks, win, buffers)


class POIRef(BaseModel):
    """A library POI by its (city, id) — a route trip's pool can draw from several places."""
    city: str
    id: str


class RoutePlanRequest(BaseModel):
    """Ad-hoc route solve (HYL-68): per-day start/end anchors + a candidate POI pool. No
    save (see POST /trips to persist). The region is derived from the anchors/POIs; a route
    that crosses regions is rejected (the within-region constraint)."""
    day_anchors: list[DayAnchor]
    poi_refs: list[POIRef] = []
    start: str = "09:00"
    end: str = "19:00"
    balance: int = 5
    time_limit: int = 3
    profile: str | None = None
    locks: list[Lock] = []
    day_windows: list[DayWindow] = []   # HYL-69: per-day overrides; empty = uniform start/end
    # HYL-72 contingency buffers (all default to no-op); see ReplanRequest.
    travel_buffer_pct: int = Field(0, ge=0, le=300)
    travel_buffer_min: int = Field(0, ge=0)
    stop_buffer_min: int = Field(0, ge=0)


@app.post("/plan-route")
def plan_route(req: RoutePlanRequest, db: Session = Depends(get_session)) -> dict:
    """Plan a multi-leg trip over per-day (start, end) anchors, choosing the best POIs for
    each leg. Returns per-day legs (start → stops → end). 422 if it crosses regions."""
    if not req.day_anchors:
        raise HTTPException(status_code=422, detail="A route needs at least one day's anchors.")
    pois = store.load_pois_by_refs([(r.city, r.id) for r in req.poi_refs], db)
    anchors = [((a.start_lat, a.start_lon, a.start_name), (a.end_lat, a.end_lon, a.end_name))
               for a in req.day_anchors]
    win = _day_windows_min(req.day_windows, req.start, req.end, len(req.day_anchors))
    buffers = (req.travel_buffer_pct, req.travel_buffer_min, req.stop_buffer_min)
    return _run_route(pois, anchors, req.start, req.end, req.balance, req.time_limit,
                      req.profile, req.locks, win, buffers)


class RouteGeometryRequest(BaseModel):
    """HYL-70: fetch decoded road geometry for an already-solved plan so the map can draw the
    real route instead of straight lines. `days` is the per-day ordered point list
    [start/base, …stops, end/base] as (lat, lon). The engine is resolved exactly as the matching
    solve did, so the geometry matches the solved costing. Derived/ephemeral — never persisted."""
    city: str = DEFAULT_CITY
    profile: str | None = None
    mode: str = "base"                       # "route" resolves the region from the day anchors
    days: list[list[tuple[float, float]]] = []


@app.post("/route-geometry")
def route_geometry(req: RouteGeometryRequest, db: Session = Depends(get_session)) -> dict:
    """Decoded (lat, lon) road path per day for the submitted ordered points — no solve, no
    persistence (a pure derived view, fetched only when the user toggles 'show actual routes').
    A day the engine can't route comes back null and the frontend keeps a straight line for it."""
    if req.mode == "route":
        anchors = [day[k] for day in req.days if len(day) >= 2 for k in (0, -1)]
        region = places.region_for_points(anchors)
        if region is None:
            raise HTTPException(
                status_code=422,
                detail="Route must lie within one supported US region "
                       "(cross-region routing isn't supported yet).")
        url = engine_base_url(region=region)
    else:
        url = _engine_url(req.city, db)
    return {"days": [engine_route_geometry(day, req.profile, url) if len(day) >= 2 else None
                     for day in req.days]}


# --- POI library: list / create / delete (the write path behind "add a POI") --

@app.get("/pois")
def list_pois(city: str = DEFAULT_CITY, db: Session = Depends(get_session)) -> dict:
    """Every POI in the city's library, planned or not — the map's 'known places'."""
    pois = store.load_pois(city, db)
    return {"pois": [p.model_dump(mode="json") for p in pois.values()]}


@app.post("/pois", status_code=201)
def create_poi(body: POICreate, city: str = DEFAULT_CITY,
               db: Session = Depends(get_session)) -> dict:
    """Add a POI. It becomes a solver candidate on the next solve (governed by
    its importance); we deliberately don't auto-replan here."""
    return store.add_poi(city, body, db).model_dump(mode="json")


@app.delete("/pois/{poi_id}")
def remove_poi(poi_id: str, city: str = DEFAULT_CITY,
               db: Session = Depends(get_session)) -> dict:
    if not store.delete_poi(city, poi_id, db):
        raise HTTPException(status_code=404, detail=f"No POI with id {poi_id!r} in {city!r}")
    return {"ok": True, "deleted": poi_id}


# --- Geocoding: Nominatim proxy for search-to-add and click-to-add ------------

@app.get("/geocode")
def geocode(q: str, limit: int = 5) -> dict:
    """Forward geocode for the search box."""
    q = q.strip()
    if not q:
        return {"results": []}
    try:
        return {"results": geocode_search(q, limit=limit)}
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Geocoder unreachable: {exc}") from exc


@app.get("/reverse")
def reverse(lat: float, lon: float) -> dict:
    """Reverse geocode a clicked point to prefill the add form's name."""
    try:
        return geocode_reverse(lat, lon)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Geocoder unreachable: {exc}") from exc


# --- Step 5: LLM candidate generation (propose names → geocode → stage) --------

@app.post("/suggest")
def suggest(req: SuggestRequest, city: str = DEFAULT_CITY,
            db: Session = Depends(get_session)) -> dict:
    """A trip brief → grounded candidate POIs. The model proposes names only; we
    geocode them (hours are never taken from the model). Returns staged candidates
    for the user to accept — nothing is added to the library or solved here."""
    existing = store.load_pois(city, db)
    try:
        proposed = propose_candidates(
            req.prompt, area=req.area, count=req.count,
            existing_names=[p.name for p in existing.values()],
        )
    except LLMNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"LLM request failed: {exc}") from exc
    candidates = ground(proposed, req.area, existing)
    return {"candidates": [c.model_dump(mode="json") for c in candidates]}


@app.post("/pois/batch", status_code=201)
def create_pois(bodies: list[POICreate], city: str = DEFAULT_CITY,
                db: Session = Depends(get_session)) -> dict:
    """Accept a batch of candidates into the library (reuses the add_poi write-path)."""
    created = [store.add_poi(city, b, db) for b in bodies]
    return {"created": [p.model_dump(mode="json") for p in created]}


# --- Trips (save / review / re-plan complete itineraries) ---------------------

class TripCreate(BaseModel):
    city: str = DEFAULT_CITY
    title: str
    status: str = "draft"              # draft | upcoming | completed (convention)
    notes: str | None = None
    start_date: date | None = None     # calendar anchor; day i = start_date + i
    days: int = 2
    start: str = "09:00"
    end: str = "19:00"
    base_lat: float | None = None      # default: the city's base
    base_lon: float | None = None
    balance: int = 5
    profile: str = "foot"
    time_limit: int = 3                # saved trips deserve a better solve than the UI's 1s
    locks: list[Lock] = []
    result: dict | None = None         # omit -> the server solves (authoritative)
    mode: str = "base"                 # "base" | "route" (HYL-68)
    day_anchors: list[DayAnchor] = []  # route mode: per-day (start, end) anchors
    poi_refs: list[POIRef] = []        # route mode: the (city, id) candidate pool
    day_windows: list[DayWindow] = []  # HYL-69: per-day overrides; empty = uniform start/end
    # HYL-72 contingency buffers (all default to no-op); persisted so re-optimize honors them.
    travel_buffer_pct: int = Field(0, ge=0, le=300)
    travel_buffer_min: int = Field(0, ge=0)
    stop_buffer_min: int = Field(0, ge=0)


class TripPatch(BaseModel):
    title: str | None = None
    status: str | None = None
    notes: str | None = None
    start_date: date | None = None


def _trip_summary(t, stop_count: int) -> dict:
    return {
        "id": t.id, "city": t.city_slug, "title": t.title, "status": t.status,
        "start_date": t.start_date.isoformat() if t.start_date else None,
        "num_days": t.num_days, "profile": t.profile, "mode": t.mode, "stops": stop_count,
        "total_travel_min": t.total_travel_min, "feasible": t.feasible,
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }


def _trip_out(t, stops) -> dict:
    """The complete trip: metadata + per-day dated, ordered stops, with dropped/locks
    read from the raw result snapshot."""
    result = t.result or {}
    res_days = result.get("days", [])
    windows = t.day_windows or []        # HYL-69: per-day [start_min, end_min]
    days = []
    for di in range(t.num_days):
        day_stops = [s for s in stops if s.day_index == di]   # already itinerary-ordered
        rd = res_days[di] if di < len(res_days) else {}
        dw = windows[di] if di < len(windows) else None
        days.append({
            "day_index": di,
            "date": (t.start_date + timedelta(days=di)).isoformat() if t.start_date else None,
            "stops": [{
                "poi_id": s.poi_id, "name": s.name, "lat": s.lat, "lon": s.lon,
                "dwell": s.dwell_min, "travel_in": s.travel_in_min,
                "arrival": s.arrival_min, "departure": s.departure_min,
                "arrival_hhmm": min_to_hhmm(s.arrival_min),
                "departure_hhmm": min_to_hhmm(s.departure_min),
                "status": s.status,   # HYL-93 day-of progress: planned | done | skipped
            } for s in day_stops],
            "travel_min": rd.get("travel_min"),
            "buffer_min": rd.get("buffer_min"),   # HYL-92: reserved travel padding (from the result snapshot)
            "return_hhmm": rd.get("return_hhmm"),
            "day_start": min_to_hhmm(dw[0]) if dw else None,   # HYL-69: this day's own window
            "day_end": min_to_hhmm(dw[1]) if dw else None,
            "start": rd.get("start"),    # route trips: per-day anchors (None for base trips)
            "end": rd.get("end"),
        })
    out = {
        **_trip_summary(t, sum(len(d["stops"]) for d in days)),
        # HYL-93: day-of progress at a glance (done counts; "stops" above is the total).
        "stops_done": sum(1 for d in days for s in d["stops"] if s["status"] == "done"),
        "notes": t.notes,
        "balance": t.balance,
        "travel_buffer_pct": t.travel_buffer_pct,   # HYL-72 contingency buffers
        "travel_buffer_min": t.travel_buffer_min,
        "stop_buffer_min": t.stop_buffer_min,
        "total_buffer_min": result.get("total_buffer_min"),   # HYL-92: total reserved travel padding
        "days": days,
        "dropped": result.get("dropped", []),
        "locks": t.locks or [],
    }
    if t.mode != "route":                # base trips expose a single base; route trips don't
        out["base"] = {"lat": t.base_lat, "lon": t.base_lon}
    return out


def _route_solve_and_meta(req: "TripCreate", db: Session):
    """Shared route-mode prep for create/update (HYL-68): load the (city, id) candidate pool,
    build per-day anchors, solve unless a result is supplied, and assemble the column meta.
    Returns (meta, result, anchor_dicts, poi_refs)."""
    if not req.day_anchors:
        raise HTTPException(status_code=422, detail="A route trip needs per-day anchors.")
    pois = store.load_pois_by_refs([(r.city, r.id) for r in req.poi_refs], db)
    anchors = [((a.start_lat, a.start_lon, a.start_name), (a.end_lat, a.end_lon, a.end_name))
               for a in req.day_anchors]
    win = _day_windows_min(req.day_windows, req.start, req.end, len(req.day_anchors))
    buffers = (req.travel_buffer_pct, req.travel_buffer_min, req.stop_buffer_min)
    result = req.result
    # Solve now (this is where the within-region guard runs); a client-supplied result is
    # trusted as-is — same as base mode — since it came from a prior region-checked solve.
    if result is None:   # the server's plan is the source of truth
        result = _run_route(pois, anchors, req.start, req.end, req.balance, req.time_limit,
                            req.profile, req.locks, win, buffers,
                            _day_keys(req.start_date, len(req.day_anchors)))
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — nothing saved: {result.get('reason')}")
    meta = dict(title=req.title, status=req.status, notes=req.notes, start_date=req.start_date,
                num_days=len(req.day_anchors), day_windows=[list(w) for w in win],
                profile=req.profile, balance=req.balance, mode="route", base_lat=None, base_lon=None,
                travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1], stop_buffer_min=buffers[2])
    return meta, result, [a.model_dump() for a in req.day_anchors], [(r.city, r.id) for r in req.poi_refs]


@app.post("/trips", status_code=201)
def create_trip(req: TripCreate, db: Session = Depends(get_session)) -> dict:
    if req.mode == "route":
        meta, result, anchors, poi_refs = _route_solve_and_meta(req, db)
        trip = store.save_trip(req.city, meta, [lk.model_dump() for lk in req.locks], result, db,
                               anchors=anchors, poi_refs=poi_refs)
        return _trip_out(trip, store.trip_stops(trip.id, db))
    base_lat, base_lon = req.base_lat, req.base_lon
    if base_lat is None or base_lon is None:
        c = store.get_city(req.city, db)
        if c is None:
            raise HTTPException(status_code=404, detail=f"Unknown city '{req.city}'")
        base_lat = c.base_lat if base_lat is None else base_lat
        base_lon = c.base_lon if base_lon is None else base_lon
    win = _day_windows_min(req.day_windows, req.start, req.end, req.days)
    buffers = (req.travel_buffer_pct, req.travel_buffer_min, req.stop_buffer_min)
    result = req.result
    if result is None:   # solve now — the server's plan is the source of truth
        result = _run(req.city, db, req.days, req.start, req.end, base_lat, base_lon,
                      req.balance, req.time_limit, req.profile, req.locks, win, buffers,
                      _day_keys(req.start_date, req.days))
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — nothing saved: {result.get('reason')}")
    meta = dict(title=req.title, status=req.status, notes=req.notes, start_date=req.start_date,
                num_days=req.days, day_windows=[list(w) for w in win],
                profile=req.profile, balance=req.balance,
                mode="base", base_lat=base_lat, base_lon=base_lon,
                travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1], stop_buffer_min=buffers[2])
    trip = store.save_trip(req.city, meta, [lk.model_dump() for lk in req.locks], result, db)
    return _trip_out(trip, store.trip_stops(trip.id, db))


@app.get("/trips")
def list_trips(city: str = DEFAULT_CITY, status: str | None = None,
               db: Session = Depends(get_session)) -> dict:
    trips = store.list_trips(city, db, status)
    counts = store.trip_stop_counts(db, [t.id for t in trips])
    return {"trips": [_trip_summary(t, counts.get(t.id, 0)) for t in trips]}


@app.get("/trips/{trip_id}")
def get_trip(trip_id: int, db: Session = Depends(get_session)) -> dict:
    t = store.get_trip(trip_id, db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    return _trip_out(t, store.trip_stops(trip_id, db))


@app.patch("/trips/{trip_id}")
def patch_trip(trip_id: int, req: TripPatch, db: Session = Depends(get_session)) -> dict:
    t = store.update_trip_meta(trip_id, req.model_dump(exclude_unset=True), db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    return _trip_out(t, store.trip_stops(trip_id, db))


class StopStatusPatch(BaseModel):
    """HYL-93: one visit's day-of progress. `planned` un-marks (the default state)."""
    status: Literal["planned", "done", "skipped"]


@app.patch("/trips/{trip_id}/stops/{day_index}/{seq}")
def patch_stop(trip_id: int, day_index: int, seq: int, req: StopStatusPatch,
               db: Session = Depends(get_session)) -> dict:
    """Mark a stop done / skipped (or back to planned) while the trip is underway.
    Returns the full trip so the client re-renders from one authoritative payload."""
    t = store.get_trip(trip_id, db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    if store.set_stop_status(trip_id, day_index, seq, req.status, db) is None:
        raise HTTPException(status_code=404,
                            detail=f"Trip {trip_id} has no stop day {day_index} seq {seq}")
    return _trip_out(t, store.trip_stops(trip_id, db))


@app.put("/trips/{trip_id}")
def update_trip(trip_id: int, req: TripCreate, db: Session = Depends(get_session)) -> dict:
    """Replace a saved trip's itinerary from the current session (params + locks +
    optional result). Like POST but in place — used by the UI's 'Save' on a loaded trip."""
    t = store.get_trip(trip_id, db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    if req.mode == "route":
        meta, result, anchors, poi_refs = _route_solve_and_meta(req, db)
        store.update_trip(t, meta, [lk.model_dump() for lk in req.locks], result, db,
                          anchors=anchors, poi_refs=poi_refs)
        return _trip_out(t, store.trip_stops(trip_id, db))
    base_lat = t.base_lat if req.base_lat is None else req.base_lat
    base_lon = t.base_lon if req.base_lon is None else req.base_lon
    win = _day_windows_min(req.day_windows, req.start, req.end, req.days)
    buffers = (req.travel_buffer_pct, req.travel_buffer_min, req.stop_buffer_min)
    result = req.result
    if result is None:
        result = _run(t.city_slug, db, req.days, req.start, req.end, base_lat, base_lon,
                      req.balance, req.time_limit, req.profile, req.locks, win, buffers,
                      _day_keys(req.start_date, req.days))
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — trip unchanged: {result.get('reason')}")
    meta = dict(title=req.title, status=req.status, notes=req.notes, start_date=req.start_date,
                num_days=req.days, day_windows=[list(w) for w in win],
                profile=req.profile, balance=req.balance,
                mode="base", base_lat=base_lat, base_lon=base_lon,
                travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1], stop_buffer_min=buffers[2])
    # Pass empty anchors/pool so a trip switched route -> base drops its stale route rows.
    store.update_trip(t, meta, [lk.model_dump() for lk in req.locks], result, db,
                      anchors=[], poi_refs=[])
    return _trip_out(t, store.trip_stops(trip_id, db))


@app.post("/trips/{trip_id}/reoptimize")
def reoptimize_trip(trip_id: int, time_limit: int = 3,
                    db: Session = Depends(get_session)) -> dict:
    """Re-solve from the trip's stored parameters + locks and replace its itinerary
    (e.g. after the POI library or routing data changed)."""
    t = store.get_trip(trip_id, db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    locks = [Lock(**lk) for lk in (t.locks or [])]
    win = [tuple(w) for w in (t.day_windows or [])]   # HYL-69: the stored per-day windows
    s_hhmm = min_to_hhmm(win[0][0]) if win else "09:00"   # fallback start/end (unused when win set)
    e_hhmm = min_to_hhmm(win[0][1]) if win else "19:00"
    buffers = (t.travel_buffer_pct, t.travel_buffer_min, t.stop_buffer_min)   # HYL-72
    keys = _day_keys(t.start_date, t.num_days)   # HYL-97: honor real weekdays when dated
    if t.mode == "route":
        rows = store.load_day_anchors(t.id, db)
        anchors = [((r.start_lat, r.start_lon, r.start_name), (r.end_lat, r.end_lon, r.end_name))
                   for r in rows]
        result = _run_route(store.load_trip_pool(t.id, db), anchors, s_hhmm, e_hhmm,
                            t.balance, time_limit, t.profile, locks, win, buffers, keys)
    else:
        result = _run(t.city_slug, db, t.num_days, s_hhmm, e_hhmm, t.base_lat, t.base_lon,
                      t.balance, time_limit, t.profile, locks, win, buffers, keys)
    if not result.get("feasible", True):
        raise HTTPException(status_code=422,
                            detail=f"Re-solve infeasible — trip unchanged: {result.get('reason')}")
    store.replace_trip_result(t, result, db)
    return _trip_out(t, store.trip_stops(trip_id, db))


# --- HYL-98: ICS export — the itinerary in the traveler's calendar -----------

def _ics_escape(s: str) -> str:
    """RFC 5545 TEXT escaping (backslash first, then structure characters)."""
    return (s.replace("\\", "\\\\").replace(";", "\\;")
             .replace(",", "\\,").replace("\n", "\\n"))


def _ics_fold(line: str) -> list[str]:
    """RFC 5545 §3.1 line folding: content lines ≤ 75 OCTETS, continuations indented
    with one space. Splits on UTF-8 byte length without breaking a multibyte char."""
    out, cur, budget = [], "", 75
    for ch in line:
        if len(cur.encode()) + len(ch.encode()) > budget:
            out.append(cur)
            cur, budget = " " + ch, 74      # continuation: the leading space costs one octet
        else:
            cur += ch
    out.append(cur)
    return out


@app.get("/trips/{trip_id}/ics")
def trip_ics(trip_id: int, db: Session = Depends(get_session)) -> Response:
    """A saved trip as an iCalendar file — one VEVENT per stop (skipped stops omitted).
    Times are written as FLOATING local times (no TZID/UTC), matching the app-wide
    naive local-time convention: 09:00 means 09:00 wherever the trip happens. UIDs are
    poi_id-based so a re-imported export UPDATES events across replans/reoptimizes
    (which reshuffle seq) instead of duplicating them; DTSTAMP tracks the trip's
    updated_at so clients can tell which export is newer."""
    t = store.get_trip(trip_id, db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    if t.start_date is None:
        raise HTTPException(
            status_code=422,
            detail="Trip has no start date — set one (PATCH start_date) to export a calendar.")
    stamp = (t.updated_at.strftime("%Y%m%dT%H%M%SZ") if t.updated_at
             else f"{t.start_date.strftime('%Y%m%d')}T000000Z")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0",
             "PRODID:-//trip-planner//EN", "CALSCALE:GREGORIAN"]
    for s in store.trip_stops(trip_id, db):
        if s.status == "skipped":
            continue
        day = (t.start_date + timedelta(days=s.day_index)).strftime("%Y%m%d")
        # poi_id is unique within a trip (city-qualified in route mode); the day/seq
        # form is only the fallback for snapshot-only stops whose library POI is gone.
        ref = s.poi_id.replace(":", "-") if s.poi_id else f"d{s.day_index}-s{s.seq}"
        lines += [
            "BEGIN:VEVENT",
            f"UID:trip-{t.id}-{ref}@trip-planner",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{day}T{s.arrival_min // 60:02d}{s.arrival_min % 60:02d}00",
            f"DTEND:{day}T{s.departure_min // 60:02d}{s.departure_min % 60:02d}00",
            f"SUMMARY:{_ics_escape(s.name)}",
            f"GEO:{s.lat};{s.lon}",
            f"LOCATION:{_ics_escape(s.name)}",   # the place name; coordinates live in GEO
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    folded = [f for line in lines for f in _ics_fold(line)]
    return Response(
        content="\r\n".join(folded) + "\r\n", media_type="text/calendar",
        headers={"Content-Disposition": f'attachment; filename="trip-{t.id}.ics"'})


# --- HYL-94: mid-day replan — the "running late" button ----------------------

class ReplanDayRequest(BaseModel):
    """Replan the REST of one day from the traveler's current time (+ position).
    `now` is "HH:MM" in the traveler's device-local clock (the same naive local-time
    convention every stored minute uses); `lat`/`lon` are optional — omit both to fall
    back to the last done stop, then the day's start anchor."""
    day_index: int
    now: str
    lat: float | None = None
    lon: float | None = None
    time_limit: int = 3


def _tail_locks(trip_locks: list, remaining_ids: set[str], day_index: int,
                now_min: int) -> list[Lock]:
    """Project a trip's stored locks onto a 1-day tail solve (HYL-94). Only locks for
    still-remaining stops matter: a day lock on this day becomes `include` (day identity
    is implicit in a 1-day solve), a pin keeps its time on day 0 — unless it already
    passed, which is the user's call to resolve (422) — and locks for done/skipped stops
    or other days are irrelevant. Pure, so it's unit-testable without a solve.

    Assumes rows and locks agree (the solver keeps them consistent): a pin/day lock
    naming ANOTHER day whose POI somehow sits among this day's remaining rows — only
    possible via stale hand-edited locks — is silently dropped rather than enforced."""
    out = []
    for raw in trip_locks or []:
        lk = Lock(**raw) if isinstance(raw, dict) else raw
        if lk.poi_id not in remaining_ids:
            continue
        if lk.type == "pin" and lk.time and (lk.day is None or lk.day == day_index):
            if _parse_hhmm(lk.time, "Pinned arrival time") < now_min:
                raise HTTPException(
                    status_code=422,
                    detail=(f"Pinned stop {lk.poi_id!r} at {lk.time} has already passed — "
                            "unpin it, or mark it done/skipped and replan again."))
            out.append(Lock(poi_id=lk.poi_id, type="pin", day=0, time=lk.time))
        elif lk.type == "day" and lk.day == day_index:
            out.append(Lock(poi_id=lk.poi_id, type="include"))
        elif lk.type == "include":
            out.append(Lock(poi_id=lk.poi_id, type="include"))
    return out


def _stops_to_pois(rows, t, db) -> list[POI]:
    """Rebuild solver candidates for a day's remaining stops. Library POIs are re-read
    so real hours/importance keep governing the tail solve (route mode resolves the
    city-qualified "city:id" refs); a stop whose library POI was deleted falls back to
    its snapshot — open all day, default importance — rather than vanishing. Hours are
    never invented: they come from the library or stay None."""
    if t.mode == "route":
        refs = [tuple(s.poi_id.split(":", 1)) for s in rows if s.poi_id and ":" in s.poi_id]
        lib = {p.id: p for p in store.load_pois_by_refs(refs, db)}
    else:
        lib = store.load_pois(t.city_slug, db)
    out = []
    for s in rows:
        p = lib.get(s.poi_id) if s.poi_id else None
        if p is None:
            p = POI(id=s.poi_id or f"stop-{s.day_index}-{s.seq}", name=s.name,
                    lat=s.lat, lon=s.lon, dwell_min=s.dwell_min)
        out.append(p)
    return out


@app.post("/trips/{trip_id}/replan-day")
def replan_day(trip_id: int, req: ReplanDayRequest,
               db: Session = Depends(get_session)) -> dict:
    """Replan the rest of ONE day from the traveler's current time and position: done
    stops stay as fixed history, skipped stops are excluded (persisted as exclude locks),
    and only the remaining stops are re-solved — start anchor = where you are, window =
    now → this day's end. Day-of counterpart to /reoptimize (which is a planning op: a
    later full re-solve rebuilds every day from the stored params and will discard this
    reflow, though done/skipped statuses survive it). On any 422 the trip is unchanged.

    Note the skip asymmetry: before a replan a skipped stop keeps its row (and badge);
    the replan deletes the row and the skip lives on ONLY as its exclude lock — that's
    deliberate ("skipped" means "not on this trip anymore"), and the lock is what the
    UI's Removed panel lists, with restore as the undo."""
    t = store.get_trip(trip_id, db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    if not 0 <= req.day_index < t.num_days:
        raise HTTPException(status_code=422,
                            detail=f"day_index must be 0..{t.num_days - 1}")
    if (req.lat is None) != (req.lon is None):
        raise HTTPException(status_code=422, detail="Pass both lat and lon, or neither.")
    now_min = _parse_hhmm(req.now, "now")
    windows = t.day_windows or []
    if req.day_index >= len(windows):
        raise HTTPException(status_code=422, detail="Trip has no stored day windows.")
    day_end = windows[req.day_index][1]
    if now_min >= day_end:
        raise HTTPException(
            status_code=422,
            detail=f"Day {req.day_index + 1} is over ({min_to_hhmm(day_end)}) — nothing to replan.")

    rows = [s for s in store.trip_stops(trip_id, db) if s.day_index == req.day_index]
    done = [s for s in rows if s.status == "done"]
    skipped_ids = [s.poi_id for s in rows if s.status == "skipped" and s.poi_id]
    remaining = [s for s in rows if s.status == "planned"]

    # Where the tail starts (client position → last done stop → the day's start anchor)
    # and where the day must still end (the base, or the route day's own end anchor).
    if t.mode == "route":
        anchor_rows = store.load_day_anchors(t.id, db)
        if req.day_index >= len(anchor_rows):
            raise HTTPException(status_code=422, detail="Route trip is missing day anchors.")
        a = anchor_rows[req.day_index]
        day_start = (a.start_lat, a.start_lon, a.start_name)
        day_end_anchor = (a.end_lat, a.end_lon, a.end_name)
    else:
        day_start = (t.base_lat, t.base_lon, None)
        day_end_anchor = (t.base_lat, t.base_lon, None)
    if req.lat is not None:
        cur, source = (req.lat, req.lon, "You are here"), "client"
    elif done:
        last = done[-1]
        cur, source = (last.lat, last.lon, last.name), "last_done"
    else:
        cur, source = day_start, "day_start"

    if t.mode == "route":
        region = places.region_for_points(
            [(cur[0], cur[1]), (day_end_anchor[0], day_end_anchor[1])])
        if region is None:
            raise HTTPException(
                status_code=422,
                detail="Current position and the day's end anchor span regions or fall "
                       "outside coverage — can't route the tail.")
        url = engine_base_url(region=region)
    else:
        url = _engine_url(t.city_slug, db)

    pois = _stops_to_pois(remaining, t, db)
    locks = _tail_locks(t.locks or [], {p.id for p in pois}, req.day_index, now_min)
    keys = _day_keys(t.start_date, t.num_days)   # HYL-97: this day's real weekday
    # Each positional replan writes a fresh (never-reused) entry into the file matrix
    # cache — harmless at these sizes, but give one-shot GPS solves a no-cache path when
    # the DB-backed matrix_cache task (CLAUDE.md "known inconsistencies") is picked up.
    result = _solve(pois, [(cur, day_end_anchor)], [(now_min, day_end)], balance=0,
                    time_limit=req.time_limit, profile=t.profile, base_url=url,
                    locks=locks, base=None,
                    travel_buffer_pct=t.travel_buffer_pct,
                    travel_buffer_min=t.travel_buffer_min,
                    stop_buffer_min=t.stop_buffer_min,
                    day_hour_keys=[keys[req.day_index]] if keys else None)
    if not result.get("feasible", True):
        raise HTTPException(status_code=422,
                            detail=f"Replan infeasible — trip unchanged: {result.get('reason')}")
    solved_day = result["days"][0]

    # Merge: this day = done history (original planned times kept) + the fresh tail.
    old_result = dict(t.result or {})
    old_days = [dict(d) for d in old_result.get("days", [])]
    while len(old_days) <= req.day_index:
        old_days.append({})
    old_day = old_days[req.day_index]
    old_by_id = {s.get("poi_id"): s for s in old_day.get("stops", [])}
    done_dicts = []
    for s in done:
        d = old_by_id.get(s.poi_id) or {
            "poi_id": s.poi_id, "name": s.name, "lat": s.lat, "lon": s.lon,
            "arrival": s.arrival_min, "departure": s.departure_min, "dwell": s.dwell_min,
            "travel_in": s.travel_in_min, "buffer_in": 0,
            "arrival_hhmm": min_to_hhmm(s.arrival_min),
            "departure_hhmm": min_to_hhmm(s.departure_min),
        }
        done_dicts.append(dict(d))
    merged_day = {
        **old_day,
        "stops": done_dicts + solved_day["stops"],
        "travel_min": (sum(d.get("travel_in", 0) for d in done_dicts)
                       + solved_day["travel_min"]),
        "buffer_min": (sum(d.get("buffer_in", 0) for d in done_dicts)
                       + solved_day["buffer_min"]),
        "return_hhmm": solved_day["return_hhmm"],
    }
    old_days[req.day_index] = merged_day
    dropped = [d for d in old_result.get("dropped", [])
               if d.get("poi_id") not in {x["poi_id"] for x in result["dropped"]}]
    new_result = {
        **old_result,
        "days": old_days,
        "dropped": dropped + result["dropped"],
        "total_travel_min": sum(d.get("travel_min") or 0 for d in old_days),
        "total_buffer_min": sum(d.get("buffer_min") or 0 for d in old_days),
    }
    # Skips become exclude locks so a later full reoptimize doesn't resurrect them
    # (new list, not in-place — JSON columns don't detect mutation).
    already = {(lk.get("poi_id"), lk.get("type")) for lk in (t.locks or [])}
    new_locks = list(t.locks or []) + [
        {"poi_id": pid, "type": "exclude", "day": None, "time": None}
        for pid in skipped_ids if (pid, "exclude") not in already]

    def row(s: dict, status: str) -> dict:
        return {"poi_id": s.get("poi_id"), "name": s.get("name", ""),
                "lat": s.get("lat", 0.0), "lon": s.get("lon", 0.0),
                "dwell_min": int(s.get("dwell", 0)),
                "arrival_min": int(s.get("arrival", 0)),
                "departure_min": int(s.get("departure", 0)),
                "travel_in_min": int(s.get("travel_in", 0)), "status": status}

    day_rows = ([row(d, "done") for d in done_dicts]
                + [row(s, "planned") for s in solved_day["stops"]])
    store.apply_day_replan(t, req.day_index, new_result, new_locks, day_rows, db)
    out = _trip_out(t, store.trip_stops(trip_id, db))
    out["replanned"] = {"day_index": req.day_index, "now": req.now,
                        "from": {"lat": cur[0], "lon": cur[1], "source": source}}
    return out


@app.delete("/trips/{trip_id}")
def remove_trip(trip_id: int, db: Session = Depends(get_session)) -> dict:
    if not store.delete_trip(trip_id, db):
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    return {"ok": True, "deleted": trip_id}


# Static frontend (declared last so it doesn't shadow the API routes above).
app.mount("/", StaticFiles(directory=str(FRONTEND), html=True), name="frontend")
