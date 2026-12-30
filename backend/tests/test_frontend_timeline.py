"""The time-spine itinerary (HYL-338), tested by running the real frontend/app.js in node.

Skipped where node isn't installed (for example the Docker `test` stage).
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).with_name("frontend_harness.js")


def run_js(snippet: str):
    done = subprocess.run([NODE, str(HARNESS), str(ROOT / "frontend" / "app.js")],
                          input=snippet, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def stop(poi_id, arrival, dwell, travel_in, **extra):
    return {"poi_id": poi_id, "name": poi_id.title(), "lat": 1.0, "lon": 2.0,
            "arrival": arrival, "departure": arrival + dwell, "dwell": dwell,
            "travel_in": travel_in, "arrival_hhmm": hhmm(arrival),
            "departure_hhmm": hhmm(arrival + dwell), **extra}


def make_plan(stops=None, **day_extra):
    """One day 09:00-19:00: museum 09:20-10:20, garden 11:00-12:00, back 12:30."""
    if stops is None:
        stops = [stop("museum", 560, 60, 20, buffer_in=0),
                 stop("garden", 660, 60, 10, buffer_in=5)]
    day = {"stops": stops, "travel_min": 60, "buffer_min": 5, "return_hhmm": "12:30",
           "day_start": "09:00", "day_end": "19:00", **day_extra}
    return {"days": [day], "dropped": [], "total_travel_min": 60, "total_buffer_min": 5,
            "profile": "foot", "base": {"lat": 1.0, "lon": 2.0}}


def day_gaps(plan):
    return run_js(f"dayGaps({json.dumps(plan['days'][0])})")


def timeline(plan, setup=""):
    return run_js(f"{setup}; renderTimeline({json.dumps(plan)}); $('timeline').innerHTML")


def rows(html):
    return re.findall(r'class="sp-row sp-(\w+)"', html)


# --- splitting the day's time --------------------------------------------------

def test_time_between_stops_splits_into_travel_buffer_and_slack():
    g = day_gaps(make_plan())
    assert g["legs"] == [{"travel": 20, "buffer": 0, "slack": 0},
                         {"travel": 10, "buffer": 5, "slack": 25}]   # 10:20 -> 11:00
    assert g["back"] == {"travel": 30, "buffer": 0, "slack": 0}      # 12:00 -> 12:30
    assert g["spare"] == 390                                         # 12:30 -> 19:00


def test_saved_trip_without_buffer_in_counts_the_buffer_as_slack():
    g = day_gaps(make_plan([stop("museum", 560, 60, 20), stop("garden", 660, 60, 10)]))
    assert g["legs"][1] == {"travel": 10, "buffer": 0, "slack": 30}
    assert g["back"]["buffer"] == 0


def test_no_slack_is_claimed_after_a_done_stop():
    # After a mid-day replan, the time since a done stop's planned end isn't slack.
    stops = [stop("museum", 560, 60, 20, status="done"),
             stop("garden", 800, 60, 10, status="planned")]
    assert day_gaps(make_plan(stops))["legs"][1]["slack"] == 0


def slacks(day_date, *statuses):
    stops = [stop(f"s{i}", 600 + 120 * i, 60, 10, status=st) for i, st in enumerate(statuses)]
    return [leg["slack"] for leg in day_gaps(make_plan(stops, date=day_date))["legs"]]


def test_a_begun_day_claims_slack_only_between_planned_stops():
    # A replan's start time isn't saved, and it deletes skipped stops, so on a day under way
    # the first leg and the time between done stops may hide a replan.
    assert slacks("2000-01-03", "planned", "planned") == [0, 50]
    assert slacks("2000-01-03", "done", "done", "planned") == [0, 0, 0]
    assert slacks("2999-01-03", "planned", "planned") == [50, 50]


def test_unknown_or_contradictory_times_never_give_slack():
    stops = [stop("museum", 545, 60, 20)]           # arrives before 09:00 + 20m
    g = day_gaps(make_plan(stops, day_end=None, return_hhmm=None))
    assert (g["legs"][0]["slack"], g["back"]["slack"], g["spare"]) == (0, 0, 0)


# --- the rendered spine --------------------------------------------------------

def test_day_renders_as_a_spine_with_travel_and_slack_between_stops():
    html = timeline(make_plan())
    assert rows(html) == ["anchor", "travel", "stop", "travel", "slack", "stop",
                          "travel", "anchor"]
    assert "walk 10m" in html and "25m slack" in html
    assert "6h 30m spare before 19:00" in html


def test_mixed_legs_are_labelled_with_their_own_mode():
    plan = make_plan([stop("museum", 560, 60, 20, mode_in="transit")], return_mode="foot")
    plan["profile"] = "mixed"
    html = timeline(plan)
    assert "transit 20m" in html and "walk 40m" in html


def test_retimed_arrival_and_day_end_warning_survive():
    plan = make_plan()
    plan["retiming"] = {"violations": 1, "days": [{
        "stops": [{"delta_min": 7, "arrival_retimed_hhmm": "09:27", "violation": None},
                  {"delta_min": 0, "arrival_retimed_hhmm": "11:00", "violation": "closes"}],
        "return_delta_min": 9, "return_retimed_hhmm": "12:39", "violation": True}]}
    html = timeline(plan)
    assert "→ 09:27" in html and "→ 12:39" in html and "arrives after closing" in html
    assert "spare before" not in html      # the planned return is known to be off


def test_a_stop_retimed_past_closing_says_when_the_place_closes():
    plan = make_plan()
    late = {"delta_min": 90, "arrival_retimed_hhmm": "12:30", "violation": "closes"}
    on_time = {"delta_min": 0, "arrival_retimed_hhmm": "09:20", "violation": None}
    for closes, text in (({"closes_hhmm": "12:15"}, "⚠ closes 12:15"), ({}, "⚠<")):
        plan["retiming"] = {"violations": 1, "days": [{
            "stops": [on_time, {**late, **closes}],
            "return_delta_min": 0, "return_retimed_hhmm": "12:30", "violation": True}]}
        html = timeline(plan)
        assert "→ 12:30" in html and text in html


def test_route_day_without_stops_and_free_base_day():
    plan = make_plan([])
    assert "(free day)" in timeline(plan)
    del plan["base"]
    plan["days"][0].update(start={"name": "A<b>"}, end={"name": "Z"})
    html = timeline(plan)
    assert "no stops · 60m" in html and "A&lt;b&gt;" in html


def test_untrusted_strings_are_escaped():
    evil = "x'\"><img src=x>"
    plan = make_plan([stop("a", 560, 60, 20) | {"poi_id": evil, "name": evil}])
    plan["dropped"] = [{"poi_id": evil, "name": evil, "importance": 1}]
    html = timeline(plan, f"locks[{json.dumps(evil)}] = "
                          f"{{poi_id: {json.dumps(evil)}, type: 'pin', day: 0, time: '<i>'}}")
    assert "<img" not in html and "<i>" not in html and "onclick" not in html


# --- controls and the sticky bar -----------------------------------------------

CLICK = """
const click = (act, id, day) => {
  const el = { dataset: { act, id, day: String(day) } };
  $("timeline").handlers.click({ target: { closest: () => el } });
};
"""


@pytest.mark.parametrize("act, lock", [
    ("lock", {"poi_id": "museum", "type": "day", "day": 0}),
    ("pin", {"poi_id": "museum", "type": "pin", "day": 0, "time": "10:30"}),
    ("remove", {"poi_id": "museum", "type": "exclude"}),
    ("include", {"poi_id": "museum", "type": "include"}),
])
def test_each_control_stages_its_lock(act, lock):
    assert run_js(CLICK + f"click('{act}', 'museum', 0); locks.museum") == lock


def test_move_select_stages_a_day_lock_and_restore_clears_it():
    out = run_js(CLICK + """
      $("timeline").handlers.change({ target: { dataset: { act: "move", id: "museum" }, value: "1" } });
      const moved = locks.museum;
      click("restore", "museum", 0);
      [moved, locks.museum === undefined]""")
    assert out == [{"poi_id": "museum", "type": "day", "day": 1}, True]


def test_sticky_bar_counts_and_glows_until_the_next_solve():
    out = run_js(CLICK + f"""
      const plan = {json.dumps(make_plan())};
      const bar = () => [$("reopt-bar").textContent, $("pending-bar").classList.contains("pending")];
      render(plan);
      const before = bar();
      click("lock", "museum", 0); click("remove", "garden", 0);
      const edited = bar();
      setStatus("⚠ Couldn't fit", true);
      const msg = $("reopt-msg").textContent;
      render({{ ...plan }});
      [before, edited, msg, bar()]""")
    assert out == [["Re-optimize", False], ["Re-optimize (2)", True],
                   "⚠ Couldn't fit", ["Re-optimize", False]]


def test_saving_shows_the_warning_for_a_pin_the_plan_does_not_follow_yet():
    saved = {**make_plan(), "id": 7, "title": "T", "status": "draft", "start_date": None, "notes": None}

    def status_after_save(trip):
        return run_js(f"""(async () => {{
          let shown;
          lastPlan = {json.dumps(make_plan())};
          fetch = async (url) => ({{ ok: true, json: async () =>
            url.startsWith("/trips?") ? {{ trips: [] }} : {json.dumps(trip)} }});
          $("status").append = (x) => {{ shown = typeof x === "string" ? x : x.className + ": " + x.textContent; }};
          await saveCurrent(true);
          return shown;
        }})()""")

    assert status_after_save(saved) == "Saved “T”."
    assert status_after_save({**saved, "warnings": ["Not in the plan yet: Museum <b>."]}) == \
        "warn: Saved “T”. ⚠ Not in the plan yet: Museum <b>."


# --- the trip's start date (HYL-436) ---------------------------------------------

DATES = """
const bar = () => [$("reopt-bar").textContent, $("pending-bar").classList.contains("pending")];
const setDate = (d) => { $("trip-date").value = d; $("trip-date").handlers.change({}); };
const sent = [];
const answer = (reply) => { fetch = async (url, opts) => {
  if (opts && opts.method === "POST") sent.push([url, JSON.parse(opts.body).start_date]);
  return { ok: true, json: async () => reply(url, opts) };
}; };
const settle = async () => { for (let i = 0; i < 20; i++) await null; };
"""


def saved_trip(**extra):
    plan = make_plan()
    return {**plan, "id": 7, "title": "T", "status": "draft", "notes": None, "mode": "base",
            "num_days": 1, "balance": 5, "locks": [], "start_date": "2027-03-01", **extra}


def in_page(body, trip=None):
    """Run `body` with saved trip 7 on the server, which also stores a changed date."""
    return run_js(DATES + f"""(async () => {{
      await settle();
      const trip = {json.dumps(trip or saved_trip(solved_start_date="2027-03-01"))};
      answer((url, opts) => {{
        if (url.startsWith("/trips?")) return {{ trips: [] }};
        if (opts && opts.method === "PATCH") Object.assign(trip, JSON.parse(opts.body));
        return url.startsWith("/trips/") ? JSON.parse(JSON.stringify(trip))
          : {{ ...{json.dumps(make_plan())}, feasible: true, solved_start_date: JSON.parse(opts.body).start_date }};
      }});
      {body}
    }})()""")


@pytest.mark.parametrize("route, url", [("false", "/replan"), ("true", "/plan-route")])
def test_plan_and_reoptimize_send_the_date_in_the_date_box(route, url):
    out = in_page(f"""
      routeMode = {route};
      if (routeMode) waypoints = [{{ name: "A", lat: 1, lon: 2 }}, {{ name: "B", lat: 1, lon: 3 }}];
      $("trip-date").value = "2027-03-01";
      $("go").handlers.click({{}}); await settle();
      $("reopt").handlers.click({{}}); await settle();
      const kept = $("trip-date").value;
      $("trip-new").handlers.click({{}}); await settle();     // a new trip starts undated
      return [sent, kept, $("trip-date").value, bar()];""")
    assert out == [[[url, "2027-03-01"], [url, "2027-03-01"], [url, None]],
                   "2027-03-01", "", ["Re-optimize", False]]


@pytest.mark.parametrize("known", [True, False])     # False: saved before plans carried their date
def test_changing_a_loaded_trips_date_asks_for_a_reoptimize(known):
    out = in_page("""
      const seen = [];
      const see = () => seen.push(bar());
      await loadTrip(7); see();
      setDate("2027-03-02"); see();
      await settle(); see();                                   // stored, still pending
      await setStopStatus(0, 0, "done"); see();                // and after a done mark
      await loadTrip(7); see();                                // and when loaded again
      $("reopt-bar").handlers.click({}); await settle(); see();
      return [seen, sent];""",
                  saved_trip(**({"solved_start_date": "2027-03-01"} if known else {})))
    asks, calm = ["Re-optimize (1)", True], ["Re-optimize", False]
    assert out == [[calm, asks, asks, asks, asks, calm], [["/replan", "2027-03-02"]]]


def test_setting_the_date_back_clears_the_request_and_edits_add_up():
    out = in_page("""
      await loadTrip(7);
      setDate(""); toggleLock("museum", 0); const both = bar();
      const msg = $("reopt-msg").textContent;
      setDate("2027-03-01"); await settle();
      return [both, msg, bar()];""")
    assert out == [["Re-optimize (2)", True],
                   "2 pending edits (new start date) — click Re-optimize", ["Re-optimize (1)", True]]


def test_a_trip_moved_before_this_visit_still_asks_for_a_reoptimize():
    trip = saved_trip(start_date="2027-03-03", solved_start_date="2027-03-01")
    assert in_page("await loadTrip(7); return bar();", trip) == ["Re-optimize (1)", True]


def test_a_moved_trip_still_shows_its_own_warning():
    trip = saved_trip(solved_start_date="2027-02-28", warnings=["Not in the plan yet: Museum."])
    assert in_page("await loadTrip(7); return $('reopt-msg').textContent;", trip) == \
        "1 pending edit (new start date) — click Re-optimize · ⚠ Not in the plan yet: Museum."


def test_deleting_the_loaded_trip_flags_the_plan_left_on_screen():
    out = in_page("""
      confirm = () => true;
      await loadTrip(7); await deleteTrip(7);
      return [$("trip-date").value, bar()];""")
    assert out == ["", ["Re-optimize (1)", True]]


def test_a_late_date_answer_does_not_bring_the_old_trip_back():
    # Change the date, then Plan (fresh) at once: the next Save must make a new trip.
    out = in_page("""
      await loadTrip(7);
      const quick = fetch; let release;
      fetch = async (url, opts) => {
        if (opts && opts.method === "PATCH") await new Promise((r) => { release = r; });
        return quick(url, opts);
      };
      setDate("2027-03-02");
      $("go").handlers.click({}); await settle();
      release(); await settle();
      return [currentTrip, $("trip-date").value, bar()];""")
    assert out == [None, "2027-03-02", ["Re-optimize", False]]


def test_undoing_the_last_edit_brings_the_earlier_message_back():
    out = in_page("""
      const msgs = () => ["reopt-msg", "status"].map((id) => $(id).textContent);
      await loadTrip(7);
      const summary = msgs();
      setDate("2027-03-02"); await settle();
      const moved = msgs();
      setDate("2027-03-01"); await settle();
      const back = msgs();
      toggleLock("museum", 0); toggleLock("garden", 0); toggleLock("museum", 0);
      touched.clear(); updatePending();
      const cleared = msgs();
      setDate("2027-03-02"); setStatus("⚠ Couldn't fit", true); setDate("2027-03-01");
      return [summary, moved, back, cleared, msgs(), bar()];""")
    summary = ["2 stops · 60m walking (+5m buffer) · 0 dropped"] * 2
    assert out == [summary, ["1 pending edit (new start date) — click Re-optimize"] * 2, summary,
                   summary, ["⚠ Couldn't fit"] * 2, ["Re-optimize", False]]
