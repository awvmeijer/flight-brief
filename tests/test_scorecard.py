"""The scorecard: which run answers for a pilot report, what the tiles say there, the summary
the page reads, and the daily job with a fake report service and fake tiles. No network."""
import datetime as dt
import functools
import gzip
import itertools
import json

import numpy as np
import pytest

from flight_brief import panel, ride, scorecard
from flight_brief.forecast import heartbeat, tiles
from flight_brief.forecast import shear_tiles as st
from flight_brief.forecast.layer import TileSource
from flight_brief.forecast.store import LocalStore
from flight_brief.jobs import scorecard as job
from flight_brief.scorecard import Report, Row
from test_forecast_brief import LEVELS, gtg_tile
from test_tiles import GRID

UTC = dt.timezone.utc


def utc(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)


def report(at: str, lat=38.5, lon=-98.0, fl=350, stated="MOD") -> Report:
    return Report(int(utc(at).timestamp()), lat, lon, fl, scorecard.classify(stated), stated)


# --- classification and regions -----------------------------------------------------------------

def test_stated_intensity_becomes_one_of_three_classes_or_nothing():
    assert scorecard.classify("NEG") == "smooth"
    assert scorecard.classify("LGT") == scorecard.classify("LGT-MOD") == "light"
    for stated in ("MOD", "MOD-SEV", "SEV", "SEV-EXTM", "EXTM"):
        assert scorecard.classify(stated) == "moderate_or_more"
    for stated in ("", None, "UNKN", "SMOOTH", "LGT-"):
        assert scorecard.classify(stated) is None
    assert scorecard.classify(" mod ") == "moderate_or_more"   # as typed, with spaces


def test_regions_are_the_us_the_north_pacific_and_everything_else():
    assert scorecard.region(38.5, -98.0) == "us"                 # Kansas
    assert scorecard.region(35.0, 145.0) == "north_pacific"      # off Japan
    assert scorecard.region(25.0, 175.0) == "north_pacific"      # west of Hawaii, past the antimeridian
    assert scorecard.region(25.0, -170.0) == "north_pacific"     # between Hawaii and the antimeridian
    assert scorecard.region(25.0, 190.0) == "north_pacific"      # the same place, 0 to 360
    assert scorecard.region(50.0, 10.0) == "elsewhere"           # Europe
    assert scorecard.region(47.45, -122.31) == "us"              # Seattle, west of 125W's box edge
    assert scorecard.region(45.0, -126.0) == "north_pacific"     # off Oregon
    assert scorecard.region(55.0, -123.0) == "elsewhere"         # British Columbia, east of 125W
    for lat, lon, want in ((20.0, 130.0, "north_pacific"), (19.9, 150.0, "elsewhere"),
                           (65.0, -125.0, "north_pacific"), (65.1, 180.0, "elsewhere"),
                           (40.0, 129.9, "elsewhere"), (40.0, -124.9, "elsewhere"),
                           (-30.0, 160.0, "elsewhere")):
        assert scorecard.region(lat, lon) == want, (lat, lon)


def test_a_record_counts_when_it_is_at_cruise_level_with_a_position_and_an_intensity():
    good = {"obsTime": 1795000000, "lat": 38.5, "lon": -98.0, "fltLvl": 350, "tbInt1": "LGT-MOD",
            "rawOb": "UA /OV ..."}
    assert scorecard.report_from_record(good) == Report(1795000000, 38.5, -98.0, 350, "light", "LGT-MOD")
    assert scorecard.report_from_record(good | {"fltLvl": "290"}).fl == 290   # a level as text
    assert scorecard.report_from_record(good | {"fltLvl": 440}).fl == 440
    for change in ({"fltLvl": 280}, {"fltLvl": 441}, {"fltLvl": None}, {"fltLvl": "UNKN"},
                   {"tbInt1": ""}, {"tbInt1": None}, {"lat": None}, {"lon": None},
                   {"obsTime": None}, {"lat": float("nan")}):
        assert scorecard.report_from_record(good | change) is None, change
    assert scorecard.report_from_record({}) is None


# --- which run answers ----------------------------------------------------------------------------

@pytest.mark.parametrize("at, valid, run_6, run_24", [
    ("2026-11-19T23:50", "2026-11-20T00:00", "2026-11-19T18:00", "2026-11-19T00:00"),
    ("2026-11-20T00:10", "2026-11-20T00:00", "2026-11-19T18:00", "2026-11-19T00:00"),
    ("2026-11-20T01:29", "2026-11-20T00:00", "2026-11-19T18:00", "2026-11-19T00:00"),
    ("2026-11-20T01:30", "2026-11-20T00:00", "2026-11-19T18:00", "2026-11-19T00:00"),  # halfway: earlier
    ("2026-11-20T01:31", "2026-11-20T03:00", "2026-11-19T18:00", "2026-11-19T00:00"),  # 9 h and 27 h
    ("2026-11-20T04:31", "2026-11-20T06:00", "2026-11-20T00:00", "2026-11-19T06:00"),
    ("2026-11-20T10:15", "2026-11-20T09:00", "2026-11-20T00:00", "2026-11-19T06:00"),
    ("2026-11-20T22:31", "2026-11-21T00:00", "2026-11-20T18:00", "2026-11-20T00:00"),
    ("2026-12-01T00:10", "2026-12-01T00:00", "2026-11-30T18:00", "2026-11-30T00:00"),  # month end
    ("2027-01-01T02:00", "2027-01-01T03:00", "2026-12-31T18:00", "2026-12-31T00:00"),  # year end
])
def test_the_estimate_is_scored_from_the_run_6_or_24_hours_before_its_valid_time(at, valid, run_6, run_24):
    assert scorecard.estimate_valid_time(utc(at)) == utc(valid)
    assert scorecard.estimate_run(utc(at), "6") == utc(run_6)
    assert scorecard.estimate_run(utc(at), "24") == utc(run_24)


@pytest.mark.parametrize("at, valid, lead_6, lead_12", [
    ("2026-11-19T23:50", "2026-11-20T00:00", ("2026-11-19T18:00", 6), ("2026-11-19T12:00", 12)),
    ("2026-11-20T00:10", "2026-11-20T00:00", ("2026-11-19T18:00", 6), ("2026-11-19T12:00", 12)),
    ("2026-11-20T01:29", "2026-11-20T01:00", ("2026-11-19T18:00", 7), ("2026-11-19T12:00", 13)),
    ("2026-11-20T01:30", "2026-11-20T01:00", ("2026-11-19T18:00", 7), ("2026-11-19T12:00", 13)),
    ("2026-11-20T01:31", "2026-11-20T02:00", ("2026-11-19T18:00", 8), ("2026-11-19T12:00", 14)),
    ("2026-11-20T05:20", "2026-11-20T05:00", ("2026-11-19T18:00", 11), ("2026-11-19T12:00", 17)),
    ("2026-11-20T05:40", "2026-11-20T06:00", ("2026-11-20T00:00", 6), ("2026-11-19T18:00", 12)),
    ("2026-11-20T23:31", "2026-11-21T00:00", ("2026-11-20T18:00", 6), ("2026-11-20T12:00", 12)),
    ("2026-12-01T03:10", "2026-12-01T03:00", ("2026-11-30T18:00", 9), ("2026-11-30T12:00", 15)),
])
def test_the_forecast_is_scored_from_the_run_that_has_the_hour_at_6_to_11_or_12_to_17(
        at, valid, lead_6, lead_12):
    assert scorecard.forecast_valid_time(utc(at)) == utc(valid)
    assert scorecard.forecast_run(utc(at), "6") == (utc(lead_6[0]), lead_6[1])
    assert scorecard.forecast_run(utc(at), "12") == (utc(lead_12[0]), lead_12[1])


def test_every_minute_of_two_days_gets_a_synoptic_run_at_the_stated_lead():
    start = utc("2026-11-30T00:00")
    for minute in range(0, 2 * 24 * 60, 7):
        at = start + dt.timedelta(minutes=minute, seconds=13)
        valid = scorecard.estimate_valid_time(at)
        assert valid.hour % 3 == 0 and abs(valid - at) <= dt.timedelta(minutes=90)
        for lead, allowed in (("6", (6, 9)), ("24", (24, 27))):
            run = scorecard.estimate_run(at, lead)
            assert run.hour in (0, 6, 12, 18) and (run.minute, run.second) == (0, 0)
            assert (valid - run) / dt.timedelta(hours=1) in allowed
        whole = scorecard.forecast_valid_time(at)
        assert abs(whole - at) <= dt.timedelta(minutes=30)
        for lead, lo in (("6", 6), ("12", 12)):
            run, hour = scorecard.forecast_run(at, lead)
            assert run.hour in (0, 6, 12, 18) and lo <= hour <= lo + 5
            assert run + dt.timedelta(hours=hour) == whole


def test_leads_other_than_the_scored_ones_and_times_without_a_zone_are_refused():
    with pytest.raises(ValueError):
        scorecard.estimate_run(utc("2026-11-20T00:00"), "12")
    with pytest.raises(ValueError):
        scorecard.forecast_run(utc("2026-11-20T00:00"), "24")
    with pytest.raises(ValueError):
        scorecard.estimate_valid_time(dt.datetime(2026, 11, 20))


# --- the GTG neighbourhood ------------------------------------------------------------------------

RUN = utc("2026-11-20T00:00")
HOT = (130, 225)   # a tile cell (row, column) near the middle of the grid


@functools.cache
def cell_centre(row: int, col: int) -> tuple[float, float]:
    """A latitude and longitude well inside a tile cell, found by search."""
    lats, lons = np.meshgrid(np.arange(30, 45, 0.01), np.arange(-110, -90, 0.01), indexing="ij")
    c, r = tiles.lambert_xy(GRID, lats, lons)
    inside = (np.rint(r) // tiles.BLOCK == row) & (np.rint(c) // tiles.BLOCK == col)
    return float(lats[inside].mean()), float(lons[inside].mean())


def gtg_with(cells: dict[tuple[float, float], int], hour=7, level=360, fill=0) -> tiles.Tile:
    """A GTG tile holding `fill` everywhere, and the given counts in the cells that contain
    the given positions, at one forecast hour and level."""
    tile = gtg_tile(RUN, fill)
    for (lat, lon), counts in cells.items():
        row, col = tile.cell(lat, lon)
        tile.edr[hour, LEVELS.index(level), row, col] = counts
    return tile


def test_the_forecast_value_is_the_highest_of_5_by_5_points_half_a_degree_each_way():
    lat, lon = cell_centre(*HOT)
    tile = gtg_with({(lat, lon): 60})
    assert tile.sample(lat, lon, 360, 7) == pytest.approx(0.30)
    assert scorecard.sample_forecast(tile, lat, lon, 360, 7) == 0.30
    for dlat, dlon in itertools.product(scorecard.NEAR_DEG, repeat=2):   # every one of the 25 points
        assert scorecard.sample_forecast(tile, lat - dlat, lon - dlon, 360, 7) == 0.30, (dlat, dlon)
    assert len(scorecard.NEAR_DEG) == 5 and max(scorecard.NEAR_DEG) == 0.5
    # A quarter of a degree past the reach, in either direction, it is not found.
    assert scorecard.sample_forecast(tile, lat - 0.75, lon, 360, 7) == 0.0
    assert scorecard.sample_forecast(tile, lat, lon + 0.75, 360, 7) == 0.0
    # Another hour and another level hold nothing.
    assert scorecard.sample_forecast(tile, lat, lon, 360, 8) == 0.0
    assert scorecard.sample_forecast(tile, lat, lon, 330, 7) == 0.0


def test_the_highest_of_two_values_in_reach_wins():
    lat, lon = cell_centre(*HOT)
    tile = gtg_with({(lat, lon): 60, (lat + 0.25, lon - 0.5): 80})
    assert scorecard.sample_forecast(tile, lat, lon, 360, 7) == 0.40
    assert scorecard.sample_forecast(tile, lat - 0.5, lon, 360, 7) == 0.30   # the higher is out of reach


def test_the_forecast_level_is_the_tile_level_nearest_the_report_within_fl285_to_fl435():
    lat, lon = cell_centre(*HOT)
    tile = gtg_with({(lat, lon): 60})                    # at FL360
    assert scorecard.sample_forecast(tile, lat, lon, 350, 7) == 0.30
    assert scorecard.sample_forecast(tile, lat, lon, 374, 7) == 0.30
    assert scorecard.sample_forecast(tile, lat, lon, 345, 7) == 0.0    # a tie goes to the lower level
    assert scorecard.sample_forecast(tile, lat, lon, 376, 7) == 0.0    # FL390
    low, high = gtg_with({(lat, lon): 60}, level=300), gtg_with({(lat, lon): 60}, level=420)
    assert scorecard.sample_forecast(low, lat, lon, 285, 7) == 0.30
    assert scorecard.sample_forecast(low, lat, lon, 284, 7) is None
    assert scorecard.sample_forecast(high, lat, lon, 435, 7) == 0.30
    assert scorecard.sample_forecast(high, lat, lon, 436, 7) is None
    assert scorecard.sample_forecast(high, lat, lon, 440, 7) is None


def test_points_without_data_are_ignored_and_no_data_at_all_is_no_value():
    lat, lon = cell_centre(*HOT)
    gaps = gtg_with({(lat, lon): 60}, fill=tiles.MISSING)
    assert scorecard.sample_forecast(gaps, lat - 0.5, lon + 0.25, 360, 7) == 0.30
    assert scorecard.sample_forecast(gaps, lat - 0.75, lon, 360, 7) is None
    assert scorecard.sample_forecast(gtg_tile(RUN, tiles.MISSING), lat, lon, 360, 7) is None
    full = gtg_tile(RUN, 20)
    assert scorecard.sample_forecast(full, 20.0, -160.0, 360, 7) is None    # outside the grid
    assert scorecard.sample_forecast(full, lat, lon, 360, 19) is None       # an hour the tile lacks
    assert scorecard.sample_forecast(full, lat, lon + 360, 360, 7) == 0.10  # longitude 0 to 360
    assert scorecard.sample_forecast(None, lat, lon, 360, 7) is None


# --- the index tile, end to end -------------------------------------------------------------------

def shear_tile(run: dt.datetime, hours=(6, 9, 24, 27), fill=st.MISSING, ti1=None) -> st.ShearTile:
    if ti1 is None:
        ti1 = np.full((len(hours), 3, st.NJ, st.NI), fill, np.uint8)
    meta = {"format": st.FORMAT, "step": st.STEP, "run": f"{run:%Y-%m-%dT%H:00Z}"}
    return st.ShearTile(ti1, list(hours), list(st.LAYER_FLS), meta)


def test_a_report_is_scored_from_the_two_index_tiles_issued_before_it():
    rep = report("2026-11-20T12:10", lat=40.0, lon=-100.0, fl=350, stated="SEV")
    row_, col = st.grid_index(40.0, -100.0)
    near = shear_tile(utc("2026-11-20T06:00"))      # 6 h before the 12Z valid time
    near.ti1[0, 1, row_, col] = 30                  # forecast hour 6, the FL363 layer: 15.0
    near.ti1[1, 1, row_, col] = 99                  # forecast hour 9: not this report's
    near.ti1[0, 0, row_, col] = 77                  # the FL320 layer: not this report's
    far = shear_tile(utc("2026-11-19T12:00"))       # 24 h before
    far.ti1[2, 1, row_, col] = 50                   # forecast hour 24: 25.0
    shear = {near.run: near, far.run: far}
    asked = []

    def gtg_run(run):
        asked.append(run)
        return None

    rows, stats = scorecard.score([rep], shear.get, gtg_run)
    assert rows == [Row(day="2026-11-20", obs_time=rep.obs_time, lat=40.0, lon=-100.0, fl=350,
                        cls="moderate_or_more", stated="SEV", region="us",
                        est_6=15.0, est_24=25.0, gtg_6=None, gtg_12=None)]
    assert (stats["est_6"], stats["est_24"], stats["gtg_6"], stats["gtg_12"]) == (1, 1, 0, 0)
    assert stats["missing_shear"] == []
    assert asked == stats["missing_gtg"] == [utc("2026-11-20T00:00"), utc("2026-11-20T06:00")]
    assert stats["missing_values"] == {"estimate": 0, "forecast": 2}
    # The tile's own choice of forecast hour is the one the run was picked for.
    assert near.sample(40.0, -100.0, 350, rep.at) == (15.0, 363, 6)
    assert far.sample(40.0, -100.0, 350, rep.at) == (25.0, 363, 24)


def test_a_report_before_a_3_hourly_valid_time_reads_forecast_hours_9_and_27():
    rep = report("2026-11-20T01:31", lat=-30.0, lon=179.9, fl=410, stated="NEG")   # valid 03Z
    row_, col = st.grid_index(-30.0, 179.9)
    near, far = shear_tile(utc("2026-11-19T18:00")), shear_tile(utc("2026-11-19T00:00"))
    near.ti1[1, 2, row_, col] = 21     # forecast hour 9, the FL415 layer: 10.5
    far.ti1[3, 2, row_, col] = 8       # forecast hour 27: 4.0
    rows, stats = scorecard.score([rep], {near.run: near, far.run: far}.get, lambda run: None)
    assert (rows[0].est_6, rows[0].est_24, rows[0].region) == (10.5, 4.0, "elsewhere")
    assert rows[0].day == "2026-11-20" and rows[0].cls == "smooth"


def test_a_run_without_a_tile_and_a_cell_without_data_leave_the_value_empty():
    reps = [report("2026-11-20T12:10"), report("2026-11-20T12:20", lat=86.0)]
    near = shear_tile(utc("2026-11-20T06:00"), fill=10)
    rows, stats = scorecard.score(reps, {near.run: near}.get, lambda run: None)
    assert [(r.est_6, r.est_24) for r in rows] == [(5.0, None), (None, None)]   # 86N has no index
    assert stats["est_6"] == 1 and stats["missing_shear"] == [utc("2026-11-19T12:00")]
    assert stats["missing_values"]["estimate"] == 2


def test_each_tile_is_asked_for_once_and_in_time_order_for_a_whole_day():
    reps = [report(f"2026-11-20T{h:02d}:{m:02d}") for h in range(24) for m in (5, 35)]
    calls = {"shear": [], "gtg": []}
    shear, gtg = shear_tile(RUN, fill=24), gtg_tile(RUN, 34)

    def shear_run(run):
        calls["shear"].append(run)
        return shear_tile(run, ti1=shear.ti1)

    def gtg_run(run):
        calls["gtg"].append(run)
        return gtg

    rows, stats = scorecard.score(reps, shear_run, gtg_run)
    for kind in calls:
        assert calls[kind] == sorted(set(calls[kind])), kind
    # 6 h and 24 h before the nine valid times from 00Z to the next 00Z: eight runs in all.
    assert calls["shear"] == [utc("2026-11-19T00:00") + dt.timedelta(hours=6 * n) for n in range(8)]
    assert calls["gtg"] == [utc("2026-11-19T12:00") + dt.timedelta(hours=6 * n) for n in range(6)]
    assert all((r.est_6, r.est_24, r.gtg_6, r.gtg_12) == (12.0, 12.0, 0.17, 0.17) for r in rows)
    assert [stats[k] for k in scorecard.VALUE_KEYS] == [48] * 4


# --- rows as a file ---------------------------------------------------------------------------------

def test_rows_survive_the_gzip_csv_round_trip():
    rows = [
        Row("2026-11-20", 1795000000, 38.5, -98.0, 350, "light", "LGT-MOD", "us", 12.5, 0.0, 0.175, None),
        Row("2026-11-20", 1795000060, -17.76, 179.9, 290, "smooth", "NEG", "elsewhere"),
        Row("2026-11-21", 1795090000, 35.0437, 145.0, 440, "moderate_or_more", "SEV-EXTM",
            "north_pacific", None, 127.0, None, 0.44),
    ]
    data = scorecard.rows_to_bytes(rows)
    assert scorecard.rows_from_bytes(data) == rows
    assert data == scorecard.rows_to_bytes(rows)             # the same bytes every time
    lines = gzip.decompress(data).decode().splitlines()
    assert lines[0] == "day,obs_time,lat,lon,fl,cls,stated,region,est_6,est_24,gtg_6,gtg_12"
    assert lines[1] == "2026-11-20,1795000000,38.5,-98.0,350,light,LGT-MOD,us,12.5,0.0,0.175,"
    assert lines[2] == "2026-11-20,1795000060,-17.76,179.9,290,smooth,NEG,elsewhere,,,,"
    assert scorecard.rows_from_bytes(scorecard.rows_to_bytes([])) == []
    with pytest.raises(ValueError, match="columns"):
        scorecard.rows_from_bytes(gzip.compress(b"day,lat\n2026-11-20,1\n"))


# --- the summary ------------------------------------------------------------------------------------

def test_auc_is_the_share_of_pairs_ranked_right_with_ties_counting_half():
    # 3 beats 1 and 2 and ties 3: 2.5 of 3, twice. 1 ties 1 and loses twice: 0.5 of 3.
    assert scorecard.auc([3, 3, 1], [1, 2, 3], min_each=1) == pytest.approx(5.5 / 9)
    assert scorecard.auc([5, 6], [1, 2, 3], min_each=1) == 1.0
    assert scorecard.auc([1, 2], [5, 6, 7], min_each=1) == 0.0
    assert scorecard.auc([4, 4], [4, 4, 4], min_each=1) == 0.5
    assert scorecard.auc([], [1.0], min_each=0) is None
    rng = np.random.default_rng(7)
    pos, neg = rng.integers(0, 12, 57) * 0.5, rng.integers(0, 9, 43) * 0.5   # many ties
    brute = sum((p > n) + 0.5 * (p == n) for p in pos for n in neg) / (len(pos) * len(neg))
    assert scorecard.auc(pos, neg) == pytest.approx(brute)


def test_auc_needs_30_reports_of_each_kind():
    assert scorecard.auc([2.0] * 29, [1.0] * 500) is None
    assert scorecard.auc([2.0] * 500, [1.0] * 29) is None
    assert scorecard.auc([2.0] * 30, [1.0] * 30) == 1.0


DAYS = [f"2026-11-{d}" for d in range(14, 24)]   # ten days


def make_rows(cls: str, count: int, region="us", days=DAYS, **columns) -> list[Row]:
    """`count` rows of one stated class; each column is a list of [value] * n blocks."""
    out = []
    for i in range(count):
        day = days[i % len(days)]
        values = {k: v[i] for k, v in columns.items()}
        out.append(Row(day, int(utc(day).timestamp()) + 60 * i, 38.5, -98.0, 350, cls,
                       {"smooth": "NEG", "light": "LGT", "moderate_or_more": "MOD"}[cls],
                       region, **values))
    return out


def hand_made() -> list[Row]:
    us = (make_rows("smooth", 40,
                    est_6=[5.0] * 20 + [12.0] * 12 + [25.0] * 8,
                    est_24=[5.0] * 25 + [None] * 15,
                    gtg_6=[0.05] * 28 + [0.17] * 12)
          + make_rows("light", 40,
                      est_6=[5.0] * 16 + [12.0] * 16 + [25.0] * 8,
                      est_24=[12.0] * 40,
                      gtg_6=[0.05] * 20 + [0.17] * 20)
          + make_rows("moderate_or_more", 40,
                      est_6=[5.0] * 8 + [12.0] * 12 + [25.0] * 20,
                      est_24=[25.0] * 35 + [None] * 5,
                      gtg_6=[0.05] * 12 + [0.17] * 8 + [0.50] * 20))
    pacific = [r for cls in scorecard.CLASSES
               for r in make_rows(cls, 10, "north_pacific", est_6=[5.0] * 10, gtg_6=[0.30] * 10)]
    return us + pacific + make_rows("smooth", 5, "elsewhere", est_6=[25.0] * 5, est_24=[25.0] * 5)


def test_summarise_every_number_of_a_hand_made_set():
    s = scorecard.summarise(hand_made(), utc("2026-11-28T09:00"))
    assert json.loads(json.dumps(s)) == s
    assert {k: v for k, v in s.items() if k != "regions"} == {
        "format": "scorecard/1", "made_at": "2026-11-28T09:00:00Z",
        "period": {"from": "2026-11-14", "to": "2026-11-23", "days": 10},
        "weight_class": "medium",
        "thresholds": {"estimate": {"light": 10.5, "moderate": 20.0},
                       "forecast": {"light": 0.15, "moderate": 0.2, "severe": 0.44}},
        "reports": {"total": 155, "smooth": 55, "light": 50, "moderate_or_more": 50},
    }
    us, pacific, elsewhere = s["regions"]
    assert {k: v for k, v in us.items() if k != "sources"} == {
        "key": "us", "scored": True, "reason": None,
        "reports": {"total": 120, "smooth": 40, "light": 40, "moderate_or_more": 40}}
    assert [(x["source"], x["lead"]) for x in us["sources"]] == [
        ("estimate", "6"), ("estimate", "24"), ("forecast", "6"), ("forecast", "12")]

    # Estimate at 6 h. Said smooth 20 + 16 + 8 = 44 times, light 12 + 16 + 12 = 40, moderate 36.
    # Of 40 moderate-or-more reports it said light or more for 32 and moderate for 20; of 40
    # smooth ones, 20 and 8. Of the 1,600 pairs it ranks 240 + 400 + 240 = 880 right and ties
    # 160 + 144 + 160 = 464: (880 + 232) / 1600 = 0.695.
    assert us["sources"][0] == {
        "source": "estimate", "lead": "6",
        "reports": {"total": 120, "smooth": 40, "light": 40, "moderate_or_more": 40},
        "auc": 0.695,
        "said": [
            {"word": "smooth", "reports": 44, "smooth": 0.455, "light": 0.364, "moderate_or_more": 0.182},
            {"word": "light", "reports": 40, "smooth": 0.3, "light": 0.4, "moderate_or_more": 0.3},
            {"word": "moderate", "reports": 36, "smooth": 0.222, "light": 0.222, "moderate_or_more": 0.556}],
        "caught": {"light": 0.8, "moderate": 0.5},
        "false_flag": {"light": 0.5, "moderate": 0.2}}

    # Estimate at 24 h: 100 of the 120 have a value, and only 25 of them are smooth reports,
    # so there is no ranking score.
    assert us["sources"][1] == {
        "source": "estimate", "lead": "24",
        "reports": {"total": 100, "smooth": 25, "light": 40, "moderate_or_more": 35},
        "auc": None,
        "said": [
            {"word": "smooth", "reports": 25, "smooth": 1.0, "light": 0.0, "moderate_or_more": 0.0},
            {"word": "light", "reports": 40, "smooth": 0.0, "light": 1.0, "moderate_or_more": 0.0},
            {"word": "moderate", "reports": 35, "smooth": 0.0, "light": 0.0, "moderate_or_more": 1.0}],
        "caught": {"light": 1.0, "moderate": 1.0},
        "false_flag": {"light": 0.0, "moderate": 0.0}}

    # Forecast at 6 h: four words, and it never said moderate. Pairs ranked right
    # 224 + 560 + 240 = 1024, ties 336 + 96 = 432: (1024 + 216) / 1600 = 0.775.
    assert us["sources"][2] == {
        "source": "forecast", "lead": "6",
        "reports": {"total": 120, "smooth": 40, "light": 40, "moderate_or_more": 40},
        "auc": 0.775,
        "said": [
            {"word": "smooth", "reports": 60, "smooth": 0.467, "light": 0.333, "moderate_or_more": 0.2},
            {"word": "light", "reports": 40, "smooth": 0.3, "light": 0.5, "moderate_or_more": 0.2},
            {"word": "moderate", "reports": 0, "smooth": None, "light": None, "moderate_or_more": None},
            {"word": "severe", "reports": 20, "smooth": 0.0, "light": 0.0, "moderate_or_more": 1.0}],
        "caught": {"light": 0.7, "moderate": 0.5},
        "false_flag": {"light": 0.3, "moderate": 0.0}}

    # Forecast at 12 h: no report has a value.
    nothing = {"smooth": None, "light": None, "moderate_or_more": None}
    assert us["sources"][3] == {
        "source": "forecast", "lead": "12",
        "reports": {"total": 0, "smooth": 0, "light": 0, "moderate_or_more": 0},
        "auc": None,
        "said": [{"word": w, "reports": 0, **nothing} for w in ("smooth", "light", "moderate", "severe")],
        "caught": {"light": None, "moderate": None},
        "false_flag": {"light": None, "moderate": None}}

    # 30 reports in ten days is 3 a day but under 100; elsewhere is never scored.
    assert pacific == {"key": "north_pacific", "scored": False, "reason": "too_few_reports",
                       "reports": {"total": 30, "smooth": 10, "light": 10, "moderate_or_more": 10},
                       "sources": []}
    assert elsewhere == {"key": "elsewhere", "scored": False, "reason": "not_collected",
                         "reports": {"total": 5, "smooth": 5, "light": 0, "moderate_or_more": 0},
                         "sources": []}


def test_the_summary_has_exactly_the_keys_the_page_reads():
    s = scorecard.summarise(hand_made(), utc("2026-11-28T09:00"))
    counts = {"total", "smooth", "light", "moderate_or_more"}
    assert list(s) == ["format", "made_at", "period", "weight_class", "thresholds", "reports", "regions"]
    assert list(s["period"]) == ["from", "to", "days"] and set(s["reports"]) == counts
    assert [r["key"] for r in s["regions"]] == ["us", "north_pacific", "elsewhere"]
    for region in s["regions"]:
        assert list(region) == ["key", "scored", "reason", "reports", "sources"]
        assert set(region["reports"]) == counts
        for entry in region["sources"]:
            assert list(entry) == ["source", "lead", "reports", "auc", "said", "caught", "false_flag"]
            assert set(entry["reports"]) == counts
            assert list(entry["caught"]) == list(entry["false_flag"]) == ["light", "moderate"]
            words = ["smooth", "light", "moderate"] + (["severe"] if entry["source"] == "forecast" else [])
            assert [x["word"] for x in entry["said"]] == words
            for x in entry["said"]:
                assert list(x) == ["word", "reports", "smooth", "light", "moderate_or_more"]


def test_the_words_are_the_page_s_words_at_its_own_thresholds():
    lgt, mod = ride.ESTIMATE_CUTS["medium"]
    edr = ride.NOAA_EDR["medium"]
    est = [lgt - 0.5, lgt, mod - 0.5, mod, 127.0]
    gtg = [edr[0] - 0.005, edr[0], edr[1] - 0.005, edr[1], edr[2] - 0.005, edr[2], 1.27]
    rows = (make_rows("smooth", len(est) * 20, est_6=est * 20)
            + make_rows("smooth", len(gtg) * 20, gtg_6=gtg * 20))
    us = scorecard.summarise(rows, utc("2026-11-28T09:00"))["regions"][0]
    by_key = {(x["source"], x["lead"]): [w["reports"] for w in x["said"]] for x in us["sources"]}
    assert by_key[("estimate", "6")] == [20, 40, 40]        # the estimate never says severe
    assert by_key[("forecast", "6")] == [20, 40, 40, 40]


def test_a_region_is_scored_from_two_reports_a_day_and_a_hundred_in_all():
    def state(count: int, days: list[str], region="north_pacific"):
        rows = make_rows("smooth", count, region, days=days, est_6=[5.0] * count, gtg_6=[0.3] * count)
        found = {r["key"]: r for r in scorecard.summarise(rows, utc("2026-11-28T09:00"))["regions"]}
        return found[region]

    sixty = ["2026-11-14", "2027-01-12"]       # first and last day of a 60-day period
    fifty = ["2026-11-14", "2027-01-02"]
    assert scorecard.summarise(make_rows("smooth", 2, days=sixty), utc("2027-01-13T09:00"))["period"] == {
        "from": "2026-11-14", "to": "2027-01-12", "days": 60}
    assert (state(119, sixty)["scored"], state(119, sixty)["reason"]) == (False, "too_few_reports")
    scored = state(120, sixty)
    assert scored["scored"] and scored["reason"] is None
    # Outside the US only the estimate is listed, whatever the rows hold.
    assert [(x["source"], x["lead"]) for x in scored["sources"]] == [("estimate", "6"), ("estimate", "24")]
    assert state(100, fifty)["scored"] and not state(99, fifty)["scored"]
    assert state(99, ["2026-11-14"])["reason"] == "too_few_reports"      # 99 in one day
    assert state(100, ["2026-11-14"])["scored"]
    elsewhere = state(500, ["2026-11-14"], region="elsewhere")
    assert (elsewhere["scored"], elsewhere["reason"], elsewhere["sources"]) == (False, "not_collected", [])
    assert len(state(200, ["2026-11-14"], region="us")["sources"]) == 4


def test_no_rows_at_all_still_gives_the_whole_shape():
    s = scorecard.summarise([], utc("2026-11-28T09:00"))
    assert s["period"] == {"from": None, "to": None, "days": 0} and s["reports"]["total"] == 0
    assert [(r["key"], r["scored"], r["reason"], r["sources"]) for r in s["regions"]] == [
        ("us", False, "too_few_reports", []), ("north_pacific", False, "too_few_reports", []),
        ("elsewhere", False, "not_collected", [])]


# --- tiles of exactly one run -----------------------------------------------------------------------

def test_tile_source_gives_the_tile_of_exactly_one_run_or_none(tmp_path):
    run, other = utc("2026-11-20T06:00"), utc("2026-11-20T12:00")
    files = {st.tile_name(run): shear_tile(run, hours=(6,), fill=10).to_bytes(),
             tiles.tile_name(run): gtg_tile(run, 30).to_bytes()}
    calls = []

    def get(url: str) -> bytes | None:
        calls.append(url)
        return files.get(url.rsplit("/", 1)[1])

    src = TileSource(tmp_path, download=True, get=get)
    shear, gtg = src.shear_run(run), src.gtg_run(run)
    assert shear.run == run and shear.sample(40.0, -100.0, 350, run + dt.timedelta(hours=6))[0] == 5.0
    assert gtg.sample(38.5, -98.0, 360, 6) == pytest.approx(0.15)
    assert calls == [f"{src.base_url}/shear-tiles-2026-11/{st.tile_name(run)}",
                     f"{src.base_url}/gtg-tiles-2026-11/{tiles.tile_name(run)}"]
    assert src.shear_run(run) is shear and src.gtg_run(run) is gtg and len(calls) == 2   # decoded once
    assert src.shear_run(other) is None and src.gtg_run(other) is None    # no older run stands in
    assert (tmp_path / "shear-tiles-2026-11" / st.tile_name(run)).exists()
    kept = TileSource(tmp_path)                                           # reads the folder only
    assert kept.shear_run(run).run == run and kept.gtg_run(run) is not None
    assert kept.shear_run(other) is None and src.errors == []


def test_a_failed_download_is_an_error_not_a_missing_tile(tmp_path):
    def get(url: str) -> bytes | None:
        raise OSError("timed out")

    src = TileSource(tmp_path, download=True, get=get)
    assert src.shear_run(RUN) is None and src.gtg_run(RUN) is None
    assert len(src.errors) == 2 and "timed out" in src.errors[0]


# --- the job ------------------------------------------------------------------------------------------

def rec(at: str, lat=38.5, lon=-98.0, fl=350, tb="MOD", raw: str | None = None) -> dict:
    return {"obsTime": int(utc(at).timestamp()), "lat": lat, "lon": lon, "fltLvl": fl, "tbInt1": tb,
            "rawOb": raw or f"UA /OV {lat} {lon}/TM {at}/FL{fl}/TB {tb}"}


def window(params: dict) -> tuple[float, float]:
    end = dt.datetime.strptime(params["date"], "%Y%m%d_%H%M").replace(tzinfo=UTC).timestamp()
    return end - 3600 * int(params["age"]), end


class FakeAWC:
    """Answers like the report service: the records inside the box whose time is in the
    `age` hours up to `date`, both ends included, and never more than 400."""

    def __init__(self, records, fail=lambda params: False):
        self.records, self.fail, self.calls = list(records), fail, []

    def __call__(self, params: dict) -> list[dict]:
        self.calls.append(dict(params))
        if self.fail(params):
            raise OSError("timed out")
        lat0, lon0, lat1, lon1 = map(float, params["bbox"].split(","))
        start, end = window(params)
        hit = [r for r in self.records if start <= r["obsTime"] <= end
               and (r["lat"] is None or r["lon"] is None
                    or (lat0 <= r["lat"] <= lat1 and lon0 <= r["lon"] <= lon1))]
        return hit[:400]


def day_of(params: dict) -> str:
    """The UTC day a request belongs to: the day its window ends in, midnight going back."""
    return f"{dt.datetime.fromtimestamp(window(params)[1] - 1, UTC):%Y-%m-%d}"


@functools.cache
def _shared():
    return np.full((4, 3, st.NJ, st.NI), 24, np.uint8), gtg_tile(RUN, 34).edr


class FakeTiles:
    """Stands in for a TileSource: the index is 12.0 and GTG 0.17 everywhere, for every run
    that is not in `missing`; a run in `broken` fails to download."""

    def __init__(self, missing=(), broken=()):
        self.missing, self.broken = set(missing), set(broken)
        self.errors: list[str] = []
        self.calls: list[tuple[str, dt.datetime]] = []

    def _get(self, kind: str, run: dt.datetime, make):
        self.calls.append((kind, run))
        if run in self.broken:
            self.errors.append(f"{kind} {run:%Y%m%dT%H}: timed out")
            return None
        return None if run in self.missing else make()

    def shear_run(self, run):
        return self._get("shear", run, lambda: shear_tile(run, ti1=_shared()[0]))

    def gtg_run(self, run):
        return self._get("gtg", run, lambda: tiles.Tile(
            _shared()[1], list(range(19)), LEVELS,
            {"format": tiles.FORMAT, "step": tiles.STEP, "block": tiles.BLOCK, "grid": GRID}))


def some_days(first: int, last: int) -> list[dict]:
    """For each day of November: a US report, one off Japan, one over Europe's side of nothing."""
    out = []
    for d in range(first, last + 1):
        out += [rec(f"2026-11-{d}T03:20", tb="NEG"), rec(f"2026-11-{d}T14:40", tb="SEV"),
                rec(f"2026-11-{d}T22:50", lat=35.0, lon=145.0, fl=390, tb="LGT")]
    return out


NOW = utc("2026-11-20T07:00")


def test_days_to_score_are_the_finished_days_without_rows_oldest_first():
    today = dt.date(2026, 11, 20)
    days = job.days_to_score(set(), today)
    assert days == [dt.date(2026, 11, d) for d in range(14, 20)]      # never before the first tiles
    assert job.days_to_score({"2026-11-14", "2026-11-16"}, today, max_days=3) == [
        dt.date(2026, 11, 15), dt.date(2026, 11, 17), dt.date(2026, 11, 18)]
    assert job.days_to_score(set(), today, since=dt.date(2026, 11, 18)) == [
        dt.date(2026, 11, 18), dt.date(2026, 11, 19)]
    assert job.days_to_score(set(), today, since=dt.date(2026, 11, 1))[0] == dt.date(2026, 11, 14)
    assert job.days_to_score(set(), today, since=today) == []          # today is not finished
    assert job.days_to_score(set(), dt.date(2027, 3, 1))[0] == dt.date(2027, 2, 2)   # 27 days back
    assert job.days_to_score(set(), dt.date(2027, 3, 1))[-1] == dt.date(2027, 2, 11)  # ten at most


def test_a_day_is_asked_in_two_hour_windows_per_box_with_a_pause_after_every_request():
    fetch, sleeps = FakeAWC(some_days(14, 14)), []
    reports, stats = job.fetch_day(dt.date(2026, 11, 14), fetch=fetch, sleep=sleeps.append)
    assert len(job.BOXES) == 6 and stats["requests"] == len(fetch.calls) == 72
    assert sleeps == [1.5] * 72
    for box in job.BOXES:
        own = [c for c in fetch.calls if c["bbox"] == box]
        assert [c["date"] for c in own] == [f"20261114_{h:02d}00" for h in range(2, 24, 2)] + ["20261115_0000"]
        assert {c["age"] for c in own} == {"2"}
    assert [r.stated for r in reports] == ["NEG", "SEV", "LGT"]
    assert stats["kept"] == 3 and stats["split"] == 0


def test_the_first_start_scores_the_oldest_days_and_the_next_starts_the_rest(tmp_path):
    store, tile_source = LocalStore(tmp_path), FakeTiles()
    fetch = FakeAWC(some_days(13, 20))
    first = job.run(store, tile_source, NOW, max_days=4, fetch=fetch, sleep=lambda s: None)
    assert first["scored"] == [dt.date(2026, 11, d) for d in (14, 15, 16, 17)] and first["failed"] == []
    assert len(fetch.calls) == 4 * 72
    assert store.names("scorecard") == {"scorecard_rows.csv.gz", "scorecard.json", "panel_rows.csv.gz"}
    # the panel: the 15th and 16th, the days whose own and next day's reports are stored
    assert first["panel_scored"] == [dt.date(2026, 11, 15), dt.date(2026, 11, 16)] and first["panel_failed"] == []
    kept = panel.rows_from_bytes(store.get("scorecard", "panel_rows.csv.gz"))
    assert kept == first["panel_rows"] and sorted({r.day for r in kept}) == ["2026-11-15", "2026-11-16"]
    assert {r.flight for r in kept} == {f.key for f in panel.PANEL} and {r.lead for r in kept} == {24, 6}
    rows = scorecard.rows_from_bytes(store.get("scorecard", "scorecard_rows.csv.gz"))
    assert len(rows) == 12 and sorted({r.day for r in rows}) == [f"2026-11-{d}" for d in (14, 15, 16, 17)]
    assert [(r.cls, r.region, r.est_6, r.est_24, r.gtg_6, r.gtg_12) for r in rows[:3]] == [
        ("smooth", "us", 12.0, 12.0, 0.17, 0.17),
        ("moderate_or_more", "us", 12.0, 12.0, 0.17, 0.17),
        ("light", "north_pacific", 12.0, 12.0, None, None)]     # GTG does not reach Japan
    summary = json.loads(store.get("scorecard", "scorecard.json"))
    assert summary == first["summary"] and summary["format"] == "scorecard/1"
    assert summary["panel"] == panel.summarise(kept) and summary["panel"]["period"]["days"] == 2
    assert summary["period"] == {"from": "2026-11-14", "to": "2026-11-17", "days": 4}
    assert summary["reports"] == {"total": 12, "smooth": 4, "light": 4, "moderate_or_more": 4}
    record = heartbeat.read(store, "scorecard")
    assert record["job"] == "scorecard" and record["newest_run"] == "2026-11-17T00:00:00Z"
    assert record["saved"] == [f"2026-11-{d}T00:00:00Z" for d in (14, 15, 16, 17)]
    assert record["skipped"] == [] and record["started_at"] == "2026-11-20T07:00:00Z"

    second = job.run(store, tile_source, NOW, max_days=4, fetch=fetch, sleep=lambda s: None)
    assert second["scored"] == [dt.date(2026, 11, 18), dt.date(2026, 11, 19)]
    assert second["panel_scored"] == [dt.date(2026, 11, 17), dt.date(2026, 11, 18)]    # the 19th waits for the 20th
    assert len(second["rows"]) == 18 and heartbeat.read(store, "scorecard")["newest_run"] == "2026-11-19T00:00:00Z"

    asked = len(fetch.calls)
    third = job.run(store, tile_source, NOW, fetch=fetch, sleep=lambda s: None)
    assert third["scored"] == [] and len(fetch.calls) == asked          # nothing new, nothing asked
    assert third["published"] and len(third["rows"]) == 18
    assert third["panel_scored"] == [] and third["panel_rows"] == second["panel_rows"]
    assert heartbeat.read(store, "scorecard")["saved"] == []
    assert scorecard.rows_from_bytes(store.get("scorecard", "scorecard_rows.csv.gz")) == third["rows"]


def test_a_day_whose_request_fails_is_skipped_and_scored_by_the_next_start(tmp_path, capsys):
    store, down = LocalStore(tmp_path), {"2026-11-15"}
    fetch = FakeAWC(some_days(14, 16), fail=lambda params: day_of(params) in down)
    sleeps = []
    first = job.run(store, FakeTiles(), utc("2026-11-17T07:00"), fetch=fetch, sleep=sleeps.append)
    assert first["scored"] == [dt.date(2026, 11, 14), dt.date(2026, 11, 16)]
    assert first["failed"] == [dt.date(2026, 11, 15)]
    assert len(fetch.calls) == 72 + 2 + 72            # the failed request is tried once more
    assert sleeps.count(1.5) == len(fetch.calls) and sleeps.count(job.RETRY_AFTER_S) == 1
    assert sorted({r.day for r in first["rows"]}) == ["2026-11-14", "2026-11-16"]
    record = heartbeat.read(store, "scorecard")
    assert record["skipped"] == ["2026-11-15T00:00:00Z"] and record["newest_run"] == "2026-11-16T00:00:00Z"
    assert "2026-11-15: skipped" in capsys.readouterr().out

    down.clear()
    second = job.run(store, FakeTiles(), utc("2026-11-17T07:00"), fetch=fetch, sleep=lambda s: None)
    assert second["scored"] == [dt.date(2026, 11, 15)] and second["failed"] == []
    assert [r.day for r in second["rows"]] == sorted(r.day for r in second["rows"])   # kept in day order
    assert sorted({r.day for r in second["rows"]}) == ["2026-11-14", "2026-11-15", "2026-11-16"]


def test_a_request_that_fails_once_and_then_answers_does_not_lose_the_day():
    state = {"failed": False}

    def flaky(params: dict) -> bool:
        if params["date"] == "20261114_1000" and params["bbox"] == job.BOXES[2] and not state["failed"]:
            state["failed"] = True
            return True
        return False

    fetch = FakeAWC(some_days(14, 14), fail=flaky)
    reports, stats = job.fetch_day(dt.date(2026, 11, 14), fetch=fetch, sleep=lambda s: None)
    assert stats["requests"] == 73 and len(reports) == 3


def test_a_reply_cut_off_part_way_fails_the_day_like_any_other_failure(tmp_path):
    import http.client

    def cut_off(params: dict) -> list[dict]:
        raise http.client.IncompleteRead(b"[{")

    with pytest.raises(job.DayFailed, match="IncompleteRead"):
        job.fetch_day(dt.date(2026, 11, 14), fetch=cut_off, sleep=lambda s: None)

    class CutOffTiles(FakeTiles):
        def shear_run(self, run):
            raise http.client.IncompleteRead(b"PK")

    with pytest.raises(job.DayFailed, match="tile not downloaded"):
        job.score_day([report("2026-11-14T12:10")], CutOffTiles())


def test_when_every_day_fails_nothing_is_written_and_the_old_heartbeat_stays(tmp_path):
    store = LocalStore(tmp_path)
    fetch = FakeAWC([], fail=lambda params: True)
    result = job.run(store, FakeTiles(), NOW, max_days=2, fetch=fetch, sleep=lambda s: None)
    assert result["scored"] == [] and len(result["failed"]) == 2 and not result["published"]
    assert store.names("scorecard") == set() and heartbeat.read(store, "scorecard") is None


def test_a_tile_that_fails_to_download_fails_the_day_but_a_tile_that_does_not_exist_does_not(tmp_path, capsys):
    store = LocalStore(tmp_path)
    fetch = FakeAWC(some_days(14, 15))
    gone, broken = utc("2026-11-13T18:00"), utc("2026-11-15T06:00")
    result = job.run(store, FakeTiles(missing={gone}, broken={broken}), utc("2026-11-16T07:00"),
                     fetch=fetch, sleep=lambda s: None)
    # 14 November is stored with gaps; 15 November needs the 06Z run that did not download.
    assert result["scored"] == [dt.date(2026, 11, 14)] and result["failed"] == [dt.date(2026, 11, 15)]
    night, day, japan = result["rows"]
    assert (night.est_6, night.est_24, night.gtg_6, night.gtg_12) == (None, 12.0, None, 0.17)   # 03:20
    assert (day.est_6, day.est_24, day.gtg_6, day.gtg_12) == (12.0, 12.0, 0.17, 0.17)           # 14:40
    assert (japan.est_6, japan.est_24, japan.gtg_6, japan.gtg_12) == (12.0, 12.0, None, None)
    out = capsys.readouterr().out
    assert "no wind-shear tile for 2026-11-13 18Z" in out and "no GTG tile for 2026-11-13 18Z" in out
    assert "2026-11-15: skipped" in out and "tile not downloaded" in out


def test_a_reply_of_400_records_is_asked_again_as_two_one_hour_windows():
    # 450 reports between 10:00 and 12:00 in one box: the two-hour reply is cut at 400.
    crowd = [rec(f"2026-11-14T{10 + i % 2}:{1 + i % 59:02d}", lat=30.0 + i * 0.01, tb="LGT",
                 raw=f"UA crowd {i}") for i in range(450)]
    fetch = FakeAWC(crowd + some_days(14, 14))
    reports, stats = job.fetch_day(dt.date(2026, 11, 14), fetch=fetch, sleep=lambda s: None)
    assert stats["split"] == 1 and stats["capped"] == 0 and stats["requests"] == 74
    assert len(reports) == 453 == stats["kept"]
    halves = [c for c in fetch.calls if c["age"] == "1"]
    assert [(c["bbox"], c["date"]) for c in halves] == [(job.BOXES[0], "20261114_1100"),
                                                        (job.BOXES[0], "20261114_1200")]
    # An hour that still fills a reply cannot be split further: it is kept and said.
    packed = [rec("2026-11-14T10:30", lat=30.0 + i * 0.01, tb="LGT", raw=f"UA packed {i}") for i in range(450)]
    reports, stats = job.fetch_day(dt.date(2026, 11, 14), fetch=FakeAWC(packed), sleep=lambda s: None)
    assert stats["split"] == 1 and stats["capped"] == 1 and len(reports) == 400


def test_reports_are_unique_across_boxes_and_windows_and_belong_to_their_own_day():
    records = [
        rec("2026-11-14T05:10", lon=-95.0),                    # on the edge of two boxes
        rec("2026-11-14T06:00", lon=-100.0, tb="LGT"),         # on the edge of two windows
        rec("2026-11-14T07:00", raw="UA same text"),           # two reports at one time: both kept
        rec("2026-11-14T07:00", lat=39.0, raw="UA other text"),
        rec("2026-11-14T00:00", tb="NEG"),                     # the day's first second
        rec("2026-11-15T00:00", tb="NEG"),                     # the next day's: not this day's
        rec("2026-11-14T09:00", fl=280),                       # below cruise level
        rec("2026-11-14T09:01", fl=450),
        rec("2026-11-14T09:02", tb=""),                        # states no intensity
        rec("2026-11-14T09:03", lat=None),                     # no position
    ]
    fetch = FakeAWC(records)
    reports, stats = job.fetch_day(dt.date(2026, 11, 14), fetch=fetch, sleep=lambda s: None)
    assert [f"{r.at:%H:%M}" for r in reports] == ["00:00", "05:10", "06:00", "07:00", "07:00"]
    assert stats["received"] > stats["unique"] == 10 and stats["kept"] == 5
    again = FakeAWC(records)
    for twice in records[:2]:                                  # the service did return them twice
        assert sum(twice in again(call) for call in fetch.calls) == 2
    next_day, _ = job.fetch_day(dt.date(2026, 11, 15), fetch=FakeAWC(records), sleep=lambda s: None)
    assert [f"{r.at:%d %H:%M}" for r in next_day] == ["15 00:00"]


def test_no_publish_scores_and_writes_nothing(tmp_path, capsys):
    store = LocalStore(tmp_path)
    result = job.run(store, FakeTiles(), NOW, max_days=1, publish=False,
                     fetch=FakeAWC(some_days(14, 14)), sleep=lambda s: None)
    assert result["scored"] == [dt.date(2026, 11, 14)] and not result["published"]
    assert len(result["rows"]) == 3 and result["summary"]["reports"]["total"] == 3
    assert store.names("scorecard") == set() and heartbeat.read(store, "scorecard") is None
    assert "nothing written" in capsys.readouterr().out


def _yesterday() -> dt.date:
    return dt.datetime.now(UTC).date() - dt.timedelta(days=1)


def test_main_scores_a_day_into_a_folder_and_writes_the_heartbeat_last(tmp_path, monkeypatch, capsys):
    day = _yesterday()
    fetch = FakeAWC([rec(f"{day}T03:20", tb="NEG"), rec(f"{day}T14:40", tb="SEV")])
    made = []

    def source(root, download=False):
        made.append((root, download))
        return FakeTiles()

    monkeypatch.setattr(job, "fetch_reports", fetch)
    monkeypatch.setattr(job, "TileSource", source)
    monkeypatch.setattr(job, "PAUSE_S", 0)
    job.main(["--store", f"dir:{tmp_path / 'store'}", "--tiles", str(tmp_path / "tiles"),
              "--since", day.isoformat(), "--max-days", "1"])
    assert made == [(str(tmp_path / "tiles"), True)]
    store = LocalStore(tmp_path / "store")
    assert store.names("scorecard") == {"scorecard_rows.csv.gz", "scorecard.json"}
    record = heartbeat.read(store, "scorecard")
    assert record["saved"] == [f"{day}T00:00:00Z"] == [record["newest_run"]]
    assert json.loads(store.get("scorecard", "scorecard.json"))["period"]["days"] == 1
    out = capsys.readouterr().out
    assert f"{day}: 2 reports kept" in out and "est_6 2 est_24 2 gtg_6 2 gtg_12 2" in out
    assert "72 requests" in out and "peak memory" in out and "scorecard " in out


def test_main_ends_with_an_error_and_no_heartbeat_when_no_day_could_be_scored(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "fetch_reports", FakeAWC([], fail=lambda params: True))
    monkeypatch.setattr(job, "TileSource", lambda root, download=False: FakeTiles())
    monkeypatch.setattr(job, "PAUSE_S", 0)
    monkeypatch.setattr(job, "RETRY_AFTER_S", 0)
    with pytest.raises(SystemExit):
        job.main(["--store", f"dir:{tmp_path}", "--since", _yesterday().isoformat()])
    assert heartbeat.read(LocalStore(tmp_path), "scorecard") is None


def test_a_panel_day_whose_tile_fails_is_skipped_and_never_holds_back_the_reports(tmp_path, capsys, monkeypatch):
    store = LocalStore(tmp_path)
    fetch = FakeAWC(some_days(14, 16))
    now = utc("2026-11-17T07:00")
    whole = panel.score_day

    source = FakeTiles()

    def cut_off(day, reports, tiles, root, **more):
        source.broken = {utc("2026-11-14T06:00")}      # the network drops once the reports are done
        return whole(day, reports, tiles, root, **more)

    monkeypatch.setattr(panel, "score_day", cut_off)
    first = job.run(store, source, now, fetch=fetch, sleep=lambda s: None)
    assert first["scored"] == [dt.date(2026, 11, d) for d in (14, 15, 16)] and first["published"]
    assert first["panel_scored"] == [] and first["panel_failed"] == [dt.date(2026, 11, 15)]
    assert "panel 2026-11-15: skipped, a later start scores it (tile not downloaded" in capsys.readouterr().out
    assert "panel_rows.csv.gz" not in store.names("scorecard")
    assert json.loads(store.get("scorecard", "scorecard.json"))["panel"]["period"]["from"] is None
    monkeypatch.setattr(panel, "score_day", whole)
    second = job.run(store, FakeTiles(), now, fetch=fetch, sleep=lambda s: None)
    assert second["scored"] == [] and second["panel_scored"] == [dt.date(2026, 11, 15)]
