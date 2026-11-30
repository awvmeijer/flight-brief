"""The scorecard page: fetching the published numbers, and drawing them."""

import json
import re
from html import unescape
from pathlib import Path

from flight_brief import page, scorepage, vrs, web

FIXTURE = Path(__file__).parent / "fixtures" / "scorecard.json"
DATA = json.loads(FIXTURE.read_text())
# This page scores reports, so "scored" is its own word; a verdict on a flight is still not.
VERDICT = re.compile(r"\b(safe|unsafe|safely|safety|rating)\b", re.IGNORECASE)


def text_of(html: str) -> str:
    return unescape(" ".join(re.sub(r"<[^>]+>", " ", html).split()))


def test_the_published_numbers_are_fetched_once_an_hour_and_kept(tmp_path: Path) -> None:
    asked: list[str] = []
    clock = [1000.0]

    def get(url: str) -> bytes:
        asked.append(url)
        return FIXTURE.read_bytes()

    source = scorepage.Source(tmp_path / "c" / "scorecard.json", get=get, clock=lambda: clock[0])
    assert source.load() == DATA and asked == [scorepage.URL]
    assert source.load() == DATA and len(asked) == 1               # within the hour: not asked again
    assert json.loads((tmp_path / "c" / "scorecard.json").read_text()) == DATA
    clock[0] += 3601
    assert source.load() == DATA and len(asked) == 2
    assert scorepage.URL.endswith("/releases/download/scorecard/scorecard.json")


def test_a_failed_fetch_uses_the_copy_on_disk_and_without_one_there_is_none(tmp_path: Path) -> None:
    def down(url: str) -> bytes:
        raise OSError("no network")

    assert scorepage.Source(tmp_path / "scorecard.json", get=down).load() is None
    (tmp_path / "scorecard.json").write_text(FIXTURE.read_text())
    assert scorepage.Source(tmp_path / "scorecard.json", get=down).load() == DATA
    # something else at that address is not a scorecard
    other = scorepage.Source(tmp_path / "x.json", get=lambda url: b'{"format": "other/1"}')
    assert other.load() is None and not (tmp_path / "x.json").exists()
    assert scorepage.Source(tmp_path / "y.json", get=lambda url: b"<html>").load() is None


def test_the_page_says_so_when_nothing_is_published() -> None:
    html = scorepage.scorecard_page(None)
    # the same page at the same address whether or not it is published: never "noindex"
    assert "has not been published yet" in html and 'content="noindex"' not in html
    assert "<table" not in html


def test_the_page_shows_every_scored_source_with_its_counts() -> None:
    html = scorepage.scorecard_page(DATA)
    words = text_of(html)
    assert "13,250 pilot reports, 14 November 2026 to 27 November 2026." in words
    assert "Contiguous United States" in words and "12,400 pilot reports" in words
    assert html.count('<div class="fb-tally">') == 6 and html.count("<table") == 8    # 4 sources, 2 panel briefs
    for lead in ("issued 6 to 9 hours before", "issued 24 to 27 hours before",
                 "issued 6 to 12 hours before", "issued 12 to 18 hours before"):
        assert lead in words
    # one source's numbers, read back from the page
    block = html[html.index('<div class="fb-tally">'):html.index('<div class="fb-tally">', html.index('<div class="fb-tally">') + 1)]
    told = text_of(block)
    assert "12,100 reports with a value from it: 2,650 smooth, 6,650 light, 2,800 moderate or more" in told
    assert "Of the 2,800 reports of moderate or more turbulence, it had said moderate for 31% and at least light for 61%." in told
    assert "Of the 2,650 reports of smooth air, it had said moderate for 5% and at least light for 17%." in told
    assert "Ranking score 0.71" in told and "71 times in 100" in told
    row = re.search(r'<tr><th scope="row">moderate</th>(.*?)</tr>', block, re.S)
    assert row and [c for c in re.findall(r'<td class="num">([^<]*)</td>', row[1])] == ["2,000", "7%", "49%", "44%"]
    assert 'width="44"' in row[1]                                   # the bar is drawn from the same shares


def test_the_forecast_has_a_fourth_word_and_empty_cases_read_plainly() -> None:
    html = scorepage.scorecard_page(DATA)
    assert html.count('<th scope="row">severe</th>') == 4            # twice the forecast, twice the panel
    assert "never said in this period" in html
    assert "No ranking score yet: fewer than 30 reports of one of the two kinds." in text_of(html)


def test_unscored_regions_say_why_and_the_limits_are_printed() -> None:
    words = text_of(scorepage.scorecard_page(DATA))
    assert "North Pacific" in words and scorepage.REASONS["too_few_reports"] in words
    assert "Everywhere else" in words and scorepage.REASONS["not_collected"] in words
    for limit in scorepage.LIMITS:
        assert limit in words
    assert "no report never counts as smooth air" in words


def test_the_fixed_flights_are_shown_per_brief_with_their_routes() -> None:
    html = scorepage.scorecard_page(DATA)
    start = html.index("<b>Fixed flights</b>")
    block = html[start:html.index("</section>", start)]
    words = text_of(block)
    assert "20 routes, 11 days" in words and "17 November 2026 to 27 November 2026" in words
    assert "within 100 nm, 90 minutes and 4,000 ft" in words and "not an airline's timetable" in words
    assert "An hour counts as the roughest report near it." in words
    assert ("Brief made 24 hours before departure 69 flight hours had a word. Pilots reported near "
            "62 of them (90%); the others are not scored. Every word came from this page's estimate.") in words
    assert ("The word came from NOAA's forecast (GTG) in 12 of the scored hours and from this "
            "page's estimate in 4.") in words
    row = re.search(r'<tr><th scope="row">smooth</th>(.*?)</tr>', block, re.S)
    assert row and re.findall(r'<td class="num">([^<]*)</td>', row[1]) == ["25", "80%", "0%", "20%"]
    # a route with 30 scored hours shows its split; one with 29 says when it will
    assert block.count("<details") == 2 and "The 20 routes" in words and "1 with 30 scored hours or more" in words
    shown = re.search(r'<tr><th scope="row">New York to Los Angeles <span class="cap">JFK-LAX</span></th>(.*?)</tr>', block, re.S)
    assert shown and re.findall(r'<td class="num">([^<]*)</td>', shown[1]) == ["14:00", "33", "25", "20%", "8", "75%"]
    waiting = re.search(r'<tr><th scope="row">Los Angeles to New York .*?</tr>', block, re.S)
    assert waiting and ">29<" in waiting[0] and "shown from 30 scored hours" in waiting[0]
    assert scorepage.PANEL_URL in block and scorepage.PANEL_URL.endswith("/scorecard/panel_rows.csv.gz")


def test_a_scorecard_published_before_the_panel_says_the_flights_are_not_scored_yet() -> None:
    for data in ({k: v for k, v in DATA.items() if k != "panel"},
                 {**DATA, "panel": {**DATA["panel"], "period": {"from": None, "to": None, "days": 0}}}):
        html = scorepage.scorecard_page(data)
        assert "The fixed flights have not been scored yet." in html
        assert html.count("<table") == 4 and "13,250 pilot reports" in text_of(html)


def test_the_page_keeps_the_wording_rules() -> None:
    html = scorepage.scorecard_page(DATA)
    # strength words stand only inside windows of the kind that measures them
    outside = re.sub(r'<section class="st-win ride">.*?</section>', "", html, flags=re.DOTALL)
    assert not re.search(r"\b(light|moderate|severe)\b", text_of(outside), re.IGNORECASE)
    assert not VERDICT.search(text_of(html))
    assert page.NOT_OPS in html
    assert "style=" not in html and "<style" not in html and "onclick" not in html


def get(app, url: str):
    out: dict = {}
    body = b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": url, "QUERY_STRING": "",
                         "REMOTE_ADDR": "127.0.0.1"},
                        lambda status, headers: out.update(status=status, headers=dict(headers))))
    return out["status"], out["headers"], body.decode()


def test_the_route_and_the_link_to_it(table: vrs.RouteTable, tmp_path: Path) -> None:
    source = scorepage.Source(tmp_path / "s.json", get=lambda url: FIXTURE.read_bytes())
    app = web.create_app(table, snapshots=None, cache=tmp_path / "c", saved=None, scorecard=source)
    status, headers, body = get(app, "/track-record")
    assert status.startswith("200") and "How the words held up" in body
    assert headers["Cache-Control"] == web.CACHE["live"] and "Content-Security-Policy" in headers
    assert '<a href="/track-record">Track record</a>' in get(app, "/")[2]
    bare = web.create_app(table, snapshots=None, cache=tmp_path / "c", saved=None)
    status, headers, body = get(bare, "/track-record")
    assert status.startswith("200") and "has not been published yet" in body
    assert headers["Cache-Control"] == "no-store"


def test_a_summary_with_no_day_scored_reads_as_not_published() -> None:
    empty = {**DATA, "period": {"from": None, "to": None, "days": 0}, "regions": []}
    assert "has not been published yet" in scorepage.scorecard_page(empty)


def test_a_fetch_that_leaves_nothing_is_tried_again_after_five_minutes(tmp_path: Path) -> None:
    clock, asked, up = [0.0], [], [False]

    def get(url: str) -> bytes:
        asked.append(clock[0])
        if not up[0]:
            raise OSError("not published yet")
        return FIXTURE.read_bytes()

    source = scorepage.Source(tmp_path / "s.json", get=get, clock=lambda: clock[0])
    assert source.load() is None
    clock[0] = 299.0
    assert source.load() is None and len(asked) == 1               # not hammered meanwhile
    clock[0], up[0] = 301.0, True
    assert source.load() == DATA and len(asked) == 2
    clock[0] = 3000.0
    assert source.load() == DATA and len(asked) == 2               # a good copy is kept an hour
