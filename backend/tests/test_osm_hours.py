"""Opening hours from OpenStreetMap (HYL-344): what the geocoder brings back, adding places,
refreshing them, and the migration that turned the old hours into rules. Nominatim is faked."""

import importlib.util
import itertools
import json
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app import candidates, geocode, main, mcp_server, models_db, osm_hours, store
from app.hours import open_intervals, readable_rule, same_rule, typical_intervals
from app.models import POICreate, ProposedPOI
from tests.test_companion import _base_trip, _zero_matrix, db  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
MONDAY = date(2027, 3, 1)
NOT_MONDAYS = "Tu-Su 10:00-17:00"
DAILY = "Mo-Su 09:00-17:00"


def record(name, osm_id=1, hours=None, lat=39.7, lon=-104.9, kind="way", **extra):
    """A Nominatim record as the API sends it."""
    return {"osm_type": kind, "osm_id": osm_id, "name": name, "display_name": f"{name}, Denver",
            "lat": str(lat), "lon": str(lon),
            "extratags": {"opening_hours": hours} if hours else None, **extra}


class FakeOsm:
    """Answers geocode's calls from a list of records and keeps what was asked."""
    def __init__(self):
        self.records, self.asked, self.down = [], [], False

    def get(self, url, params, headers, timeout):
        self.asked.append((url.rsplit("/", 1)[1], params))
        request = httpx.Request("GET", url)
        if self.down:
            raise httpx.ConnectError("no network", request=request)
        what = self.asked[-1][0]
        if what == "lookup":
            ids = params["osm_ids"].split(",")
            found = [r for r in self.records if geocode._osm_ref(r) in ids]
        elif what == "search":
            found = [r for r in self.records if r["name"].lower() in params["q"].lower()
                     or params["q"].lower() in r["name"].lower()][:params["limit"]]
        else:
            found = self.records[0] if self.records else {"error": "Unable to geocode"}
        return httpx.Response(200, json=found, request=request)

    def calls(self, what):
        return [p for w, p in self.asked if w == what]


@pytest.fixture
def osm(monkeypatch):
    fake = FakeOsm()
    monkeypatch.setattr(geocode.httpx, "get", fake.get)
    monkeypatch.setattr(osm_hours.time, "sleep", lambda s: None)
    return fake


@pytest.fixture
def denver(db):  # noqa: F811
    store.add_city("Denver", 39.75, -104.99, "west", db)
    return db


def add(db, name, **fields):  # noqa: F811
    return store.add_poi("denver", POICreate(name=name, lat=39.7, lon=-104.9, **fields), db)


def refresh(db, **req):  # noqa: F811
    return main.refresh_hours(main.HoursRefresh(**{"city": "denver", **req}), db)


def hours_of(db, poi_id):  # noqa: F811
    p = store.load_pois("denver", db)[poi_id]
    return p.hours_rule, p.hours_source


def names(entries):
    return sorted(((e["name"], e["was"], e["now"]) for e in entries), key=lambda e: e[0])


# --- rules ---------------------------------------------------------------------

@pytest.mark.parametrize("text, rule", [
    ("Tu-Su 10:00-17:00", "Tu-Su 10:00-17:00"),
    ("  Tu-Su  10:00-17:00\n", "Tu-Su 10:00-17:00"),
    ('"by appointment"', '"by appointment"'),
    (None, None), ("", None), ("  ", None),
    ("call us", None),
    ('Mo "' + "x" * 260 + '"', None),
    ('Mo-Su 09:00-17:00 "a\x00b"', None),        # Postgres can't store it
])
def test_only_readable_rules_are_stored(text, rule):
    assert readable_rule(text) == rule


@pytest.mark.parametrize("text, rule", [
    ("Mo-Th, Sa, Su 10:00-17:00; Fr 10:00-20:00", "Mo-Th,Sa,Su 10:00-17:00; Fr 10:00-20:00"),
    ("Mo , We 10:00-12:00, 14:00-17:00", "Mo,We 10:00-12:00, 14:00-17:00"),
    ("Mo-Fr 09:00-17:00; PH, Sa, Su off", "Mo-Fr 09:00-17:00; PH,Sa,Su off"),
    ("Mo-We 10:00-17:00, Th, Fr 10:00-20:00", "Mo-We 10:00-17:00, Th,Fr 10:00-20:00"),
    ("Jan-Mar, Jun Mo, We 10:00-12:00", "Jan-Mar,Jun Mo,We 10:00-12:00"),
    ("Mo[1, 3] 10:00-12:00", "Mo[1,3] 10:00-12:00"),
    ("Mo-Fr, 10:00-17:00", "Mo-Fr 10:00-17:00"),
    ("Tu-Su 10:00-17:00; Mo[1, 3], Dec 25 off", "Tu-Su 10:00-17:00; Mo[1,3] off; Dec 25 off"),
    ("Tu-Su 10:00-17:00; week 9, 11, PH off", "Tu-Su 10:00-17:00; week 9,11 off; PH off"),
    ("Mo-Su 10:00-17:00; Mo, off", "Mo-Su 10:00-17:00; Mo off"),
    # days the parser can't join
    ("Tu-Su 10:00-17:00; Dec 25, PH off", "Tu-Su 10:00-17:00; Dec 25 off; PH off"),
    ("Mo-Su 10:00-17:00; PH, easter off", "Mo-Su 10:00-17:00; PH off; easter off"),
    ("Tu-Su 10:00-17:00, Dec 25, PH 12:00-13:00, 14:00-15:00",
     "Tu-Su 10:00-17:00, Dec 25 12:00-13:00, 14:00-15:00, PH 12:00-13:00, 14:00-15:00"),
    ("Dec 24, Su (sunrise+01:00)-12:00", "Dec 24 (sunrise+01:00)-12:00; Su (sunrise+01:00)-12:00"),
    ("Apr-Sep Mo-Su 10:00-18:00, Oct-Mar, Tu-Su 10:00-16:00",
     "Apr-Sep Mo-Su 10:00-18:00, Oct-Mar Tu-Su 10:00-16:00"),
    # each part has its own hours, state or note: not a list
    *((r, r) for r in ("Mo-Fr 10:00-17:00, Sa 10:00-14:00", "Mo off, Tu 10:00-17:00",
                       "Mo-Fr sunrise-sunset, Sa 10:00-14:00", "24/7, Mo off",
                       'Mo-Su "by appointment, or call", Sa 10:00-14:00')),
])
def test_a_spaced_list_of_days_is_one_list(text, rule):
    """The parser reads "Mo, We 10:00-17:00" as open all of Monday."""
    assert readable_rule(text) == rule


@pytest.mark.parametrize("text", ["Tu-Su 10:00-17:00; Dec 25, PH off", "Tu-Su 10:00-17:00; PH, Dec 25 off"])
def test_dates_and_holidays_in_one_list_keep_the_rule(text):
    ordinary_monday, christmas, new_year, tuesday = open_intervals(readable_rule(text), [
        MONDAY, date(2027, 12, 25), date(2027, 1, 1), date(2027, 3, 2)], 39.7, -104.9)
    assert (ordinary_monday, christmas, new_year) == ((), (), ())
    assert tuesday == ((600, 1020),)


DAYS = ["Mo", "Tu-Th", "PH", "Mo[1]", "Dec 25", "Mar", "easter", "week 9", "Dec 24-Jan 2"]


@pytest.mark.parametrize("hours", ["off", "10:00-12:00, 14:00-15:00"])
def test_a_list_of_any_days_applies_to_each_of_them(hours):
    year = [date(2027, 1, 1) + timedelta(days=i) for i in range(365)]
    base = "09:00-17:00; " if hours == "off" else ""

    def read(rule):
        return open_intervals(readable_rule(base + rule), year, 39.7, -104.9)

    alone = {d: read(f"{d} {hours}") for d in DAYS}
    pick = min if hours == "off" else max           # closed on either, or open on either
    for a, b in itertools.permutations(DAYS, 2):
        if hours != "off" and a in ("Mar", "Dec 24-Jan 2") and b in ("Mo", "Tu-Th", "Mo[1]"):
            pick_ = min                             # a season's weekdays
        else:
            pick_ = pick
        assert read(f"{a}, {b} {hours}") == [pick_(x, y) for x, y in zip(alone[a], alone[b])], (a, b)


def test_a_spaced_day_list_from_osm_does_not_open_a_place_at_night(osm):
    osm.records = [record("Museum", 12, "Mo, We 10:00-17:00")]
    [hit] = geocode.search("Museum")
    week = [MONDAY + timedelta(days=i) for i in range(3)]
    assert open_intervals(hit["hours_rule"], week, 39.7, -104.9) == [((600, 1020),), (), ((600, 1020),)]


def test_rules_that_say_the_same_are_not_a_change():
    assert same_rule("Mo-Su 09:00-17:00", "09:00-17:00")
    assert same_rule(None, None)
    assert not same_rule("09:00-17:00", "09:00-16:00")
    assert not same_rule(None, "09:00-17:00")


# --- the geocoder ----------------------------------------------------------------

def test_search_and_map_click_bring_hours_and_the_osm_id(osm):
    osm.records = [record("Museum", 12, NOT_MONDAYS)]
    [hit] = main.geocode("museum")["results"]
    click = main.reverse(39.7, -104.9)
    for place in (hit, click):
        assert (place["osm_ref"], place["hours_rule"]) == ("W12", NOT_MONDAYS)
    assert [p["extratags"] for _, p in osm.asked] == [1, 1]


def test_records_without_usable_hours_or_id(osm):
    osm.records = [record("A", 1, "ring the bell"), record("A", 2),
                   {"name": "A", "display_name": "A", "lat": "1", "lon": "2"}]
    assert [(h["osm_ref"], h["hours_rule"]) for h in geocode.search("A")] == [
        ("W1", None), ("W2", None), (None, None)]
    osm.records = []
    assert geocode.reverse(1.0, 2.0) == {"name": "", "display_name": "", "lat": 1.0, "lon": 2.0,
                                         "osm_ref": None, "hours_rule": None}


def test_ai_suggestions_get_hours_from_osm_only(osm):
    osm.records = [record("Museum", 12, NOT_MONDAYS)]
    idea = ProposedPOI.model_validate({"name": "Museum", "hours_rule": "24/7", "osm_ref": "N9"})
    [c] = candidates.ground([idea], None, {})
    assert (c.hours_rule, c.osm_ref) == (NOT_MONDAYS, "W12")
    [c] = candidates.ground([ProposedPOI.model_validate({"name": "Nowhere", "hours_rule": "24/7"})], None, {})
    assert (c.hours_rule, c.osm_ref) == (None, None)


# --- adding over MCP -------------------------------------------------------------

@pytest.fixture
def mcp(denver, monkeypatch):
    monkeypatch.setattr(mcp_server, "SessionLocal", lambda: nullcontext(denver))
    return mcp_server


def test_mcp_add_poi_reads_hours_itself(mcp, osm):
    osm.records = [record("Museum", 12, NOT_MONDAYS)]
    by_id = mcp.add_poi("The museum", 39.7, -104.9, city="denver", osm_ref="W12")
    assert (by_id["hours_rule"], by_id["hours_source"], by_id["osm_ref"]) == (NOT_MONDAYS, "osm", "W12")
    by_name = mcp.add_poi("Denver Museum", 39.7, -104.9, city="denver")
    assert (by_name["hours_rule"], by_name["osm_ref"]) == (NOT_MONDAYS, "W12")
    with pytest.raises(TypeError):
        mcp.add_poi("Museum", 39.7, -104.9, city="denver", hours_rule="24/7")


def test_mcp_add_poi_ignores_an_osm_id_that_is_somewhere_else(mcp, osm):
    osm.records = [record("Museum", 12, NOT_MONDAYS, lat=42.3)]     # not where the place is
    osm.records[0]["name"] = "Another"
    poi = mcp.add_poi("Museum", 39.7, -104.9, city="denver", osm_ref="W12")
    assert (poi["hours_rule"], poi["osm_ref"]) == (None, None)


def test_mcp_add_poi_works_without_osm(mcp, osm):
    osm.down = True
    poi = mcp.add_poi("Museum", 39.7, -104.9, city="denver", osm_ref="W12")
    assert (poi["id"], poi["hours_rule"], poi["hours_source"]) == ("museum", None, None)


# --- refreshing ------------------------------------------------------------------

def test_refresh_reads_known_places_by_id_and_lists_what_changed(denver, osm):
    add(denver, "Museum", osm_ref="W1", hours_rule=DAILY, hours_source="osm")
    add(denver, "Zoo", osm_ref="W2", hours_rule=DAILY, hours_source="osm")
    add(denver, "Park", osm_ref="W3")
    add(denver, "Garden", osm_ref="W4")
    osm.records = [record("Museum", 1, NOT_MONDAYS), record("Zoo", 2, "09:00-17:00"),
                   record("Park", 3, "24/7"), record("Garden", 4)]
    out = refresh(denver)
    assert [set(p["osm_ids"].split(",")) for p in osm.calls("lookup")] == [{"W1", "W2", "W3", "W4"}]
    assert not osm.calls("search")
    assert names(out["changed"]) == [("Museum", DAILY, NOT_MONDAYS), ("Park", None, "24/7")]
    assert (out["checked"], out["not_checked"], out["no_hours"]) == (4, 0, ["Garden"])
    assert hours_of(denver, "museum") == (NOT_MONDAYS, "osm")
    assert refresh(denver)["changed"] == []


def test_refresh_keeps_typed_hours_and_says_osm_differs(denver, osm):
    add(denver, "Museum", osm_ref="W1", open="09:00", close="17:00")
    add(denver, "Zoo", osm_ref="W2", open="09:00", close="17:00")
    add(denver, "Cleared", osm_ref="W3", hours_source="manual")
    osm.records = [record("Museum", 1, NOT_MONDAYS), record("Zoo", 2, "09:00-17:00"),
                   record("Cleared", 3, "24/7")]
    out = refresh(denver)
    assert out["changed"] == []
    assert names(out["differs"]) == [("Cleared", None, "24/7"), ("Museum", DAILY, NOT_MONDAYS)]
    assert hours_of(denver, "museum") == (DAILY, "manual")
    assert hours_of(denver, "cleared") == (None, "manual")


def test_refresh_never_loses_hours(denver, osm):
    for i, name in enumerate(("Untagged", "Garbled", "Deleted"), start=1):
        add(denver, name, osm_ref=f"W{i}", hours_rule=NOT_MONDAYS, hours_source="osm")
    osm.records = [record("Untagged", 1), record("Garbled", 2, "see website")]
    out = refresh(denver)
    assert {n for n, _, _ in names(out["kept"])} == {"Untagged", "Garbled", "Deleted"}
    assert out["changed"] == []
    assert {hours_of(denver, p) for p in ("untagged", "garbled", "deleted")} == {(NOT_MONDAYS, "osm")}


def test_refresh_asks_for_fifty_places_a_call(denver, osm):
    for i in range(1, 121):
        add(denver, f"P{i}", osm_ref=f"N{i}")
    osm.records = [record(f"P{i}", i, "24/7", kind="node") for i in range(1, 121)]
    out = refresh(denver)
    assert [len(p["osm_ids"].split(",")) for p in osm.calls("lookup")] == [50, 50, 20]
    assert len(out["changed"]) == 120


def test_refresh_finds_places_without_an_osm_id_by_name(denver, osm):
    add(denver, "Denver Union Station")
    add(denver, "Zoo")
    osm.records = [record("Union Station Cafe", 7, "07:00-10:00"), record("Union Station", 8, "24/7")]
    out = refresh(denver)
    assert names(out["changed"]) == [("Denver Union Station", None, "24/7")]
    assert out["not_found"] == ["Zoo"]
    assert store.load_pois("denver", denver)["denver-union-station"].osm_ref == "W8"
    west, south, east, north = map(float, osm.calls("search")[0]["viewbox"].split(","))
    assert west < -104.9 < east and south < 39.7 < north
    assert osm.calls("search")[0]["bounded"] == 1


@pytest.mark.parametrize("name, on_osm, other_names", [
    ("Kinkaku-ji (Golden Pavilion)", "鹿苑寺", {"name": "鹿苑寺", "name:en": "Kinkaku-ji"}),
    ("Cafe Central", "Café Central", {}),
])
def test_names_match_in_any_language_and_without_accents(denver, monkeypatch, name, on_osm, other_names):
    add(denver, name)
    asked = []

    def get(url, params, **kw):
        asked.append(params)
        return httpx.Response(200, json=[record(on_osm, 5, "24/7", namedetails=other_names)],
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(geocode.httpx, "get", get)
    assert names(refresh(denver)["changed"]) == [(name, None, "24/7")]
    assert asked[0]["namedetails"] == 1 and "(" not in asked[0]["q"]


def test_the_nearest_of_two_branches_is_the_place(denver, osm):
    add(denver, "Museum")
    far, here = record("Museum", 1, "24/7", lat=39.709), record("Museum", 2, NOT_MONDAYS)
    osm.records = [far, here]
    assert names(refresh(denver)["changed"]) == [("Museum", None, NOT_MONDAYS)]
    assert store.load_pois("denver", denver)["museum"].osm_ref == "W2"


def test_another_branchs_hours_do_not_stand_in_for_missing_ones(denver, osm):
    add(denver, "Museum")
    osm.records = [record("Museum", 1, "24/7", lat=39.709), record("Museum", 2)]
    out = refresh(denver)
    assert (out["changed"], out["no_hours"]) == ([], ["Museum"])
    # but the same place's other record does: its entrance, 50 m away
    osm.records = [record("Museum", 2), record("Museum", 3, NOT_MONDAYS, lat=39.70045)]
    assert osm_hours.for_new_place("Museum", 39.7, -104.9, None)["osm_ref"] == "W3"


def test_only_the_citys_own_name_is_ignored_in_a_place_name(db, osm):  # noqa: F811
    label = "Boston, USA (MBTA subway + light rail)"
    store.add_city("Boston", 42.36, -71.06, "northeast", db)
    db.get(models_db.City, "boston").label = label
    db.commit()
    store.add_poi("boston", POICreate(name="Boston Light", lat=42.36, lon=-71.06), db)
    osm.records = [record("Boston Light", 5, "24/7", lat=42.36, lon=-71.06)]
    assert names(main.refresh_hours(main.HoursRefresh(city="boston"), db)["changed"]) == [
        ("Boston Light", None, "24/7")]


def test_a_place_named_like_its_city_matches_nothing(denver, osm):
    add(denver, "Denver")
    osm.records = [record("Denver", 7, "24/7")]
    assert refresh(denver)["not_found"] == ["Denver"]


def test_repeated_refreshes_reach_every_place(denver, osm):
    for i in range(osm_hours.FIND_MAX + 3):
        add(denver, f"Place{i:02}")
    first = refresh(denver)
    assert (first["checked"], first["not_checked"]) == (osm_hours.FIND_MAX, 3)
    asked = len(osm.calls("search"))
    assert refresh(denver)["not_checked"] == 0
    assert {p["q"] for p in osm.calls("search")[asked:]} >= {f"Place{i:02}" for i in range(10, 13)}


def test_nothing_changes_when_osm_cannot_be_read(denver, osm):
    add(denver, "Museum", osm_ref="W1", hours_rule=DAILY, hours_source="osm")
    osm.down = True
    with pytest.raises(main.HTTPException) as e:
        refresh(denver)
    assert e.value.status_code == 502
    assert hours_of(denver, "museum") == (DAILY, "osm")


def test_hours_that_changed_during_a_refresh_are_left_alone(denver, osm, monkeypatch):
    add(denver, "Museum", osm_ref="W1", hours_rule=DAILY, hours_source="osm")
    add(denver, "Zoo", osm_ref="W2")
    osm.records = [record("Museum", 1, "24/7"), record("Zoo", 2, "24/7")]
    lookup = geocode.lookup

    def slow_lookup(refs):
        row = denver.get(models_db.POI, ("denver", "museum"))
        row.hours_rule, row.hours_source = NOT_MONDAYS, "manual"
        denver.delete(denver.get(models_db.POI, ("denver", "zoo")))
        denver.commit()
        return lookup(refs)

    monkeypatch.setattr(geocode, "lookup", slow_lookup)
    out = refresh(denver)
    assert (out["changed"], sorted(out["skipped"])) == ([], ["Museum", "Zoo"])
    assert hours_of(denver, "museum") == (NOT_MONDAYS, "manual")


def test_refresh_for_a_route_trip_covers_its_pool(denver, osm):
    store.add_city("Boulder", 40.01, -105.27, "west", denver)
    add(denver, "Museum", osm_ref="W1")
    add(denver, "Elsewhere", osm_ref="W2")
    store.add_poi("boulder", POICreate(name="Museum", lat=40.0, lon=-105.2, osm_ref="W3"), denver)
    osm.records = [record("Museum", i, "24/7") for i in (1, 2, 3)]
    anchor = {"start_lat": 39.75, "start_lon": -104.99, "end_lat": 40.01, "end_lon": -105.27}
    trip = main.create_trip(main.TripCreate(
        city="denver", title="R", mode="route", day_anchors=[anchor],
        poi_refs=[{"city": "denver", "id": "museum"}, {"city": "boulder", "id": "museum"}],
        result={"feasible": True, "dropped": [], "days": [{"stops": []}]}), denver)
    out = refresh(denver, trip_id=trip["id"])
    assert {(c["city"], c["poi_id"]) for c in out["changed"]} == {("denver", "museum"), ("boulder", "museum")}
    with pytest.raises(main.HTTPException) as e:
        refresh(denver, trip_id=999)
    assert e.value.status_code == 404


# --- saved trips the new hours rule out -------------------------------------------

@pytest.fixture
def next_monday():
    today = date.today()
    return today + timedelta(days=7 - today.weekday())


def test_refresh_lists_upcoming_trips_with_a_stop_that_is_now_closed(db, osm, next_monday):  # noqa: F811
    trip = _base_trip(db, start_date=next_monday)
    over = _base_trip(db, start_date=date(2020, 3, 2))
    undated = _base_trip(db)
    row = db.get(models_db.POI, ("denver", "bravo"))
    row.osm_ref = "W1"
    for poi_id, ref in (("alpha", "W2"), ("charlie", "W3")):
        db.get(models_db.POI, ("denver", poi_id)).osm_ref = ref
    db.commit()
    osm.records = [record("Bravo", 1, "Tu-Su 08:00-20:00"), record("Alpha", 2, "24/7")]
    out = refresh(db, trip_id=trip["id"])
    assert [t["trip_id"] for t in out["trips"]] == [trip["id"]]
    assert out["trips"][0]["problem"].lower() == "bravo is closed that day."
    assert {over["id"], undated["id"]}.isdisjoint(t["trip_id"] for t in out["trips"])


def test_a_stop_already_done_is_not_listed(db, osm, next_monday):  # noqa: F811
    trip = _base_trip(db, start_date=next_monday)
    seq = [s["poi_id"] for s in trip["days"][0]["stops"]].index("bravo")
    main.patch_stop(trip["id"], 0, seq, main.StopStatusPatch(status="done"), db=db)
    db.get(models_db.POI, ("denver", "bravo")).osm_ref = "W1"
    db.commit()
    osm.records = [record("Bravo", 1, "Tu-Su 08:00-20:00")]
    out = refresh(db)
    assert len(out["changed"]) == 1 and out["trips"] == []


def test_refreshed_hours_reach_the_next_plan(db, osm, next_monday, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    trip = _base_trip(db, start_date=next_monday)
    db.get(models_db.POI, ("denver", "bravo")).osm_ref = "W1"
    db.commit()
    osm.records = [record("Bravo", 1, "Tu-Su 08:00-20:00")]
    refresh(db)
    out = main.reoptimize_trip(trip["id"], time_limit=1, db=db)
    assert "bravo" not in [s["poi_id"] for d in out["days"] for s in d["stops"]]


# --- taking OSM's hours over typed ones -------------------------------------------

def test_use_osm_hours_replaces_the_typed_ones_the_user_saw(denver):
    add(denver, "Museum", open="09:00", close="17:00")

    def use(was, rule=NOT_MONDAYS, poi_id="museum"):
        return main.use_osm_hours(main.UseOsmHours(
            city="denver", poi_id=poi_id, was=was, hours_rule=rule), denver)

    for args, status in ((("24/7",), 409), ((DAILY, "gibberish"), 422), ((DAILY, "24/7", "gone"), 404)):
        with pytest.raises(main.HTTPException) as e:
            use(*args)
        assert e.value.status_code == status
        assert hours_of(denver, "museum") == (DAILY, "manual")
    assert use(DAILY) == {"ok": True, "trips": []}
    assert hours_of(denver, "museum") == (NOT_MONDAYS, "osm")


def test_mcp_refresh_hours(mcp, denver, osm):
    add(denver, "Museum", osm_ref="W1")
    osm.records = [record("Museum", 1, "24/7")]
    assert names(mcp.refresh_hours(city="denver")["changed"]) == [("Museum", None, "24/7")]
    osm.down = True
    assert set(mcp.refresh_hours(city="denver")) == {"error"}
    assert set(mcp.refresh_hours(trip_id=999)) == {"error"}


# --- one odd stored value ----------------------------------------------------------

def test_an_unreadable_stored_rule_is_unknown_hours_everywhere(db, osm, next_monday, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "get_matrix_min", _zero_matrix)
    trip = _base_trip(db, start_date=next_monday)
    row = db.get(models_db.POI, ("denver", "bravo"))
    row.hours_rule, row.hours_source, row.osm_ref = "not a rule", "something", "W1"
    db.commit()
    assert len(main.list_pois("denver", db)["pois"]) == 3
    out = main.reoptimize_trip(trip["id"], time_limit=1, db=db)
    assert "bravo" in [s["poi_id"] for d in out["days"] for s in d["stops"]]
    osm.records = [record("Bravo", 1, "24/7")]
    assert [(c["was"], c["now"]) for c in refresh(db)["changed"]] == [("not a rule", "24/7")]
    assert hours_of(db, "bravo") == ("24/7", "osm")


# --- the migration -------------------------------------------------------------------

def test_the_migration_turns_stored_hours_into_rules():
    path = next((ROOT / "alembic" / "versions").glob("a7d3e5c9b1f2*.py"))
    spec = importlib.util.spec_from_file_location("hyl344", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    stored = {
        "daily": {"default": {"open": "09:00", "close": "17:00"}},
        "closed-mondays": {d: {"open": "10:00", "close": "17:00"}
                           for d in ("tue", "wed", "thu", "fri", "sat", "sun")},
        "none": None, "empty": {}, "garbled": {"default": {"open": "soon", "close": "17:00"}},
        "odd": ["09:00"],
    }
    engine = sa.create_engine("sqlite://")
    pois = sa.Table("pois", sa.MetaData(), sa.Column("city_slug", sa.String, primary_key=True),
                    sa.Column("id", sa.String, primary_key=True), sa.Column("hours", sa.JSON))
    with engine.begin() as conn:
        pois.create(conn)
        conn.execute(pois.insert(), [{"city_slug": c, "id": i, "hours": h}
                                     for c in ("denver", "boston") for i, h in stored.items()])
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            rows = conn.execute(sa.text(
                "SELECT id, hours_rule, hours_source, hours_checked_at, osm_ref FROM pois "
                "WHERE city_slug = 'denver'")).all()
            assert {r[0]: tuple(r[1:]) for r in rows} == {
                "daily": (DAILY, "manual", None, None),
                "closed-mondays": ("Tu,We,Th,Fr,Sa,Su 10:00-17:00", "manual", None, None),
                **{k: (None, None, None, None) for k in ("none", "empty", "garbled", "odd")}}
            migration.downgrade()
        kept = conn.execute(sa.select(pois).where(pois.c.city_slug == "boston")).all()
        assert {r.id: r.hours for r in kept} == stored


# --- the seed data --------------------------------------------------------------------

SEEDS = sorted((ROOT / "data").glob("pois.*.json"))


@pytest.mark.skipif(not SEEDS, reason="the seed places are not in the Docker test image")
def test_seed_places_carry_readable_rules():
    places = [p for f in SEEDS for p in json.loads(f.read_text()).values()]
    with_hours = [p for p in places if "hours_rule" in p]
    assert with_hours and not any("hours" in p for p in places)
    for p in with_hours:
        assert readable_rule(p["hours_rule"]) == p["hours_rule"]
        assert p["hours_source"] in ("osm", "manual")
        assert (p["hours_source"] == "osm") == ("hours_checked_at" in p)


@pytest.mark.skipif(not SEEDS, reason="the seed places are not in the Docker test image")
@pytest.mark.parametrize("city, poi_id, late_days, late", [
    ("denver", "denver-art-museum", {4}, 1200), ("boston", "mfa", {3, 4}, 1320)])
def test_the_seed_museums_are_shut_at_night_and_on_their_closed_day(city, poi_id, late_days, late):
    p = json.loads((ROOT / "data" / f"pois.{city}.json").read_text())[poi_id]
    week = [MONDAY + timedelta(days=i) for i in range(7)]
    at = (p["lat"], p["lon"])
    shut = {1} if poi_id == "mfa" else set()
    assert open_intervals(p["hours_rule"], week, *at) == [
        () if d in shut else ((600, late if d in late_days else 1020),) for d in range(7)]
    assert typical_intervals(p["hours_rule"], *at, date(2027, 1, 1)) == ((600, 1020),)


@pytest.mark.skipif(not (ROOT / "scripts" / "migrate_json_to_db.py").exists(),
                    reason="scripts/ is not in the Docker test image")
def test_seeding_again_keeps_the_hours_a_place_has(db, monkeypatch):  # noqa: F811
    spec = importlib.util.spec_from_file_location("seed", ROOT / "scripts" / "migrate_json_to_db.py")
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)
    monkeypatch.setattr(seed, "SessionLocal", lambda: nullcontext(db))
    seed.main()
    assert hours_of(db, "denver-zoo") == ("09:00-16:00", "osm")
    checked = store.load_pois("denver", db)["denver-zoo"].hours_checked_at
    assert checked.replace(tzinfo=timezone.utc) == datetime(2026, 12, 23, tzinfo=timezone.utc)
    row = db.get(models_db.POI, ("denver", "denver-zoo"))
    row.hours_rule, row.hours_source = "10:00-12:00", "manual"
    cleared = db.get(models_db.POI, ("denver", "nature-science"))
    cleared.hours_rule, cleared.hours_source = None, "manual"
    db.commit()
    seed.main()
    assert hours_of(db, "denver-zoo") == ("10:00-12:00", "manual")
    assert hours_of(db, "nature-science") == (None, "manual")
