"""Shared fixtures/helpers for the pure-unit suite.

Everything here is offline: no Postgres, no routing engine, no network. Solver tests
build POIs and integer-minute matrices by hand; I/O seams are monkeypatched in the
individual test modules.
"""

import functools

import pytest

from app import main, solver
from app.check import Travel, check_plan
from app.models import POI, Hours


def checked(plan_trip):
    """`plan_trip`, failing the test when the independent checker (HYL-346) rejects a plan
    the solver calls feasible. The matrices a test hands the solver are its travel times."""
    @functools.wraps(plan_trip)
    def plan(pois, matrix_min, day_anchors, day_windows, *args, **kw):
        res = plan_trip(pois, matrix_min, day_anchors, day_windows, *args, **kw)
        if res["feasible"]:
            per_day = [d["matrix_min"] for d in kw.get("day_matrices") or []] \
                or [matrix_min] * len(day_anchors)
            first_poi = 1 + max(max(pair) for pair in day_anchors)
            problems = check_plan(
                res["days"], day_windows, kw.get("poi_windows") or {},
                travel=Travel([{"any": m} for m in per_day],
                              {p.id: first_poi + k for k, p in enumerate(pois)}, day_anchors),
                stop_buffer_min=kw.get("stop_buffer_min", 0),
                dwell={p.id: p.dwell_min for p in pois}, locks=kw.get("locks") or [])
            assert problems == []
        return res
    return plan


@pytest.fixture(autouse=True)
def every_plan_is_checked(request, monkeypatch):
    """Put the checker behind every solve in the suite, direct or through main."""
    for module in (request.module, main):
        if getattr(module, "plan_trip", None) is solver.plan_trip:
            monkeypatch.setattr(module, "plan_trip", checked(solver.plan_trip))


def make_poi(
    poi_id: str,
    *,
    name: str | None = None,
    importance: float = 0.5,
    dwell_min: int = 60,
    hours: dict | None = None,
    lat: float = 0.0,
    lon: float = 0.0,
) -> POI:
    """Build a models.POI for solver tests. `hours` accepts either Hours objects or
    plain {"open": "HH:MM", "close": "HH:MM"} dicts, e.g. {"default": {...}}."""
    parsed = None
    if hours is not None:
        parsed = {
            k: v if isinstance(v, Hours) else Hours(**v)
            for k, v in hours.items()
        }
    return POI(
        id=poi_id, name=name or poi_id, lat=lat, lon=lon,
        importance=importance, dwell_min=dwell_min, hours=parsed,
    )


def matrix_from_positions(positions: list[float], gap: int = 10) -> list[list[int]]:
    """Symmetric integer-minute matrix from 1-D positions: travel(i, j) = |posᵢ-posⱼ|*gap."""
    return [[int(abs(a - b) * gap) for b in positions] for a in positions]


def uniform_windows(num_days: int, start: int = 540, end: int = 1140) -> list[tuple[int, int]]:
    """A `day_windows` list (HYL-69) where every day shares one (start, end) window —
    the same-hours-every-day case. Defaults to 09:00-19:00."""
    return [(start, end)] * num_days


def base_line(num_days: int, poi_positions: list[float], gap: int = 10,
              start: int = 540, end: int = 1140):
    """(day_anchors, day_windows, matrix) for a single-base trip on a line: the base
    (position 0) duplicated into 2*num_days co-located anchor nodes, then POIs at
    `poi_positions` (same order as the `pois` list passed to plan_trip), plus a uniform
    per-day window list. Mirrors how main._run lays out a base-mode solve — every day
    starts and ends at the base, with the same hours unless overridden."""
    day_anchors = [(2 * i, 2 * i + 1) for i in range(num_days)]
    positions = [0.0] * (2 * num_days) + list(poi_positions)
    return day_anchors, uniform_windows(num_days, start, end), matrix_from_positions(positions, gap)
