"""Is the hosted site well? Reads its `/health.json` and says what is wrong.

The site's own numbers: the schedule units spent this month and today, the newest forecast
run it has, and when the track record was made. A scheduled workflow (`health.yml`) runs this
file a few times a day; when it finds something wrong it fails, and GitHub writes to the
repository's owner. That is the whole alarm: no account and no key anywhere.

Run as a file, with nothing but the standard library:

    python3 src/flight_brief/health.py https://example.org

Exit 0 when all is well or the site is still behind a login, 1 when something is wrong.
"""
import json
import sys
import urllib.error
import urllib.request
from typing import Any

UNITS_SHARE = 0.8        # of the month's units: say so before they are gone
FORECAST_MAX_H = 18.0    # a run is 10 h old at most when all is on time; the job can be 4 h late
TRACK_RECORD_MAX_H = 36.0  # made once a day
USER_AGENT = "flight-brief/0.3 (health check)"


def problems(data: dict[str, Any]) -> list[str]:
    """What is wrong in one `/health.json` answer, in plain sentences. Empty when all is
    well. A part the site leaves out (no schedule, no forecasts) is not a problem."""
    found: list[str] = []
    units = data.get("units")
    if isinstance(units, dict):
        if not units.get("countable", True):
            found.append("The schedule units cannot be counted, so flight look-ups are off.")
        else:
            month, limit = units.get("month", 0), units.get("monthly_limit", 0)
            if limit and month >= UNITS_SHARE * limit:
                found.append(f"{month} of {limit} schedule units are spent this month.")
            if units.get("left_now", 1) <= 0:
                found.append("No schedule units are left for now (the day's or the month's "
                             f"share is spent: {units.get('today', 0)} today, {month} this "
                             "month), so flight look-ups are off.")
    forecast = data.get("forecast")
    if isinstance(forecast, dict):
        age = forecast.get("age_h")
        if age is None:
            found.append("The site has no forecast run.")
        elif age > FORECAST_MAX_H:
            found.append(f"The newest forecast run is {age:.0f} hours old.")
    record = data.get("track_record")
    if isinstance(record, dict):
        age = record.get("age_h")
        if age is None:
            found.append("The track record is not published.")
        elif age > TRACK_RECORD_MAX_H:
            found.append(f"The track record was made {age:.0f} hours ago.")
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    url = argv[0].rstrip("/") + "/health.json"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:  # noqa: S310
            body, kind = reply.read(), reply.headers.get("Content-Type", "")
        if "json" not in kind and (b"Vercel" in body or b"vercel" in body):
            # Vercel's login answers 200 or 401 with its own page, depending on the caller.
            print(f"{url}: behind a login. Nothing to check until it is public.")
            return 0
        data = json.loads(body)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            print(f"{url}: behind a login ({exc.code}). Nothing to check until it is public.")
            return 0
        print(f"{url} answered {exc.code}.")
        return 1
    except (OSError, ValueError) as exc:
        print(f"{url} could not be read: {exc}")
        return 1
    found = problems(data if isinstance(data, dict) else {})
    for line in found:
        print(line)
    if not found:
        print(f"All well at {data.get('at')}: {json.dumps(data)}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
