"""The scorecard page, shown as "Track record": how the words on a brief held up against
what pilots reported.

The numbers come from `scorecard.json`, which the `scorecard` job publishes as a release
asset (`jobs/scorecard.py`; the shape is `scorecard.summarise`). This module fetches that
file, keeps it for an hour, and draws it. The same file carries the panel, the fixed flights
scored hour by hour (`panel.summarise`). It measures the words `ride.py` writes, so its
windows are of the kind "ride": the third place, after the answer and its explanation, where
a strength word stands outside a quotation.
"""
from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from . import page, ride

URL = "https://github.com/awvmeijer/flight-brief/releases/download/scorecard/scorecard.json"
ROWS_URL = "https://github.com/awvmeijer/flight-brief/releases/download/scorecard/scorecard_rows.csv.gz"
PANEL_URL = "https://github.com/awvmeijer/flight-brief/releases/download/scorecard/panel_rows.csv.gz"
USER_AGENT = "flight-brief/0.3 (scorecard page)"
FORMAT = "scorecard/1"
MAX_AGE_S = 3600.0
RETRY_S = 300.0   # after a fetch that left nothing to show

SOURCE_NAMES = {"estimate": "This page's estimate", "forecast": "NOAA's forecast (GTG)"}
SOURCE_ABOUT = {
    "estimate": "The wind-shear index this project computes from NOAA's wind forecast. It is "
                "what a brief shows wherever no official forecast exists.",
    "forecast": "NOAA's Graphical Turbulence Guidance, which covers the contiguous United "
                "States. A brief uses it there instead of the estimate."}
LEADS = {("estimate", "6"): "issued 6 to 9 hours before",
         ("estimate", "24"): "issued 24 to 27 hours before",
         ("forecast", "6"): "issued 6 to 12 hours before",
         ("forecast", "12"): "issued 12 to 18 hours before"}
REGIONS = {"us": "Contiguous United States", "north_pacific": "North Pacific",
           "elsewhere": "Everywhere else"}
REASONS = {"too_few_reports": "Not scored yet: too few pilot reports here say how the air was.",
           "not_collected": "Not scored: pilot reports from these regions are not collected yet."}
# What a pilot stated, in the page's words. The third class is the reports' own grouping.
STATED = {"smooth": ride.WORDS[0], "light": ride.WORDS[1],
          "moderate_or_more": f"{ride.WORDS[2]} or more"}
LIMITS = (
    "A pilot report says how the air was at one place and one moment. Where nobody reported, "
    "nothing is scored: no report never counts as smooth air.",
    "Pilots report bumps far more often than smooth air. So the shares of rough reports on "
    "this page are higher than what a flight meets, and they say how the words rank, not how "
    "often you will be shaken.",
    "How many of the forecasts were wrong cannot be measured this way. What can be measured is "
    "how the reports that exist fall on each side of a word.",
    "The intensity is one pilot's judgement in their own aircraft, and a report's position and "
    "time are approximate. The words scored here are the ones a brief gives for a medium-size "
    "airliner.",
    "Each report is matched with the forecast for the nearest time within 90 minutes, the "
    "highest value within half a degree, and the nearest level. Only reports between FL290 "
    "and FL440 that state an intensity are used.",
    "For the fixed flights, an hour counts as the roughest report near it, and busy airspace "
    "has many reports an hour. So an hour is rough far more often than a single report is, and "
    "the figures for hours cannot be set beside the figures for reports.",
)

Get = Callable[[str], bytes]


def http_get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    with urllib.request.urlopen(request, timeout=15) as reply:  # noqa: S310
        return reply.read()


class Source:
    """The published scorecard, fetched at most once an hour and kept beside the app's other
    fetched files. When the fetch fails the copy on disk is used, however old; when there is
    none, there is no scorecard to show and the fetch is tried again after five minutes."""

    def __init__(self, cache: Path, url: str = URL, get: Get = http_get,
                 clock: Callable[[], float] = time.time, max_age: float = MAX_AGE_S) -> None:
        self.cache, self.url, self.get, self.clock, self.max_age = cache, url, get, clock, max_age
        self._kept: tuple[float, dict[str, Any] | None] | None = None

    def _read(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("format") == FORMAT else None

    def load(self) -> dict[str, Any] | None:
        now = self.clock()
        if self._kept is not None and now - self._kept[0] < self.max_age:
            return self._kept[1]
        try:
            body = self.get(self.url)
            data = json.loads(body)
            if not isinstance(data, dict) or data.get("format") != FORMAT:
                raise ValueError("not a scorecard")
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            part = self.cache.with_suffix(".part")
            part.write_bytes(body)
            part.replace(self.cache)
        except (OSError, ValueError):
            data = self._read()
            if data is None:
                # Nothing to show: ask again soon, the file may only not be published yet.
                self._kept = (now - self.max_age + RETRY_S, None)
                return None
        self._kept = (now, data)
        return data


# --- drawing ----------------------------------------------------------------------------------

def pct(share: float | None) -> str:
    return "–" if share is None else f"{round(share * 100)}%"


def count(n: int) -> str:
    return f"{n:,}"


def _split(entry: dict[str, Any]) -> str:
    """One row's reports as a bar in three parts: stated smooth, light, moderate or more."""
    parts, x = [], 0.0
    for key, cls in (("smooth", "s0"), ("light", "s1"), ("moderate_or_more", "s2")):
        width = round(100 * (entry.get(key) or 0.0), 1)
        parts.append(f'<rect class="{cls}" x="{x:g}" width="{width:g}" height="6"/>')
        x += width
    return ('<svg class="fb-split" viewBox="0 0 100 6" preserveAspectRatio="none" '
            f'aria-hidden="true">{"".join(parts)}</svg>')


def _said(said: list[dict[str, Any]], key: str = "reports", unit: str = "Reports") -> str:
    """The table of one source: per word it gave, how many reports (or hours, with `key`
    "hours") and how those split by what pilots stated."""
    rows = []
    for row in said:
        if not row[key]:
            rows.append(f'<tr><th scope="row">{page.e(row["word"])}</th><td class="num">0</td>'
                        '<td colspan="4" class="unknown">never said in this period</td></tr>')
            continue
        rows.append(
            f'<tr><th scope="row">{page.e(row["word"])}</th>'
            f'<td class="num">{count(row[key])}</td>'
            + "".join(f'<td class="num">{pct(row[k])}</td>' for k in STATED)
            + f"<td>{_split(row)}</td></tr>")
    head = "".join(f'<th scope="col">{page.e(word)}</th>' for word in STATED.values())
    return ('<div class="st-table-scroll"><table class="st-table fb-said">'
            f'<thead><tr><th scope="col">It said</th><th scope="col">{page.e(unit)}</th>'
            f'{head}<th scope="col"><span class="vh">Split</span></th></tr></thead>\n'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def _source(entry: dict[str, Any]) -> str:
    key, lead = entry["source"], entry["lead"]
    n = entry["reports"]
    caught, false_flag = entry["caught"], entry["false_flag"]
    facts = [
        f"Of the {count(n['moderate_or_more'])} reports of {STATED['moderate_or_more']} "
        f"turbulence, it had said {ride.WORDS[2]} for {pct(caught.get('moderate'))} and at "
        f"least {ride.WORDS[1]} for {pct(caught.get('light'))}.",
        f"Of the {count(n['smooth'])} reports of smooth air, it had said {ride.WORDS[2]} for "
        f"{pct(false_flag.get('moderate'))} and at least {ride.WORDS[1]} for "
        f"{pct(false_flag.get('light'))}.",
    ]
    if entry.get("auc") is not None:
        facts.append(
            f"Ranking score {entry['auc']:.2f}: take one rough report and one smooth one at "
            f"random, and its value was higher for the rough one {round(entry['auc'] * 100)} "
            "times in 100. A coin toss gives 50.")
    else:
        facts.append("No ranking score yet: fewer than 30 reports of one of the two kinds.")
    return (f'<div class="fb-tally"><h3>{page.e(SOURCE_NAMES[key])} '
            f'<span class="cap">{page.e(LEADS[(key, lead)])}</span></h3>\n'
            f'<p class="fb-small">{count(n["total"])} reports with a value from it: '
            + ", ".join(f"{count(n[k])} {page.e(word)}" for k, word in STATED.items())
            + f"</p>\n{_said(entry['said'])}\n"
            + '<ul class="fb-assume">' + "".join(f"<li>{page.e(x)}</li>" for x in facts)
            + "</ul></div>")


def _region(region: dict[str, Any]) -> str:
    name = REGIONS.get(region["key"], region["key"])
    n = region["reports"]
    if not region["scored"]:
        reason = REASONS.get(region.get("reason") or "", "Not scored.")
        return page.win(name, f"{count(n['total'])} reports", f"<p>{page.e(reason)}</p>",
                        die="off", kind="ride")
    used = []
    for entry in region["sources"]:
        if entry["source"] not in used:
            used.append(entry["source"])
    about = "".join(f"<li><b>{page.e(SOURCE_NAMES[s])}.</b> {page.e(SOURCE_ABOUT[s])}</li>"
                    for s in used)
    body = (f'<ul class="fb-assume">{about}</ul>\n'
            + "\n".join(_source(entry) for entry in region["sources"]))
    return page.win(name, f"{count(n['total'])} pilot reports", body, kind="ride",
                    foot="<span>What pilots reported, against what a brief would have said"
                         "</span>")


def _routes(lead: dict[str, Any], least: int) -> str:
    """Every panel route at one lead: its scored hours, and once it has `least` of them, how
    often pilots reported the top class in the hours called smooth and in the others."""
    rough = STATED["moderate_or_more"]
    rows = []
    for route in lead["routes"]:
        name = (f'<th scope="row">{page.e(route["from"])} to {page.e(route["to"])} '
                f'<span class="cap">{page.e(route["key"])}</span></th>'
                f'<td class="num">{page.e(route["departs"])}</td>')
        if not route["shown"]:
            rows.append(f'<tr>{name}<td class="num">{count(route["scored"])}</td>'
                        f'<td colspan="4" class="unknown">shown from {least} scored hours</td></tr>')
            continue
        calm, bumpy = route["calm"], route["bumpy"]
        rows.append(f'<tr>{name}<td class="num">{count(route["scored"])}</td>'
                    + "".join(f'<td class="num">{count(x["hours"])}</td>'
                              f'<td class="num">{pct(x["moderate_or_more"])}</td>'
                              for x in (calm, bumpy)) + "</tr>")
    return ('<div class="st-table-scroll"><table class="st-table fb-said fb-routes">'
            '<thead><tr><th scope="col">Route</th><th scope="col">Leaves, UTC</th>'
            '<th scope="col">Scored hours</th>'
            f'<th scope="col">Called {page.e(ride.WORDS[0])}</th>'
            f'<th scope="col">of those, {page.e(rough)} reported</th>'
            f'<th scope="col">Called {page.e(ride.WORDS[1])} or stronger</th>'
            f'<th scope="col">of those, {page.e(rough)} reported</th></tr></thead>\n'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def _panel_lead(lead: dict[str, Any], least: int) -> str:
    forecast, estimate = lead["sources"]["forecast"], lead["sources"]["estimate"]
    if forecast and estimate:
        where = (f"The word came from NOAA's forecast (GTG) in {count(forecast)} of the scored "
                 f"hours and from this page's estimate in {count(estimate)}.")
    elif forecast:
        where = "Every word came from NOAA's forecast (GTG)."
    else:
        where = "Every word came from this page's estimate."
    shown = sum(1 for route in lead["routes"] if route["shown"])
    return (f'<div class="fb-tally"><h3>Brief made {lead["lead"]} hours before departure</h3>\n'
            f'<p class="fb-small">{count(lead["said"])} flight hours had a word. Pilots reported '
            f'near {count(lead["scored"])} of them ({pct(lead["coverage"])}); the others are not '
            f"scored. {page.e(where)}</p>\n"
            f'{_said(lead["table"], "hours", "Hours")}\n'
            f'<details class="fb-evidence fb-fold"><summary><b>The {len(lead["routes"])} routes'
            f'</b><span class="cap">{shown} with {least} scored hours or more</span></summary>\n'
            f"{_routes(lead, least)}</details></div>")


def _panel(panel: dict[str, Any] | None) -> str:
    """The fixed flights: the same routes every day, scored hour by hour."""
    if not panel or not panel.get("period", {}).get("from"):
        return page.win("Fixed flights", "not scored yet",
                        "<p>The fixed flights have not been scored yet. A day is scored once the "
                        "pilot reports of the day after it are in.</p>", die="off")
    near, period = panel["near"], panel["period"]
    body = (
        f'<p>The same {panel["flights"]} routes, flown on paper every day at a fixed hour. For '
        "each hour of each flight, the word a brief gave is set against the pilot reports made "
        f'within {near["nm"]} nm, {near["minutes"]} minutes and {near["feet"]:,} ft of where the '
        "aircraft would have been. An hour counts as the roughest report near it.</p>\n"
        '<p class="fb-more">The routes and hours are this project\'s choice, not an airline\'s '
        "timetable, and each route is drawn as a great circle. The briefs are made again from "
        "the saved forecasts; the warnings in force at that moment are not kept, so they play "
        "no part here.</p>\n"
        + "\n".join(_panel_lead(lead, panel["min_route_hours"]) for lead in panel["leads"]))
    return page.win("Fixed flights", f'{panel["flights"]} routes, {period["days"]} days', body,
                    kind="ride",
                    foot=f'<span>{_day(period["from"])} to {_day(period["to"])}</span>'
                         f'<span><a href="{PANEL_URL}">Every flight hour</a> is public</span>')


def _day(text: str) -> str:
    return datetime.fromisoformat(text).strftime("%-d %B %Y")


ABOUT = ("How Flight Brief's words held up: each forecast word, smooth to severe, checked "
         "against what pilots reported in the air. The method, the numbers and the limits.")


def scorecard_page(data: dict[str, Any] | None) -> str:
    title = f"Track record {page.DOT} {page.SITE}"
    head = ('<section class="fb-route">' + page.cap("Track record")
            + "<h1>How the words held up</h1>"
            '<p class="fb-lede">Every pilot report at cruise level, compared with what a brief '
            "would have said for that place and time.</p></section>")
    if data is None or not data.get("period", {}).get("from"):   # none yet, or no day scored
        body = page.win("Track record", "not published yet",
                        "<p>The track record has not been published yet. It is worked out once a "
                        "day from pilot reports and the saved forecasts.</p>", die="off")
        return page.layout(title, f"{head}\n{body}", path="/track-record", description=ABOUT)
    period, n = data["period"], data["reports"]
    made = datetime.fromisoformat(data["made_at"].replace("Z", "+00:00"))
    summary = page.win(
        "What was scored", f"{period['days']} days",
        f'<p class="fb-sum">{count(n["total"])} pilot reports, {_day(period["from"])} to '
        f'{_day(period["to"])}.</p>\n'
        '<p class="fb-more">Pilots stated '
        + ", ".join(f"{page.e(word)} in {count(n[k])}" for k, word in STATED.items())
        + ". Each report is set against the word a brief would have given for a medium-size "
          "airliner at that place, level and time, from a forecast issued hours before.</p>\n"
        '<ul class="fb-legend" aria-label="Key to the bars">'
        + "".join(f'<li class="cap"><svg class="fb-split key" viewBox="0 0 6 6" aria-hidden="true">'
                  f'<rect class="{cls}" width="6" height="6"/></svg>pilots stated {page.e(word)}</li>'
                  for cls, word in zip(("s0", "s1", "s2"), STATED.values(), strict=True))
        + "</ul>",
        kind="ride",
        foot=f"<span>Worked out {page.e(page.day_hhmm(made))}</span>"
             f'<span><a href="{URL}">The numbers</a> and '
             f'<a href="{ROWS_URL}">every report</a> are public</span>')
    regions = "\n".join(_region(r) for r in data["regions"])
    limits = page.win("What this cannot tell you", f"{len(LIMITS)} limits",
                      '<ul class="fb-unknown">'
                      + "".join(f"<li>{page.e(x)}</li>" for x in LIMITS) + "</ul>",
                      die="off", kind="ride")
    return page.layout(title, f"{head}\n{summary}\n{regions}\n{_panel(data.get('panel'))}\n{limits}",
                       path="/track-record", description=ABOUT)
