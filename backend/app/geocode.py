"""Thin Nominatim (OpenStreetMap) geocoding client.

Powers the two "add a POI" entry points: forward geocoding (search box: text →
places) and reverse geocoding (map click: a point → a name to prefill).

Proxied server-side on purpose — Nominatim's usage policy wants a valid,
identifying User-Agent and only light traffic, neither of which a browser can
reliably supply. Same thin-client shape as osrm.py. Config:

    NOMINATIM_URL   default https://nominatim.openstreetmap.org
    NOMINATIM_UA    a contactable User-Agent (Nominatim asks callers to identify)

Every record also carries the place's OSM id and, when OSM has readable ones, its opening
hours (HYL-344). `lookup` reads known places again by that id.
"""

import math
import os
from collections.abc import Sequence

import httpx

from .hours import readable_rule

DEFAULT_NOMINATIM_URL = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org")
USER_AGENT = os.environ.get("NOMINATIM_UA", "trip-planner/0.1 (personal use)")
LOOKUP_MAX = 50         # places per /lookup call, Nominatim's limit
NEAR_DEG = 0.01         # about 1 km: how far `search(near=...)` looks
_OSM_TYPES = {"node": "N", "way": "W", "relation": "R"}


def _norm(item: dict) -> dict:
    """Reduce a Nominatim record to what the add form needs."""
    return {
        "name": item.get("name") or item.get("display_name", "").split(",")[0],
        "display_name": item.get("display_name", ""),
        "lat": float(item["lat"]),
        "lon": float(item["lon"]),
        "osm_ref": _osm_ref(item),
        "hours_rule": readable_rule((item.get("extratags") or {}).get("opening_hours")),
    }


def _osm_ref(item: dict) -> str | None:
    """The record's OSM id, such as "W123"."""
    kind = _OSM_TYPES.get(item.get("osm_type"))
    return f"{kind}{item['osm_id']}" if kind and item.get("osm_id") else None


def search(q: str, limit: int = 5, base_url: str = DEFAULT_NOMINATIM_URL,
           near: tuple[float, float] | None = None) -> list[dict]:
    """Forward geocode: free text → up to `limit` candidate places. `near` = (lat, lon) keeps
    it to places around that point, and adds `names`: every name OSM has for each, in any
    language."""
    params = {"q": q, "format": "jsonv2", "limit": limit, "addressdetails": 0, "extratags": 1}
    if near:
        lat, lon = near
        wide = NEAR_DEG / max(0.1, math.cos(math.radians(lat)))
        params |= {"viewbox": f"{lon - wide},{lat - NEAR_DEG},{lon + wide},{lat + NEAR_DEG}",
                   "bounded": 1, "namedetails": 1}
    resp = httpx.get(
        f"{base_url}/search",
        params=params,
        headers={"User-Agent": USER_AGENT},
        timeout=10.0,
    )
    resp.raise_for_status()
    return [{**_norm(it), **({"names": list((it.get("namedetails") or {}).values())} if near else {})}
            for it in resp.json()]


def lookup(refs: Sequence[str], base_url: str = DEFAULT_NOMINATIM_URL) -> dict[str, dict]:
    """Places by OSM id ("W123"), at most LOOKUP_MAX of them, keyed by that id. An id OSM no
    longer has is left out."""
    resp = httpx.get(
        f"{base_url}/lookup",
        params={"osm_ids": ",".join(refs), "format": "jsonv2", "extratags": 1},
        headers={"User-Agent": USER_AGENT},
        timeout=20.0,
    )
    resp.raise_for_status()
    return {p["osm_ref"]: p for p in map(_norm, resp.json()) if p["osm_ref"]}


def reverse(lat: float, lon: float, base_url: str = DEFAULT_NOMINATIM_URL,
            detail: bool = False) -> dict:
    """Reverse geocode: a clicked point → a single named place.

    Falls back to the clicked coordinates with an empty name when Nominatim has
    nothing there (e.g. open water) so the add form can still proceed.

    `detail=True` also requests structured address fields and returns them under
    an `address` key (e.g. `ISO3166-2-lvl4` / `state`) — used by places.py to map
    a base coordinate to its region. The default stays lean for the add form.
    """
    params = {"lat": lat, "lon": lon, "format": "jsonv2", "extratags": 1}
    if detail:
        params["addressdetails"] = 1
    resp = httpx.get(
        f"{base_url}/reverse",
        params=params,
        headers={"User-Agent": USER_AGENT},
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        return {"name": "", "display_name": "", "lat": lat, "lon": lon,
                "osm_ref": None, "hours_rule": None,
                **({"address": {}} if detail else {})}
    out = _norm(data)
    if detail:
        out["address"] = data.get("address", {})
    return out
