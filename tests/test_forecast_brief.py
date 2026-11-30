"""The forecast layer in the brief: GTG over the contiguous US, read from tiles."""

import datetime as dt
from pathlib import Path

import numpy as np

from brief_helpers import AA273, SEVERITY, SQ231, brief, own_strings, utc
from flight_brief import vrs
from flight_brief.brief import GTG_FLAG
from flight_brief.forecast import layer, tiles
from flight_brief.forecast.layer import TileSource
from flight_brief.render import render
from test_tiles import GRID

LEVELS = [300, 330, 360, 390, 420]


def gtg_tile(run: dt.datetime, counts: int = 0) -> tiles.Tile:
    """A whole-grid GTG tile holding one value everywhere (in 0.005 steps)."""
    ny, nx = -(-GRID["ny"] // tiles.BLOCK), -(-GRID["nx"] // tiles.BLOCK)
    edr = np.full((19, len(LEVELS), ny, nx), counts, np.uint8)
    return tiles.Tile(edr, list(range(19)), LEVELS,
                      {"format": tiles.FORMAT, "step": tiles.STEP, "block": tiles.BLOCK,
                       "grid": GRID, "run": run.isoformat()})


def put_gtg(root: Path, run: dt.datetime, counts: int = 0) -> TileSource:
    path = root / f"gtg-tiles-{run:%Y-%m}" / tiles.tile_name(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gtg_tile(run, counts).to_bytes())
    return TileSource(root)


RUN = utc("2026-11-14T00:00")  # the newest GTG run posted by AA273's issue time, 03:00 UTC


def test_runs_before_counts_only_runs_already_posted() -> None:
    at = utc("2026-11-14T01:00")
    assert layer.runs_before(at, layer.GTG_LAG, 2) == [utc("2026-11-13T18:00"),
                                                      utc("2026-11-13T12:00")]
    assert layer.runs_before(utc("2026-11-14T01:30"), layer.GTG_LAG, 1) == [RUN]


def test_tile_source_downloads_once_and_keeps_the_file(tmp_path: Path) -> None:
    calls: list[str] = []
    data = gtg_tile(RUN).to_bytes()

    def get(url: str) -> bytes | None:
        calls.append(url)
        return data if url.endswith(tiles.tile_name(RUN)) else None

    src = TileSource(tmp_path, download=True, get=get)
    found = src.gtg(utc("2026-11-14T03:00"))
    assert found is not None and found[1] == RUN and found[2] == calls[-1]
    assert TileSource(tmp_path).gtg(utc("2026-11-14T03:00")) is not None  # read from the folder
    assert len(calls) == 1


def test_tile_source_falls_back_to_an_older_run_and_reports_a_failed_fetch(tmp_path: Path) -> None:
    older = RUN - dt.timedelta(hours=6)
    data = gtg_tile(older).to_bytes()

    def get(url: str) -> bytes | None:
        if url.endswith(tiles.tile_name(RUN)):
            raise OSError("timed out")
        return data if url.endswith(tiles.tile_name(older)) else None

    src = TileSource(tmp_path, download=True, get=get)
    found = src.gtg(utc("2026-11-14T03:00"))
    assert found is not None and found[1] == older
    assert src.errors and "timed out" in src.errors[0]


def test_a_us_route_gets_a_gtg_line_for_its_hours_over_the_us(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    b = brief(table, *AA273, tiles=put_gtg(tmp_path, RUN))
    us_hours = [h for h in b.hours if "gtg" in h.sources]
    assert us_hours, "AA273 flies over the contiguous US"
    for h in us_hours:
        assert h.sources["gtg"].state == "nothing_found"
        assert h.gtg is not None and h.gtg["edr"] == 0 and h.gtg["run"] == RUN.isoformat()
    assert "GTG speaks for" in b.summary
    assert any(p.source == "gtg" and not p.stale for p in b.provenance)


def test_gtg_at_or_over_the_flag_flags_the_hour_and_prints_the_number(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    counts = round(0.30 / tiles.STEP)
    b = brief(table, *AA273, tiles=put_gtg(tmp_path, RUN, counts))
    h = next(h for h in b.hours if "gtg" in h.sources)
    assert h.sources["gtg"].state == "flagged" and h.state == "flagged"
    assert "0.30" in h.sources["gtg"].text and f"{GTG_FLAG:.2f}" in h.sources["gtg"].text
    assert h.gtg is not None and h.gtg["flagged"] and h.gtg["category"] is None
    assert "GTG forecast" in render(b)


def test_no_gtg_tile_leaves_the_line_out_with_a_note(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    b = brief(table, *AA273, tiles=TileSource(tmp_path))
    assert all("gtg" not in h.sources for h in b.hours)
    assert any(p.source == "gtg" and p.stale and "left out" in (p.note or "")
               for p in b.provenance)
    assert "GTG line left out" in render(b)


def test_a_route_outside_the_us_has_no_gtg_line(table: vrs.RouteTable, tmp_path: Path) -> None:
    run = utc("2026-11-03T18:00")
    b = brief(table, *SQ231, tiles=put_gtg(tmp_path, run))
    assert all("gtg" not in h.sources and h.gtg is None for h in b.hours)
    assert all(p.source != "gtg" for p in b.provenance)


def test_gtg_beyond_18_hours_is_too_early_with_a_time_to_check_again(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    code, day, clock, _ = AA273
    early = utc("2026-11-13T09:00")  # about 18 h before departure; newest run is 06Z
    b = brief(table, code, day, clock, early, tiles=put_gtg(tmp_path, utc("2026-11-13T06:00")))
    late = [h for h in b.hours if "gtg" in h.sources and h.sources["gtg"].state == "too_early"]
    assert late
    for h in late:
        check = h.sources["gtg"].check_after
        assert check is not None and check > early  # never a time already past
        run = check - layer.GTG_LAG  # a real run, the first to reach this hour
        assert run.hour % 6 == 0 and run.minute == 0
        reach = dt.timedelta(hours=layer.GTG_REACH_H)
        assert run + reach >= h.end > run - dt.timedelta(hours=6) + reach


def test_gtg_does_not_cover_a_low_cruise_level(table: vrs.RouteTable, tmp_path: Path) -> None:
    b = brief(table, *AA273, tiles=put_gtg(tmp_path, RUN), cruise_fl=240)
    h = next(h for h in b.hours if "gtg" in h.sources)
    assert h.sources["gtg"].state == "not_covered"


def test_with_tiles_the_brief_reaches_as_far_as_the_index(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    code, day, clock, _ = AA273
    b = brief(table, code, day, clock, utc("2026-11-12T06:00"), tiles=TileSource(tmp_path))
    assert b.status == "ok"  # about 46 h out: inside 54 h
    assert brief(table, code, day, clock, utc("2026-11-12T06:00")).status == "too_far_out"
    far = brief(table, code, day, clock, utc("2026-11-11T06:00"), tiles=TileSource(tmp_path))
    assert far.status == "too_far_out" and "54 hours" in (far.message or "")


def test_the_forecast_lines_name_no_intensity(table: vrs.RouteTable, tmp_path: Path) -> None:
    b = brief(table, *AA273, tiles=put_gtg(tmp_path, RUN, round(0.30 / tiles.STEP)))
    for h in b.hours:
        for key in ("gtg", "shear"):
            if key in h.sources:
                assert not SEVERITY.search(h.sources[key].text)
    assert not any(SEVERITY.search(s) for s in own_strings(b.record()))


# --- the wind-shear index --------------------------------------------------------------------

from flight_brief.brief import SHEAR_FLAG, SHEAR_RATES  # noqa: E402
from flight_brief.forecast import shear_tiles as st  # noqa: E402

SHEAR_RUN = utc("2026-11-03T18:00")  # the newest GFS run posted by SQ231's issue time, 23:00


def put_shear(root: Path, run: dt.datetime, value: float = 0.0,
              spot: tuple[float, float, float] | None = None) -> TileSource:
    """A tile holding `value` everywhere; `spot` = (lat, lon, value) sets one grid point in
    every hour and layer."""
    ti1 = np.full((len(st.FORECAST_HOURS), len(st.LAYER_FLS), 721, 1440), value)
    if spot:
        row, col = st.grid_index(spot[0], spot[1])
        ti1[:, :, row, col] = spot[2]
    tile = st.ShearTile(st.quantise(ti1), list(st.FORECAST_HOURS), list(st.LAYER_FLS),
                        {"format": st.FORMAT, "run": run.strftime("%Y-%m-%dT%H:%MZ"),
                         "step": st.STEP})
    data = tile.to_bytes()
    assert st.ShearTile.from_bytes(data).run == run
    path = root / f"shear-tiles-{run:%Y-%m}" / st.tile_name(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return TileSource(root)


def test_the_index_speaks_for_every_hour_of_a_long_flight_the_evening_before(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    b = brief(table, *SQ231, tiles=put_shear(tmp_path, SHEAR_RUN, 3.0))
    assert [h.sources["shear"].state for h in b.hours] == ["nothing_found"] * len(b.hours)
    assert all(h.shear and h.shear["value"] == 3.0 and not h.shear["flagged"] for h in b.hours)
    assert f"Wind-shear index speaks for {len(b.hours)} of {len(b.hours)} hours" in b.summary
    assert any(p.source == "wind-shear index" and p.issued_at == SHEAR_RUN and not p.stale
               for p in b.provenance)


def test_an_index_value_at_the_flag_reads_elevated_wind_shear_with_its_measured_rates(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    b = brief(table, *SQ231, tiles=put_shear(tmp_path, SHEAR_RUN, SHEAR_FLAG))
    line = b.hours[3].sources["shear"]
    assert line.state == "flagged"
    assert line.text == f"Elevated wind shear: index 8, flag at 8 ({SHEAR_RATES})"
    assert b.hours[3].state == "flagged"
    text = render(b)
    assert "Wind-shear index" in text and "Elevated wind shear" in text


def test_the_index_finds_a_high_value_near_the_route_and_only_there(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    quiet = brief(table, *SQ231, tiles=put_shear(tmp_path / "a", SHEAR_RUN, 1.0))
    lat, lon = quiet.route.points[len(quiet.route.points) // 2]
    b = brief(table, *SQ231, tiles=put_shear(tmp_path / "b", SHEAR_RUN, 1.0, (lat, lon, 20.0)))
    flagged = [h.index for h in b.hours if h.sources["shear"].state == "flagged"]
    assert 1 <= len(flagged) <= 2 and b.hours[flagged[0] - 1].shear["value"] == 20.0
    far = brief(table, *SQ231, tiles=put_shear(tmp_path / "c", SHEAR_RUN, 1.0,
                                               (lat + 3.0, lon, 20.0)))
    assert not any(h.sources["shear"].state == "flagged" for h in far.hours)


def test_a_cruise_level_outside_the_measured_range_is_not_covered(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    b = brief(table, *SQ231, tiles=put_shear(tmp_path, SHEAR_RUN, 20.0), cruise_fl=250)
    assert {h.sources["shear"].state for h in b.hours} == {"not_covered"}
    assert all(h.shear is None for h in b.hours)


def test_no_index_tile_is_stale_never_nothing_found(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    b = brief(table, *SQ231, tiles=TileSource(tmp_path))
    assert {h.sources["shear"].state for h in b.hours} == {"stale"}
    assert any(p.source == "wind-shear index" and p.stale for p in b.provenance)
    assert "NOT an all clear" in render(b)


def test_an_old_index_run_is_used_and_named_as_old(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    old = SHEAR_RUN - dt.timedelta(hours=18)
    b = brief(table, *SQ231, tiles=put_shear(tmp_path, old, 2.0))
    assert b.hours[0].sources["shear"].state == "nothing_found"
    note = next(p.note for p in b.provenance if p.source == "wind-shear index")
    assert note and "Wind-shear index last updated" in note and note in render(b)


def test_hours_beyond_the_index_horizon_are_too_early(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    code, day, clock, _ = SQ231
    at = utc("2026-11-02T04:00")  # about 44 h before departure; newest run is 00Z
    b = brief(table, code, day, clock, at, tiles=put_shear(tmp_path, utc("2026-11-02T00:00")))
    states = [h.sources["shear"].state for h in b.hours]
    assert states[0] == "nothing_found" and states[-1] == "too_early"
    last = b.hours[-1]
    check = last.sources["shear"].check_after
    assert check is not None and check > at  # never a time already past
    run = check - layer.SHEAR_LAG  # a real run, the first to reach this hour
    assert run.hour % 6 == 0 and run.minute == 0
    reach = dt.timedelta(hours=layer.SHEAR_REACH_H)
    assert run + reach >= last.end > run - dt.timedelta(hours=6) + reach


def test_over_the_us_the_two_forecasts_can_disagree(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    put_gtg(tmp_path, RUN)
    src = put_shear(tmp_path, utc("2026-11-13T18:00"), 20.0)
    b = brief(table, *AA273, tiles=src)
    h = next(h for h in b.hours if "gtg" in h.sources)
    assert h.sources["shear"].state == "flagged" and h.sources["gtg"].state == "nothing_found"
    assert h.agreement == "disagree" and "the sources disagree" in render(b)


def test_an_hour_a_newer_run_would_reach_is_stale_not_too_early(
        table: vrs.RouteTable, tmp_path: Path) -> None:
    # Issued at 03:00 with only the 12Z GTG run of the day before: it ends at 06Z, but the
    # 00Z run is posted and reaches these hours, so the tile is late, not the forecast.
    b = brief(table, *AA273, tiles=put_gtg(tmp_path, RUN - dt.timedelta(hours=12)))
    states = {h.sources["gtg"].state for h in b.hours if "gtg" in h.sources and
              h.end > RUN - dt.timedelta(hours=12) + dt.timedelta(hours=layer.GTG_REACH_H)}
    assert states == {"stale"}
    assert "GTG last updated 15 h ago" in render(b)


def test_first_run_reaching_rounds_up_to_a_real_run() -> None:
    # AA1 on 29 November: hour 4 ended 18:20; the 00Z run stops at 18:00, so it is the 06Z run
    assert layer.first_run_reaching(utc("2026-11-29T18:20"), 18) == utc("2026-11-29T06:00")
    assert layer.first_run_reaching(utc("2026-11-29T18:00"), 18) == utc("2026-11-29T00:00")
    assert layer.first_run_reaching(utc("2026-11-29T00:01"), 18) == utc("2026-11-28T12:00")


def test_gairmet_check_names_the_next_package_that_reaches_the_hour() -> None:
    from flight_brief.brief import gairmet_check
    # read at 06:42: the 03Z package ends at 16:30, so 17:20 waits for the 09Z one (08:45)
    assert gairmet_check(utc("2026-11-29T17:20"), utc("2026-11-29T06:42")) == utc(
        "2026-11-29T08:45")
    # an hour two packages away
    assert gairmet_check(utc("2026-11-30T00:10"), utc("2026-11-29T06:42")) == utc(
        "2026-11-29T14:45")
    # the 09Z package is out at 08:50, so the next is 15Z; never a time already past
    assert gairmet_check(utc("2026-11-29T10:00"), utc("2026-11-29T08:50")) == utc(
        "2026-11-29T14:45")


def test_a_run_that_is_not_published_yet_is_not_asked_for_again_for_ten_minutes(
        tmp_path: Path) -> None:
    older = RUN - dt.timedelta(hours=6)
    data, calls = gtg_tile(older).to_bytes(), []

    def get(url: str) -> bytes | None:
        calls.append(url)
        return data if url.endswith(tiles.tile_name(older)) else None

    src = TileSource(tmp_path, download=True, get=get)
    clock = [100.0]
    src.clock = lambda: clock[0]
    for _ in range(3):   # three briefs: the missing newest run is asked for once
        found = src.gtg(utc("2026-11-14T03:00"))
        assert found is not None and found[1] == older
    assert [url.endswith(tiles.tile_name(RUN)) for url in calls] == [True, False]
    clock[0] += layer.MISSING_FOR_S + 1   # and again once the ten minutes are over
    src.gtg(utc("2026-11-14T03:00"))
    assert len(calls) == 3 and calls[-1].endswith(tiles.tile_name(RUN))


def test_no_download_starts_after_the_deadline_and_the_brief_is_told(tmp_path: Path) -> None:
    calls: list[str] = []
    src = TileSource(tmp_path, download=True, get=lambda url: calls.append(url))  # type: ignore[arg-type,func-returns-value]
    clock = [50.0]
    src.clock = lambda: clock[0]
    src.deadline = 60.0
    clock[0] = 61.0
    assert src.gtg(utc("2026-11-14T03:00")) is None and calls == []
    assert src.errors and "not fetched in time" in src.errors[0]


def test_warming_fetches_the_kinds_side_by_side_and_the_brief_reuses_them(tmp_path: Path) -> None:
    import threading

    data, calls, together = gtg_tile(RUN).to_bytes(), [], threading.Barrier(3, timeout=5)

    def get(url: str) -> bytes | None:
        calls.append(url)
        if len(calls) <= 3:
            together.wait()   # passes only when three downloads are open at the same time
        return data if url.endswith(tiles.tile_name(RUN)) else None

    src = TileSource(tmp_path, download=True, get=get)
    for thread in src.warm(utc("2026-11-14T03:00"), budget_s=30):
        thread.join(timeout=10)
    assert src.deadline is not None and not together.broken
    asked = len(calls)
    found = src.gtg(utc("2026-11-14T03:00"))   # in memory now: nothing more is fetched
    assert found is not None and found[1] == RUN and len(calls) == asked
