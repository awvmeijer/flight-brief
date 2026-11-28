"""The panel: the same flights briefed every day, so the track record follows fixed routes.

Twenty routes, most of them over the contiguous US and the rest across the North Pacific,
each flown on paper once a day at a fixed hour. For every hour of every flight the brief's
word is set against the pilot reports made near where the aircraft would have been
(docs/DESIGN.md, "Phase 4, Panel and real routes" and "Phase 5, Scorecard").

What a panel flight is, and is not:

- a route and a departure hour chosen by this project. It is not an airline's flight and the
  hour is not from a timetable;
- flown along the great circle at the cruise level and speed a brief assumes for the distance,
  as a medium-size airliner;
- briefed twice, 24 hours and 6 hours before departure, by `brief.make_brief` itself with the
  forecast tiles NOAA had posted by then. Warnings and pilot reports of that moment are not
  kept, so the word comes from the forecast layers only: NOAA's GTG where it reaches, the
  wind-shear estimate elsewhere.

The unit is one route-hour: an hour of a flight, take-off to landing. It is scored when at
least one cruise-level pilot report that states an intensity lies within 100 nm of that
hour's track, within 90 minutes of the aircraft passing, and within 4,000 ft of the cruise
level. The roughest such report is what the hour counts as. An hour with no report nearby is
not scored: no report never counts as smooth air.

This module is the logic only. `jobs/scorecard.py` runs it after the day's reports are stored.
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
from collections.abc import Sequence
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from . import brief, ride
from .core.route import TimedPoint, distance_nm, timeline
from .forecast import layer
from .resolve import Leg
from .vrs import Airport

UTC = dt.timezone.utc
LEADS = (24, 6)                 # hours before departure at which a panel flight is briefed
NEAR_NM = brief.CORRIDOR_NM     # 100 nm
NEAR_FL = brief.CORRIDOR_FT // 100   # 4,000 ft
NEAR_MIN = 90
MIN_ROUTE_HOURS = 30            # a route is shown from this many scored hours
CLASSES = ("smooth", "light", "moderate_or_more")


def _airport(icao: str, iata: str, name: str, location: str, country: str, lat: float,
             lon: float, tz: str) -> Airport:
    return Airport(code=icao, name=name, icao=icao, iata=iata, location=location,
                   country=country, lat=lat, lon=lon, tz=tz)


# Positions and names from OurAirports (public domain), as in the route table.
AIRPORTS = {a.iata: a for a in (
    _airport("KATL", "ATL", "Hartsfield Jackson Atlanta International Airport", "Atlanta", "US",
             33.6367, -84.428101, "America/New_York"),
    _airport("KBOS", "BOS", "General Edward Lawrence Logan International Airport", "Boston", "US",
             42.3643, -71.005203, "America/New_York"),
    _airport("KDEN", "DEN", "Denver International Airport", "Denver", "US",
             39.861698, -104.672997, "America/Denver"),
    _airport("KDFW", "DFW", "Dallas Fort Worth International Airport", "Dallas-Fort Worth", "US",
             32.896801, -97.038002, "America/Chicago"),
    _airport("KJFK", "JFK", "John F Kennedy International Airport", "New York", "US",
             40.639801, -73.7789, "America/New_York"),
    _airport("KLAX", "LAX", "Los Angeles International Airport", "Los Angeles", "US",
             33.942501, -118.407997, "America/Los_Angeles"),
    _airport("KMIA", "MIA", "Miami International Airport", "Miami", "US",
             25.7932, -80.290604, "America/New_York"),
    _airport("KMSP", "MSP", "Minneapolis-St Paul International/Wold-Chamberlain Airport",
             "Minneapolis", "US", 44.882, -93.221802, "America/Chicago"),
    _airport("KORD", "ORD", "Chicago O'Hare International Airport", "Chicago", "US",
             41.9786, -87.9048, "America/Chicago"),
    _airport("KPHX", "PHX", "Phoenix Sky Harbor International Airport", "Phoenix", "US",
             33.434299, -112.012001, "America/Phoenix"),
    _airport("KSEA", "SEA", "Seattle Tacoma International Airport", "Seattle", "US",
             47.449001, -122.308998, "America/Los_Angeles"),
    _airport("KSFO", "SFO", "San Francisco International Airport", "San Francisco", "US",
             37.618999, -122.375, "America/Los_Angeles"),
    _airport("KSLC", "SLC", "Salt Lake City International Airport", "Salt Lake City", "US",
             40.788399, -111.977997, "America/Denver"),
    _airport("PANC", "ANC", "Ted Stevens Anchorage International Airport", "Anchorage", "US",
             61.1744, -149.996002, "America/Anchorage"),
    _airport("PHNL", "HNL", "Honolulu International Airport", "Honolulu", "US",
             21.318701, -157.921997, "Pacific/Honolulu"),
    _airport("RJAA", "NRT", "Narita International Airport", "Tokyo", "JP",
             35.764702, 140.386002, "Asia/Tokyo"),
    _airport("RJTT", "HND", "Tokyo-Haneda International Airport", "Tokyo", "JP",
             35.552299, 139.779999, "Asia/Tokyo"),
)}


@dataclass(frozen=True)
class Flight:
    """One panel flight: a route and the UTC hour it leaves the gate, every day."""
    origin: str          # IATA code, a key of AIRPORTS
    destination: str
    departs: str         # HH:MM UTC

    @property
    def key(self) -> str:
        return f"{self.origin}-{self.destination}"

    @property
    def leg(self) -> Leg:
        return Leg(index=1, origin=AIRPORTS[self.origin], destination=AIRPORTS[self.destination])

    def departure(self, day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day, dt.time.fromisoformat(self.departs), UTC)


# Fourteen routes over the contiguous US, where most pilot reports are made, and six across
# the North Pacific. The hours fall in the US daytime, when pilots report most.
PANEL = (
    Flight("JFK", "LAX", "14:00"), Flight("LAX", "JFK", "16:00"),
    Flight("ORD", "SFO", "15:00"), Flight("SFO", "ORD", "18:00"),
    Flight("ATL", "SEA", "16:00"), Flight("SEA", "ATL", "19:00"),
    Flight("BOS", "DFW", "13:00"), Flight("DFW", "BOS", "17:00"),
    Flight("DEN", "MIA", "15:00"), Flight("MIA", "DEN", "20:00"),
    Flight("MSP", "PHX", "18:00"), Flight("PHX", "MSP", "21:00"),
    Flight("SLC", "ATL", "14:00"), Flight("DEN", "ORD", "22:00"),
    Flight("SFO", "HNL", "18:00"), Flight("HNL", "LAX", "22:00"),
    Flight("SEA", "ANC", "19:00"), Flight("LAX", "HND", "19:00"),
    Flight("NRT", "SFO", "08:00"), Flight("SEA", "NRT", "20:00"),
)


# --- what a brief said ----------------------------------------------------------------------------

class Posted:
    """The tiles as a brief issued at some past moment found them, read through a source that
    gives the tile of exactly one run (`shear_run`, `gtg_run`): the newest run NOAA had posted
    by then that has a tile. No wind and storm-cloud tile, which the word does not need, and
    no GTG for a brief issued too early for GTG to reach the flight."""

    def __init__(self, tiles: Any, with_gtg: bool = True):
        self._tiles, self._with_gtg = tiles, with_gtg
        self._none: set[tuple[str, dt.datetime]] = set()   # runs found to have no tile

    @property
    def errors(self) -> list[str]:
        return self._tiles.errors

    def _newest(self, kind: str, load, runs: list[dt.datetime]):
        for run in runs:
            if (kind, run) in self._none:
                continue
            tile = load(run)
            if tile is None:
                self._none.add((kind, run))
                continue
            return tile, run, None
        return None

    def shear(self, as_of: dt.datetime):
        return self._newest("shear", self._tiles.shear_run,
                            layer.runs_before(as_of, layer.SHEAR_LAG, layer.SHEAR_LOOK_BACK))

    def gtg(self, as_of: dt.datetime):
        if not self._with_gtg:
            return None
        return self._newest("gtg", self._tiles.gtg_run,
                            layer.runs_before(as_of, layer.GTG_LAG, layer.GTG_LOOK_BACK))

    def wx(self, as_of: dt.datetime):
        return None


@dataclass(frozen=True)
class Said:
    """One hour of a panel flight as a brief gave it: the hour's track and its word."""
    hour: int                    # 1-based
    start: dt.datetime
    end: dt.datetime
    track: list[TimedPoint]
    level: int | None            # 0 smooth to 3 severe; None when the brief had no word
    source: str | None           # "forecast" (NOAA's GTG) or "estimate"


def briefed(flight: Flight, day: dt.date, lead: int, posted: Posted, root: Path) -> tuple[int, list[Said]]:
    """(cruise level, the hours) of the brief made `lead` hours before `flight` left on `day`.
    `root` is a snapshot folder with nothing in it: the warnings of that moment are not kept."""
    departure = flight.departure(day)
    made = brief.make_brief(flight.key, flight.leg, day, departure, departure - dt.timedelta(hours=lead),
                            root, tiles=posted)  # type: ignore[arg-type]
    if made.status != "ok" or made.flight is None:
        raise ValueError(f"no brief for {flight.key} on {day} at {lead} h: {made.status}")
    points = timeline(brief.make_flight(flight.key, flight.leg, departure))
    hours = [Said(hour=h.index, start=h.start, end=h.end,
                  track=brief._segment(points, h.start, h.end),  # noqa: SLF001
                  level=h.ride_level, source=h.ride_source) for h in made.hours]
    return made.flight.cruise_fl, hours


# --- what pilots reported -------------------------------------------------------------------------

def near(reports: Sequence[Any], track: list[TimedPoint], cruise_fl: int) -> list[Any]:
    """The reports that count for one route-hour: within 4,000 ft of the cruise level, and
    within 100 nm of a point of the hour's track that the aircraft passes within 90 minutes
    of the report. A report needs `obs_time` (unix seconds), `lat`, `lon`, `fl` and `cls`."""
    window = NEAR_MIN * 60
    t0, t1 = track[0].t.timestamp() - window, track[-1].t.timestamp() + window
    lats = [p.lat for p in track]
    lo, hi = min(lats) - 2, max(lats) + 2
    found = []
    for r in reports:
        if not t0 <= r.obs_time <= t1 or abs(r.fl - cruise_fl) > NEAR_FL or not lo <= r.lat <= hi:
            continue
        if any(abs(p.t.timestamp() - r.obs_time) <= window
               and distance_nm(p.lat, p.lon, r.lat, r.lon) <= NEAR_NM for p in track):
            found.append(r)
    return found


# --- rows -----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Row:
    """One route-hour of one brief. `level` is None when the brief had no word for the hour."""
    day: str             # the UTC date the flight left the gate, YYYY-MM-DD
    flight: str          # "JFK-LAX"
    lead: int            # hours before departure the brief was made
    hour: int            # 1-based, from take-off
    start: int           # the hour's start, unix seconds
    fl: int              # cruise level
    level: int | None
    source: str | None
    reports: int         # pilot reports near this hour
    smooth: int
    light: int
    moderate_or_more: int

    @property
    def worst(self) -> str | None:
        """What the hour counts as: the roughest report near it, or None without one."""
        return next((c for c in reversed(CLASSES) if getattr(self, c)), None)


COLUMNS = tuple(f.name for f in fields(Row))
_OPTIONAL = ("level", "source")


def days_needed(flight: Flight, day: dt.date) -> set[str]:
    """The UTC dates whose pilot reports a flight leaving on `day` is scored with."""
    departure = flight.departure(day)
    points = timeline(brief.make_flight(flight.key, flight.leg, departure))
    window = dt.timedelta(minutes=NEAR_MIN)
    first, last = (points[0].t - window).date(), (points[-1].t + window).date()
    return {(first + dt.timedelta(days=n)).isoformat() for n in range((last - first).days + 1)}


def days_to_score(have: set[str], report_days: set[str], first: dt.date,
                  max_days: int) -> list[dt.date]:
    """The days from `first` on that have no panel row yet and whose pilot reports are all
    stored (every date any panel flight of that day needs), oldest first."""
    if not report_days:
        return []
    last = dt.date.fromisoformat(max(report_days))
    out = []
    for n in range(max((last - first).days + 1, 0)):
        day = first + dt.timedelta(days=n)
        if day.isoformat() in have:
            continue
        if all(days_needed(flight, day) <= report_days for flight in PANEL):
            out.append(day)
    return out[:max(max_days, 0)]


def score_day(day: dt.date, reports: Sequence[Any], tiles: Any, root: Path,
              flights: Sequence[Flight] = PANEL) -> list[Row]:
    """The rows of every panel flight leaving on `day`, both leads. `tiles` gives the tile of
    one run (`shear_run`, `gtg_run`); the briefs are made in the order of their moment, so a
    source that keeps a few decoded tiles is asked for each about once."""
    posted = {lead: Posted(tiles, with_gtg=lead <= layer.GTG_REACH_H) for lead in LEADS}
    todo = sorted(((flight.departure(day) - dt.timedelta(hours=lead), n, lead)
                   for n, flight in enumerate(flights) for lead in LEADS))
    matched: dict[tuple[int, int], dict[str, int]] = {}
    rows = []
    for _, n, lead in todo:
        flight = flights[n]
        cruise_fl, hours = briefed(flight, day, lead, posted[lead], root)
        for h in hours:
            if (n, h.hour) not in matched:        # the reports near an hour do not depend on the lead
                found = near(reports, h.track, cruise_fl)
                matched[(n, h.hour)] = {"reports": len(found), **{
                    c: sum(1 for r in found if r.cls == c) for c in CLASSES}}
            rows.append(Row(day=day.isoformat(), flight=flight.key, lead=lead, hour=h.hour,
                            start=int(h.start.timestamp()), fl=cruise_fl, level=h.level,
                            source=h.source, **matched[(n, h.hour)]))
    order = {flight.key: n for n, flight in enumerate(flights)}
    rows.sort(key=lambda r: (order[r.flight], -r.lead, r.hour))
    return rows


def rows_to_bytes(rows: Sequence[Row]) -> bytes:
    """The rows as a gzip CSV with a header line; an empty value is an empty field."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow(["" if getattr(row, name) is None else getattr(row, name)
                         for name in COLUMNS])
    return gzip.compress(out.getvalue().encode(), compresslevel=9, mtime=0)


def rows_from_bytes(data: bytes) -> list[Row]:
    reader = csv.DictReader(io.StringIO(gzip.decompress(data).decode()))
    if reader.fieldnames is not None and tuple(reader.fieldnames) != COLUMNS:
        raise ValueError(f"unexpected panel columns {reader.fieldnames}")
    return [Row(day=r["day"], flight=r["flight"], source=r["source"] or None,
                level=int(r["level"]) if r["level"] else None,
                **{k: int(r[k]) for k in COLUMNS if k not in ("day", "flight", *_OPTIONAL)})
            for r in reader]


# --- the summary ------------------------------------------------------------------------------------

def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _split(rows: Sequence[Row]) -> dict[str, Any]:
    """Scored hours by what they count as: how many, and the share of each class."""
    worst = [r.worst for r in rows]
    return {"hours": len(rows), **{c: _share(worst.count(c), len(rows)) for c in CLASSES}}


def _lead(rows: Sequence[Row], lead: int, flights: Sequence[Flight]) -> dict[str, Any]:
    said = [r for r in rows if r.level is not None]
    scored = [r for r in said if r.reports]
    routes = []
    for flight in flights:
        own = [r for r in rows if r.flight == flight.key]
        own_said = [r for r in own if r.level is not None]
        own_scored = [r for r in own_said if r.reports]
        shown = len(own_scored) >= MIN_ROUTE_HOURS
        entry: dict[str, Any] = {
            "key": flight.key, "from": AIRPORTS[flight.origin].location,
            "to": AIRPORTS[flight.destination].location, "departs": flight.departs,
            "hours": len(own), "said": len(own_said), "scored": len(own_scored), "shown": shown}
        if shown:
            entry["calm"] = _split([r for r in own_scored if r.level == 0])
            entry["bumpy"] = _split([r for r in own_scored if (r.level or 0) >= 1])
        routes.append(entry)
    return {
        "lead": lead, "hours": len(rows), "said": len(said), "scored": len(scored),
        "coverage": _share(len(scored), len(said)),
        "sources": {s: sum(1 for r in scored if r.source == s) for s in ("forecast", "estimate")},
        "table": [{"word": word, **_split([r for r in scored if r.level == level])}
                  for level, word in enumerate(ride.WORDS)],
        "routes": routes,
    }


def summarise(rows: Sequence[Row], flights: Sequence[Flight] = PANEL) -> dict[str, Any]:
    """The panel as the page reads it: per lead, how many route-hours were flown, had a word
    and were scored; the scored hours by the word the brief gave; and every route, with its
    own split once it has 30 scored hours."""
    days = sorted({r.day for r in rows})
    span = ((dt.date.fromisoformat(days[-1]) - dt.date.fromisoformat(days[0])).days + 1
            if days else 0)
    return {
        "flights": len(flights),
        "period": {"from": days[0] if days else None, "to": days[-1] if days else None,
                   "days": span},
        "near": {"nm": round(NEAR_NM), "minutes": NEAR_MIN, "feet": NEAR_FL * 100},
        "min_route_hours": MIN_ROUTE_HOURS,
        "leads": [_lead([r for r in rows if r.lead == lead], lead, flights) for lead in LEADS],
    }
