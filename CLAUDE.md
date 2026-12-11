# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

A personal, time-aware trip planner: an LLM proposes places, the app *disposes* — it
produces a feasibility-checked schedule (opening hours + dwell + road travel time) and
the user stays in control via locks and re-optimizing, not re-prompting. FastAPI +
OR-Tools backend, vanilla-JS + Leaflet frontend, Postgres store, self-hosted routing.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt
```

The web app and MCP server require **Postgres** and a **routing engine** (Valhalla by
default). The standalone scripts (`table_matrix.py`, `plan.py`) only need the routing
engine.

## Running

```bash
# --- Database (required by the web app / MCP server) ---
docker compose up -d db                 # Postgres on :5432 (tripplanner/tripplanner)
alembic upgrade head                    # create schema (reads DATABASE_URL, default localhost)
.venv/bin/python scripts/migrate_json_to_db.py   # seed cities + POIs from data/*.json (idempotent)

# --- Web app + map UI at http://localhost:8000 ---
bash scripts/serve.sh                   # legacy single-city default (Kyoto, Valhalla :8002)
bash scripts/serve-city.sh denver       # an onboarded catalog city (points env at its engine)
ROUTING_ENGINE=osrm bash scripts/serve.sh        # use the OSRM fallback engine instead

# Raw uvicorn (what the scripts exec):
uvicorn --app-dir backend app.main:app --port 8000 --reload

# --- Full stack in containers (Postgres + 4 regional Valhalla + api) ---
docker compose up -d --build            # see docker-compose.yml header for the topology

# --- MCP server (stdio; from the backend/ dir because app uses relative imports) ---
cd backend && ../.venv/bin/python -m app.mcp_server
bash scripts/mcp-server.sh [city]       # launcher that also resolves a city's engine/base
```

## Routing engines

```bash
bash scripts/build_valhalla.sh                   # Kyoto/Kansai tileset -> Valhalla :8002
python scripts/onboard_city.py <city> [--rebuild]  # build+serve a catalog city (data/cities.json)
python scripts/build_engine.py <region> [--rebuild] # build a US census-region tileset (data/regions.json)
python scripts/table_matrix.py                   # smoke test: print the travel-time matrix
python scripts/plan.py --days 2                  # smoke test: solve an itinerary from the CLI
```

Onboarding builds are heavy and occasional: build **one region/city at a time** and
watch `docker stats`. See `scripts/build_engine.py` for why a single merged regional
PBF is used instead of multiple per-state extracts (multi-PBF crashes on border tiles,
valhalla/valhalla#3925).

Onboarding **inputs must match the tile footprint.** Geofabrik downloads go through
`curl` (follows redirects + retries) and an extract is **rejected if < 1 MB** — a wrong
region slug 302-redirects to an HTML page that otherwise fails cryptically deep in the
build. A **GTFS feed must stay inside the OSM extract** or tile-building segfaults on
out-of-footprint stops; hence the optional `route_types` trim on `cities.json` feeds
(`onboard_city.py:_trim`) and the preference for single-operator metros / whole-region
extracts.

**Two Valhalla images, on purpose** (don't "unify" them): `build_engine.py` (regional
engines) runs the **official `valhalla/valhalla` 3.7.0** (pinned digest) driven by
`scripts/valhalla_build.sh`, because the **gis-ops image** that `onboard_city.py` uses is
frozen at **3.5.1 and core-dumps building dense-metro tiles**. Transit must be built
`ingest_transit → convert_transit → build_tiles` (convert *before* build_tiles) or the
level-3 transit tiles end up empty.

## Migrations

```bash
alembic revision --autogenerate -m "msg"   # env.py reads metadata from app.models_db
alembic upgrade head
```

There is a **pure-unit `pytest` suite** (`backend/tests/`; dev deps in
`backend/requirements-dev.txt`) and **no linter configured**. The unit tests need no
Postgres / routing engine / network — every I/O seam is monkeypatched — and cover the
solver (TTDP + the four lock types + graceful infeasibility), the matrix cache key +
unreachable-arc repair, grounding, LLM-output parsing, and US-region resolution. The two
smoke scripts above remain the only thing exercising a *live* routing engine.

### Iterating + checking (no build step, no linter)
- Run the unit tests: `pytest` (or `.venv/bin/pytest`) from the repo root (config in
  `pyproject.toml`). They gate two ways: the Docker `test` stage
  (`docker build -f backend/Dockerfile --target test .`) and a local **pre-push** hook
  (install once per clone: `bash scripts/install-hooks.sh`). The default image build /
  `docker compose up -d --build api` does **not** run them — `runtime` is a separate lean
  stage with no pytest.
- Frontend edits are **live** (compose bind-mounts `frontend/` read-only). **Backend
  changes need `docker compose up -d --build api`** — which re-runs `alembic upgrade head`
  and **wipes the in-container `data/matrix_cache.json`** (it's `.dockerignore`d, not
  baked), i.e. a recreate forces a fresh travel-time matrix.
- Syntax-check the frontend (no host `node`): `docker run --rm -v "$PWD/frontend":/f:ro node:20-alpine node --check /f/app.js`.
- Quick backend check without the stack: `PYTHONPATH=backend .venv/bin/python -c "from app import main, store"` (engine/DB are lazy — imports don't connect). Full verification = curl the running api (no browser automation here).

## Architecture

### The grounding invariant (the core design rule)
"AI proposes, the app disposes." The LLM is an *idea generator that returns place names
only* — it must never supply coordinates or opening hours. This is enforced structurally,
not by convention: `llm.py` returns `ProposedPOI` (names + soft metadata, no hours),
`candidates.ground()` geocodes each name via Nominatim to get real coordinates (flagging
anything that doesn't resolve), and hours stay null until OSM/curation fills them. The
same invariant governs all three "add a place" front doors: the web `/suggest` flow, the
MCP `add_poi` tool (which refuses to accept hours at all), and manual add. When touching
this path, preserve it — don't let model output become a source of truth.

### Module seams (don't bypass these)
- **`engine.py`** is the *only* place that picks a routing backend (`ROUTING_ENGINE`:
  valhalla default | osrm). Everything else imports `table_durations`/`base_url` from
  `engine`, never from `valhalla.py`/`osrm.py` directly.
- **`store.py`** is the *only* module that knows how persistence works (Postgres via
  SQLAlchemy). Every other module passes a `city` slug + a `Session` (FastAPI
  `Depends(get_session)`, or `SessionLocal()` outside a request). Pydantic API models
  live in `models.py`; ORM models in `models_db.py`.
- **`main._solve()`** is the shared "solve + shape for the map" core; `_run` (base mode —
  one hotel) and `_run_route` (HYL-68 route mode — per-day start/end anchors) wrap it, behind
  `/plan`, `/replan`, `/plan-route`, and trip create/update/reoptimize. Changes to response
  shape go here. A route whose anchors/POIs cross regions is rejected via
  `places.region_for_points` (one regional engine can't route across regions yet).

### Solver (`solver.py`)
OR-Tools Tourist Trip Design Problem. Days are vehicles; each day has its **own start and
end anchor** (HYL-68) — `plan_trip(pois, matrix, day_anchors, …)` where `day_anchors` is a
`(start_node, end_node)` index pair per day (a single base is the special case where every
anchor shares the base's coords). Matrix layout: anchor/depot nodes `0..A-1`, then POIs;
co-located anchors are kept as distinct nodes (OR-Tools requires unique start/end indices).
Opening hours → time windows, dwell → service time, importance → drop-penalty (so low-value
POIs are shed when a day can't hold everything), `balance` → a count dimension that evens
stops across days. User edits are **locks** turned into hard constraints: `exclude` (drop),
`include` (must-visit, any day), `day` (must be on day N), `pin` (fixed arrival time).
Infeasible locks return a graceful `feasible:false` reason rather than throwing.
Two **contingency buffers** (HYL-72) reserve real schedule time: `stop_buffer_min` adds a
per-stop pad **inside the time callback only** — it pushes later arrivals without shrinking
opening-hours windows or the reported visit duration (so it's distinct from bumping `dwell`);
the per-leg **travel buffer** is folded into the matrix upstream (see `matrix.py`).
**Per-day travel modes** (HYL-74 tier 2): `plan_trip` optionally takes `day_matrices` — one
`{matrix_min, raw_matrix_min, mode_matrix}` per day, overriding the scalar matrix args — and
registers one travel/time callback pair per *distinct* matrix triple, bound per vehicle
(`SetArcCostEvaluatorOfVehicle` + `AddDimensionWithVehicleTransits`; the single-matrix solve
is the degenerate case and produces identical output). Days sharing a mode must share the
same matrix objects. The API takes `day_modes` (one profile per day, validated like
`day_windows`; None = trip-wide profile), persisted as a nullable JSON `trips.day_modes`.

### Travel-time matrix (`matrix.py`)
Builds the integer-minute matrix the solver consumes (anchor/depot nodes first, then POIs).
Cached on disk at `data/matrix_cache.json`, keyed by `sha1(coords + profile + base_url)`
so a different region/engine can't collide. For symmetric modes (foot/bicycle) a
one-directional unreachable arc is mirrored from its reverse so one bad OSM edge doesn't
strand a POI. Transit is special: Valhalla's matrix endpoint can't do multimodal, so the
matrix is assembled from per-pair `/route` calls at one representative departure time.
`inflate_travel()` optionally pads every *real* leg for contingency (HYL-72 travel buffer:
`× pct` and/or `+ floor_min`, leaving co-located and `UNREACHABLE` arcs untouched). It runs in
`main._solve` **after** the cache read and **before** the solve, so the padding feeds the
objective and the Time dimension — while the on-disk cache stays buffer-agnostic (the buffer
is never baked into `matrix_cache.json`). The solve runs on the inflated matrix but `plan_trip`
also receives the **raw** matrix (`raw_matrix_min`), so reporting splits the two (HYL-92):
`travel_min`/`total_travel_min` stay the honest road time while the reserved padding surfaces
as its own `buffer_min`/`total_buffer_min` (per stop: `travel_in` + `buffer_in`) — so "travel"
never silently includes slack. `stop_buffer_min` is separate again: it reserves time inside the
Time callback only and was never part of `travel_min`.

The **`mixed` profile** (HYL-74) is the element-wise min of the foot and transit matrices
(`get_mixed_matrix_min`; each half cached under its own key, the derived min not cached) plus
a parallel per-arc mode matrix. The solver consumes the min like any matrix and annotates each
stop's `mode_in` / each day's `return_mode` (keys absent for single-mode profiles); loaded
trips get them merged back from the `trips.result` snapshot (no `trip_stops` column — the
`buffer_in` precedent). Mode choice happens on the raw minutes, and `inflate_travel` is
monotonic, so the travel buffer can't flip a winner. Mixed is Valhalla-only: `main._solve`
422s it under OSRM (`osrm.py` carries import-safe seam stubs). `/route-geometry` accepts
per-day `leg_modes` and then returns `{segments: [{mode, path}, …]}` per day, each leg routed
with its own costing.

### Time-aware transit (`retime.py`, HYL-73)
The matrix prices every transit leg at ONE representative departure (`valhalla._depart`,
weekday 10:00), so after a **feasible** `transit`/`mixed` solve `main._solve` re-queries each
transit leg at its *actual* planned departure clock time (same service date) and attaches the
drift as `out["retiming"]` — per stop `arrival_retimed_hhmm`/`delta_min` + `closes`/`pin`
violations, per day the retimed return + day-end overrun (phase 1). Arrivals only ever shift
later (`max` with planned — pins/window-openings hold), the HYL-72 buffers absorb drift
before it shows, and a failed re-query silently keeps the matrix value. Under per-day modes
only transit/mixed days are re-timed (`day_modes` param). Live solve responses only —
deliberately NOT merged into `_trip_out` (stale drift misleads); it reappears on reoptimize.
The engine seam is `leg_seconds(a, b, depart_min)` (main builds it from
`engine.transit_route_seconds` + `engine.depart_date`); OSRM is gated off (no transit).

**Phase 2 (the re-solve loop in `main._solve`)**: when retiming shows violations or drift ≥
`RETIME_DELTA_OK_MIN` (env, default 5), `retime.apply_retimed_arcs` writes the chosen legs'
retimed minutes back over their matrix arcs (max rule — arcs never get faster, so values are
monotone and can't oscillate; a re-timed mixed arc reaching the foot time is clamped and its
mode flipped to foot) and the solve+retime repeats, up to `RETIME_MAX_RESOLVES` extra passes
(env, default 2; 0 disables the loop). Best solution wins (fewest violations, then least
drift) with solve 1 seeding it, so responses are never worse than the phase-1 report; fixed
point / infeasible re-solve / all-flipped-to-foot end the loop early. Raw+mode matrices are
copied before the first write (zero-buffer `inflate_travel` returns the raw object itself —
aliasing). Only *chosen* arcs are re-priced; unchosen arcs keep the representative estimate
(deliberate: ~stops+days `/route` calls per iteration instead of K×N² bucket matrices).
`retiming.iterations` = solves performed.

### Multi-city + regional engines
POIs/trips are scoped by `city_slug` in Postgres (composite PK `(city_slug, id)`), so
switching city is a query, not a process swap. Each city row carries a `region` that
selects a regional Valhalla URL (`data/regions.json`, or `VALHALLA_REGION_URL_TEMPLATE`
in compose); an unknown/None region falls back to `VALHALLA_URL` (the legacy/non-US
engine, e.g. Kyoto). Endpoints take a `?city=` param defaulting to `DEFAULT_CITY`.

### Saved trips (`trips` / `trip_stops`)
A solved itinerary can be saved as a **trip**: metadata (title, status, `start_date`) +
solve params + locks + the raw `_run` result, with each visit normalized into a
`trip_stops` row (composite PK `(trip_id, day_index, seq)`). Stops **snapshot**
name/lat/lon and keep `poi_id` as a *soft* reference (no FK), so a trip still renders
after a library POI is edited or deleted. A **route trip** (HYL-68, `mode="route"`) also
persists its per-day anchors (`trip_day_anchors`) + candidate pool (`trip_pois`, soft
`(city_slug, poi_id)` refs spanning towns) and solves through `_run_route`; a base trip
keeps its single `base_*` and solves through `_run`. Persisted solve params include the
HYL-72 buffer triple (`travel_buffer_pct`/`travel_buffer_min`/`stop_buffer_min`), so
`reoptimize` reproduces the same cushions. Because library ids are unique only
*within* a city but a route pool spans towns, `store.load_pois_by_refs` hands the solver
**city-qualified ids** (`"city:id"`, `store.pool_poi_id`) so a slug shared across cities
can't collide — route-mode stops/dropped and locks all speak that qualified id. API: `POST/GET/PUT/PATCH/DELETE /trips`
+ `POST /trips/{id}/reoptimize`; MCP adds `save_trip`/`save_route_trip`/`list_trips`/`get_trip`
plus `add_trip_poi`/`set_trip_pois`/`reoptimize_trip`. The frontend "Saved trips" panel loads
a trip back into the live planner (base or route — restoring controls, anchors, and locks).

### Trip companion (day-of execution — HYL-93/94/95/97/98)
The app also follows the traveler *during* a dated trip. Every clock/date is **naive
device-local** (the phone's clock is the truth; nothing is timezone-converted — a stored
09:00 means 09:00 wherever the trip happens). The pieces:
- **Per-stop progress** (HYL-93): `trip_stops.status` ∈ `planned | done | skipped`, set via
  `PATCH /trips/{id}/stops/{day_index}/{seq}` (MCP `mark_stop`). Distinct from the dead
  `POI.status` — progress is a fact about the visit on *this* trip. Statuses survive a full
  `/reoptimize` (carried by `poi_id` in `store.replace_trip_result`).
- **Mid-day replan** (HYL-94): `POST /trips/{id}/replan-day` (MCP `replan_day`) re-solves the
  REST of one day from `{now, lat?, lon?}` — done stops stay as fixed history, skipped stops
  become persisted `exclude` locks, and only that day's rows/result are swapped
  (`store.apply_day_replan`). It's a plain 1-day `_solve` (current position = start anchor,
  window `now → day_end`, stored HYL-72 buffers); the solver needed no changes. Position
  fallback: client coords → last done stop → day start anchor; a pinned stop whose time
  already passed is an actionable 422. `/reoptimize` stays the *planning* op — it rebuilds
  every day from stored params and discards a mid-day reflow (statuses survive).
- **Today panel** (HYL-95, frontend): appears when a *loaded saved trip's* dates include the
  device-local today — done/skip buttons, a now-line, per-stop Google Maps handoff links,
  Leaflet locate-me, "Replan from here" (geolocation, graceful no-coords fallback). It hides
  whenever the on-screen plan isn't the saved state (day/seq must address saved rows).
  `@media (max-width: 720px)` stacks map-over-sidebar for phone use.
- **Weekday hours** (HYL-97): `plan_trip(day_hour_keys=…)` resolves each POI's hours per day:
  `hours[key]` → `hours["default"]` → *closed that day* when the dict is weekday-curated
  (omit a key to say "closed Mondays"). Dated trips derive keys from `start_date`; undated
  solves pass None and keep the old default-entry behavior exactly.
- **ICS export** (HYL-98): `GET /trips/{id}/ics` — floating local-time VEVENTs, skipped stops
  omitted; 422 until the trip has a `start_date`.

### Frontend (`frontend/app.js`)
Single-file vanilla JS + Leaflet, no build step (compose mounts it read-only for live
edits). Edits are staged **locally** as locks and only sent to the server on
Re-optimize — `lastPlan` is re-rendered without a solve in between. All POI/LLM/Nominatim
strings are untrusted; route every interpolated value through `esc()` (or `textContent`)
before it reaches `innerHTML`/popups.
Route mode's candidate pool can span cities (HYL-79): a checklist in the route panel picks
which places' libraries feed the pool, and `poolItems()` unions them into the cross-city
`poi_refs` the backend already accepts (`store.load_pois_by_refs`). The pool is reconstructed
on load from the trip's city-qualified (`city:id`) stop/dropped ids — no backend change. Anchor
markers are built from each day's own start/end so disjoint legs (a day's start ≠ the prior
day's end, reachable via `/plan-route`/MCP) still render every node, not just a connected chain.

## Known inconsistencies (state of the migration)
- The store moved from per-city JSON files to Postgres, but `README.md` and some scripts
  (notably `scripts/plan.py`) still reference `data/pois.json` and predate the DB. The
  running web app and MCP server use `store.py` (Postgres); treat the DB as authoritative.
- `models_db.MatrixCache` (table `matrix_cache`) is defined and migrated but **unused** —
  the live cache is the `data/matrix_cache.json` file. Wiring it through the DB (which
  would also fix the file cache's read-modify-write race) is an open task.

## Config (env; `.env` is gitignored and auto-sourced by the serve scripts)
- `DATABASE_URL` — Postgres DSN (default `…@localhost:5432/tripplanner`).
- `ROUTING_ENGINE` (valhalla|osrm), `ROUTE_PROFILE` (default mode, foot; profiles:
  foot | car | bicycle | transit | mixed — mixed = per-leg walk-vs-transit, HYL-74;
  requests may also send per-day `day_modes`).
- `RETIME_MAX_RESOLVES`, `RETIME_DELTA_OK_MIN` — the HYL-73 phase-2 time-aware re-solve
  loop (extra solves cap, tolerated drift minutes; 0 resolves disables the loop).
- `VALHALLA_URL`, `VALHALLA_REGION_HOST`/`VALHALLA_REGION_URL_TEMPLATE`,
  `VALHALLA_SNAP_RADIUS`, `VALHALLA_DEPART` (transit departure).
- `LLM_PROVIDER` (openai|anthropic), `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL` — one
  httpx client drives any OpenAI-compatible endpoint (OpenAI/Groq/Together/Ollama) plus
  Anthropic. No key → `/suggest` returns a clear 503; everything else works.
- `DEFAULT_CITY`, `BASE_LAT/BASE_LON/BASE_NAME`, `CITY_LABEL` — the active-city bootstrap
  for the un-parameterized endpoints (set by `serve-city.sh`).
