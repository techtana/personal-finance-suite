"""A page's first answers, built into the page itself.

Each page used to load, then ask the API for its data: one more round trip after the page
arrived, two when one answer waited on another. Over a long link (a server far away) each
round trip is a quarter of a second. Now the server puts those first answers in the page,
taken from the answer cache (perf.py), so a page view is one request.

The page's scripts ask for exactly the same addresses as before. static/app.js answers each
from the page once, the first time it is asked, and goes to the API for anything else and
every time after, so a refresh after a change always reads fresh data. An address the server
predicted wrong (a filter in the page's URL, another day) simply goes to the API as before.

Dates: the pages ask for ranges that start on the device's local today. The device tells the
server its UTC offset in the `tzo` cookie (static/app.js); until it has, date-dependent
answers are left out and fetched as before.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from flask import current_app, request

import perf

IDENTITY_HEADERS = ("Tailscale-User-Login", "Tailscale-User-Name")


def device_today() -> date | None:
    """The device's local date, from the `tzo` cookie (JavaScript's getTimezoneOffset())."""
    raw = request.cookies.get("tzo", "")
    try:
        minutes = int(raw)
    except ValueError:
        return None
    if not -14 * 60 <= minutes <= 14 * 60:
        return None
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).date()


def add_months(d: date, n: int) -> date:
    """JavaScript's d.setMonth(d.getMonth() + n): the day carries over, Jan 31 + 1 is Mar 3 (or 2)."""
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1) + timedelta(days=d.day - 1)


def _range_years() -> int:
    try:
        return max(1, min(50, int(request.args.get("range", "1"))))
    except ValueError:
        return 1


def expand(paths) -> list[str]:
    """Fill in {today}, {in12m}, {to_range} and {year}; leave out what needs a date the device hasn't given."""
    today = device_today()
    out = []
    for p in paths:
        if "{" in p:
            if today is None:
                continue
            p = p.format(today=today.isoformat(), in12m=add_months(today, 12).isoformat(),
                         to_range=add_months(today, 12 * _range_years()).isoformat(), year=today.year)
        out.append(p)
    return out


def answers(paths) -> dict:
    """{api path: {"rev": X-Data-Rev, "body": parsed JSON}} for each path that answered 200 with JSON."""
    if not paths:
        return {}
    client = current_app.test_client()
    headers = {h: request.headers[h] for h in IDENTITY_HEADERS if h in request.headers}
    # The page request already passed the allowed-logins check; the identity goes along so
    # answers that name the person (none of the built-in ones today) would still be right.
    environ = {perf.INTERNAL: True, perf.FOR_PAGE: True}
    out = {}
    for path in expand(paths):
        try:
            r = client.get("/api" + path, headers=headers, environ_base=environ)
        except Exception:  # the page still loads; the script asks the API as before
            current_app.logger.exception("Building %s into the page failed", path)
            continue
        if r.status_code == 200 and r.mimetype == "application/json":
            out[path] = {"rev": r.headers.get("X-Data-Rev"), "body": r.get_json()}
    return out
