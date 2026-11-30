"""The page as a hosted function (Vercel): `app` is the WSGI app.

What differs from `brief-web` on a laptop:

- **Route table.** It is not in git. A hosted copy downloads the one this repository
  publishes (release `route-table`, built by the `route-table` workflow) into its temporary
  folder when it starts.
- **Kept files.** There is no disk that lasts. Fetched weather and forecast tiles go to the
  temporary folder and are fetched again by the next instance. Saved briefs, and the
  schedule's kept answers and unit counter, go to a private Vercel Blob store
  (`blobstore.py`) when `BLOB_READ_WRITE_TOKEN` is set.
- **Schedules need the store.** The unit counter is what stops look-ups before the month's
  free units are gone, and it only counts across instances in the store. So with a key but
  without the store, schedules stay off.
- The caller's address is read from X-Forwarded-For.

Settings, all from the environment: `AERODATABOX_KEY`, `MAPBOX_TOKEN`,
`BLOB_READ_WRITE_TOKEN`, and optionally `SITE_URL` (this copy's own address, for canonical
links, share cards and the sitemap; by default the production address Vercel gives the
project), `FLIGHT_BRIEF_ANALYTICS=vercel` (put Vercel Web Analytics' script on the pages),
`GOOGLE_SITE_VERIFICATION`, `AERODATABOX_MONTHLY_UNITS` (the schedule plan's
units a month, default 400), `FLIGHT_BRIEF_ROUTES_URL` (another place to get the route table
from) and `FLIGHT_BRIEF_TMP` (the temporary folder, default /tmp/flight-brief).

The Mapbox token is sent to every visitor's browser, so only a public one is used: a token
that does not start with `pk.` is left out and the maps stay off.
"""
from __future__ import annotations

import gzip
import logging
import re
import os
import shutil
import sys
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

from . import page, scorepage
from .blobstore import BlobPath
from .forecast.layer import TileSource
from .schedule import KEEP, Schedule
from .vrs import RouteTable
from .web import create_app, create_light_app, light

ROUTES_URL = "https://github.com/awvmeijer/flight-brief/releases/download/route-table/vrs.sqlite.gz"
USER_AGENT = "flight-brief/0.3 (hosted page)"
KEPT = "flight-brief"   # the folder of this app in the store


def fetch_routes(path: Path, url: str, opener: Callable[..., Any] = urllib.request.urlopen) -> Path:
    """The route table at `path`, downloaded and unpacked from `url` when it is not there."""
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(f".{os.getpid()}.part")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    with opener(request, timeout=20) as reply, gzip.open(reply) as packed, part.open("wb") as out:
        shutil.copyfileobj(packed, out, 1 << 20)
    part.replace(path)
    return path


def monthly_units(text: str, default: int = 400) -> int:
    """The plan's units a month as set in the environment; the default when that is not a
    whole number between 1 and a million."""
    return int(text) if text.strip().isdigit() and 0 < int(text) <= 1_000_000 else default


def site_url(env: Any) -> str:
    """This copy's own address: `SITE_URL` when set, else the production address Vercel
    gives the project. Empty when neither is a plain https address."""
    given = (env.get("SITE_URL") or "").strip().rstrip("/")
    if not given and (env.get("VERCEL_PROJECT_PRODUCTION_URL") or "").strip():
        given = "https://" + env["VERCEL_PROJECT_PRODUCTION_URL"].strip().rstrip("/")
    return given if re.fullmatch(r"https://[A-Za-z0-9.-]{4,100}", given) else ""


def verification(text: str) -> str:
    """Google Search Console's value, when it looks like one."""
    return text.strip() if re.fullmatch(r"[A-Za-z0-9_-]{10,100}", text.strip()) else ""


def build(environ: dict[str, str] | None = None, *, routes: Path | None = None,
          blob: Any = None) -> Callable[..., Iterable[bytes]]:
    env = os.environ if environ is None else environ
    tmp = Path(env.get("FLIGHT_BRIEF_TMP") or "/tmp/flight-brief")  # noqa: S108
    table = RouteTable(routes or fetch_routes(tmp / "vrs.sqlite",
                                              env.get("FLIGHT_BRIEF_ROUTES_URL") or ROUTES_URL))
    stored = bool(env.get("BLOB_READ_WRITE_TOKEN", "").strip()) or blob is not None
    kept = BlobPath(KEPT, blob) if stored else None
    key = env.get("AERODATABOX_KEY", "").strip()
    units = monthly_units(env.get("AERODATABOX_MONTHLY_UNITS", ""))
    schedule = (Schedule(key, kept / "schedule", monthly_units=units)  # type: ignore[arg-type]
                if key and kept is not None else None)
    token = env.get("MAPBOX_TOKEN", "").strip()
    mapbox = token if token.startswith("pk.") else None
    site = site_url(env)
    page.configure(site_url=site, analytics=env.get("FLIGHT_BRIEF_ANALYTICS", "") == "vercel",
                   verification=verification(env.get("GOOGLE_SITE_VERIFICATION", "")))
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(levelname)s %(name)s: %(message)s")
    print(f"Flight Brief hosted: route table {table.path}; "
          f"kept files {'in the blob store' if stored else 'off (no BLOB_READ_WRITE_TOKEN)'}; "
          f"schedules {f'on, {units} units a month' if schedule else 'off'}; "
          f"map {'on' if mapbox else 'off (not a public token)' if token else 'off'}; "
          f"address {site or 'not set'}; page counts {'on' if page.Hosting.analytics else 'off'}",
          file=sys.stderr, flush=True)
    return create_app(table, snapshots=None, cache=tmp / "cache",
                      saved=kept / "saved" if kept is not None else None,  # type: ignore[arg-type]
                      tiles=TileSource(tmp / "tiles", download=True), schedule=schedule,
                      mapbox=mapbox, behind_proxy=True, keep_saved=KEEP,
                      # the store counts writes by the month: a brief is kept when asked for
                      save_on_request=True,
                      scorecard=scorepage.Source(tmp / "cache" / "scorecard.json"))


_app: Callable[..., Iterable[bytes]] | None = None
_light = create_light_app()   # the static files: needs no route table, so it never waits


PATH_KEY = "__path"   # vercel.json's rewrite puts the address that was asked for here


def asked(environ: dict[str, Any]) -> dict[str, Any]:
    """The request as the visitor made it. Vercel rewrites every address to this function and
    hands over the function's own address; the rewrite carries the visitor's path in the query
    string, and this puts it back."""
    pairs = parse_qsl(environ.get("QUERY_STRING", ""), keep_blank_values=True)
    path = next((v for k, v in pairs if k == PATH_KEY), None)
    if path is None:
        return environ
    return {**environ, "PATH_INFO": "/" + path.lstrip("/"),
            "QUERY_STRING": urlencode([(k, v) for k, v in pairs if k != PATH_KEY])}


def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
    """The WSGI app, built on the first request and kept for the instance's life."""
    global _app  # noqa: PLW0603
    environ = asked(environ)
    if _app is None:
        if light(environ.get("PATH_INFO", "")):
            return _light(environ, start_response)
        _app = build()
    return _app(environ, start_response)
