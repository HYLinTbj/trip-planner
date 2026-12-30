"""Unit tests for the Pydantic API models — mainly POICreate.to_poi's hours logic
(typed hours win over OSM's, and only the user or OSM supplies any).
"""

import pytest
from pydantic import ValidationError

from app.models import POICreate, ProposedPOI


def _hours(**fields):
    p = POICreate(name="Cafe", lat=1.0, lon=2.0, **fields).to_poi("cafe")
    assert (p.hours_checked_at is not None) == (p.hours_source is not None)
    return p.hours_rule, p.hours_source


OSM = {"hours_rule": "Tu-Su 10:00-17:00", "hours_source": "osm", "osm_ref": "W12"}


@pytest.mark.parametrize("fields, stored", [
    ({}, (None, None)),
    ({"open": "09:00", "close": "17:00"}, ("Mo-Su 09:00-17:00", "manual")),
    ({"open": "", "close": ""}, (None, None)),
    ({"hours_rule": " Tu-Su  10:00-17:00 "}, ("Tu-Su 10:00-17:00", "manual")),
    (OSM, ("Tu-Su 10:00-17:00", "osm")),
    ({**OSM, "open": "09:00", "close": "17:00"}, ("Mo-Su 09:00-17:00", "manual")),  # typed wins
    ({**OSM, "hours_rule": None}, (None, None)),                # on OSM, without hours
    ({**OSM, "hours_rule": "ask the owner"}, (None, None)),     # won't parse: unknown
    ({**OSM, "hours_rule": '"' + "x" * 300 + '"'}, (None, None)),
    ({"hours_source": "manual"}, (None, "manual")),             # the user cleared OSM's hours
])
def test_hours_of_a_new_place(fields, stored):
    assert _hours(**fields) == stored


@pytest.mark.parametrize("fields, message", [
    ({"hours_rule": "ten to five"}, "Can't read"),
    ({"hours_rule": '"' + "x" * 300 + '"'}, "Can't read"),
    ({"open": "nine", "close": "17:00"}, "times like 09:00"),
    ({"open": "09:00", "close": "09:00"}, "24/7"),
    ({"open": "09:00", "close": "17:00", "hours_rule": "24/7"}, "not both"),
    ({"open": "09:00"}, "both Opens and Closes"),
    ({**OSM, "close": "17:00"}, "both Opens and Closes"),       # not OSM's hours instead
    ({"osm_ref": "W1,W2"}, "osm_ref"),
])
def test_typed_hours_that_make_no_sense_are_refused(fields, message):
    with pytest.raises(ValidationError, match=message):
        _hours(**fields)


def test_to_poi_passes_through_fields():
    p = POICreate(name="Park", lat=1.0, lon=2.0, dwell_min=90,
                  importance=0.8, tags=["nature"], notes="nice").to_poi("park")
    assert p.dwell_min == 90
    assert p.importance == 0.8
    assert p.tags == ["nature"]
    assert p.notes == "nice"


def test_proposed_poi_defaults():
    p = ProposedPOI(name="X")
    assert p.importance == 0.5
    assert p.tags == []
    assert p.dwell_min is None
    assert p.area is None
