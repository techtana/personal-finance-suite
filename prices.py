"""Daily share prices for what your brokerage accounts hold.

Once a day the app asks a free quote service for the closing prices of the symbols
your imported trades hold or held, from the first trade on, and stores them as price
points (source "fetched"). Holdings are valued with them, today and in the net-worth
history. Only ticker symbols leave the server: no amounts, accounts or names.

A price typed in by hand on the Balances page (Share prices tab) is never replaced.
Turn fetching off with PRICE_SOURCE=off; prices can still be typed in.

    flask prices update     fetch now
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from models import ChangeEvent, PricePoint, db

log = logging.getLogger(__name__)

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{query}"
USER_AGENT = "personal-finance-suite/1.0"
TIMEOUT = 20
CHECK_INTERVAL_SECONDS = 6 * 3600   # look every 6 hours; fetch at most once per day
HISTORY_PAD_DAYS = 7                # a little before the first trade, for weekends and holidays

_status: dict = {"last_run": None, "last_ok_day": None, "errors": {}, "updated": 0}
_lock = threading.Lock()
_CUSIP = re.compile(r"^[0-9]{3}[0-9A-Z]{5}[0-9]$")


class PriceError(Exception):
    pass


def source() -> str:
    return (os.environ.get("PRICE_SOURCE") or "yahoo").strip().lower()


def enabled() -> bool:
    return source() != "off"


def status() -> dict:
    return {"source": source(), "enabled": enabled(), **_status}


def _quotable(symbol: str) -> bool:
    """Ticker symbols only: a CUSIP (what some exports give instead) can't be looked up."""
    return bool(symbol) and not _CUSIP.match(symbol) and len(symbol) <= 12


def symbols_held() -> dict:
    """{symbol: first trade date} for every symbol a brokerage trade moved."""
    out: dict = {}
    q = (db.session.query(ChangeEvent.symbol, db.func.min(ChangeEvent.date))
         .filter(ChangeEvent.symbol.isnot(None), ChangeEvent.quantity.isnot(None))
         .group_by(ChangeEvent.symbol))
    for sym, first in q:
        if sym and first:
            out[sym.upper()] = first
    return out


def fetch_closes(symbol: str, start: str, end: str) -> list[tuple[str, int]]:
    """[(date, cents)] daily closes from start to end, from Yahoo Finance's chart endpoint."""
    p1 = int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp())
    p2 = int((datetime.fromisoformat(end) + timedelta(days=1)).replace(tzinfo=timezone.utc).timestamp())
    url = YAHOO_URL.format(symbol=urllib.parse.quote(symbol.replace(".", "-"), safe="-"),
                           query=urllib.parse.urlencode({"period1": p1, "period2": p2, "interval": "1d"}))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise PriceError("no prices found for this symbol")
        raise PriceError(f"quote service answered {e.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise PriceError(f"couldn't reach the quote service ({getattr(e, 'reason', e)})")
    except ValueError:
        raise PriceError("the quote service sent something that isn't JSON")
    chart = body.get("chart") or {}
    result = (chart.get("result") or [None])[0]
    if not result:
        raise PriceError(((chart.get("error") or {}).get("description")) or "no prices found for this symbol")
    offset = (result.get("meta") or {}).get("gmtoffset") or 0
    stamps = result.get("timestamp") or []
    closes = (((result.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
    out = {}
    for ts, close in zip(stamps, closes):
        if close is None or close <= 0:
            continue
        d = datetime.fromtimestamp(ts + offset, tz=timezone.utc).date().isoformat()
        if start <= d <= end:
            out[d] = round(close * 100)
    return sorted(out.items())


def update_prices(today: str | None = None, fetch=None) -> dict:
    """Fetch the closes each held symbol is missing, up to today. Never touches a typed-in price.

    Returns {updated, symbols, errors: {symbol: message}, skipped: [symbol]}.
    fetch(symbol, start, end) can stand in for the quote service (tests).
    """
    fetch = fetch or fetch_closes
    today = today or date.today().isoformat()
    report = {"updated": 0, "symbols": [], "errors": {}, "skipped": []}
    with _lock:
        for sym, first in sorted(symbols_held().items()):
            if not _quotable(sym):
                report["skipped"].append(sym)
                continue
            existing = {p.date: p for p in PricePoint.query.filter_by(ticker=sym).all()}
            fetched = [d for d, p in existing.items() if p.source == "fetched"]
            begin = (date.fromisoformat(first) - timedelta(days=HISTORY_PAD_DAYS)).isoformat()
            ranges = [(begin, today)]
            if fetched:
                # Only what is missing: before the earliest fetched day (an older statement was
                # imported since) and after the newest.
                ranges = [(begin, (date.fromisoformat(min(fetched)) - timedelta(days=1)).isoformat()),
                          ((date.fromisoformat(max(fetched)) + timedelta(days=1)).isoformat(), today)]
            ranges = [(a, b) for a, b in ranges if a <= b]
            if not ranges:
                continue
            try:
                closes = [c for a, b in ranges for c in fetch(sym, a, b)]
            except PriceError as e:
                report["errors"][sym] = str(e)
                continue
            for d, cents in closes:
                if d not in existing:
                    db.session.add(PricePoint(ticker=sym, date=d, price=cents, source="fetched"))
                    report["updated"] += 1
            report["symbols"].append(sym)
        db.session.commit()
    _status.update({"last_run": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "errors": report["errors"], "updated": report["updated"]})
    if not report["errors"]:
        _status["last_ok_day"] = today
    return report


def start_scheduler(app):
    """Fetch prices shortly after start, then once a day, in a background thread."""
    if app.config.get("TESTING") or not enabled():
        return
    if app.debug and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        return
    stop = threading.Event()

    def loop():
        wait = 30
        while not stop.wait(wait):
            wait = CHECK_INTERVAL_SECONDS
            if _status["last_ok_day"] == date.today().isoformat():
                continue
            with app.app_context():
                try:
                    r = update_prices()
                    if r["updated"]:
                        log.info("Fetched %d share prices", r["updated"])
                    for sym, err in r["errors"].items():
                        log.warning("Price fetch for %s failed: %s", sym, err)
                except Exception as e:  # keep the thread alive; try again next time
                    _status["errors"] = {"*": str(e)}
                    log.warning("Price fetch failed: %s", e)
                finally:
                    db.session.remove()

    threading.Thread(target=loop, name="price-fetch", daemon=True).start()


# ── Command line ──────────────────────────────────────────────────────────────

import click  # noqa: E402
from flask.cli import AppGroup  # noqa: E402

prices_cli = AppGroup("prices", help="Share prices for the holdings in brokerage accounts.")


@prices_cli.command("update")
def update_cmd():
    """Fetch the daily closes the held symbols are missing."""
    if not enabled():
        raise click.ClickException("Price fetching is off (PRICE_SOURCE=off).")
    r = update_prices()
    click.echo(f"{r['updated']} price(s) saved for {', '.join(r['symbols']) or 'no symbols'}")
    for sym in r["skipped"]:
        click.echo(f"skipped {sym}: not a ticker symbol (a CUSIP can't be looked up)")
    for sym, err in r["errors"].items():
        click.echo(f"{sym}: {err}", err=True)
