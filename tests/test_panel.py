"""The panel: fixed flights, which reports count for a route-hour, the rows and the summary.
No network; the tiles are the fakes of test_scorecard."""
import datetime as dt
from pathlib import Path

import pytest

from flight_brief import brief, panel, ride
from flight_brief.core.route import timeline
from flight_brief.panel import PANEL, Flight, Row
from test_scorecard import FakeTiles, report, utc

DAY = dt.date(2026, 11, 17)
JFK_LAX = PANEL[0]


def track(flight: Flight = JFK_LAX, day: dt.date = DAY):
    return timeline(brief.make_flight(flight.key, flight.leg, flight.departure(day)))


def row(flight="JFK-LAX", lead=24, hour=1, level=0, source="estimate", day="2026-11-17",
        smooth=0, light=0, rough=0) -> Row:
    return Row(day=day, flight=flight, lead=lead, hour=hour, start=0, fl=360, level=level,
               source=source if level is not None else None, reports=smooth + light + rough,
               smooth=smooth, light=light, moderate_or_more=rough)


def test_the_panel_is_twenty_routes_at_cruise_levels_the_forecasts_cover():
    assert len(PANEL) == 20 and len({f.key for f in PANEL}) == 20
    us = 0
    for flight in PANEL:
        made = brief.make_flight(flight.key, flight.leg, flight.departure(DAY))
        assert brief.SHEAR_FL[0] <= made.cruise_fl <= brief.SHEAR_FL[1]
        ends = (flight.leg.origin, flight.leg.destination)
        us += all(brief.in_conus(a.lat, a.lon) for a in ends)
        assert all(brief.reports_cover(a.lat, a.lon) for a in ends)   # where pilots report
    assert us == 14
    assert JFK_LAX.departure(DAY) == utc("2026-11-17T14:00") and JFK_LAX.key == "JFK-LAX"


def test_a_report_counts_within_100_nm_90_minutes_and_4000_ft():
    points = track()
    hour = brief._segment(points, points[0].t, points[0].t + dt.timedelta(hours=1))
    mid = hour[len(hour) // 2]
    at = lambda minutes: f"{mid.t + dt.timedelta(minutes=minutes):%Y-%m-%dT%H:%M}"   # noqa: E731
    on = report(at(0), lat=mid.lat, lon=mid.lon, fl=360)
    assert panel.near([on], hour, 360) == [on]
    assert panel.near([report(at(0), lat=mid.lat, lon=mid.lon, fl=400)], hour, 360) != []
    assert panel.near([report(at(0), lat=mid.lat, lon=mid.lon, fl=410)], hour, 360) == []
    assert panel.near([report(at(0), lat=mid.lat + 1.5, lon=mid.lon, fl=360)], hour, 360) != []   # 90 nm
    assert panel.near([report(at(0), lat=mid.lat + 1.9, lon=mid.lon, fl=360)], hour, 360) == []   # 114 nm
    # 100 minutes from the nearest point, but within 90 of the hour's last point 80 nm on: not near that one
    late = report(f"{hour[-1].t + dt.timedelta(minutes=100):%Y-%m-%dT%H:%M}", lat=hour[-1].lat, lon=hour[-1].lon, fl=360)
    assert panel.near([late], hour, 360) == []
    edge = report(f"{hour[-1].t + dt.timedelta(minutes=85):%Y-%m-%dT%H:%M}", lat=hour[-1].lat, lon=hour[-1].lon, fl=360)
    assert panel.near([edge], hour, 360) == [edge]


def test_an_hour_counts_as_the_roughest_report_near_it():
    assert row(smooth=3).worst == "smooth" and row(smooth=3, light=1).worst == "light"
    assert row(smooth=3, light=1, rough=1).worst == "moderate_or_more" and row().worst is None


def test_rows_survive_the_gzip_csv_round_trip():
    rows = [row(smooth=2, rough=1), row(level=None, hour=2), row(lead=6, level=3, source="forecast", light=4)]
    data = panel.rows_to_bytes(rows)
    assert panel.rows_from_bytes(data) == rows and panel.rows_to_bytes(rows) == data
    with pytest.raises(ValueError, match="unexpected panel columns"):
        import gzip
        panel.rows_from_bytes(gzip.compress(b"a,b\n1,2\n"))


def test_a_day_waits_for_the_reports_of_every_date_its_flights_need():
    assert panel.days_needed(JFK_LAX, DAY) == {"2026-11-17"}
    late = next(f for f in PANEL if f.key == "SEA-NRT")
    assert panel.days_needed(late, DAY) == {"2026-11-17", "2026-11-18"}
    stored = {f"2026-11-{d}" for d in (14, 15, 16, 17, 19)}
    first = dt.date(2026, 11, 15)
    # the 17th needs the 18th, which is not stored; the 18th and 19th have no later day yet
    assert panel.days_to_score(set(), stored, first, 10) == [dt.date(2026, 11, 15), dt.date(2026, 11, 16)]
    assert panel.days_to_score({"2026-11-15"}, stored, first, 10) == [dt.date(2026, 11, 16)]
    assert panel.days_to_score(set(), stored, first, 1) == [dt.date(2026, 11, 15)]
    assert panel.days_to_score(set(), set(), first, 10) == []


def test_a_day_is_briefed_twice_per_flight_and_matched_once(tmp_path: Path):
    points = track()
    on = report(f"{points[10].t:%Y-%m-%dT%H:%M}", lat=points[10].lat, lon=points[10].lon, fl=350, stated="MOD")
    calm = report(f"{points[10].t:%Y-%m-%dT%H:%M}", lat=points[10].lat, lon=points[10].lon, fl=370, stated="NEG")
    tiles = FakeTiles()
    rows = panel.score_day(DAY, [on, calm], tiles, tmp_path, flights=PANEL[:2])
    mine = [r for r in rows if r.flight == "JFK-LAX"]
    assert [r.lead for r in mine] == [24] * 5 + [6] * 5 and [r.hour for r in mine[:5]] == [1, 2, 3, 4, 5]
    assert {r.fl for r in mine} == {360} and mine[0].start == int(points[0].t.timestamp())
    for lead in (24, 6):
        first = next(r for r in mine if r.lead == lead and r.hour == 1)
        assert (first.reports, first.smooth, first.light, first.moderate_or_more) == (2, 1, 0, 1)
        assert first.worst == "moderate_or_more"
    # the fake GTG tile says 0.17 everywhere it has data: light for a medium aircraft, from the forecast
    six = [r for r in mine if r.lead == 6 and r.level is not None]
    assert six and {(r.level, r.source) for r in six} == {(ride.noaa_level(0.17, "medium"), "forecast")}
    # no GTG tile is asked for a brief made 24 hours ahead, which GTG cannot reach
    early = min(when for kind, when in tiles.calls if kind == "gtg")
    assert early >= utc("2026-11-17T08:00") - dt.timedelta(hours=18)
    assert rows == sorted(rows, key=lambda r: ([f.key for f in PANEL].index(r.flight), -r.lead, r.hour))


def test_summarise_counts_hours_words_and_routes():
    rows = (
        [row(hour=n, level=0, smooth=1) for n in range(20)]                 # called smooth, was smooth
        + [row(hour=n, level=0, rough=1) for n in range(5)]                 # called smooth, was rough
        + [row(hour=n, level=2, rough=2, light=1) for n in range(6)]        # called moderate, was rough
        + [row(hour=n, level=1, light=1) for n in range(2)]                 # called light, was light
        + [row(hour=n, level=1) for n in range(7)]                          # a word, no report near
        + [row(hour=n, level=None, smooth=1) for n in range(3)]             # a report, no word
        + [row(flight="LAX-JFK", hour=n, level=2, rough=1, day="2026-11-19") for n in range(29)]
        + [row(lead=6, hour=1, level=3, source="forecast", rough=1)])
    out = panel.summarise(rows)
    assert out["flights"] == 20 and out["min_route_hours"] == 30
    assert out["period"] == {"from": "2026-11-17", "to": "2026-11-19", "days": 3}
    assert out["near"] == {"nm": 100, "minutes": 90, "feet": 4000}
    day, six = out["leads"]
    assert (day["lead"], day["hours"], day["said"], day["scored"]) == (24, 72, 69, 62)
    assert day["coverage"] == round(62 / 69, 3) and day["sources"] == {"forecast": 0, "estimate": 62}
    assert day["table"] == [
        {"word": "smooth", "hours": 25, "smooth": 0.8, "light": 0.0, "moderate_or_more": 0.2},
        {"word": "light", "hours": 2, "smooth": 0.0, "light": 1.0, "moderate_or_more": 0.0},
        {"word": "moderate", "hours": 35, "smooth": 0.0, "light": 0.0, "moderate_or_more": 1.0},
        {"word": "severe", "hours": 0, "smooth": None, "light": None, "moderate_or_more": None}]
    assert len(day["routes"]) == 20
    assert day["routes"][0] == {
        "key": "JFK-LAX", "from": "New York", "to": "Los Angeles", "departs": "14:00",
        "hours": 43, "said": 40, "scored": 33, "shown": True,
        "calm": {"hours": 25, "smooth": 0.8, "light": 0.0, "moderate_or_more": 0.2},
        "bumpy": {"hours": 8, "smooth": 0.0, "light": 0.25, "moderate_or_more": 0.75}}
    assert day["routes"][1] == {"key": "LAX-JFK", "from": "Los Angeles", "to": "New York",
                                "departs": "16:00", "hours": 29, "said": 29, "scored": 29,
                                "shown": False}                    # one hour short of 30
    assert (six["hours"], six["scored"], six["sources"]) == (1, 1, {"forecast": 1, "estimate": 0})
    assert six["table"][3] == {"word": "severe", "hours": 1, "smooth": 0.0, "light": 0.0, "moderate_or_more": 1.0}


def test_no_rows_still_give_the_whole_shape():
    out = panel.summarise([])
    assert out["period"] == {"from": None, "to": None, "days": 0}
    assert [lead["scored"] for lead in out["leads"]] == [0, 0] and out["leads"][0]["coverage"] is None
