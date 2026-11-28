"""Score the forecasts against pilot reports, one finished UTC day at a time.

Each start reads the rows already stored, finds the finished days not yet in them (from
`--since`, by default 27 days back, the reach of NOAA's report history, and never before the
first day with tiles) up to yesterday, and scores at most `--max-days` of them, oldest first.
For a day it asks the Aviation Weather Center for the pilot reports of six boxes in two-hour
windows, keeps the cruise-level reports that state an intensity, and reads the wind-shear
index and GTG tiles issued earlier at each report (`scorecard.py` says which). Then it writes
all rows and the summary the page reads, and last the heartbeat.

After the reports it scores the panel (`panel.py`): the fixed flights of every day whose
reports are all stored, briefed from the tiles posted 24 and 6 hours before each left. That
asks nothing new of the report service. A panel day that fails is said and tried again by a
later start; it never holds back the report rows.

A day is stored only when every report request and every tile download for it succeeded. A
day that failed is said, left out, and scored by a later start. A run that has no tile at all
leaves the values that needed it empty, and the job says how many.

    python -m flight_brief.jobs.scorecard --store releases
    python -m flight_brief.jobs.scorecard --store dir:/tmp/scorecard --since 2026-11-26 --max-days 1
"""
from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import resource
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import awc, panel, scorecard
from ..forecast import heartbeat
from ..forecast.layer import TileSource
from ..forecast.store import open_store

JOB = "scorecard"
GROUP = "scorecard"
ROWS_NAME = "scorecard_rows.csv.gz"
SUMMARY_NAME = "scorecard.json"
PANEL_NAME = "panel_rows.csv.gz"
FIRST_DAY = dt.date(2026, 11, 14)   # the first day with tiles
LOOK_BACK_DAYS = 27                 # the API keeps about 30 days of reports
MAX_DAYS = 10
# lat0, lon0, lat1, lon1: the boxes a collector on the owner's machine uses. The US east of
# 110W in four, the east Pacific with the US west, and the west Pacific.
BOXES = ("24,-110,50,-95", "24,-95,50,-87", "24,-87,50,-80", "24,-80,50,-66",
         "-50,-180,60,-110", "-50,100,60,180")
WINDOW_H = 2
CAP = 400          # a reply this long may be cut short
PAUSE_S = 1.5      # after every request: 40 a minute, under half the API's limit
RETRY_AFTER_S = 5.0
TIMEOUT_S = 30.0
UTC = dt.timezone.utc
# What a request that did not work raises: the network, a cut-off reply, a reply that is not JSON.
FAILURES = (OSError, http.client.HTTPException, ValueError)

Fetch = Callable[[dict[str, str]], list[dict[str, Any]]]


class DayFailed(Exception):
    """A request for this day failed; the day is not stored and a later start scores it."""


def fetch_reports(params: dict[str, str]) -> list[dict[str, Any]]:
    """One request to the Aviation Weather Center's pilot-report endpoint."""
    return awc.get_records("pirep", params, timeout=TIMEOUT_S)


def midnight(day: dt.date) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, tzinfo=UTC)


def days_to_score(have: set[str], today: dt.date, since: dt.date | None = None,
                  max_days: int = MAX_DAYS) -> list[dt.date]:
    """The finished UTC days from `since` to yesterday that have no row yet, oldest first."""
    first = max(since or today - dt.timedelta(days=LOOK_BACK_DAYS), FIRST_DAY)
    days = [first + dt.timedelta(days=n) for n in range(max((today - first).days, 0))]
    return [d for d in days if d.isoformat() not in have][:max(max_days, 0)]


def fetch_day(day: dt.date, *, fetch: Fetch | None = None, sleep: Callable[[float], None] = time.sleep,
              pause: float | None = None) -> tuple[list[scorecard.Report], dict[str, int]]:
    """The reports of one UTC day worth scoring, and what it took to get them.

    Every box is asked in two-hour windows. A reply that holds 400 records may be cut short,
    so that window is asked again as two one-hour windows. Reports are unique by
    (obsTime, rawOb) across boxes and windows. A request that fails is tried once more;
    if it fails again the day raises `DayFailed`.
    """
    fetch = fetch or fetch_reports
    pause = PAUSE_S if pause is None else pause
    start = midnight(day)
    stats = {"requests": 0, "received": 0, "unique": 0, "kept": 0, "split": 0, "capped": 0}
    seen: dict[tuple[Any, Any], dict[str, Any]] = {}

    def ask(box: str, end: dt.datetime, hours: int) -> list[dict[str, Any]]:
        params = {"bbox": box, "age": str(hours), "date": awc.stamp(end)}
        for attempt in (1, 2):
            stats["requests"] += 1
            try:
                records = fetch(params)
            except FAILURES as exc:
                sleep(pause)
                if attempt == 2:
                    raise DayFailed(f"{awc.describe('pirep', params)}: {exc}") from exc
                sleep(RETRY_AFTER_S)
                continue
            sleep(pause)
            return records
        raise AssertionError("unreachable")

    for box in BOXES:
        for n in range(1, 24 // WINDOW_H + 1):
            end = start + dt.timedelta(hours=WINDOW_H * n)
            replies = [ask(box, end, WINDOW_H)]
            if len(replies[0]) >= CAP:
                stats["split"] += 1
                halves = [ask(box, end - dt.timedelta(hours=half), 1) for half in (1, 0)]
                stats["capped"] += sum(1 for reply in halves if len(reply) >= CAP)
                replies += halves    # the cut reply's records count too; they are unique anyway
            for reply in replies:
                stats["received"] += len(reply)
                for record in reply:
                    seen.setdefault((record.get("obsTime"), record.get("rawOb")), record)
    stats["unique"] = len(seen)
    lo, hi = start.timestamp(), (start + dt.timedelta(days=1)).timestamp()
    reports = [r for r in map(scorecard.report_from_record, seen.values())
               if r is not None and lo <= r.obs_time < hi]
    reports.sort(key=lambda r: (r.obs_time, r.lat, r.lon, r.fl, r.stated))
    stats["kept"] = len(reports)
    return reports, stats


class Checked:
    """The tiles of `tiles` (a `TileSource`, or anything with its `shear_run`, `gtg_run` and
    `errors`), one run at a time. A tile that could not be downloaded, as opposed to one that
    does not exist, raises `DayFailed`: its values would be empty for no reason."""

    def __init__(self, tiles) -> None:
        self._tiles = tiles
        self.errors: list[str] = tiles.errors

    def _get(self, load, run: dt.datetime):
        before = len(self._tiles.errors)
        try:
            tile = load(run)
        except http.client.HTTPException as exc:      # a download cut off part-way
            raise DayFailed(f"tile not downloaded: {run:%Y-%m-%d %HZ}: {exc!r}") from exc
        if len(self._tiles.errors) > before:
            raise DayFailed(f"tile not downloaded: {self._tiles.errors[-1]}")
        return tile

    def shear_run(self, run: dt.datetime):
        return self._get(self._tiles.shear_run, run)

    def gtg_run(self, run: dt.datetime):
        return self._get(self._tiles.gtg_run, run)


def score_day(reports: list[scorecard.Report], tiles) -> tuple[list[scorecard.Row], dict[str, Any]]:
    """Rows for one day's reports from the tiles of `tiles`; see `Checked`."""
    checked = Checked(tiles)
    return scorecard.score(reports, checked.shear_run, checked.gtg_run)


def read_rows(store) -> list[scorecard.Row]:
    """The rows stored so far; none before the first start."""
    if ROWS_NAME not in store.names(GROUP):
        return []
    return scorecard.rows_from_bytes(store.get(GROUP, ROWS_NAME))


def read_panel(store) -> list[panel.Row]:
    """The panel rows stored so far; none before the first start that scored a panel day."""
    if PANEL_NAME not in store.names(GROUP):
        return []
    return panel.rows_from_bytes(store.get(GROUP, PANEL_NAME))


def score_panel(have: list[panel.Row], reports: list[scorecard.Row], tiles, *,
                since: dt.date | None = None, max_days: int = MAX_DAYS
                ) -> tuple[list[panel.Row], list[dt.date], list[dt.date]]:
    """The panel days that can be scored now: (their rows, the days scored, the days that
    failed). A day counts from the day after the first day with tiles, since its first briefs
    are made the day before, and only once the reports of every date its flights need are
    stored (`reports`, the rows of the report scorecard)."""
    first = max(since or FIRST_DAY, FIRST_DAY + dt.timedelta(days=1))
    todo = panel.days_to_score({r.day for r in have}, {r.day for r in reports}, first, max_days)
    print(f"panel: {len(have)} row(s) stored for {len({r.day for r in have})} day(s); "
          f"{len(todo)} day(s) to score" + (f": {todo[0]} to {todo[-1]}" if todo else ""))
    new: list[panel.Row] = []
    scored, failed = [], []
    with tempfile.TemporaryDirectory() as nothing:      # the warnings of a past moment are not kept
        for day in todo:
            t0 = time.monotonic()
            try:
                rows = panel.score_day(day, reports, Checked(tiles), Path(nothing))
            except DayFailed as exc:
                print(f"panel {day}: skipped, a later start scores it ({exc})")
                failed.append(day)
                continue
            new.extend(rows)
            scored.append(day)
            for lead in panel.LEADS:
                own = [r for r in rows if r.lead == lead]
                said = [r for r in own if r.level is not None]
                print(f"panel {day}, brief {lead} h before: {len(own)} route-hours, "
                      f"{len(said)} with a word, {sum(1 for r in said if r.reports)} scored")
            print(f"panel {day}: {time.monotonic() - t0:.0f} s")
    return new, scored, failed


def _runs(runs: list[dt.datetime]) -> str:
    return ", ".join(f"{run:%Y-%m-%d %HZ}" for run in runs)


def run(store, tiles, now: dt.datetime, *, since: dt.date | None = None, max_days: int = MAX_DAYS,
        publish: bool = True, fetch: Fetch | None = None,
        sleep: Callable[[float], None] = time.sleep, pause: float | None = None) -> dict[str, Any]:
    """One start of the job. Returns {"rows", "summary", "scored", "failed", "published"},
    and for the panel {"panel_rows", "panel_scored", "panel_failed"}.

    Nothing is written with `publish=False`, nor when every day tried has failed: then the
    old heartbeat stays, as after any start that did not end well.
    """
    rows = read_rows(store)
    todo = days_to_score({r.day for r in rows}, now.astimezone(UTC).date(), since, max_days)
    print(f"{len(rows)} row(s) stored for {len({r.day for r in rows})} day(s); "
          f"{len(todo)} day(s) to score" + (f": {todo[0]} to {todo[-1]}" if todo else ""))
    scored, failed = [], []
    for day in todo:
        t0 = time.monotonic()
        try:
            reports, got = fetch_day(day, fetch=fetch, sleep=sleep, pause=pause)
            new, stats = score_day(reports, tiles)
        except DayFailed as exc:
            print(f"{day}: skipped, a later start scores it ({exc})")
            failed.append(day)
            continue
        rows.extend(new)
        scored.append(day)
        gone = stats["missing_shear"] + stats["missing_gtg"]
        print(f"{day}: {got['kept']} reports kept of {got['unique']} unique "
              f"({got['received']} received) | values: "
              + " ".join(f"{key} {stats[key]}" for key in scorecard.VALUE_KEYS)
              + f" | {len(gone)} run(s) without a tile (values asked of them: estimate "
              f"{stats['missing_values']['estimate']}, forecast {stats['missing_values']['forecast']})"
              f" | {got['requests']} requests, {got['split']} window(s) split"
              f" | {time.monotonic() - t0:.0f} s")
        if stats["missing_shear"]:
            print(f"{day}: no wind-shear tile for {_runs(stats['missing_shear'])}")
        if stats["missing_gtg"]:
            print(f"{day}: no GTG tile for {_runs(stats['missing_gtg'])}")
        if got["capped"]:
            print(f"{day}: {got['capped']} one-hour window(s) still held {CAP} records; "
                  "some reports may be missing")
        if not got["kept"]:
            print(f"{day}: no report kept, so the day leaves no row and is asked again next time")

    rows.sort(key=lambda r: (r.day, r.obs_time, r.lat, r.lon, r.fl, r.stated))
    panel_rows = read_panel(store)
    order = {flight.key: n for n, flight in enumerate(panel.PANEL)}
    new, panel_scored, panel_failed = score_panel(panel_rows, rows, tiles, since=since,
                                                  max_days=max_days)
    panel_rows.extend(new)
    panel_rows.sort(key=lambda r: (r.day, order.get(r.flight, len(order)), -r.lead, r.hour))
    summary = scorecard.summarise(rows, dt.datetime.now(UTC))
    summary["panel"] = panel.summarise(panel_rows)
    all_failed = bool(todo) and not scored
    published = publish and not all_failed
    if published:
        store.put(GROUP, ROWS_NAME, scorecard.rows_to_bytes(rows), overwrite=True)
        if panel_rows:
            store.put(GROUP, PANEL_NAME, panel.rows_to_bytes(panel_rows), overwrite=True)
        store.put(GROUP, SUMMARY_NAME, json.dumps(summary, indent=1).encode(), overwrite=True)
        days = sorted({r.day for r in rows})
        # Written last, so a start that failed anywhere above leaves the old heartbeat in place.
        record = heartbeat.write(
            store, JOB, started=now, finished=dt.datetime.now(UTC),
            newest_run=midnight(dt.date.fromisoformat(days[-1])) if days else None,
            saved=[midnight(d) for d in scored], skipped=[midnight(d) for d in failed])
        print(f"wrote {GROUP}/{ROWS_NAME} ({len(rows)} rows), "
              + (f"{GROUP}/{PANEL_NAME} ({len(panel_rows)} rows) " if panel_rows else "")
              + f"and {GROUP}/{SUMMARY_NAME}")
        print(f"heartbeat: finished {record['finished_at']}, last scored day {record['newest_run']}")
    elif not publish:
        print("--no-publish: nothing written")
    print_summary(summary)
    return {"rows": rows, "summary": summary, "scored": scored, "failed": failed,
            "published": published, "panel_rows": panel_rows, "panel_scored": panel_scored,
            "panel_failed": panel_failed}


def print_summary(summary: dict[str, Any]) -> None:
    period, n = summary["period"], summary["reports"]
    print(f"scorecard {period['from']} to {period['to']} ({period['days']} day(s)): "
          f"{n['total']} reports, {n['smooth']} smooth, {n['light']} light, "
          f"{n['moderate_or_more']} moderate or more")
    for region in summary["regions"]:
        n = region["reports"]
        state = "scored" if region["scored"] else f"not scored ({region['reason']})"
        print(f"  {region['key']}: {n['total']} reports ({n['smooth']} smooth, {n['light']} light, "
              f"{n['moderate_or_more']} moderate or more), {state}")
        for s in region["sources"]:
            said = ", ".join(f"{x['word']} {x['reports']}" for x in s["said"])
            print(f"    {s['source']} lead {s['lead']}: {s['reports']['total']} reports with a value"
                  f" | AUC {s['auc']} | said {said} | caught light {s['caught']['light']} "
                  f"moderate {s['caught']['moderate']} | false flag light {s['false_flag']['light']} "
                  f"moderate {s['false_flag']['moderate']}")
    for lead in summary.get("panel", {}).get("leads", []):
        table = ", ".join(f"{x['word']} {x['hours']}" for x in lead["table"])
        shown = sum(1 for r in lead["routes"] if r["shown"])
        print(f"  panel, brief {lead['lead']} h before: {lead['hours']} route-hours, {lead['said']} "
              f"with a word, {lead['scored']} scored (coverage {lead['coverage']}) | said {table}"
              f" | {shown} of {len(lead['routes'])} routes past {summary['panel']['min_route_hours']}"
              " scored hours")


def peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (1024 * 1024 if sys.platform == "darwin" else 1024)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--store", required=True, help="'releases' or 'dir:<path>'")
    ap.add_argument("--tiles", help="folder to keep downloaded tiles in (default: a temporary one)")
    ap.add_argument("--max-days", type=int, default=MAX_DAYS)
    ap.add_argument("--since", type=dt.date.fromisoformat,
                    help=f"first day to score, YYYY-MM-DD (default: {LOOK_BACK_DAYS} days back; "
                         f"never before {FIRST_DAY})")
    ap.add_argument("--no-publish", action="store_true",
                    help="score and print, write nothing to the store")
    args = ap.parse_args(argv)
    store = open_store(args.store)
    now = dt.datetime.now(UTC)
    with tempfile.TemporaryDirectory() as scratch:
        tiles = TileSource(args.tiles or scratch, download=True)
        result = run(store, tiles, now, since=args.since, max_days=args.max_days,
                     publish=not args.no_publish)
    print(f"peak memory {peak_rss_mb():.0f} MB")
    if result["failed"] and not result["scored"]:
        sys.exit("no day could be scored; nothing written")


if __name__ == "__main__":
    main()
