"""Opening hours on the stop card and the start-date banner (HYL-347), tested by running the
real frontend/app.js in node."""

import json
import re

import pytest

from tests.test_frontend_timeline import NODE, in_page, make_plan, run_js, saved_trip, stop, timeline

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

BANNER = "$('date-banner').hidden"


def hours(open_, no_close=False, note=None):
    return {"open": open_, "no_close": no_close, "note": note}


def card(h, start_date="2027-03-01", **extra):
    """The hours part of the card of a stop visited 11:00-12:00 on a day 09:00-19:00."""
    plan = make_plan([stop("museum", 660, 60, 20, hours=h, **extra)])
    plan["solved_start_date"] = start_date
    html = timeline(plan, f"$('trip-date').value = {json.dumps(start_date or '')}")
    found = re.search(r'<div class="hours">.*?(?=<div class="stop-ctl">)', html)
    return found[0] if found else ""


def words(html):
    return re.sub(r"<[^>]+>", "", html)


def segments(html):
    return [(cls, float(left), float(width)) for cls, left, width in
            re.findall(r'<span class="(hb[^"]*)" style="left:([\d.]+)%;width:([\d.]+)%"', html)]


def test_the_bar_marks_the_visit_on_the_days_hours():
    html = card(hours([[600, 1020]]))
    assert words(html) == "10:00–17:00"
    assert segments(html) == [("hb-open", 10.0, 70.0), ("hb-visit", 20.0, 10.0)]   # of 09:00-19:00
    assert 'aria-label="10:00–17:00. Visit 11:00–12:00."' in html


@pytest.mark.parametrize("h, text", [
    (hours([[540, 720], [600, 1560]]), "09:00–12:00, 10:00–02:00"),
    (hours([[0, 1440]]), "Open 24 hours"),
    (hours([[600, 1440]]), "10:00–24:00"),
    (hours([[600, 1440]], no_close=True), "Opens 10:00, closing time not given"),
    (hours([[540, 780], [840, 1440]], no_close=True), "09:00–13:00, opens 14:00, closing time not given"),
    (hours(None), "Hours unknown, planned as always open"),
    (hours(None, note="by appointment"), "Hours unknown (by appointment), planned as always open"),
    (hours([]), "⚠ Closed this day"),
    (hours([[780, 1020]]), "13:00–17:00 ⚠ the visit is outside these hours"),
])
def test_what_the_card_says(h, text):
    assert words(card(h)) == text


def test_a_missing_closing_time_is_not_drawn_as_open_until_midnight():
    assert segments(card(hours([[600, 1440]], no_close=True)))[0][0] == "hb-open hb-fade"


@pytest.mark.parametrize("status", ["done", "skipped"])
def test_a_finished_stop_gets_no_warning(status):
    assert "warn" not in card(hours([]), status=status) + card(hours([[780, 1020]]), status=status)


def test_a_trip_without_dates_shows_usual_hours():
    assert words(card(hours([[600, 1020]]), start_date=None)) == "Usually 10:00–17:00"
    assert words(card(hours([[600, 1440]], no_close=True), start_date=None)) == \
        "Usually opens 10:00, closing time not given"


def test_a_note_from_the_map_is_escaped():
    html = card(hours(None, note='<img src=x onerror="alert(1)">'))
    assert "<img" not in html and "&lt;img" in html


def test_a_day_without_saved_start_and_end_still_draws():
    plan = make_plan([stop("museum", 660, 60, 20, hours=hours([[600, 1020]]))], day_start=None, day_end=None)
    assert segments(timeline(plan)) == [("hb-open", 0.0, 100.0), ("hb-visit", 0.0, 100.0)]


def test_the_banner_asks_for_a_date_until_there_is_one():
    out = in_page(f"""
      const seen = [], see = () => seen.push({BANNER});
      $("go").handlers.click({{}}); await settle(); see();        // planned without a date
      setDate("2027-03-01"); see();
      setDate(""); see();
      await loadTrip(7); see();                                  // a dated trip
      confirm = () => true; await deleteTrip(7); see();
      return seen;""")
    assert out == [False, True, False, True, False]


def test_a_new_date_hides_hours_that_belong_to_the_old_one():
    plan = make_plan([stop("museum", 660, 60, 20, hours=hours([[600, 1020]]))])
    out = run_js(f"""
      const plan = {json.dumps({**plan, "solved_start_date": "2027-03-01"})};
      $("trip-date").value = "2027-03-01"; render(plan);
      const before = $("timeline").innerHTML;
      $("trip-date").value = "2027-03-02"; $("trip-date").handlers.change({{}});
      [before, $("timeline").innerHTML]""")
    assert "10:00–17:00" in out[0] and "Mon Mar 1" in out[0]
    assert "10:00–17:00" not in out[1] and "Tue Mar 2" in out[1]
    assert "Start date changed: re-optimize to see the hours" in out[1]


@pytest.mark.parametrize("new, header", [("2027-03-02", " · Tue Mar 2"), ("", "")])
def test_changing_a_saved_trips_date_also_hides_its_old_hours(new, header):
    trip = saved_trip(solved_start_date="2027-03-01")
    trip["days"][0].update(date="2027-03-01",
                           stops=[stop("museum", 660, 60, 20, hours=hours([[600, 1020]]))])
    before, after = in_page(f"""
      await loadTrip(7); const before = $("timeline").innerHTML;
      setDate("{new}"); await settle();
      return [before, $("timeline").innerHTML];""", trip)
    assert "Mon Mar 1" in before and "10:00–17:00" in before
    assert "Mar 1" not in after and "10:00–17:00" not in after and header in words(after)
    assert "Start date changed" in after


def test_a_loaded_trip_moved_before_this_visit_shows_its_new_days_hours():
    # The server sends the hours of the trip's dates now, whatever it was planned for.
    trip = saved_trip(start_date="2027-03-02", solved_start_date="2027-03-01")
    trip["days"][0].update(date="2027-03-02", stops=[stop("museum", 660, 60, 20, hours=hours([]))])
    assert "Closed this day" in in_page("await loadTrip(7); return $('timeline').innerHTML;", trip)
