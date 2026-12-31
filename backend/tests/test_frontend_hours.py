"""Opening hours on the page (HYL-344): the add form, the refresh report and AI suggestions,
tested by running the real frontend/app.js in node."""

import json

import pytest

from tests.test_frontend_timeline import NODE, run_js

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

RULE = "Tu-Su 10:00-17:00"
HIT = {"name": "Museum", "osm_ref": "W12", "hours_rule": RULE}
EVIL = '<img src=x onerror="alert(1)">'


def add_form(steps, hit=HIT, clicked=False):
    """The hours the form sends after `steps`, having picked `hit`."""
    return run_js(f"""beginAdd(1, 2, {json.dumps(hit["name"])}); setOsm({json.dumps(hit)}, {json.dumps(clicked)});
                      {steps}; hoursPayload()""")


def sent(rule, source, ref="W12", opens="", closes=""):
    return {"open": opens, "close": closes, "hours_rule": rule, "hours_source": source, "osm_ref": ref}


def test_the_add_form_sends_osm_hours_until_the_user_types_their_own():
    assert add_form("") == sent(RULE, "osm")
    assert add_form("$('f-rule').value = '24/7'") == sent("24/7", "manual")
    assert add_form("$('f-open').value = '09:00'; $('f-close').value = '17:00'") == \
        sent(RULE, "osm", opens="09:00", closes="17:00")            # the server lets typed ones win
    assert add_form("$('f-rule').value = ''") == sent(None, "manual")    # wrong hours, cleared
    assert add_form("", {**HIT, "hours_rule": None}) == sent(None, None)


def test_the_form_says_where_the_hours_came_from():
    note = "[$('f-osm').hidden, $('f-osm').textContent, $('f-advanced').open]"
    hidden, text, is_open = run_js(f"beginAdd(1, 2, ''); setOsm({json.dumps(HIT)}); {note}")
    assert (hidden, is_open) == (False, True) and "OpenStreetMap (Museum)" in text
    assert "always open" in run_js(f"beginAdd(1, 2, ''); setOsm({json.dumps({**HIT, 'hours_rule': None})}); {note}")[1]
    assert run_js(f"beginAdd(1, 2, ''); setOsm({json.dumps(HIT)}); beginAdd(3, 4, ''); {note}") == [True, "", False]
    assert run_js(f"beginAdd(1, 2, ''); setOsm({json.dumps(HIT)}); beginAdd(3, 4, ''); hoursPayload()") == \
        sent(None, None, None)


def test_renaming_a_clicked_place_drops_the_hours_of_what_was_clicked():
    rename = "$('f-name').value = 'Union Station'; $('f-name').handlers.input()"
    assert add_form(rename, clicked=True) == sent(None, None, None)
    assert add_form(rename) == sent(RULE, "osm")         # picked from the search: only a nicer name
    typed = "$('f-rule').value = '24/7';" + rename
    assert add_form(typed, clicked=True) == sent("24/7", "manual", None)


@pytest.mark.parametrize("field, value, payload", [
    ("f-rule", "24/7", sent("24/7", "manual")),
    ("f-open", "09:00", sent(None, None, opens="09:00"))])
def test_a_late_map_click_answer_leaves_typed_hours_alone(field, value, payload):
    got, rule, is_open, hidden = run_js(f"""(() => {{
        beginAdd(1, 2, "");
        $("{field}").value = "{value}";
        setOsm({json.dumps(HIT)}, true);
        return [hoursPayload(), $("f-rule").value, $("f-advanced").open, $("f-osm").hidden];
    }})()""")
    assert got == payload
    assert (rule, is_open, hidden) == (("24/7", True, True) if field == "f-rule" else ("", False, True))


REPORT = {
    "checked": 5, "not_checked": 2,
    "changed": [{"city": "denver", "poi_id": "a", "name": "Museum", "was": None, "now": RULE, "osm_name": "Museum"}],
    "differs": [{"city": "denver", "poi_id": "b", "name": "Zoo", "was": "24/7", "now": "09:00-16:00", "osm_name": "City Zoo"}],
    "kept": [], "skipped": [], "no_hours": ["Park"], "not_found": [],
    "trips": [{"trip_id": 1, "title": "Spring", "problem": "day 1: Museum is closed that day."}],
}


def report(r, then="$('hours-report').innerHTML"):
    return run_js(f"hoursReport = {json.dumps(r)}; renderHoursReport(); {then}")


def test_the_refresh_report_lists_what_changed():
    html = report(REPORT)
    assert f"Museum: unknown → {RULE}" in html
    assert "(City Zoo on the map)</span>: yours 24/7, theirs 09:00-16:00" in html and 'data-use="0"' in html
    assert "Spring: day 1: Museum is closed that day." in html
    assert "5 checked, 2 left" in html
    assert "Not found" not in html and "last hours kept" not in html


def test_osm_text_is_escaped_everywhere_it_is_shown():
    entry = {k: EVIL for k in ("city", "poi_id", "name", "was", "now")} | {"osm_name": EVIL + "2"}
    html = report({"checked": 1, "not_checked": 0, "changed": [entry], "differs": [entry], "kept": [entry],
                   "skipped": [EVIL], "no_hours": [EVIL], "not_found": [EVIL],
                   "trips": [{"trip_id": 1, "title": EVIL, "problem": EVIL}]})
    assert "<img" not in html and html.count("&lt;img") == 15
    candidate = {"name": "A", "status": "resolved", "display_name": "A", "hours_rule": EVIL,
                 "importance": 0.5, "dwell_min": 60, "tags": []}
    html = run_js(f"candidates = [{json.dumps(candidate)}]; renderCandidates(); $('candidates').innerHTML")
    assert "Hours: &lt;img" in html and "<img" not in html


def test_use_theirs_sends_the_two_rules_the_user_saw():
    asked, html = report(REPORT, """(async () => {
        const asked = [];
        fetch = async (url, init) => { asked.push([url, init && init.body && JSON.parse(init.body)]);
                                       return { ok: true, json: async () => ({ trips: [], pois: [] }) }; };
        await useOsmHours(0);
        return [asked, $('hours-report').innerHTML];
    })()""")
    assert asked[0] == ["/hours/use-osm", {"city": "denver", "poi_id": "b", "was": "24/7", "hours_rule": "09:00-16:00"}]
    assert "yours" not in html and "24/7 → 09:00-16:00" in html


def test_use_theirs_keeps_the_trips_other_warnings():
    zoo = {"trip_id": 1, "title": "Spring", "problem": "day 1: Zoo is closed that day."}
    html = report(REPORT, f"""(async () => {{
        fetch = async () => ({{ ok: true, json: async () => ({{ trips: [{json.dumps(zoo)}], pois: [] }}) }});
        await useOsmHours(0);
        return $('hours-report').innerHTML;
    }})()""")
    assert "Museum is closed that day." in html and "Zoo is closed that day." in html


def test_errors_are_shown_as_words():
    def said(body):
        return run_js(f"problem({{ status: 422, text: async () => {json.dumps(json.dumps(body))} }})")

    assert said({"detail": "Couldn't read OpenStreetMap"}) == "Couldn't read OpenStreetMap"
    assert said({"detail": [{"msg": "Value error, Can't read the rule."}]}) == "Can't read the rule."
