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

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import places, store
from .candidates import ground
from .db import get_session
from .engine import (DEFAULT_PROFILE, ROUTING_ENGINE, base_url as engine_base_url,
                     depart_date as engine_depart_date,
                     route_geometry as engine_route_geometry,
                     route_geometry_segments as engine_route_geometry_segments,
                     table_durations, to_minutes,
                     transit_route_seconds as engine_transit_route_seconds)
from .geocode import reverse as geocode_reverse, search as geocode_search
from .llm import LLMNotConfigured, propose_candidates
from .matrix import get_matrix_min, get_mixed_matrix_min, inflate_travel
from .models import DayAnchor, DayWindow, Lock, POICreate, SuggestRequest
from .retime import apply_retimed_arcs, retime_plan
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


def _solve(pois, anchors, day_windows, balance, time_limit, profile, base_url, locks, base,
           travel_buffer_pct=0, travel_buffer_min=0, stop_buffer_min=0, day_modes=None) -> dict:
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
    modes = day_modes or [profile or DEFAULT_PROFILE] * len(anchors)
    # HYL-74 `mixed` must branch BEFORE get_matrix_min: an unknown profile would fall
    # through valhalla.costing_for's pedestrian default and silently cache a foot
    # matrix under a "mixed" key. One matrix per DISTINCT mode — days sharing a mode
    # share the same objects (the solver dedups by identity), and each source matrix
    # is already disk-cached per profile.
    if "mixed" in modes and ROUTING_ENGINE == "osrm":
        raise HTTPException(status_code=422,
                            detail="The mixed walk+transit profile needs the Valhalla engine.")
    try:
        mats = {}
        for m in dict.fromkeys(modes):
            if m == "mixed":
                mm, mo = get_mixed_matrix_min(coords, cache_path=str(CACHE_PATH),
                                              base_url=base_url)
            else:
                mm = get_matrix_min(coords, profile=m, cache_path=str(CACHE_PATH),
                                    base_url=base_url)
                mo = None
            # Pad every leg for contingency (kept out of the on-disk cache so it stays
            # buffer-agnostic). The solve runs on the inflated matrix, but the raw one is
            # handed alongside so reporting can split real travel from the reserved buffer
            # (HYL-92). For mixed, modes were decided on the raw min — inflation is
            # monotonic, so it can't flip which mode won an arc.
            mats[m] = {"raw": mm, "mode": mo,
                       "inflated": inflate_travel(mm, travel_buffer_pct, travel_buffer_min)}
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Routing engine unreachable: {exc}") from exc

    # API honesty: in a city with no usable transit the mixed min-matrix IS the foot
    # matrix, and a "mixed" plan is silently pure walking. The frontend gates the option
    # per city, but API/MCP callers deserve a signal (never let an approximation
    # masquerade). Not a 422 — the plan is still valid, just not what the name implies.
    mixed_all_foot = "mixed" in mats and not any(
        c == "transit" for row in mats["mixed"]["mode"] for c in row)

    def solve() -> dict:
        if day_modes:
            day_matrices = [{"matrix_min": mats[m]["inflated"], "raw_matrix_min": mats[m]["raw"],
                             "mode_matrix": mats[m]["mode"]} for m in modes]
            return plan_trip(pois, None, day_anchors, day_windows, time_limit, balance=balance,
                             locks=locks, stop_buffer_min=stop_buffer_min,
                             day_matrices=day_matrices)
        m0 = mats[modes[0]]                   # scalar profile: today's exact single-matrix path
        return plan_trip(pois, m0["inflated"], day_anchors, day_windows, time_limit,
                         balance=balance, locks=locks, stop_buffer_min=stop_buffer_min,
                         raw_matrix_min=m0["raw"], mode_matrix=m0["mode"])

    def stop_out(s: dict) -> dict:
        p = by_id[s["poi_id"]]
        return {
            **s, "lat": p.lat, "lon": p.lon,
            "arrival_hhmm": min_to_hhmm(s["arrival"]),
            "departure_hhmm": min_to_hhmm(s["departure"]),
        }

    def shape(res: dict) -> dict:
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
                    # HYL-74: the mode of the leg to the day's end anchor (mixed profile only)
                    **({"return_mode": d["return_mode"]} if "return_mode" in d else {}),
                    # HYL-74 tier 2: this day's own travel mode (only when day_modes were given)
                    **({"mode": modes[i]} if day_modes else {}),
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
        if base is not None:                  # base trips still expose a single "base"
            out["base"] = {"lat": base[0], "lon": base[1]}
        if mixed_all_foot:
            out["warnings"] = ["No usable transit found here — every mixed leg falls "
                               "back to walking."]
        return out

    out = shape(solve())

    # HYL-73 phase 1: the matrix priced every transit leg at ONE representative departure;
    # re-query each transit leg at its actual planned clock time and surface the drift as
    # a parallel view + warnings. Best-effort and Valhalla-only (OSRM has no transit);
    # canonical numbers stay untouched. Gated per day under day_modes (HYL-74 tier 2):
    # only transit/mixed days are re-timed.
    if not (out["feasible"] and any(m in ("transit", "mixed") for m in modes)
            and ROUTING_ENGINE != "osrm"):
        return out

    def leg_seconds(a, b, depart_min):
        depart = _retime_depart_iso(depart_min)
        if depart is None:
            return None
        return engine_transit_route_seconds(a, b, base_url, depart)

    pins = {lk.poi_id: hhmm_to_min(lk.time) for lk in locks
            if lk.type == "pin" and lk.time}

    def retime(o: dict) -> dict | None:
        return retime_plan(o["days"], day_windows, by_id, pins,
                           stop_buffer_min=stop_buffer_min, leg_seconds=leg_seconds,
                           day_modes=modes if day_modes else None)

    retiming = retime(out)
    if retiming is None:
        return out

    # HYL-73 phase 2: feed the retimed leg minutes BACK into the matrix and re-solve, so
    # the schedule (order + drops) adapts to real departure-time transit — not just the
    # report. Solution-leg re-pricing: only chosen arcs are updated (max rule — arcs never
    # get faster), unchosen arcs keep the representative estimate; iterate to a cap and
    # keep the best solution seen (fewest violations, then least drift). Solve 1 seeds
    # `best`, so the response is never worse than the phase-1 output.
    def max_delta(rt: dict) -> int:
        return max([s["delta_min"] for d in rt["days"] for s in d["stops"]]
                   + [d["return_delta_min"] for d in rt["days"]], default=0)

    def score(rt: dict) -> tuple[int, int]:
        return (rt["violations"],
                sum(s["delta_min"] for d in rt["days"] for s in d["stops"])
                + sum(d["return_delta_min"] for d in rt["days"]))

    node_of = {p.id: 2 * len(anchors) + k for k, p in enumerate(pois)}
    transit_modes = [m for m in dict.fromkeys(modes) if m in ("transit", "mixed")]
    foot_matrix = None                        # the mixed clamp's reference; a free cache hit
    best = (out, retiming)
    resolves = 0
    copied = False
    while (retiming["violations"] > 0 or max_delta(retiming) >= RETIME_DELTA_OK_MIN) \
            and resolves < RETIME_MAX_RESOLVES:
        if not copied:
            # Defensive copies before the first write: with zero buffers inflate_travel
            # returns the raw object itself, and the raw/mode matrices must not leak
            # retimed values outside this solve.
            for m in transit_modes:
                mats[m]["raw"] = [row[:] for row in mats[m]["raw"]]
                if mats[m]["mode"] is not None:
                    mats[m]["mode"] = [row[:] for row in mats[m]["mode"]]
            copied = True
        if "mixed" in transit_modes and foot_matrix is None:
            foot_matrix = get_matrix_min(coords, profile="foot", cache_path=str(CACHE_PATH),
                                         base_url=base_url)
        changed = 0
        for m in transit_modes:
            # Each day's legs write into ITS mode's matrix; a synthetic gate keeps the
            # other entries' days out (their mode string won't pass the transit check).
            gate = [dm if dm == m else "foot" for dm in modes] if day_modes else None
            changed += apply_retimed_arcs(
                mats[m]["raw"], retiming["days"], out["days"], node_of, day_anchors,
                day_modes=gate,
                foot=foot_matrix if m == "mixed" else None,
                mode_matrix=mats[m]["mode"])
        if changed == 0:                      # fixed point — nothing new learned
            break
        for m in transit_modes:
            mats[m]["inflated"] = inflate_travel(mats[m]["raw"],
                                                 travel_buffer_pct, travel_buffer_min)
        out2 = shape(solve())
        resolves += 1
        if not out2["feasible"]:              # slower arcs broke a lock — keep best
            break
        rt2 = retime(out2)
        if rt2 is None:                       # e.g. every leg flipped to foot — perfect
            best = (out2, None)
            break
        if score(rt2) < score(best[1]):
            best = (out2, rt2)
        out, retiming = out2, rt2             # continue from the newest state

    out, retiming = best
    if retiming is not None:
        retiming["iterations"] = 1 + resolves   # total solves this response reflects
        out["retiming"] = retiming
    return out


def _run(city, db, days, start, end, base_lat, base_lon, balance, time_limit, profile, locks,
         day_windows=None, buffers=(0, 0, 0), day_modes=None) -> dict:
    """Base-mode solve: one hotel — every day starts and ends at the base. `day_windows`
    (per-day (start_min, end_min)) defaults to the scalar start/end repeated for every day.
    `buffers` is the HYL-72 (travel_pct, travel_min, stop_min) contingency triple;
    `day_modes` the validated HYL-74 per-day profile list (None = scalar profile)."""
    pois = list(store.load_pois(city, db).values())
    anchors = [((base_lat, base_lon, None), (base_lat, base_lon, None)) for _ in range(days)]
    win = day_windows or _day_windows_min([], start, end, days)   # validates scalar start/end
    return _solve(pois, anchors, win, balance, time_limit,
                  profile, _engine_url(city, db), locks, base=(base_lat, base_lon),
                  travel_buffer_pct=buffers[0], travel_buffer_min=buffers[1],
                  stop_buffer_min=buffers[2], day_modes=day_modes)


def _run_route(pois, anchors, start, end, balance, time_limit, profile, locks,
               day_windows=None, buffers=(0, 0, 0), day_modes=None) -> dict:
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
                  stop_buffer_min=buffers[2], day_modes=day_modes)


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
                _day_modes(req.day_modes, req.days))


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
                      _day_modes(req.day_modes, len(req.day_anchors)))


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
                detail="Route must lie within one supported US region "
                       "(cross-region routing isn't supported yet).")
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
        rd_stops = rd.get("stops", [])

        def stop_dict(si: int, s) -> dict:
            out = {
                "poi_id": s.poi_id, "name": s.name, "lat": s.lat, "lon": s.lon,
                "dwell": s.dwell_min, "travel_in": s.travel_in_min,
                "arrival": s.arrival_min, "departure": s.departure_min,
                "arrival_hhmm": min_to_hhmm(s.arrival_min),
                "departure_hhmm": min_to_hhmm(s.departure_min),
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
        })
    out = {
        **_trip_summary(t, sum(len(d["stops"]) for d in days)),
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
    dm = _day_modes(req.day_modes, len(req.day_anchors))
    result = req.result
    # Solve now (this is where the within-region guard runs); a client-supplied result is
    # trusted as-is — same as base mode — since it came from a prior region-checked solve.
    if result is None:   # the server's plan is the source of truth
        result = _run_route(pois, anchors, req.start, req.end, req.balance, req.time_limit,
                            req.profile, req.locks, win, buffers, dm)
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — nothing saved: {result.get('reason')}")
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
    dm = _day_modes(req.day_modes, req.days)
    result = req.result
    if result is None:   # solve now — the server's plan is the source of truth
        result = _run(req.city, db, req.days, req.start, req.end, base_lat, base_lon,
                      req.balance, req.time_limit, req.profile, req.locks, win, buffers, dm)
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — nothing saved: {result.get('reason')}")
    meta = dict(title=req.title, status=req.status, notes=req.notes, start_date=req.start_date,
                num_days=req.days, day_windows=[list(w) for w in win], day_modes=dm,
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
    dm = _day_modes(req.day_modes, req.days)
    result = req.result
    if result is None:
        result = _run(t.city_slug, db, req.days, req.start, req.end, base_lat, base_lon,
                      req.balance, req.time_limit, req.profile, req.locks, win, buffers, dm)
        if not result.get("feasible", True):
            raise HTTPException(status_code=422,
                                detail=f"Solve infeasible — trip unchanged: {result.get('reason')}")
    meta = dict(title=req.title, status=req.status, notes=req.notes, start_date=req.start_date,
                num_days=req.days, day_windows=[list(w) for w in win], day_modes=dm,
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
    dm = t.day_modes or None                                  # HYL-74: stored per-day modes
    if t.mode == "route":
        rows = store.load_day_anchors(t.id, db)
        anchors = [((r.start_lat, r.start_lon, r.start_name), (r.end_lat, r.end_lon, r.end_name))
                   for r in rows]
        result = _run_route(store.load_trip_pool(t.id, db), anchors, s_hhmm, e_hhmm,
                            t.balance, time_limit, t.profile, locks, win, buffers, dm)
    else:
        result = _run(t.city_slug, db, t.num_days, s_hhmm, e_hhmm, t.base_lat, t.base_lon,
                      t.balance, time_limit, t.profile, locks, win, buffers, dm)
    if not result.get("feasible", True):
        raise HTTPException(status_code=422,
                            detail=f"Re-solve infeasible — trip unchanged: {result.get('reason')}")
    store.replace_trip_result(t, result, db)
    return _trip_out(t, store.trip_stops(trip_id, db))


@app.delete("/trips/{trip_id}")
def remove_trip(trip_id: int, db: Session = Depends(get_session)) -> dict:
    if not store.delete_trip(trip_id, db):
        raise HTTPException(status_code=404, detail=f"No trip {trip_id}")
    return {"ok": True, "deleted": trip_id}


# Static frontend (declared last so it doesn't shadow the API routes above).
app.mount("/", StaticFiles(directory=str(FRONTEND), html=True), name="frontend")
