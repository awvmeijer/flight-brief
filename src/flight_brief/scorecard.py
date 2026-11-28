"""The scorecard: what the forecasts said where a pilot later reported the ride.

The unit is one pilot report at cruise level (FL290 to FL440) that states a turbulence
intensity. It is compared with the forecasts issued earlier, at the valid time nearest the
report, using the highest forecast value within 0.5 degree and the layer nearest the report
(docs/DESIGN.md, "Phase 5, Scorecard"). Two sources are scored:

``estimate``  the worldwide wind-shear index tile, at leads "6" and "24": the run 6 h (or 24 h)
              before the 3-hourly valid time nearest the report when that valid hour is a
              multiple of 6, else 9 h (27 h) before, so the run is always a 00/06/12/18Z run.
``forecast``  NOAA's GTG tile over the contiguous US, at leads "6" and "12": the run for which
              the whole hour nearest the report is forecast hour 6 to 11, or 12 to 17.

A report exactly halfway between two valid times goes to the earlier one, as the tile does.

This module is the logic only: no network, no GRIB decoding. `jobs/scorecard.py` fetches the
reports and the tiles and stores the result. Rows are kept as a gzip CSV, one line per report;
`summarise` turns them into the JSON the page reads.

The words are the page's words for a medium aircraft (`ride.estimate_level`,
`ride.noaa_level`). Only the share of smooth reports that were flagged can be measured, not
the share of flags that were false: nobody reports the smooth air they did not fly through.
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, fields
from typing import Any

import numpy as np

from . import brief, ride

UTC = dt.timezone.utc
FORMAT = "scorecard/1"
WEIGHT = "medium"
CRUISE_FL = (290, 440)            # a report counts from FL290 to FL440, both included
GTG_FL = (285, 435)               # the GTG tile's levels, FL300 to FL420, reach this far
ESTIMATE_STEP_H = 3               # the index tile's valid times
ESTIMATE_LEADS = ("6", "24")
FORECAST_LEADS = ("6", "12")
RUN_STEP_H = 6
NEAR_DEG = (-0.5, -0.25, 0.0, 0.25, 0.5)   # the GTG neighbourhood: 5 x 5 points, 0.5 degree each way
CLASSES = ("smooth", "light", "moderate_or_more")
REGIONS = ("us", "north_pacific", "elsewhere")
VALUE_KEYS = ("est_6", "est_24", "gtg_6", "gtg_12")
# (source, lead, the row's column), in the order the summary lists them.
SOURCES = (("estimate", "6", "est_6"), ("estimate", "24", "est_24"),
           ("forecast", "6", "gtg_6"), ("forecast", "12", "gtg_12"))
MIN_PER_DAY = 2                   # a region is scored from 2 reports a day on average ...
MIN_REPORTS = 100                 # ... and 100 reports in all
MIN_AUC = 30                      # reports of each kind before a ranking score is given
FLAG_WORDS = ((1, "light"), (2, "moderate"))   # caught and false_flag: this word or stronger

_STATED = {"NEG": "smooth", "LGT": "light", "LGT-MOD": "light", "MOD": "moderate_or_more",
           "MOD-SEV": "moderate_or_more", "SEV": "moderate_or_more",
           "SEV-EXTM": "moderate_or_more", "EXTM": "moderate_or_more"}


# --- one report ---------------------------------------------------------------------------------

def classify(tbInt1: str | None) -> str | None:  # noqa: N803  (the API's field name)
    """What a report's stated intensity counts as: "smooth", "light", "moderate_or_more", or
    None when it states none. As docs/recon/estimate_calibration.py `cls`."""
    return _STATED.get((tbInt1 or "").strip().upper())


def region(lat: float, lon: float) -> str:
    """"us" inside the contiguous US; "north_pacific" from 20N to 65N and from 130E eastward
    across the antimeridian to 125W, outside the contiguous US; else "elsewhere"."""
    lon = (lon + 180) % 360 - 180
    if brief.in_conus(lat, lon):
        return "us"
    if 20 <= lat <= 65 and (lon >= 130 or lon <= -125):
        return "north_pacific"
    return "elsewhere"


@dataclass(frozen=True)
class Report:
    """A pilot report worth scoring: at cruise level, with a position and a stated intensity."""
    obs_time: int        # unix seconds
    lat: float
    lon: float
    fl: int              # flight level, hundreds of feet
    cls: str             # one of CLASSES
    stated: str          # the intensity as the report states it, e.g. "LGT-MOD"

    @property
    def at(self) -> dt.datetime:
        return dt.datetime.fromtimestamp(self.obs_time, UTC)


def report_from_record(record: dict[str, Any]) -> Report | None:
    """The report in an Aviation Weather Center `pirep` record, or None when it is not at
    cruise level, states no intensity, or has no time or position."""
    stated = str(record.get("tbInt1") or "").strip().upper()
    kind = classify(stated)
    try:
        obs_time = int(record["obsTime"])
        lat, lon, level = float(record["lat"]), float(record["lon"]), float(record["fltLvl"])
    except (KeyError, TypeError, ValueError):
        return None
    if kind is None or obs_time <= 0 or not all(map(math.isfinite, (lat, lon, level))):
        return None
    if not (CRUISE_FL[0] <= level <= CRUISE_FL[1] and abs(lat) <= 90 and abs(lon) <= 360):
        return None
    return Report(obs_time, lat, lon, round(level), kind, stated)


# --- which run answers for a report ---------------------------------------------------------------

def _nearest(at: dt.datetime, step_h: int) -> dt.datetime:
    """The time on a `step_h`-hourly clock nearest `at`; the earlier one when exactly between."""
    if at.tzinfo is None:
        raise ValueError("a report time needs a time zone")
    step = step_h * 3600
    whole, rest = divmod(at.timestamp(), step)
    return dt.datetime.fromtimestamp((whole + (1 if rest > step / 2 else 0)) * step, UTC)


def estimate_valid_time(obs_time: dt.datetime) -> dt.datetime:
    """The index tile's valid time (00, 03, ... 21Z) nearest a report."""
    return _nearest(obs_time, ESTIMATE_STEP_H)


def estimate_run(obs_time: dt.datetime, lead: str) -> dt.datetime:
    """The GFS run whose index tile is scored against a report at lead "6" or "24"."""
    if lead not in ESTIMATE_LEADS:
        raise ValueError(f"the estimate is scored at leads {ESTIMATE_LEADS}, not {lead!r}")
    valid = estimate_valid_time(obs_time)
    hours = int(lead) + (0 if valid.hour % RUN_STEP_H == 0 else ESTIMATE_STEP_H)
    return valid - dt.timedelta(hours=hours)


def forecast_valid_time(obs_time: dt.datetime) -> dt.datetime:
    """The whole hour nearest a report: GTG's valid times."""
    return _nearest(obs_time, 1)


def forecast_run(obs_time: dt.datetime, lead: str) -> tuple[dt.datetime, int]:
    """(GTG run, forecast hour) scored against a report at lead "6" (forecast hour 6 to 11)
    or "12" (forecast hour 12 to 17)."""
    if lead not in FORECAST_LEADS:
        raise ValueError(f"the forecast is scored at leads {FORECAST_LEADS}, not {lead!r}")
    valid = forecast_valid_time(obs_time)
    hour = int(lead) + valid.hour % RUN_STEP_H
    return valid - dt.timedelta(hours=hour), hour


# --- reading a tile at a report ---------------------------------------------------------------------

def sample_estimate(tile, lat: float, lon: float, fl: float, obs_time: dt.datetime) -> float | None:
    """The index tile's value for a report: highest within 0.5 degree, nearest layer, the
    forecast hour nearest the report. None when the tile has nothing there or then."""
    if tile is None:
        return None
    found = tile.sample(lat, lon, fl, obs_time)
    return None if found is None else float(found[0])


def sample_forecast(tile, lat: float, lon: float, fl: float, forecast_hour: int) -> float | None:
    """The GTG tile's value for a report: the highest EDR among 5 x 5 points 0.25 degree apart
    centred on the report, at the tile level nearest the report (the lower on a tie).

    None for a report outside the GTG grid or outside FL285 to FL435, for a forecast hour the
    tile does not hold, and where none of the 25 points has data.
    """
    if tile is None or not GTG_FL[0] <= fl <= GTG_FL[1]:
        return None
    if forecast_hour not in tile.forecast_hours:
        return None
    lon = (lon + 180) % 360 - 180
    if tile.cell(lat, lon) is None:
        return None
    level = min(tile.flight_levels, key=lambda q: abs(q - fl))
    best = math.nan
    for dlat in NEAR_DEG:
        for dlon in NEAR_DEG:
            value = tile.sample(lat + dlat, lon + dlon, level, forecast_hour)
            if not math.isnan(value) and (math.isnan(best) or value > best):
                best = value
    return None if math.isnan(best) else round(best, 3)


# --- rows -----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Row:
    """One scored report. A value is None when no forecast value was found for it."""
    day: str             # the report's UTC date, YYYY-MM-DD
    obs_time: int        # unix seconds
    lat: float
    lon: float
    fl: int
    cls: str
    stated: str
    region: str
    est_6: float | None = None
    est_24: float | None = None
    gtg_6: float | None = None
    gtg_12: float | None = None


COLUMNS = tuple(f.name for f in fields(Row))


def make_row(report: Report, values: dict[str, float | None]) -> Row:
    return Row(day=f"{report.at:%Y-%m-%d}", obs_time=report.obs_time, lat=report.lat,
               lon=report.lon, fl=report.fl, cls=report.cls, stated=report.stated,
               region=region(report.lat, report.lon), **{k: values.get(k) for k in VALUE_KEYS})


def score(reports: Sequence[Report], shear_run: Callable[[dt.datetime], Any],
          gtg_run: Callable[[dt.datetime], Any]) -> tuple[list[Row], dict[str, Any]]:
    """Rows for `reports`, read from the tiles `shear_run(run)` and `gtg_run(run)` return
    (None for a run with no tile).

    Each tile is asked for once and used in one stretch, both leads together, runs in time
    order, so a caller that keeps a few decoded tiles never holds more. The second value is
    what happened: per column how many reports got a value; the runs that had no tile; and
    per source how many values were asked of such a run (for the forecast that includes
    reports outside the GTG grid, which no tile would have answered).
    """
    values: list[dict[str, float | None]] = [{} for _ in reports]
    stats: dict[str, Any] = {key: 0 for key in VALUE_KEYS}
    stats.update(missing_shear=[], missing_gtg=[], missing_values={"estimate": 0, "forecast": 0})
    wanted: dict[str, dict[dt.datetime, list[tuple[int, str, int | None]]]] = {
        "estimate": {}, "forecast": {}}
    for i, r in enumerate(reports):
        for source, lead, key in SOURCES:
            if source == "estimate":
                wanted[source].setdefault(estimate_run(r.at, lead), []).append((i, key, None))
            elif GTG_FL[0] <= r.fl <= GTG_FL[1]:
                run, hour = forecast_run(r.at, lead)
                wanted[source].setdefault(run, []).append((i, key, hour))
    for source, load, missing in (("estimate", shear_run, stats["missing_shear"]),
                                  ("forecast", gtg_run, stats["missing_gtg"])):
        for run in sorted(wanted[source]):
            tile = load(run)
            if tile is None:
                missing.append(run)
                stats["missing_values"][source] += len(wanted[source][run])
                continue
            for i, key, hour in wanted[source][run]:
                r = reports[i]
                value = (sample_estimate(tile, r.lat, r.lon, r.fl, r.at) if hour is None
                         else sample_forecast(tile, r.lat, r.lon, r.fl, hour))
                if value is not None:
                    values[i][key] = value
                    stats[key] += 1
            del tile
    return [make_row(r, v) for r, v in zip(reports, values)], stats


def _text(value: Any) -> str:
    if value is None:
        return ""
    return repr(float(value)) if isinstance(value, float) else str(value)


def rows_to_bytes(rows: Iterable[Row]) -> bytes:
    """The rows as a gzip CSV with a header line; an empty value is an empty field."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow([_text(getattr(row, name)) for name in COLUMNS])
    return gzip.compress(out.getvalue().encode(), compresslevel=9, mtime=0)


def rows_from_bytes(data: bytes) -> list[Row]:
    reader = csv.DictReader(io.StringIO(gzip.decompress(data).decode()))
    if reader.fieldnames is not None and tuple(reader.fieldnames) != COLUMNS:
        raise ValueError(f"unexpected scorecard columns {reader.fieldnames}")
    return [Row(day=r["day"], obs_time=int(r["obs_time"]), lat=float(r["lat"]),
                lon=float(r["lon"]), fl=int(r["fl"]), cls=r["cls"], stated=r["stated"],
                region=r["region"], **{k: float(r[k]) if r[k] else None for k in VALUE_KEYS})
            for r in reader]


# --- the summary ------------------------------------------------------------------------------------

def auc(positive: Sequence[float], negative: Sequence[float], min_each: int = MIN_AUC) -> float | None:
    """The chance that a value from `positive` is higher than one from `negative`, a tie
    counting half. From ranks (Mann-Whitney). None when either has fewer than `min_each`."""
    n_pos, n_neg = len(positive), len(negative)
    if n_pos < max(min_each, 1) or n_neg < max(min_each, 1):
        return None
    both = np.concatenate([np.asarray(positive, float), np.asarray(negative, float)])
    _, inverse, counts = np.unique(both, return_inverse=True, return_counts=True)
    last = np.cumsum(counts)                        # the highest rank among equal values
    rank = (last - (counts - 1) / 2)[inverse]       # tied values share the mean of their ranks
    u = rank[:n_pos].sum() - n_pos * (n_pos + 1) / 2
    return float(u / (n_pos * n_neg))


def _counts(rows: Sequence[Row]) -> dict[str, int]:
    out = {"total": len(rows)}
    out.update({c: sum(1 for r in rows if r.cls == c) for c in CLASSES})
    return out


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _source(rows: Sequence[Row], source: str, lead: str, key: str) -> dict[str, Any]:
    """One source at one lead, over the rows it has a value for."""
    level_of = ride.estimate_level if source == "estimate" else ride.noaa_level
    words = ride.WORDS[:3] if source == "estimate" else ride.WORDS
    have = [(r, getattr(r, key)) for r in rows if getattr(r, key) is not None]
    levels = [(r.cls, level_of(v, WEIGHT)) for r, v in have]
    said = []
    for level, word in enumerate(words):
        stated = [c for c, said_level in levels if said_level == level]
        entry: dict[str, Any] = {"word": word, "reports": len(stated)}
        entry.update({c: _share(stated.count(c), len(stated)) for c in CLASSES})
        said.append(entry)

    def at_or_above(cls: str) -> dict[str, float | None]:
        of = [said_level for c, said_level in levels if c == cls]
        return {word: _share(sum(1 for q in of if q >= level), len(of))
                for level, word in FLAG_WORDS}

    score_ = auc([v for r, v in have if r.cls == "moderate_or_more"],
                 [v for r, v in have if r.cls == "smooth"])
    return {"source": source, "lead": lead, "reports": _counts([r for r, _ in have]),
            "auc": None if score_ is None else round(score_, 3), "said": said,
            "caught": at_or_above("moderate_or_more"), "false_flag": at_or_above("smooth")}


def summarise(rows: Sequence[Row], made_at: dt.datetime) -> dict[str, Any]:
    """The scorecard as the page reads it (format "scorecard/1").

    The period runs from the first to the last day that has a row, both included. A region
    is scored when it has at least 2 reports a day on average over the period and at least
    100 reports in all; "elsewhere" never is, because reports are not collected there.
    """
    days = sorted({r.day for r in rows})
    span = ((dt.date.fromisoformat(days[-1]) - dt.date.fromisoformat(days[0])).days + 1
            if days else 0)
    lgt, mod = ride.ESTIMATE_CUTS[WEIGHT]
    edr = ride.NOAA_EDR[WEIGHT]
    regions = []
    for name in REGIONS:
        own = [r for r in rows if r.region == name]
        if name == "elsewhere":
            scored, reason = False, "not_collected"
        elif len(own) >= MIN_REPORTS and len(own) >= MIN_PER_DAY * span:
            scored, reason = True, None
        else:
            scored, reason = False, "too_few_reports"
        sources = [_source(own, source, lead, key) for source, lead, key in SOURCES
                   if scored and (source == "estimate" or name == "us")]
        regions.append({"key": name, "scored": scored, "reason": reason,
                        "reports": _counts(own), "sources": sources})
    return {
        "format": FORMAT,
        "made_at": made_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "period": {"from": days[0] if days else None, "to": days[-1] if days else None,
                   "days": span},
        "weight_class": WEIGHT,
        "thresholds": {"estimate": {"light": lgt, "moderate": mod},
                       "forecast": {"light": edr[0], "moderate": edr[1], "severe": edr[2]}},
        "reports": _counts(rows),
        "regions": regions,
    }
