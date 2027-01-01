"""FastAPI app: travel-time matrix, itinerary planning, lock-aware re-planning,
and the static web UI.

Scale-up phase 1: POIs/plans live in Postgres (see store.py), scoped by `city`.
Endpoints take a `city` query param (defaulting to DEFAULT_CITY) so the same
process serves every city — the phase 3 picker will pass it explicitly.

Run:  bash scripts/serve.sh   (→ http://localhost:8000)
"""

import logging
import os
import re
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cached_property
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import osm_hours, places, store
from .candidates import ground
from .check import Travel, check_locks, check_plan, describe
from .db import get_session
from .engine import (DEFAULT_PROFILE, ROUTING_ENGINE, base_url as engine_base_url,
                     depart_date as engine_depart_date,
                     route_geometry as engine_route_geometry,
                     route_geometry_segments as engine_route_geometry_segments,
                     table_durations, to_minutes,
                     transit_route_seconds as engine_transit_route_seconds)
from .geocode import reverse as geocode_reverse, search as geocode_search
from .hours import DAY, DayIntervals, hours_card, readable_rule, trip_windows
from .llm import LLMNotConfigured, propose_candidates
from .matrix import cached_matrix_min, get_matrix_min, get_mixed_matrix_min, inflate_travel
from .models import POI, DayAnchor, DayWindow, Lock, POICreate, SuggestRequest
from .retime import apply_retimed_arcs, retime_plan
from .solver import hhmm_to_min, min_to_hhmm, plan_trip

app = FastAPI(title="Trip Planner")
log = logging.getLogger(__name__)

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

# HYL-73 phase 2: the time-aware re-solve loop. Extra solves allowed beyond the first
# (0 disables the loop entirely — phase-1 reporting still runs), and the max retimed
# drift (minutes) tolerated without triggering a re-solve.
RETIME_MAX_RESOLVES = int(os.environ.get("RETIME_MAX_RESOLVES", "2"))
RETIME_DELTA_OK_MIN = int(os.environ.get("RETIME_DELTA_OK_MIN", "5"))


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
    """Set any place as a trip base: resolve its region from the coordinates, then
    create (or reuse) a lightweight place with its own POI library + trips. 422 when
    the point isn't in supported coverage (the engines cover the contiguous US and Canada)."""
    try:
        region = places.region_for_point(body.lat, body.lon)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Geocoder unreachable: {exc}") from exc
    if region is None:
        raise HTTPException(
            status_code=422,
            detail=("Outside supported coverage — routing covers the contiguous US and "
                    "Canada (Alaska, Hawaii, and other countries aren't routable yet)."),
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


PROFILES = {"foot", "car", "bicycle", "transit", "mixed"}


def _retime_depart_iso(depart_min: int) -> str | None:
    """ISO departure for a re-timed leg, on the representative service date. None once
    the leave time has drifted past midnight — wrapping (% 1440) would query the SAME
    date's morning (the previous night's schedule), returning an unrealistically fast
    leg; the honest move is to keep the matrix value (the day is already blown, and the
    day-end violation flags it)."""
    if not 0 <= depart_min < 1440:
        return None
    return f"{engine_depart_date()}T{min_to_hhmm(depart_min)}"


def _day_modes(day_modes: list[str] | None, num_days: int) -> list[str] | None:
    """Validated per-day travel modes (HYL-74 tier 2), or None when the trip-wide
    profile applies to every day (empty/None input — fully backward compatible).
    Mirrors _day_windows_min: exactly one entry per day, each a known profile."""
    if not day_modes:
        return None
    if len(day_modes) != num_days:
        raise HTTPException(
            status_code=422,
            detail=f"day_modes needs exactly {num_days} "
                   f"entr{'y' if num_days == 1 else 'ies'} (one per day); got {len(day_modes)}.")
    for m in day_modes:
        if m not in PROFILES:
            raise HTTPException(
                status_code=422,
                detail=f"day_modes entries must be one of foot|car|bicycle|transit|mixed (got '{m}').")
    return list(day_modes)


def _trip_dates(start_date: date | None, num_days: int) -> list[date] | None:
    """The calendar date of each trip day, so opening hours follow the real weekdays and
    holidays. None for an undated trip."""
    if start_date is None:
        return None
    return [start_date + timedelta(days=i) for i in range(num_days)]


# --- The solve, in stages (HYL-342) --------------------------------------------
#
# _solve runs five stages in order: travel times -> solve loop -> check -> explain ->
# shape. A _SolveRequest carries the inputs (never modified) and a _SolvePass carries one
# solved plan together with the matrices it was solved on, so every stage after the loop
# reads the travel times that produced the plan being returned.

@dataclass(frozen=True)
class _SolveRequest:
    """What one solve was asked for, plus the node layout derived from it: each day's two
    anchors are nodes 2*i and 2*i+1, then the POIs."""
    pois: list[POI]
    anchors: list[tuple]
    day_windows: list[tuple[int, int]]
    balance: int
    time_limit: int
    profile: str                      # trip-wide profile, default already applied
    base_url: str
    locks: list[Lock]
    base: tuple[float, float] | None
    travel_buffer_pct: int
    travel_buffer_min: int
    stop_buffer_min: int
    day_modes: list[str] | None
    dates: list[date] | None          # one per day; None = undated

    @cached_property
    def by_id(self) -> dict[str, POI]:
        return {p.id: p for p in self.pois}

    @cached_property
    def coords(self) -> list[tuple[float, float]]:
        return ([(a[k][0], a[k][1]) for a in self.anchors for k in (0, 1)]
                + [(p.lat, p.lon) for p in self.pois])

    @cached_property
    def day_anchors(self) -> list[tuple[int, int]]:
        return [(2 * i, 2 * i + 1) for i in range(len(self.anchors))]

    @cached_property
    def node_of(self) -> dict[str, int]:
        return {p.id: 2 * len(self.anchors) + k for k, p in enumerate(self.pois)}

    @cached_property
    def poi_windows(self) -> dict[str, list[DayIntervals]]:
        """Each POI's open intervals on each trip day."""
        return trip_windows(self.pois, self.dates, len(self.anchors))

    @cached_property
    def modes(self) -> list[str]:
        """The travel mode of each day."""
        return self.day_modes or [self.profile] * len(self.anchors)

    @cached_property
    def transit_modes(self) -> list[str]:
        """The distinct modes whose legs depend on the clock time."""
        return [m for m in dict.fromkeys(self.modes) if m in ("transit", "mixed")]


@dataclass(frozen=True)
class _ModeMatrices:
    """One travel mode's minutes. `inflated` (raw + the HYL-72 travel buffer) is what the
    solver plans on; with no buffer it is the same object as `raw`. `engine` is what the
    routing engine said, by single mode (foot and transit for `mixed`). Re-timing never
    changes it, and only the checker reads it."""
    raw: list[list[int]]
    inflated: list[list[int]]
    mode: list[list[str]] | None      # per-arc foot/transit, `mixed` only
    engine: dict[str, list[list[int]]]


@dataclass
class _SolvePass:
    """One solved plan and the matrices it was solved on. Those matrices are never written
    to afterwards: a re-solve prices its own copies (_reprice)."""
    mats: dict[str, _ModeMatrices]    # by travel mode
    result: dict                      # plan_trip's output
    days: list[dict]                  # the result's days with places and clock times
    retiming: dict | None = None      # HYL-73 drift report; None = nothing to re-time

    @property
    def feasible(self) -> bool:
        return self.result.get("feasible", True)


def _solve(pois, anchors, day_windows, balance, time_limit, profile, base_url, locks, base,
           travel_buffer_pct=0, travel_buffer_min=0, stop_buffer_min=0, day_modes=None,
           dates=None) -> dict:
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

    `day_modes` (HYL-74 tier 2): a validated per-day profile list (one entry per day) —
    each day (vehicle) travels on its own mode's matrix. None = the scalar `profile`
    everywhere, taking exactly the single-matrix path.

    `dates`: the calendar date of each day, which decides each place's opening hours. None =
    undated: each place uses its most common day.
    """
    # Validate every pin's arrival time before it reaches the solver's bare hhmm_to_min
    # (where "12:70" would silently become 13:10). This is the shared choke for all solve
    # paths — /plan, /replan, /plan-route, trips, reoptimize, and the MCP tools (HYL-85).
    for lk in locks:
        if lk.type == "pin" and lk.time is not None:
            _parse_hhmm(lk.time, "Pinned arrival time")
    req = _SolveRequest(
        pois=pois, anchors=anchors, day_windows=day_windows, balance=balance,
        time_limit=time_limit, profile=profile or DEFAULT_PROFILE, base_url=base_url,
        locks=locks, base=base, travel_buffer_pct=travel_buffer_pct,
        travel_buffer_min=travel_buffer_min, stop_buffer_min=stop_buffer_min,
        day_modes=day_modes, dates=dates)

    mats = _travel_times(req)
    solved = _solve_loop(req, mats)
    _check(req, solved)
    _explain(req, solved)
    return _shape(req, solved, warnings=_travel_warnings(mats))


# Stage 1: travel times

def _travel_times(req: _SolveRequest) -> dict[str, _ModeMatrices]:
    """One set of matrices per DISTINCT mode — days sharing a mode share the same objects
    (the solver dedups by identity), and each source matrix is already disk-cached per
    profile."""
    # HYL-74 `mixed` must branch BEFORE get_matrix_min: an unknown profile would fall
    # through valhalla.costing_for's pedestrian default and silently cache a foot
    # matrix under a "mixed" key.
    if "mixed" in req.modes and ROUTING_ENGINE == "osrm":
        raise HTTPException(status_code=422,
                            detail="The mixed walk+transit profile needs the Valhalla engine.")
    try:
        mats = {}
        for m in dict.fromkeys(req.modes):
            if m == "mixed":
                raw, mode, engine = get_mixed_matrix_min(
                    req.coords, cache_path=str(CACHE_PATH), base_url=req.base_url)
            else:
                raw = get_matrix_min(req.coords, profile=m, cache_path=str(CACHE_PATH),
                                     base_url=req.base_url)
                mode, engine = None, {m: raw}
            mats[m] = _with_buffer(req, raw, mode, engine)
        return mats
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Routing engine unreachable: {exc}") from exc


def _with_buffer(req: _SolveRequest, raw, mode, engine) -> _ModeMatrices:
    """Pad every leg for contingency (kept out of the on-disk cache so it stays
    buffer-agnostic). The solve runs on the inflated matrix, but the raw one is kept
    alongside so reporting can split real travel from the reserved buffer (HYL-92). For
    mixed, modes were decided on the raw min — inflation is monotonic, so it can't flip
    which mode won an arc."""
    return _ModeMatrices(
        raw=raw, mode=mode, engine=engine,
        inflated=inflate_travel(raw, req.travel_buffer_pct, req.travel_buffer_min))


def _travel_warnings(mats: dict[str, _ModeMatrices]) -> list[str]:
    """API honesty: in a city with no usable transit the mixed min-matrix IS the foot
    matrix, and a "mixed" plan is silently pure walking. The frontend gates the option
    per city, but API/MCP callers deserve a signal (never let an approximation
    masquerade). Not a 422 — the plan is still valid, just not what the name implies.

    Reads the first travel times, before re-timing can flip arcs to foot: this is about
    the city, not about one plan's departures."""
    if "mixed" in mats and not any(c == "transit" for row in mats["mixed"].mode for c in row):
        return ["No usable transit found here — every mixed leg falls back to walking."]
    return []


# Stage 2: solve loop

def _solve_loop(req: _SolveRequest, mats: dict[str, _ModeMatrices]) -> _SolvePass:
    """Solve, re-time the transit legs, and re-solve while the drift matters. Returns the
    best pass, still paired with its own matrices.

    HYL-73 phase 1: the matrix priced every transit leg at ONE representative departure;
    _retime re-queries each at its actual planned clock time and surfaces the drift as
    a parallel view + warnings. Canonical numbers stay untouched.

    HYL-73 phase 2: feed the retimed leg minutes BACK into the matrix and re-solve, so
    the schedule (order + drops) adapts to real departure-time transit — not just the
    report. Solution-leg re-pricing: only chosen arcs are updated (max rule — arcs never
    get faster), unchosen arcs keep the representative estimate; iterate to a cap and
    keep the best solution seen (fewest violations, then least drift). Solve 1 seeds
    `best`, so the response is never worse than the phase-1 output."""
    best = current = _solve_once(req, mats)
    if current.retiming is None:
        return best

    foot_matrix = None                        # the mixed clamp's reference; a free cache hit
    resolves = 0
    while (current.retiming["violations"] > 0
           or _max_drift(current.retiming) >= RETIME_DELTA_OK_MIN) \
            and resolves < RETIME_MAX_RESOLVES:
        if "mixed" in req.transit_modes and foot_matrix is None:
            foot_matrix = get_matrix_min(req.coords, profile="foot",
                                         cache_path=str(CACHE_PATH), base_url=req.base_url)
        repriced = _reprice(req, current, foot_matrix)
        if repriced is None:                  # fixed point — nothing new learned
            break
        current = _solve_once(req, repriced)
        resolves += 1
        if not current.feasible:              # slower arcs broke a lock — keep best
            break
        if current.retiming is None:          # e.g. every leg flipped to foot — perfect
            best = current
            break
        if _drift_score(current.retiming) < _drift_score(best.retiming):
            best = current

    if best.retiming is not None:
        best.retiming["iterations"] = 1 + resolves   # total solves this response reflects
    return best


def _solve_once(req: _SolveRequest, mats: dict[str, _ModeMatrices]) -> _SolvePass:
    """One solver run on `mats`, with its transit legs re-timed."""
    kw = {"balance": req.balance, "locks": req.locks, "stop_buffer_min": req.stop_buffer_min,
          "poi_windows": req.poi_windows}
    if req.day_modes:
        day_matrices = [{"matrix_min": mats[m].inflated, "raw_matrix_min": mats[m].raw,
                         "mode_matrix": mats[m].mode} for m in req.modes]
        result = plan_trip(req.pois, None, req.day_anchors, req.day_windows, req.time_limit,
                           day_matrices=day_matrices, **kw)
    else:                                     # scalar profile: the single-matrix path
        m0 = mats[req.modes[0]]
        result = plan_trip(req.pois, m0.inflated, req.day_anchors, req.day_windows,
                           req.time_limit, raw_matrix_min=m0.raw, mode_matrix=m0.mode, **kw)
    solved = _SolvePass(mats=mats, result=result, days=_place_days(req, result))
    solved.retiming = _retime(req, solved)
    return solved


def _retime(req: _SolveRequest, solved: _SolvePass) -> dict | None:
    """The plan's transit legs at their planned departure times, or None when there is
    nothing to re-time. Best-effort and Valhalla-only (OSRM has no transit). Gated per day
    under day_modes (HYL-74 tier 2): only transit/mixed days are re-timed."""
    if not (solved.feasible and req.transit_modes and ROUTING_ENGINE != "osrm"):
        return None

    def leg_seconds(a, b, depart_min):
        depart = _retime_depart_iso(depart_min)
        if depart is None:
            return None
        return engine_transit_route_seconds(a, b, req.base_url, depart)

    pins = {lk.poi_id: hhmm_to_min(lk.time) for lk in req.locks
            if lk.type == "pin" and lk.time}
    return retime_plan(solved.days, req.day_windows, req.poi_windows, pins,
                       stop_buffer_min=req.stop_buffer_min, leg_seconds=leg_seconds,
                       day_modes=req.modes if req.day_modes else None)


def _reprice(req: _SolveRequest, solved: _SolvePass, foot_matrix) -> dict[str, _ModeMatrices] | None:
    """The matrices for the next pass: `solved`'s, with its chosen transit legs at their
    re-timed minutes. None when no arc moved. Writes go to copies, because `solved` keeps
    its own matrices and pass 1's raw ones belong to the matrix builder."""
    mats = dict(solved.mats)
    changed = 0
    for m in req.transit_modes:
        raw = [row[:] for row in mats[m].raw]
        mode = [row[:] for row in mats[m].mode] if mats[m].mode is not None else None
        # Each day's legs write into ITS mode's matrix; a synthetic gate keeps the
        # other entries' days out (their mode string won't pass the transit check).
        gate = [dm if dm == m else "foot" for dm in req.modes] if req.day_modes else None
        changed += apply_retimed_arcs(
            raw, solved.retiming["days"], solved.days, req.node_of, req.day_anchors,
            day_modes=gate, foot=foot_matrix if m == "mixed" else None, mode_matrix=mode)
        mats[m] = _with_buffer(req, raw, mode, mats[m].engine)
    return mats if changed else None


def _max_drift(rt: dict) -> int:
    return max([s["delta_min"] for d in rt["days"] for s in d["stops"]]
               + [d["return_delta_min"] for d in rt["days"]], default=0)


def _drift_score(rt: dict) -> tuple[int, int]:
    """Lower is better: fewest violations, then least total drift."""
    return (rt["violations"],
            sum(s["delta_min"] for d in rt["days"] for s in d["stops"])
            + sum(d["return_delta_min"] for d in rt["days"]))


# Stage 3: check

def _check(req: _SolveRequest, solved: _SolvePass) -> None:
    """Have the independent checker (check.py) read the plan about to be returned. If it
    disagrees with the solver, the solver is wrong: block the plan, so no caller can show or
    save it, and say which stop failed and why (HYL-341). A stop that only re-timing makes
    late is not a failure. It keeps its warning in `retiming`."""
    if not solved.feasible:
        return
    problems = check_plan(
        _plan_times(solved.days), req.day_windows, req.poi_windows,
        travel=_leg_times(req, [solved.mats[m].engine for m in req.modes]),
        stop_buffer_min=req.stop_buffer_min,
        dwell={p.id: p.dwell_min for p in req.pois}, locks=req.locks)
    if not problems:
        return
    log.error("The checker rejected a plan: %s", problems)
    solved.result = {
        "feasible": False,
        "reason": "The planner made a mistake, so this plan isn't used: "
                  + describe(problems, len(req.day_windows)),
        "days": [], "dropped": [], "auto_dropped": [],
        "total_travel_min": 0, "total_buffer_min": 0,
    }
    solved.days = []
    solved.retiming = None


def _leg_times(req: _SolveRequest, engine: list[dict]) -> Travel:
    return Travel(engine, req.node_of, req.day_anchors,
                  req.travel_buffer_pct, req.travel_buffer_min)


def _plan_times(days: list[dict]) -> list[dict]:
    """A shaped plan's days as the checker reads them. Missing times count as 0, as they do
    when the plan is stored."""
    return [{"stops": [{"poi_id": s.get("poi_id"), "name": s.get("name") or "A stop",
                        "arrival": int(s.get("arrival", 0)),
                        "departure": int(s.get("departure", 0)),
                        "mode_in": s.get("mode_in"), "status": s.get("status")}
                       for s in d.get("stops", [])],
             "return_min": hhmm_to_min(d["return_hhmm"]) if d.get("return_hhmm") else None,
             "return_mode": d.get("return_mode"), "replanned": d.get("replanned")}
            for d in days]


def _timed_pins(locks: list[Lock]) -> list[dict]:
    """The pins that ask for a time, in the shape a plan carries them."""
    left_out = {lk.poi_id for lk in locks if lk.type == "exclude"}
    return [{"poi_id": lk.poi_id, "day": lk.day, "time": lk.time} for lk in locks
            if lk.type == "pin" and lk.time and lk.poi_id not in left_out]


def _pin_warning(days: list[dict], locks: list[dict], num_days: int) -> str | None:
    """What to say about a saved trip whose plan doesn't follow all of its pins yet."""
    pins = [Lock(type="pin", **p) for p in _timed_pins([Lock(**lk) for lk in locks])
            if _HHMM_RE.match(p["time"])]
    problems = check_locks(days, pins, num_days, fresh=False)
    return (f"Not in the plan yet: {describe(problems, num_days)} "
            "Re-optimize, or replan the day." if problems else None)


def _marks_that_hold(result: dict, same_trip: bool, dates: list[date] | None) -> dict:
    """The sent plan with done/skipped marks only on days of the same trip that still have
    the date they were marked on. A copy, or a day moved to another date, is a plan again."""
    def day_out(i: int, d: dict) -> dict:
        now = dates[i].isoformat() if dates and i < len(dates) else None
        if same_trip and d.get("date") == now:
            return d
        return {**d, "stops": [{**s, "status": "planned"} for s in d.get("stops", [])]}

    return {**result, "days": [day_out(i, d) for i, d in enumerate(result.get("days", []))]}


def _check_sent_plan(result: dict, city: str, db: Session, pois, anchors, day_windows, profile,
                     locks, buffers, day_modes, dates, same_trip: bool) -> dict:
    """Check a plan the client sent to be saved, before anything is stored, and return it as
    it should be stored. 422 when it doesn't hold up against the trip it is saved with: its
    dates, hours, pins and buffers. `same_trip` = it replaces the trip it came from.

    No engine is asked: legs are checked when the matrix cache has this trip's travel times,
    which it does after a solve of the same places. It doesn't for a route trip saved under a
    city in another region than its anchors. Transit legs aren't checked: their minutes
    change with the date they were fetched on, so the cache may hold other ones than the plan
    was made with. Where a leg isn't checked, visits still may not overlap. Of the locks, only
    pins the plan was solved with count. The page can save edits that wait for a re-optimize,
    and a pin has to be saved before replan-day can follow it: _trip_out warns about those."""
    for lk in locks:
        if lk.type == "pin" and lk.time is not None:
            _parse_hhmm(lk.time, "Pinned arrival time")
    req = _SolveRequest(
        pois=pois, anchors=anchors, day_windows=day_windows, balance=0, time_limit=0,
        profile=profile or DEFAULT_PROFILE, base_url=_engine_url(city, db), locks=locks,
        base=None, travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1],
        stop_buffer_min=buffers[2], day_modes=day_modes, dates=dates)
    engine = {}
    for m in dict.fromkeys(req.modes):
        engine[m] = {single: None if single == "transit" else
                     cached_matrix_min(req.coords, single, CACHE_PATH, req.base_url)
                     for single in (("foot", "transit") if m == "mixed" else (m,))}
    pins = _timed_pins(locks)
    try:
        result = _marks_that_hold(result, same_trip, dates)
        result["solved_pins"] = [p for p in pins if p in (result.get("solved_pins") or [])]
        # Kept as sent, even when the trip has moved: the check below holds the stops to the
        # new dates, but places left out for the old ones still need a re-optimize.
        if result.get("solved_start_date") is not None:
            date.fromisoformat(result["solved_start_date"])
        days = _plan_times(result["days"])
        # A route plan can hold a place that has since left the trip's pool: it has hours too.
        others = {s["poi_id"] for d in days for s in d["stops"] if s["poi_id"]} - set(req.by_id)
        refs = [tuple(pid.split(":", 1)) for pid in others if ":" in pid]
        openings = req.poi_windows | trip_windows(
            store.load_pois_by_refs(refs, db), dates, len(day_windows))
        problems = check_plan(
            days, day_windows, openings,
            travel=_leg_times(req, [engine[m] for m in req.modes]),
            stop_buffer_min=req.stop_buffer_min,
            locks=[Lock(type="pin", **p) for p in result["solved_pins"]],
            fresh=False)
    except (AttributeError, OverflowError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Not saved: the plan can't be read.") from exc
    if problems:
        raise HTTPException(
            status_code=422,
            detail=f"Not saved: {describe(problems, len(day_windows))} "
                   "Move or remove that stop, or change the trip, then re-optimize and save again.")
    return result


# Stage 4: explain

def _explain(req: _SolveRequest, solved: _SolvePass) -> None:
    """Empty until HYL-349 adds the reasons for left-out places. It reads `solved.mats`,
    the travel times the returned plan was solved on."""


# Stage 5: shape

def _place_days(req: _SolveRequest, result: dict) -> list[dict]:
    """The solver's days with coordinates, names and clock times: the response's `days`.
    Built once per pass, because re-timing reads it too."""
    def stop_out(s: dict) -> dict:
        p = req.by_id[s["poi_id"]]
        return {
            **s, "lat": p.lat, "lon": p.lon,
            "arrival_hhmm": min_to_hhmm(s["arrival"]),
            "departure_hhmm": min_to_hhmm(s["departure"]),
        }

    def anchor_out(a: tuple) -> dict:
        return {"lat": a[0], "lon": a[1], "name": a[2]}

    return [
        {
            "stops": [stop_out(s) for s in d["stops"]],
            "return_hhmm": min_to_hhmm(d["return_min"]),
            "travel_min": d["travel_min"],
            "buffer_min": d["buffer_min"],   # HYL-92: reserved travel padding, kept distinct from travel
            "day_start": min_to_hhmm(req.day_windows[i][0]),
            "day_end": min_to_hhmm(req.day_windows[i][1]),
            "start": anchor_out(req.anchors[i][0]),
            "end": anchor_out(req.anchors[i][1]),
            # HYL-74: the mode of the leg to the day's end anchor (mixed profile only)
            **({"return_mode": d["return_mode"]} if "return_mode" in d else {}),
            # HYL-74 tier 2: this day's own travel mode (only when day_modes were given)
            **({"mode": req.modes[i]} if req.day_modes else {}),
        }
        for i, d in enumerate(result["days"])
    ]


def _shape(req: _SolveRequest, solved: _SolvePass, warnings: list[str]) -> dict:
    """The API response for the returned pass."""
    res = solved.result
    for d, day in enumerate(solved.days):       # HYL-347: each stop card's opening hours
        for s in day["stops"]:
            p = req.by_id[s["poi_id"]]
            s["hours"] = hours_card(p.hours_rule, req.poi_windows[p.id][d],
                                    req.dates[d] if req.dates else None, p.lat, p.lon)
    out = {
        "feasible": solved.feasible,
        "reason": res.get("reason"),
        "days": solved.days,
        "dropped": [
            {"poi_id": pid, "name": req.by_id[pid].name, "lat": req.by_id[pid].lat,
             "lon": req.by_id[pid].lon, "importance": req.by_id[pid].importance}
            for pid in (res["dropped"] + res["auto_dropped"])
        ],
        "total_travel_min": res["total_travel_min"],
        "total_buffer_min": res["total_buffer_min"],   # HYL-92: total reserved travel padding
        "profile": req.profile,   # the solved costing, so /route-geometry matches it
        # The start date these opening hours belong to (None = undated). The page compares it
        # with the trip's date to tell when the plan needs a re-optimize.
        "solved_start_date": req.dates[0].isoformat() if req.dates else None,
    }
    if pins := _timed_pins(req.locks):
        out["solved_pins"] = pins         # a save holds the plan to these (_check_sent_plan)
    if req.base is not None:              # base trips still expose a single "base"
        out["base"] = {"lat": req.base[0], "lon": req.base[1]}
    if warnings:
        out["warnings"] = warnings
    if solved.retiming is not None:
        out["retiming"] = solved.retiming
    return out


def _run(city, db, days, start, end, base_lat, base_lon, balance, time_limit, profile, locks,
         day_windows=None, buffers=(0, 0, 0), day_modes=None, dates=None) -> dict:
    """Base-mode solve: one hotel — every day starts and ends at the base. `day_windows`
    (per-day (start_min, end_min)) defaults to the scalar start/end repeated for every day.
    `buffers` is the HYL-72 (travel_pct, travel_min, stop_min) contingency triple;
    `day_modes` the validated HYL-74 per-day profile list (None = scalar profile);
    `dates` the calendar date of each day (None = undated)."""
    pois = list(store.load_pois(city, db).values())
    anchors = [((base_lat, base_lon, None), (base_lat, base_lon, None)) for _ in range(days)]
    win = day_windows or _day_windows_min([], start, end, days)   # validates scalar start/end
    return _solve(pois, anchors, win, balance, time_limit,
                  profile, _engine_url(city, db), locks, base=(base_lat, base_lon),
                  travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1],
                  stop_buffer_min=buffers[2], day_modes=day_modes,
                  dates=dates)


def _run_route(pois, anchors, start, end, balance, time_limit, profile, locks,
               day_windows=None, buffers=(0, 0, 0), day_modes=None, dates=None) -> dict:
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
            detail=("Route must lie within one supported region (a US census region or "
                    "Canada) — its anchors span regions or fall outside coverage "
                    "(cross-region routing isn't supported yet)."),
        )
    win = day_windows or _day_windows_min([], start, end, len(anchors))   # validates scalar start/end
    return _solve(pois, anchors, win, balance, time_limit,
                  profile, engine_base_url(region=region), locks, base=None,
                  travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1],
                  stop_buffer_min=buffers[2], day_modes=day_modes,
                  dates=dates)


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
    start_date: date | None = None      # day i = start_date + i; None = undated
    day_windows: list[DayWindow] = []   # HYL-69: per-day overrides; empty = uniform start/end
    day_modes: list[str] | None = None  # HYL-74: per-day profiles; empty/None = `profile` everywhere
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
                req.balance, req.time_limit, req.profile, req.locks, win, buffers,
                _day_modes(req.day_modes, req.days), _trip_dates(req.start_date, req.days))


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
    start_date: date | None = None      # day i = start_date + i; None = undated
    day_windows: list[DayWindow] = []   # HYL-69: per-day overrides; empty = uniform start/end
    day_modes: list[str] | None = None  # HYL-74: per-day profiles; empty/None = `profile` everywhere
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
                      req.profile, req.locks, win, buffers,
                      _day_modes(req.day_modes, len(req.day_anchors)),
                      _trip_dates(req.start_date, len(req.day_anchors)))


class RouteGeometryRequest(BaseModel):
    """HYL-70: fetch decoded road geometry for an already-solved plan so the map can draw the
    real route instead of straight lines. `days` is the per-day ordered point list
    [start/base, …stops, end/base] as (lat, lon). The engine is resolved exactly as the matching
    solve did, so the geometry matches the solved costing. Derived/ephemeral — never persisted."""
    city: str = DEFAULT_CITY
    profile: str | None = None
    mode: str = "base"                       # "route" resolves the region from the day anchors
    days: list[list[tuple[float, float]]] = []
    # HYL-74: per-day leg modes (foot|car|bicycle|transit — a mixed day sends its per-leg
    # foot/transit split, a single-mode day a uniform list), len(days[i]) - 1 per day. A
    # day with modes returns {"segments": [{"mode", "path"}, ...]} instead of one path,
    # each leg routed with its own costing (leg_modes wins over `profile` there).
    # None / a null day entry keeps the single-path shape.
    leg_modes: list[list[str] | None] | None = None


@app.post("/route-geometry")
def route_geometry(req: RouteGeometryRequest, db: Session = Depends(get_session)) -> dict:
    """Decoded (lat, lon) road path per day for the submitted ordered points — no solve, no
    persistence (a pure derived view, fetched only when the user toggles 'show actual routes').
    A day the engine can't route comes back null and the frontend keeps a straight line for it."""
    if req.leg_modes is not None:
        if len(req.leg_modes) != len(req.days):
            raise HTTPException(status_code=422, detail="leg_modes must align 1:1 with days.")
        for day, modes in zip(req.days, req.leg_modes):
            if modes is None:
                continue
            if len(modes) != max(len(day) - 1, 0):
                raise HTTPException(
                    status_code=422,
                    detail="Each day's leg_modes needs one mode per leg (len(day) - 1).")
            if not set(modes) <= {"foot", "car", "bicycle", "transit"}:
                raise HTTPException(status_code=422,
                                    detail="leg_modes are foot|car|bicycle|transit "
                                           "(a mixed day sends its per-leg foot/transit modes).")
    if req.mode == "route":
        anchors = [day[k] for day in req.days if len(day) >= 2 for k in (0, -1)]
        region = places.region_for_points(anchors)
        if region is None:
            raise HTTPException(
                status_code=422,
                detail="Route must lie within one supported region (a US census region or "
                       "Canada; cross-region routing isn't supported yet).")
        url = engine_base_url(region=region)
    else:
        url = _engine_url(req.city, db)

    def day_out(i: int, day):
        if len(day) < 2:
            return None
        modes = req.leg_modes[i] if req.leg_modes else None
        if modes:
            # A uniform-mode day (per-day modes send leg_modes for every day) keeps the
            # single whole-chain call — 1 /route instead of one per leg. The old
            # single-path shape comes back; the client renders both.
            if len(set(modes)) == 1:
                return engine_route_geometry(day, modes[0], url)
            segs = engine_route_geometry_segments(day, modes, url)
            return {"segments": segs} if segs else None
        return engine_route_geometry(day, req.profile, url)

    return {"days": [day_out(i, day) for i, day in enumerate(req.days)]}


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


# --- Opening hours from OpenStreetMap (HYL-344) -------------------------------

class HoursRefresh(BaseModel):
    """The places to ask OSM about again: a saved trip's, or a city's whole library."""
    trip_id: int | None = None
    city: str = DEFAULT_CITY


@app.post("/hours/refresh")
def refresh_hours(req: HoursRefresh, db: Session = Depends(get_session)) -> dict:
    """Re-read opening hours from OSM and list what changed. Hours the user typed are never
    replaced: where OSM says something else, `differs` lists it, and /hours/use-osm takes it.
    `trips` lists stops of upcoming saved trips that the new hours no longer allow."""
    if req.trip_id is None:
        pois = {(req.city, pid): p for pid, p in store.load_pois(req.city, db).items()}
    else:
        t = store.get_trip(req.trip_id, db)
        if t is None:
            raise HTTPException(status_code=404, detail=f"No trip {req.trip_id}")
        if t.mode == "route":
            pois = {tuple(p.id.split(":", 1)): p for p in store.load_trip_pool(t.id, db)}
        else:                       # a base trip draws on its city's whole library
            pois = {(t.city_slug, pid): p for pid, p in store.load_pois(t.city_slug, db).items()}
    areas = {c.slug: c.label for c in store.list_cities(db)}
    try:
        found = osm_hours.refresh(pois, areas)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502,
                            detail=f"Couldn't read OpenStreetMap, so no hours changed: {exc}") from exc
    written = store.save_hours(pois, found.updates, db)
    changed = [c for c in found.changed if (c["city"], c["poi_id"]) in written]
    return {
        "checked": len(found.checked), "not_checked": found.not_checked,
        "changed": changed, "differs": found.differs, "kept": found.kept,
        # Their hours changed while OSM was being read, so what it said wasn't stored.
        "skipped": [c["name"] for c in found.changed if c not in changed],
        "no_hours": found.no_hours, "not_found": found.not_found,
        "trips": _trips_against_hours({(c["city"], c["poi_id"]) for c in changed}, db),
    }


class UseOsmHours(BaseModel):
    """Take OSM's hours for a place whose own were typed. `was` and `hours_rule` are the two
    the user was shown."""
    city: str
    poi_id: str
    was: str | None
    hours_rule: str


@app.post("/hours/use-osm")
def use_osm_hours(req: UseOsmHours, db: Session = Depends(get_session)) -> dict:
    key = (req.city, req.poi_id)
    poi = store.load_pois(req.city, db).get(req.poi_id)
    if poi is None:
        raise HTTPException(status_code=404, detail=f"No POI with id {req.poi_id!r} in {req.city!r}")
    rule = readable_rule(req.hours_rule)
    if rule is None:
        raise HTTPException(status_code=422, detail="That opening-hours rule can't be read.")
    if poi.hours_rule != req.was or key not in store.save_hours(
            {key: poi}, {key: {"hours_rule": rule, "hours_source": "osm"}}, db):
        raise HTTPException(status_code=409, detail=f"The hours of {poi.name} have changed since. "
                                                    "Refresh hours again.")
    return {"ok": True, "trips": _trips_against_hours({key}, db)}


def _trips_against_hours(changed: set[tuple[str, str]], db: Session) -> list[dict]:
    """The saved trips still to come (or under way) with a planned stop at a `changed` place
    outside its hours now, as the checker reads them: [{trip_id, title, problem}]. A trip isn't
    changed here; Re-optimize fixes it."""
    out = []
    # The server's date can be a day ahead of the traveler's.
    trips = [t for t in store.dated_trips(db)
             if t.start_date + timedelta(days=t.num_days) >= date.today()] if changed else []
    for t in trips:
        def ref(poi_id: str) -> tuple[str, str]:
            return tuple(poi_id.split(":", 1)) if t.mode == "route" else (t.city_slug, poi_id)

        rows = [s for s in store.trip_stops(t.id, db) if s.poi_id and ref(s.poi_id) in changed]
        if not rows:
            continue
        pois = [p if t.mode == "route" else p.model_copy(update={"id": p.id.split(":", 1)[1]})
                for p in store.load_pois_by_refs(list({ref(s.poi_id) for s in rows}), db)]
        # Only the hours are in question, so each stop is read on its own ("replanned") and
        # no day has an end to run past.
        days = [{"replanned": True, "stops": [
                    {"poi_id": s.poi_id, "name": s.name, "arrival": s.arrival_min,
                     "departure": s.departure_min, "status": s.status}
                    for s in rows if s.day_index == d]} for d in range(t.num_days)]
        problems = check_plan(days, [(0, 2 * DAY)] * t.num_days,
                              trip_windows(pois, _trip_dates(t.start_date, t.num_days), t.num_days),
                              fresh=False)
        if problems:
            out.append({"trip_id": t.id, "title": t.title,
                        "problem": describe(problems, t.num_days)})
    return out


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
    geocode them (hours come from OSM, never from the model). Returns staged candidates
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
    day_modes: list[str] | None = None # HYL-74: per-day profiles; empty/None = `profile` everywhere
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


def _stop_hours(t, stops, db: Session) -> dict[tuple[int, int], dict]:
    """Each saved stop's opening hours for its card, by (day, seq). Read from the library for
    the trip's dates as they are now, like the checker on the next save, so a trip moved or
    refreshed since it was planned doesn't show old hours."""
    pois = _stops_to_pois(stops, t, db)
    dates = _trip_dates(t.start_date, t.num_days)
    windows = trip_windows(pois, dates, t.num_days)
    return {(s.day_index, s.seq): hours_card(p.hours_rule, windows[p.id][s.day_index],
                                             dates[s.day_index] if dates else None, p.lat, p.lon)
            for s, p in zip(stops, pois) if s.day_index < t.num_days}


def _trip_out(t, stops, db: Session) -> dict:
    """The complete trip: metadata + per-day dated, ordered stops, with dropped/locks
    read from the raw result snapshot."""
    hours = _stop_hours(t, stops, db)
    result = t.result or {}
    res_days = result.get("days", [])
    windows = t.day_windows or []        # HYL-69: per-day [start_min, end_min]
    days = []
    for di in range(t.num_days):
        day_stops = [s for s in stops if s.day_index == di]   # already itinerary-ordered
        rd = res_days[di] if di < len(res_days) else {}
        rd_stops = rd.get("stops", [])

        def stop_dict(si: int, s) -> dict:
            out = {
                "poi_id": s.poi_id, "name": s.name, "lat": s.lat, "lon": s.lon,
                "dwell": s.dwell_min, "travel_in": s.travel_in_min,
                "arrival": s.arrival_min, "departure": s.departure_min,
                "arrival_hhmm": min_to_hhmm(s.arrival_min),
                "departure_hhmm": min_to_hhmm(s.departure_min),
                "status": s.status,   # HYL-93 day-of progress: planned | done | skipped
                "hours": hours[s.day_index, s.seq],
            }
            # HYL-74: mode_in has no trip_stops column (per-stop extras ride in the result
            # snapshot, like buffer_in). Merge it back positionally — rows were built from
            # this same result, so index si is the same stop.
            if si < len(rd_stops) and "mode_in" in rd_stops[si]:
                out["mode_in"] = rd_stops[si]["mode_in"]
            return out

        dw = windows[di] if di < len(windows) else None
        days.append({
            "day_index": di,
            "date": (t.start_date + timedelta(days=di)).isoformat() if t.start_date else None,
            "stops": [stop_dict(si, s) for si, s in enumerate(day_stops)],
            "travel_min": rd.get("travel_min"),
            "buffer_min": rd.get("buffer_min"),   # HYL-92: reserved travel padding (from the result snapshot)
            "return_hhmm": rd.get("return_hhmm"),
            "day_start": min_to_hhmm(dw[0]) if dw else None,   # HYL-69: this day's own window
            "day_end": min_to_hhmm(dw[1]) if dw else None,
            "start": rd.get("start"),    # route trips: per-day anchors (None for base trips)
            "end": rd.get("end"),
            **({"return_mode": rd["return_mode"]} if "return_mode" in rd else {}),
            # HYL-74 tier 2: the day's own travel mode, from the result snapshot
            **({"mode": rd["mode"]} if "mode" in rd else {}),
            **({"replanned": True} if rd.get("replanned") else {}),   # HYL-94, for the next save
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
    if result.get("solved_pins"):
        out["solved_pins"] = result["solved_pins"]
    if "solved_start_date" in result:    # absent on trips saved before plans carried it
        out["solved_start_date"] = result["solved_start_date"]
    if warning := _pin_warning(days, t.locks or [], t.num_days):
        out["warnings"] = [warning]
    if t.mode != "route":                # base trips expose a single base; route trips don't
        out["base"] = {"lat": t.base_lat, "lon": t.base_lon}
    return out


def _route_solve_and_meta(req: "TripCreate", db: Session, same_trip: bool = False):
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
    dm = _day_modes(req.day_modes, len(req.day_anchors))
    result = req.result
    # Solve now (this is where the within-region guard runs). A client-supplied result came
    # from a prior region-checked solve, so its region isn't looked up again — same as base
    # mode, it only goes through the checker.
    if result is None:   # the server's plan is the source of truth
        result = _run_route(pois, anchors, req.start, req.end, req.balance, req.time_limit,
                            req.profile, req.locks, win, buffers, dm,
                            _trip_dates(req.start_date, len(req.day_anchors)))
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — nothing saved: {result.get('reason')}")
    else:
        result = _check_sent_plan(
            result, req.city, db, pois, anchors, win, req.profile, req.locks, buffers, dm,
            _trip_dates(req.start_date, len(req.day_anchors)), same_trip)
    meta = dict(title=req.title, status=req.status, notes=req.notes, start_date=req.start_date,
                num_days=len(req.day_anchors), day_windows=[list(w) for w in win], day_modes=dm,
                profile=req.profile, balance=req.balance, mode="route", base_lat=None, base_lon=None,
                travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1], stop_buffer_min=buffers[2])
    return meta, result, [a.model_dump() for a in req.day_anchors], [(r.city, r.id) for r in req.poi_refs]


@app.post("/trips", status_code=201)
def create_trip(req: TripCreate, db: Session = Depends(get_session)) -> dict:
    if req.mode == "route":
        meta, result, anchors, poi_refs = _route_solve_and_meta(req, db)
        trip = store.save_trip(req.city, meta, [lk.model_dump() for lk in req.locks], result, db,
                               anchors=anchors, poi_refs=poi_refs)
        return _trip_out(trip, store.trip_stops(trip.id, db), db)
    base_lat, base_lon = req.base_lat, req.base_lon
    if base_lat is None or base_lon is None:
        c = store.get_city(req.city, db)
        if c is None:
            raise HTTPException(status_code=404, detail=f"Unknown city '{req.city}'")
        base_lat = c.base_lat if base_lat is None else base_lat
        base_lon = c.base_lon if base_lon is None else base_lon
    win = _day_windows_min(req.day_windows, req.start, req.end, req.days)
    buffers = (req.travel_buffer_pct, req.travel_buffer_min, req.stop_buffer_min)
    dm = _day_modes(req.day_modes, req.days)
    result = req.result
    if result is None:   # solve now — the server's plan is the source of truth
        result = _run(req.city, db, req.days, req.start, req.end, base_lat, base_lon,
                      req.balance, req.time_limit, req.profile, req.locks, win, buffers, dm,
                      _trip_dates(req.start_date, req.days))
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — nothing saved: {result.get('reason')}")
    else:
        result = _check_sent_plan(
            result, req.city, db, list(store.load_pois(req.city, db).values()),
            [((base_lat, base_lon, None),) * 2] * req.days, win, req.profile, req.locks,
            buffers, dm, _trip_dates(req.start_date, req.days), same_trip=False)
    meta = dict(title=req.title, status=req.status, notes=req.notes, start_date=req.start_date,
                num_days=req.days, day_windows=[list(w) for w in win], day_modes=dm,
                profile=req.profile, balance=req.balance,
                mode="base", base_lat=base_lat, base_lon=base_lon,
                travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1], stop_buffer_min=buffers[2])
    trip = store.save_trip(req.city, meta, [lk.model_dump() for lk in req.locks], result, db)
    return _trip_out(trip, store.trip_stops(trip.id, db), db)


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
    return _trip_out(t, store.trip_stops(trip_id, db), db)


@app.patch("/trips/{trip_id}")
def patch_trip(trip_id: int, req: TripPatch, db: Session = Depends(get_session)) -> dict:
    t = store.update_trip_meta(trip_id, req.model_dump(exclude_unset=True), db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    return _trip_out(t, store.trip_stops(trip_id, db), db)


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
    return _trip_out(t, store.trip_stops(trip_id, db), db)


@app.put("/trips/{trip_id}")
def update_trip(trip_id: int, req: TripCreate, db: Session = Depends(get_session)) -> dict:
    """Replace a saved trip's itinerary from the current session (params + locks +
    optional result). Like POST but in place — used by the UI's 'Save' on a loaded trip."""
    t = store.get_trip(trip_id, db)
    if t is None:
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    if req.mode == "route":
        meta, result, anchors, poi_refs = _route_solve_and_meta(req, db, same_trip=True)
        store.update_trip(t, meta, [lk.model_dump() for lk in req.locks], result, db,
                          anchors=anchors, poi_refs=poi_refs)
        return _trip_out(t, store.trip_stops(trip_id, db), db)
    base_lat = t.base_lat if req.base_lat is None else req.base_lat
    base_lon = t.base_lon if req.base_lon is None else req.base_lon
    win = _day_windows_min(req.day_windows, req.start, req.end, req.days)
    buffers = (req.travel_buffer_pct, req.travel_buffer_min, req.stop_buffer_min)
    dm = _day_modes(req.day_modes, req.days)
    result = req.result
    if result is None:
        result = _run(t.city_slug, db, req.days, req.start, req.end, base_lat, base_lon,
                      req.balance, req.time_limit, req.profile, req.locks, win, buffers, dm,
                      _trip_dates(req.start_date, req.days))
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — trip unchanged: {result.get('reason')}")
    else:
        result = _check_sent_plan(
            result, t.city_slug, db, list(store.load_pois(t.city_slug, db).values()),
            [((base_lat, base_lon, None),) * 2] * req.days, win, req.profile, req.locks,
            buffers, dm, _trip_dates(req.start_date, req.days), same_trip=True)
    meta = dict(title=req.title, status=req.status, notes=req.notes, start_date=req.start_date,
                num_days=req.days, day_windows=[list(w) for w in win], day_modes=dm,
                profile=req.profile, balance=req.balance,
                mode="base", base_lat=base_lat, base_lon=base_lon,
                travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1], stop_buffer_min=buffers[2])
    # Pass empty anchors/pool so a trip switched route -> base drops its stale route rows.
    store.update_trip(t, meta, [lk.model_dump() for lk in req.locks], result, db,
                      anchors=[], poi_refs=[])
    return _trip_out(t, store.trip_stops(trip_id, db), db)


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
    dm = t.day_modes or None                                  # HYL-74: stored per-day modes
    dates = _trip_dates(t.start_date, t.num_days)
    if t.mode == "route":
        rows = store.load_day_anchors(t.id, db)
        anchors = [((r.start_lat, r.start_lon, r.start_name), (r.end_lat, r.end_lon, r.end_name))
                   for r in rows]
        result = _run_route(store.load_trip_pool(t.id, db), anchors, s_hhmm, e_hhmm,
                            t.balance, time_limit, t.profile, locks, win, buffers, dm, dates)
    else:
        result = _run(t.city_slug, db, t.num_days, s_hhmm, e_hhmm, t.base_lat, t.base_lon,
                      t.balance, time_limit, t.profile, locks, win, buffers, dm, dates)
    if not result.get("feasible", True):
        raise HTTPException(status_code=422,
                            detail=f"Re-solve infeasible — trip unchanged: {result.get('reason')}")
    store.replace_trip_result(t, result, db)
    return _trip_out(t, store.trip_stops(trip_id, db), db)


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
    dates = _trip_dates(t.start_date, t.num_days)
    # Each positional replan writes a fresh (never-reused) entry into the file matrix
    # cache — harmless at these sizes, but give one-shot GPS solves a no-cache path when
    # the DB-backed matrix_cache task (CLAUDE.md "known inconsistencies") is picked up.
    result = _solve(pois, [(cur, day_end_anchor)], [(now_min, day_end)], balance=0,
                    time_limit=req.time_limit, profile=t.profile, base_url=url,
                    locks=locks, base=None,
                    travel_buffer_pct=t.travel_buffer_pct,
                    travel_buffer_min=t.travel_buffer_min,
                    stop_buffer_min=t.stop_buffer_min,
                    # HYL-74 tier 2: the tail travels on this day's own stored mode
                    day_modes=([t.day_modes[req.day_index]]
                               if t.day_modes and req.day_index < len(t.day_modes) else None),
                    dates=[dates[req.day_index]] if dates else None)   # this day's own date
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
        "replanned": True,      # the stops no longer follow from each other (check.py)
        # HYL-74: the fresh tail's last leg decides the return mode (mixed days only)
        **({"return_mode": solved_day["return_mode"]} if "return_mode" in solved_day else {}),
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
    # The tail was solved with this day's pins, some of them perhaps saved since the last plan.
    now_pinned = {p["poi_id"] for p in result.get("solved_pins", [])}
    new_result["solved_pins"] = [
        p for p in _timed_pins([Lock(**lk) for lk in t.locks or []])
        if p["poi_id"] in now_pinned or p in old_result.get("solved_pins", [])]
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
    out = _trip_out(t, store.trip_stops(trip_id, db), db)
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
