#!/usr/bin/env python3
"""Record a city's real travel times so the solver tests can use them offline (HYL-345).

Run once on the machine with the routing engines, from the repo root:

    .venv/bin/python scripts/record_trip.py denver --region west

It reads only committed, public data (the city's base in data/cities.json and its places
in data/pois.<city>.json as they were before HYL-345), never the database or saved trips. It asks the running engine
for travel times, plans each test trip with the solver as it was before HYL-345 (from git
history) to have something to compare with, and writes
backend/tests/fixtures/recorded/<city>.json. It changes nothing else: data/matrix_cache.json
is neither read nor written. Commit the new file; test_recorded_trips.py picks it up.
"""

import argparse
import json
import subprocess
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import httpx  # noqa: E402

from app import engine  # noqa: E402
from app.matrix import get_matrix_min  # noqa: E402
from app.models import POI, Hours  # noqa: E402

RECORDED = ROOT / "backend" / "tests" / "fixtures" / "recorded"
SOLVER_BEFORE = "7b78a5e"        # main just before HYL-345
PROFILES = ("foot", "car", "transit")
DAYS = 3
WINDOW = (540, 1140)             # 09:00-19:00
START_DATE = "2027-03-01"        # a made-up trip on a Monday, so the weekday keys below are mon, tue, wed
WEEKDAYS = ("mon", "tue", "wed")


class PlaceBefore(POI):
    """A place with the hours format of that time, which the solver before HYL-345 reads."""
    hours: dict[str, Hours] | None = None


def file_before(path: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), "show", f"{SOLVER_BEFORE}:{path}"],
                          check=True, capture_output=True, text=True).stdout


def solver_before():
    """plan_trip as it was before HYL-345, loaded from git history."""
    source = file_before("backend/app/solver.py")
    module = types.ModuleType("app.solver_before")
    module.__package__ = "app"
    exec(source, module.__dict__)
    return module.plan_trip


def with_closed_days(places: list[dict]) -> list[dict]:
    """The same places, each one with hours closed on one of the three days in turn. These
    closures are made up for the test; the travel times are the real part."""
    out, turn = [], 0
    for p in places:
        if p["hours"]:
            opening = next(iter(p["hours"].values()))
            p = {**p, "hours": {d: opening for i, d in enumerate(WEEKDAYS) if i != turn % DAYS}}
            turn += 1
        out.append(p)
    return out


def nodes_to_trip(minutes: list[list[int]]) -> list[list[int]]:
    """A recorded [base, *places] matrix laid out as plan_trip wants it: two base nodes
    per day, then the places."""
    order = [0] * (2 * DAYS) + list(range(1, len(minutes)))
    return [[minutes[i][j] for j in order] for i in order]


def record(base: dict, places: list[dict], minutes: dict[str, list[list[int]]], plan_before) -> dict:
    trips = []
    for profile, matrix in minutes.items():
        for name, start_date, trip_places in (
                ("same hours every day", None, places),
                ("closed days, Monday to Wednesday", START_DATE, with_closed_days(places))):
            pois = [PlaceBefore(**p) for p in trip_places]
            res = plan_before(pois, nodes_to_trip(matrix), [(2 * i, 2 * i + 1) for i in range(DAYS)],
                              [WINDOW] * DAYS, time_limit_s=3, balance=5,
                              day_hour_keys=list(WEEKDAYS) if start_date else None)
            trips.append({
                "name": name, "profile": profile, "start_date": start_date, "days": DAYS,
                "window": list(WINDOW), "places": trip_places,
                "before": {"stops": sum(len(d["stops"]) for d in res["days"]),
                           "travel_min": res["total_travel_min"]}})
    return {"solver_before": SOLVER_BEFORE, "base": base, "minutes": minutes, "trips": trips}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("city", help="a city with data/pois.<city>.json, for example denver")
    ap.add_argument("--region", help="the engine's region in data/regions.json, for example west")
    ap.add_argument("--engine-url", help="use this routing engine instead, for example http://localhost:8004")
    args = ap.parse_args()

    base = json.loads((ROOT / "data" / "cities.json").read_text())[args.city]["base"]
    seed = json.loads(file_before(f"data/pois.{args.city}.json"))
    places = [{"id": pid, "name": p["name"], "lat": p["lat"], "lon": p["lon"],
               "dwell_min": p["dwell_min"], "importance": p["importance"], "hours": p.get("hours")}
              for pid, p in seed.items()]
    coords = [(base["lat"], base["lon"])] + [(p["lat"], p["lon"]) for p in places]

    minutes = {}
    for profile in PROFILES:
        url = args.engine_url or engine.base_url(profile, region=args.region)
        print(f"{profile}: {len(coords)} places from {url} ...", flush=True)
        try:
            minutes[profile] = get_matrix_min(coords, profile=profile, base_url=url)
        except (httpx.HTTPError, ValueError) as exc:
            print(f"  skipped: {exc}")
    if "foot" not in minutes:
        sys.exit("No walking times, so nothing was written. Is the routing engine running?")

    RECORDED.mkdir(parents=True, exist_ok=True)
    out = RECORDED / f"{args.city}.json"
    out.write_text(json.dumps(record(base, places, minutes, solver_before()), indent=1) + "\n")
    print(f"Wrote {out.relative_to(ROOT)}. Now run: .venv/bin/pytest -q backend/tests/test_recorded_trips.py")


if __name__ == "__main__":
    main()
