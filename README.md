# Flight Brief

A planned page where a passenger types a flight code and date and gets a weather and turbulence brief, with a public record of how the forecasts did. The design is [`docs/DESIGN.md`](docs/DESIGN.md); the data-source recon is [`docs/RECON.md`](docs/RECON.md).

This is version 0.2: a brief from the command line or from a local page, fetched live from NOAA's open services, with a wind-shear index worldwide and NOAA's GTG turbulence forecast over the contiguous US. On the page you find a flight by its route and date or by its number, and the page is drawn after [`docs/UI.md`](docs/UI.md). Not yet built: real routes from flown tracks for the panel flights (Phase 4 of the design).

## The brief

`brief` resolves a flight code to its airports, takes the departure time as typed, and prints what each source knows for each hour of the flight. By default it is live: it fetches what the brief needs from NOAA's Aviation Weather Center at that moment. With `--snapshots` it reads a snapshot directory offline instead.

```bash
uv run --extra routes python -m flight_brief.vrs --out data/vrs.sqlite   # once: build the route table
uv run brief UA29 2026-11-17 --dep 08:45                                  # live, for a flight in the next 54 hours
uv run brief SQ231 2026-11-04 --dep 08:00 --as-of 2026-11-03T23:00 --snapshots tests/fixtures/snapshots   # offline replay
```

- **Live:** without `--snapshots` the brief is issued now, for a flight that departs within the next 54 hours (30 with `--no-forecast`). One brief makes 3 to about 15 requests: one worldwide `sigmet` call, `taf` and `metar` for the two airports, the five G-AIRMET snapshots when the route crosses the contiguous US, and pilot reports for boxes along the part of the route flown within the next 6 hours, where the region has reports. What comes back is kept as snapshots in `--cache` (default `~/.cache/flight-brief/live`, or `$FLIGHT_BRIEF_CACHE`) and reused for 30 minutes, also by a brief for another flight. A request that fails or times out (10 seconds) does not stop the brief: that source reads "last updated ... ago". `--as-of` belongs to `--snapshots` and is refused without it. `FLIGHT_BRIEF_DEBUG=1` prints one line per request or cache hit on stderr. The cache is never cleared; delete the directory to start over.

- **Arguments:** the date and `--dep` are local at the origin, and `--dep` and `--arr` are gate times. However the groundspeed is found (`--arr`, `--gs`, `--aircraft` or the distance), the brief counts 30 minutes on the ground: take-off 20 minutes after the departure time, and at the gate 10 minutes after landing. Hour 1 starts at take-off. `--as-of` is the UTC time an offline brief is issued at. `--json` prints the brief record of `docs/DESIGN.md` instead of text. `--leg` picks a leg of a multi-leg number, `--airline` picks one when a code is shared, and `--from` with `--to` give the airports when a number does not map. `--fl` and `--gs` replace the assumed cruise level and groundspeed. `--aircraft` takes an ICAO type code such as `AT72` or `A320`, a family or maker's name such as `777`, `A350` or `Boeing 777-300ER`, or the word `turboprop`, `jet` or `piston`; a type that is not recognised is noted in the brief's assumptions and the distance decides: a turboprop or piston type sets the default cruise level and groundspeed from this project's own table of round numbers, while a jet type leaves the distance defaults as they are. `--arr` and `--gs` take precedence over the type for the speed, and `--fl` for the level. `--arr` is the local arrival time at the destination: with it the groundspeed is worked out from the two gate times less 30 minutes on the ground, so each hour lines up with the right stretch of the route; without it the arrival is an estimate that counts no winds.
- **Sources read:** SIGMETs from the `sigmet` feed, G-AIRMET high-level turbulence areas over the contiguous US, pilot reports within 100 nm and 4,000 ft of the route, and TAF and METAR for the two airports. On top of those come the two forecasts, read from the tiles the scheduled jobs publish (see below):
  - **Wind-shear index, worldwide.** For each flight hour the highest index value along that stretch, at cruise levels FL290 to FL440, up to 54 hours after the GFS run. At 8 or more the hour reads "Elevated wind shear", with the measured rates beside it: that flag catches 72% of rough-air pilot reports and also 35% of smooth ones (`docs/RECON.md`). It is an index, not a turbulence forecast, and names no intensity.
  - **GTG, contiguous US.** NOAA's turbulence forecast for hours over the US within 18 hours of its run, as an eddy dissipation rate. The hour is flagged at 0.22, which is this project's own number: NOAA's intensity names depend on the aircraft, so none is used, and the flag's hit rate has not been measured yet.
  - **Where the tiles come from:** a live brief downloads the newest tile of each kind from this repository's releases into `--tiles` (default `~/.cache/flight-brief/tiles`, or `$FLIGHT_BRIEF_TILES`): about 11 MB for the index and 5 MB for GTG, once per run. `--no-forecast` leaves both out. With `--snapshots` the forecasts are read only when `--tiles` names a folder, and nothing is downloaded. A tile that is missing reads "no tile available", never "nothing found"; a run more than 18 hours old (9 for GTG) is used and named as old.
  - **Where two forecasts speak for the same hour** the brief says whether they agree.
- **Snapshots:** live and offline use one layout, that of `oceanic-flight-watch`'s store, `<source>/<YYYY-MM-DD>/<HHMM>Z[_<tag>].json.gz`. That store has no G-AIRMETs; `python -m flight_brief.awc gairmet --at <time> --out <dir>` saves them in the same layout.
- **Route table:** built from [VRS standing-data](https://github.com/vradarserver/standing-data) (CC0), including its aircraft type codes, with each airport's time zone added by timezonefinder (boundary data from timezone-boundary-builder, ODbL). Airports VRS does not have come from a small supplement, `src/flight_brief/data/airports_extra.csv`, copied from [OurAirports](https://ourairports.com/data/) (public domain, The Unlicense); so far one, Totegegie in the Gambier Islands. Routes VRS does not have are in `routes_extra.csv` beside it: each is one fact typed by hand from the airline's schedule, not copied from a database; so far one, VT956 Papeete to Gambier. It is about 37 MB and is not committed.
- **The plain answer:** each ten minutes of the flight gets one of four words, smooth, light, moderate or severe, and the source that names it (`src/flight_brief/ride.py`, the `ride` block of a brief):
  - **official warning:** a SIGMET for turbulence or mountain waves (issued for severe turbulence) or a G-AIRMET high-level turbulence area (issued for moderate) in force on that stretch;
  - **NOAA forecast:** GTG's value named with [NOAA's own thresholds](https://aviationweather.gov/gfa/help/) for the aircraft's weight class (medium when no aircraft type is given);
  - **estimate:** where no official forecast exists, the wind-shear index. Its cut points are set so that over the US it says light and moderate as often as GTG does on the same stretches; it never says severe, and it is drawn and labelled as an estimate. How well it agrees with GTG and with pilot reports is in [`docs/recon/README.md`](docs/recon/README.md).
  - Where nothing speaks, the answer is "not known yet", never smooth. Where GTG speaks, the estimate is not used. A warning can only raise the word.
- **Storms, wind and crosswind:** a thunderstorm warning on the route is told as a storm; with the wind and storm-cloud tile (below) the brief also says where the model's storm clouds reach within 5,000 ft of the cruise level, and the headwind or tailwind per hour. At each airport it gives the crosswind on the runway best aligned with the forecast wind (runway directions from [OurAirports](https://ourairports.com/data/), public domain); the runway in use is not known in advance.
- **Wording:** a strength word stands only in what `ride.py` writes, always with its source, and in an official source's own text, which is carried in `quoted` fields and printed inside quotation marks. Never "safe", "unsafe" or a score.

The modules under `src/flight_brief/core/` are copied from `oceanic-flight-watch` (MIT, same author); each file says what changed.

## The page

`brief-web` serves the same brief as a page, server-rendered on the standard library. The design is in [`docs/UI.md`](docs/UI.md): Breakwise's dark sheet, one green, drawn as a head-up display.

```bash
uv run brief-web --port 8000 --saved data/saved      # live: open http://127.0.0.1:8000/
uv run brief-web --port 8000 --snapshots tests/fixtures/snapshots --as-of 2026-11-03T23:00 --saved data/saved
# offline demo: open http://127.0.0.1:8000/f/SQ231/2026-11-04/1?dep=08:00
```

Without `--snapshots` the page is live, like the command line: it fetches from NOAA on request, keeps what it fetched for 30 minutes, and downloads the forecast tiles (`--tiles`, `--no-forecast` as on the command line). It is meant to run on your own machine: it serves one request at a time and is not hosted anywhere yet.

Two optional keys, read from the environment and from nowhere else:

| Variable | What it turns on | Without it |
|---|---|---|
| `AERODATABOX_KEY` | Scheduled flights from [AeroDataBox](https://aerodatabox.com/) through RapidAPI: the flights of a route on a day with their times and aircraft, and the time of a flight number | A route lists the flight numbers the route table knows, and you type the departure time |
| `MAPBOX_TOKEN` | The route on a Mapbox globe, style `navigation-night-v1` | The route window says the map is not set up |

- **Finding a flight:** `/` has two forms. The first takes where from, where to (a city, an airport name or a code) and the date, and goes to `/r/{FROM}/{TO}/{date}`, which lists that day's flights; each one links to its brief with the time, the aircraft and both airports already in the address. Several airports that fit what was typed become a list to choose from. The second form takes a flight number and a date; with a schedule key the departure time may be left empty.
- **Schedule use:** one route search is two calls of 2 units each, one flight-number look-up is 2 units, and the free plan has 400 units a month. A whole airport-day is kept in `<cache>/schedule` and reused for 6 hours, so another destination from the same airport costs nothing; files older than 7 days are deleted, which is AeroDataBox's retention limit. Every call first writes one small file under `<cache>/schedule/units/<month>/`, and the count is the number of files, so two copies of the app cannot lose each other's calls. Calling stops 20 units short of 400 a month, and a day may spend at most twice its even share of what the month has left; the page then falls back to the route table. When the count cannot be read, nothing is sent. Only days from yesterday to three days ahead (UTC) are asked for, and a flight number is looked up only when the route table knows its airline, so a far date or a made-up number costs nothing. After the gateway answers that the allowance is used up, nothing is sent for an hour. If the second half of an airport's day fails, the first half is kept and not paid for again. Their free plan is for non-commercial use and requires the credit the page shows. None of this has been run against the live service yet: it is built from their published specification.
- **Addresses:** a brief lives at `/f/{code}/{date}/{leg}?dep=HH:MM`, one per flight and leg, with the code in capitals. `/go` is the flight-number form's target and redirects there; a number with several legs or several departures becomes a list of links. Optional parameters: `arr`, `aircraft`, `from` and `to` (the two airports), `fl`, `gs` and `airline`, each meaning what the command line's option means.
- **What it shows:** the flight between its two airports as head-up-display symbology (initial track, groundspeed, cruise level); then the window "The ride": the answer in sentences, one bar per ten minutes of flight grouped by hour, and what each of the four words means for a passenger; the route map, coloured by that answer; a window for what the brief cannot know yet; and the two airports with their crosswind. Everything else sits under one fold, "Show the evidence", which opens without JavaScript: how the words were chosen, the hour strip, one lane per source with a cell per hour, what each source says in words, the assumptions, and every file the brief read.
- **World map:** `/map` shows the estimate worldwide and the model's storm clouds reaching FL300 or higher, for each forecast hour of the newest run and three cruise levels. It needs `MAPBOX_TOKEN`. It shows the estimate only; NOAA's official forecast for the US is on a different grid and is not on this map.
- **Scripts:** the page works without JavaScript except for the map. `static/app.js` adds airport suggestions (from `/airports?q=`) and the loading screen shown while a brief is made; `static/map.js` draws the map. With a Mapbox token the visitor's browser contacts Mapbox for the map; otherwise it contacts no other host.
- **Fonts:** the design uses Switzer, whose licence forbids putting the files in a public repository, so they are not in git. Copy `switzer-*.woff2` from the design package into `src/flight_brief/static/straat/fonts/`; without them the page falls back to Inter or the system font.
- **Data:** with `--snapshots` it reads that store as known at `--as-of`. Without it the page is live and calls `flight_brief.live.fetch` to fill `--cache`.
- **Saved briefs:** with `--saved`, every brief that renders is written once with its inputs to `<dir>/<code>/<date>/leg<leg>-<issued>-<hash>.json`, where the hash is of what was typed. When a schedule is in use, saved briefs older than 7 days are deleted (they hold the schedule's times, which may not be kept longer); the clearing runs after a save, a few times a day. `/f/{code}/{date}/{leg}/saved/{issued}-{hash}` draws that record again without reading or fetching anything, and says it is a saved brief and when it was issued.
- **Limits:** every value is checked against a strict pattern before anything else happens; 30 brief, route and look-up pages per address per 10 minutes, kept in memory; those pages carry `noindex`; a Content-Security-Policy allows the app's own files and Mapbox's, and no inline style or script. `--behind-proxy` takes the address from `X-Forwarded-For`. The server is `wsgiref`, one request at a time.

## The track record

`/track-record` shows how the words of a brief held up against what pilots reported. The design calls it the scorecard; that is its name in the code.

- **Unit:** one pilot report at cruise level (FL290 to FL440) that states an intensity. No report is never counted as smooth air.
- **What it is set against:** the word a brief would have given for a medium-size airliner at that place, level and time: from the estimate (issued 6 to 9 and 24 to 27 hours before) everywhere, and from NOAA's GTG (issued 6 to 12 and 12 to 18 hours before) over the contiguous US. Matching is the recon's: the forecast time within 90 minutes, the highest value within 0.5 degree, the nearest level.
- **What it prints,** per region and source, each with its count: for every word, how the reports split into smooth, light and moderate or more; the share of rough reports that had the word; the share of smooth reports that had it; and a ranking score (AUC).
- **Fixed flights (the panel):** 20 routes, 14 over the contiguous US and 6 across the North Pacific, each flown on paper once a day at a fixed UTC hour (`src/flight_brief/panel.py`). The brief is made again as it stood 24 and 6 hours before departure, from the saved forecasts only, and each flight hour is set against the pilot reports within 100 nm, 90 minutes and 4,000 ft of the track; the roughest one is what the hour counts as. A route shows its own figures from 30 scored hours. The routes and hours are this project's choice, not a timetable, and the route is a great circle: flown tracks are not read yet. A day is scored once the reports of the day after it are stored. Rows: `scorecard/panel_rows.csv.gz`, one per flight hour and brief.
- **Regions:** the contiguous US and the North Pacific are scored when they have enough reports; everything else says why it is not.
- **Where the numbers come from:** the `scorecard` workflow runs once a day. It fetches the day's pilot reports from NOAA's Aviation Weather Center, reads the saved forecast tiles, and publishes `scorecard/scorecard.json` (the summary the page draws) and `scorecard/scorecard_rows.csv.gz` (one row per report) as release assets. The page fetches the summary at most once an hour.
- **Code:** `src/flight_brief/scorecard.py` (matching and the summary), `src/flight_brief/panel.py` (the fixed flights), `src/flight_brief/jobs/scorecard.py` (the job), `src/flight_brief/scorepage.py` (the page).

## Hosting on Vercel

The same page runs as one Vercel function: `api/index.py` is the entry point, `vercel.json` sends every address to it, and `src/flight_brief/hosted.py` puts the app together. What differs from a laptop:

- **Route table:** it is not in git. The `route-table` workflow builds it every Monday and publishes it as the release asset `route-table/vrs.sqlite.gz`; a hosted copy downloads and unpacks it into `/tmp` when it starts (about 14 MB).
- **Fetched weather and forecast tiles** go to `/tmp` and are fetched again by the next instance.
- **A hosted copy saves a brief only on request.** The store counts writes by the month, so a brief is kept when the visitor follows "Keep a copy of this brief" (the brief's address with `keep=1`), and the visitor is sent to the copy. `brief-web --saved` on a laptop still keeps every brief.
- **Saved briefs and the schedule's kept answers and unit counter** go to a private [Vercel Blob](https://vercel.com/docs/vercel-blob) store, under `flight-brief/`. The store is connected to the project, which sets `BLOB_READ_WRITE_TOKEN`. Without it nothing is saved.
- **Schedules need the store.** The unit counter is what stops look-ups before the month's free units are gone, and only the store counts across instances. With `AERODATABOX_KEY` but no store, schedules stay off. A call that cannot be counted is not sent, and when the count cannot be read nothing is sent either. `AERODATABOX_MONTHLY_UNITS` sets the plan's units a month (default 400).
- **The rate limit** in the app is per instance and in memory, so on a hosted copy it is a brake, not a guarantee. The guarantee is a rule in the Vercel project's firewall, set outside this repository: briefs and route searches (`/f/...`, `/r...`, `/go`) are limited to 20 a minute per address and answered with 429 beyond that. `/robots.txt` keeps crawlers off those pages, the airport suggestions and the map pictures.
- **The map token** is sent to every browser, so only a public Mapbox token (starting `pk.`) is used; anything else is left out and the maps stay off. Restrict the token to the site's address in the Mapbox account.
- **Fonts:** Switzer's licence keeps its files out of git, so a hosted copy shows Inter or the system font.
- **What Vercel's caches keep.** The static files (for a year, at an address that carries a hash of their content), the map pictures, the airport suggestions, the home page, the world map and the track record say `s-maxage`, so repeat requests are answered without starting the app. Pages that ask a source (a route on a day, a look-up, a brief) say `no-store`. The static files are served before the route table has been downloaded, so a style sheet never waits for it.
- **Forecast tiles** are fetched side by side while the weather sources are read, 15 seconds at most for one file, and none is started more than 25 seconds into a brief; what is late is said in the brief's notes. A run that is not published yet is not asked for again for 10 minutes.
- **The log** has one line for each request: method, path (never the query), status and milliseconds, and for a brief the time the sources took and the time saving took.
- **For search engines and shared links.** Every page has a description and a share card; the pages that may be indexed (home, track record, world map, privacy, and a route with no day such as `/r/AMS/GRU`) name their canonical address. `/sitemap.xml` lists them, with the routes of the fixed flights. Pages for one day or one flight stay `noindex`, and a route page for a day that is over redirects to the route's own page. The address comes from `SITE_URL`, or else from the production address Vercel gives the project.
- **Page counts** are off unless `FLIGHT_BRIEF_ANALYTICS=vercel` is set and Web Analytics is switched on for the project in Vercel. `/privacy` says what is kept.
- **The alarm.** `/health.json` gives the site's own numbers: schedule units spent this month and today, the newest forecast run, the age of the track record. The `health` workflow reads it four times a day with `src/flight_brief/health.py` and fails when 80% of the month's units are spent, when no units are left for now, when the newest forecast run is older than 18 hours, when the track record is older than 36 hours or when the site does not answer. GitHub then writes to the repository's owner. While the site is behind Vercel's login the check passes without checking. Set the repository variable `SITE_URL` when the site moves to another address.
- **The GRIB decoder** (`eccodes`) is needed only by the tile jobs. It is in the `dev` group and the `jobs` extra, not in the dependencies a hosted copy installs.

| Variable | Set where | What it does |
|---|---|---|
| `BLOB_READ_WRITE_TOKEN` | by Vercel, when the Blob store is connected | saved briefs, schedule counter |
| `AERODATABOX_KEY` | project settings, by hand | scheduled flights (only with the store) |
| `AERODATABOX_MONTHLY_UNITS` | project settings, optional | the schedule plan's units a month (default 400) |
| `SITE_URL` | project settings, optional | the site's own address, when it is not Vercel's production address |
| `FLIGHT_BRIEF_ANALYTICS` | project settings, optional | `vercel` puts Vercel Web Analytics' script on the pages |
| `GOOGLE_SITE_VERIFICATION` | project settings, optional | the value Google Search Console gives for the site |
| `MAPBOX_TOKEN` | project settings, by hand | the maps, public `pk.` tokens only; limit the token to the site's address at Mapbox |
| `FLIGHT_BRIEF_ROUTES_URL` | optional | another place to get the route table from |

## What runs

| Workflow | When | What it does |
|---|---|---|
| `decode-check` | pull requests, manual | Unit tests, then a live check on a Linux runner: fetches GFS 0.25 degree and GTG messages by byte range, decodes them with eccodes, computes the Ellrod TI1 index, prints timing and peak memory |
| `gtg-tiles` | four tries after each NOAA run, at :47 past the hour from 01:47, 07:47, 13:47 and 19:47 UTC | Saves NOAA's GTG turbulence forecast for the contiguous US as compact tiles, then reads the newest one back and compares it with a direct decode at six points |
| `shear-tiles` | four tries after each GFS run, at :37 past the hour from 04:37, 10:37, 16:37 and 22:37 UTC | Computes the Ellrod TI1 wind-shear index from each GFS run, worldwide, and saves the highest value within 0.5 degree of every grid point as one compact tile, then reads the newest one back and compares it with a direct computation at six points |
| `route-table` | Mondays 05:23 UTC | Builds the route table and publishes it as `route-table/vrs.sqlite.gz` for the hosted page, after reading it back |
| `scorecard` | daily 06:53 UTC | Scores the pilot reports of each finished day against the saved forecasts, then the fixed flights of each day whose reports are complete, and publishes the track record's numbers |

GitHub does not keep these times. With one slot per run, measured over 16 to 28 November 2026, each tile job started about twice a day, 2 to 4 hours after its slot, so a NOAA run could wait up to 9 hours to be saved. Each start saves every run still missing, so nothing is lost by a late start; the four tries per run are there to shorten the wait.

## GTG tiles

NOMADS keeps two days of GTG files, so the tiles are the only history of that forecast this project will have.

- **Which runs:** 00, 06, 12 and 18 UTC, forecast hours 0 to 18. A late or skipped job catches up on the next start, as long as that is within about a day and a half.
- **What is kept:** combined eddy dissipation rate (GRIB2 parameter 0-19-30) at FL300, 330, 360, 390 and 420, as the highest value in each 12 km cell (4 x 4 points of the 3 km grid), in 8-bit steps of 0.005 m^2/3 s^-1.
- **What is not kept:** the 3 km detail, the other 46 levels, and the split into clear-air, mountain-wave and convective turbulence.
- **Where:** assets of the release `gtg-tiles-YYYY-MM` in this repository, one file per run, about 4.6 MB each. Long-term storage is still open in the design.
- **Format:** a numpy `.npz`, described in [`src/flight_brief/forecast/tiles.py`](src/flight_brief/forecast/tiles.py).
- **Heartbeat:** after every start that ends well, the job overwrites `gtg-tiles.json` in the release `heartbeats` with when it finished and the newest run the store holds. The page's "source stale" state will read it; a job that keeps failing shows as an old heartbeat. See [`heartbeat.py`](src/flight_brief/forecast/heartbeat.py).

Reading one:

```python
from flight_brief.forecast.tiles import Tile

tile = Tile.from_bytes(open("gtg_conus_edr_12km_20261114T12Z.npz", "rb").read())
tile.sample(39.86, -104.67, flight_level=360, forecast_hour=6)   # EDR near Denver
```

## Wind-shear index tiles

Worldwide, the page will show a wind-shear index computed from open GFS winds. It is an index of wind shear, not a turbulence forecast, and it carries no severity: the brief only says whether it is at or above a threshold, with the rates the recon measured for that threshold.

- **Which runs:** GFS 00, 06, 12 and 18 UTC from NOAA's public AWS bucket, forecast hours 6 to 54 every 3 h (17 hours). A run is taken once its hour-54 index is posted, about 4 h after run time. Each start saves every run of the last two days that the store lacks, oldest first.
- **What is kept:** Ellrod TI1 (vertical wind shear times deformation) in units of 1e-7 s^-2, for three layers: 300-250 hPa (about FL320), 250-200 hPa (FL363) and 200-150 hPa (FL415), on the 0.25 degree grid, in 8-bit steps of 0.5. Values are rounded down, so the thresholds 8 and 12 compare exactly as the unrounded values would. Values of 127 and above are stored as 127. There is no value poleward of 85 degrees.
- **Within 0.5 degree:** each grid point holds the highest value among the 5 x 5 grid points centred on it: two points (0.5 degree) either side in latitude and in longitude, both ends included, wrapping in longitude. A reader takes one value at the grid point nearest its position. This is the neighbourhood of the recon's measurement ([`docs/recon/fallback_skill.py`](docs/recon/fallback_skill.py)), so its rates carry over. It is a square, and because a position goes to its nearest grid point first, the reach from the position itself is 0.5 degree give or take 0.125.
- **What is not kept:** the value at the grid point alone, other levels, and forecast hours past 54.
- **A second, small tile per run** (`gfs_global_wx_<run>Z.npz`, about 4 MB, same release): the winds of the three layers at every whole degree in 2-knot steps, and how high the model's convective clouds reach within 0.5 degree, as a flight level in steps of 5. The cloud top is a model field at coarse resolution: it says where the model expects deep convection, not where a storm cell will be. The brief does not read this tile yet. Format: [`src/flight_brief/forecast/wx_tiles.py`](src/flight_brief/forecast/wx_tiles.py).
- **Where:** assets of the release `shear-tiles-YYYY-MM` in this repository, one file per run, about 11 MB each (about 1.3 GB a month). Long-term storage is still open in the design.
- **Format:** a numpy `.npz`, described in [`src/flight_brief/forecast/shear_tiles.py`](src/flight_brief/forecast/shear_tiles.py).
- **Heartbeat:** `shear-tiles.json` in the release `heartbeats`, written as for the GTG job.

Reading one:

```python
import datetime as dt
from flight_brief.forecast.shear_tiles import ShearTile

tile = ShearTile.from_bytes(open("gfs_global_ti1_0p25_20261114T12Z.npz", "rb").read())
when = dt.datetime(2026, 11, 15, 9, 20, tzinfo=dt.timezone.utc)
tile.sample(51.47, -0.46, flight_level=370, valid_time=when)   # (value, layer flight level, forecast hour) or None
```

`sample` uses the layer whose flight level is nearest and the forecast hour nearest the time, and returns `None` when no forecast hour is within 1.5 h, when the latitude is poleward of 85 degrees, or when the cell has no data.

## Working commands

```bash
uv sync
uv run pytest                      # no network
uv run pytest -m network           # the tests that fetch from NOAA
uv run brief UA29 2026-11-17 --dep 08:45   # live: your flight, local date and time at the origin
FLIGHT_BRIEF_DEBUG=1 uv run brief UA29 2026-11-17 --dep 08:45 --cache /tmp/brief-cache   # show each request
uv run brief SQ231 2026-11-04 --dep 08:00 --as-of 2026-11-03T23:00 --snapshots tests/fixtures/snapshots
uv run brief-web --port 8000 --snapshots tests/fixtures/snapshots --as-of 2026-11-03T23:00
uv run python -m flight_brief.jobs.decode_check
uv run python -m flight_brief.jobs.gtg_tiles --store dir:/tmp/tiles --max-runs 1 --verify
uv run python -m flight_brief.jobs.shear_tiles --store dir:/tmp/tiles --max-runs 1 --hours 6,30,54 --verify
```

Sources are keyless NOAA services only: the Aviation Weather Center API for the live brief (at most 100 requests a minute, one plain call each), GFS from the public AWS bucket, GTG from NOMADS, with a pause after every NOMADS request.
