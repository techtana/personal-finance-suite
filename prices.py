"""Daily share prices for what your brokerage accounts hold.

Once a day the app asks a free quote service for the closing prices of the symbols
your imported trades hold or held, from the first trade on, and stores them as price
points (source "fetched"). Holdings are valued with them, today and in the net-worth
history. Only ticker symbols leave the server: no amounts, accounts or names.

A price fetched on its own day may be from before the market closed, so it is fetched again
until a later day has confirmed it.

A price typed in by hand on the Balances page (Share prices tab) is never replaced.
Turn fetching off with PRICE_SOURCE=off; prices can still be typed in.

The index funds your investments are compared with (engine/benchmark.py) are fetched the same
way, with their dividends, from the day you first invested.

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

from sqlalchemy import delete, insert, update

from engine.benchmark import FUNDS
from engine.security import LIQUID_ASSET_KINDS
from models import Asset, ChangeEvent, IndexPrice, PricePoint, db, get_iso_date

log = logging.getLogger(__name__)

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{query}"
USER_AGENT = "personal-finance-suite/1.0"
TIMEOUT = 20
CHECK_INTERVAL_SECONDS = 6 * 3600   # look every 6 hours; fetch at most once per day
SPLIT_JUMP = 1.35                   # a "correction" this big is a split (3:2 is 1.5), not a late close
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


def _chart(symbol: str, start: str, end: str, **extra) -> tuple[list, dict]:
    """([(date, close)], {date: dividend}) from start to end, from Yahoo Finance's chart endpoint."""
    p1 = int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp())
    p2 = int((datetime.fromisoformat(end) + timedelta(days=1)).replace(tzinfo=timezone.utc).timestamp())
    url = YAHOO_URL.format(symbol=urllib.parse.quote(symbol.replace(".", "-"), safe="-"),
                           query=urllib.parse.urlencode({"period1": p1, "period2": p2, "interval": "1d", **extra}))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise PriceError("no prices found for this symbol")
        if e.code == 400 and b"Data doesn't exist for startDate" in e.read():
            return [], {}  # the symbol is fine, but it has no prices in these days (not listed yet)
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

    def day(ts):
        return datetime.fromtimestamp(ts + offset, tz=timezone.utc).date().isoformat()

    out = {day(ts): close for ts, close in zip(stamps, closes) if close is not None and close > 0}
    paid = {day(v["date"]): v["amount"] for v in ((result.get("events") or {}).get("dividends") or {}).values()
            if v.get("date") and v.get("amount")}
    return sorted((d, c) for d, c in out.items() if start <= d <= end), paid


def fetch_closes(symbol: str, start: str, end: str) -> list[tuple[str, int]]:
    """[(date, cents)] daily closes from start to end."""
    return [(d, round(close * 100)) for d, close in _chart(symbol, start, end)[0]]


def fetch_fund(symbol: str, start: str, end: str) -> list[tuple[str, float, float]]:
    """[(date, close, dividend)] in dollars, daily from start to end."""
    closes, paid = _chart(symbol, start, end, events="div")
    return [(d, close, paid.get(d, 0.0)) for d, close in closes]


def update_prices(today: str | None = None, fetch=None) -> dict:
    """Fetch the closes each held symbol is missing, up to today, and correct the ones saved before
    their market closed. Never touches a typed-in price.

    Returns {updated, symbols, errors: {symbol: message}, skipped: [symbol]}.
    fetch(symbol, start, end) can stand in for the quote service (tests).
    """
    fetch = fetch or fetch_closes
    today = today or date.today().isoformat()
    now = get_iso_date()  # UTC, like created_at: US markets have closed when the UTC day ends
    report = {"updated": 0, "symbols": [], "errors": {}, "skipped": []}
    with _lock:
        for sym, first in sorted(symbols_held().items()):
            if not _quotable(sym):
                report["skipped"].append(sym)
                continue
            existing = {p.date: p for p in PricePoint.query.filter_by(ticker=sym).all()}
            fetched = [d for d, p in existing.items() if p.source == "fetched"]
            unsure = {d: existing[d] for d in fetched if existing[d].created_at <= d < now}
            begin = (date.fromisoformat(first) - timedelta(days=HISTORY_PAD_DAYS)).isoformat()
            ranges = [(begin, today)]
            if fetched:
                # Only what is missing: before the earliest fetched day (an older statement was
                # imported since) and after the newest, or from the first unconfirmed close.
                newest = (date.fromisoformat(max(fetched)) + timedelta(days=1)).isoformat()
                ranges = [(begin, (date.fromisoformat(min(fetched)) - timedelta(days=1)).isoformat()),
                          (min([newest, *unsure]), today)]
            ranges = [(a, b) for a, b in ranges if a <= b]
            if not ranges:
                continue
            closes = []
            for a, b in ranges:  # one range failing doesn't hold back the other's prices
                try:
                    closes += fetch(sym, a, b)
                except PriceError as e:
                    report["errors"][sym] = str(e)
            confirmed = []
            for d, cents in closes:
                if d in unsure:
                    point = unsure[d]
                    confirmed.append(point.id)
                    # After a split the service restates old prices. Shares are counted as they were
                    # that day, so the price stays as it was too. The price moved between the fetch and
                    # the close as well, so the jump is never exactly the split's ratio. Below 10 cents
                    # rounding alone can jump that much, but reverse splits happen there too: keep it.
                    low, high = sorted((cents, point.price))
                    if low != high and not (low and high / low >= SPLIT_JUMP):
                        point.price = cents
                        report["updated"] += 1
                elif d not in existing:
                    db.session.add(PricePoint(ticker=sym, date=d, price=cents, source="fetched"))
                    report["updated"] += 1
            if confirmed:  # not through the session: confirming isn't a change for the audit log
                db.session.execute(update(PricePoint.__table__).where(PricePoint.__table__.c.id.in_(confirmed))
                                   .values(created_at=now))
            if sym not in report["errors"]:
                report["symbols"].append(sym)
        db.session.commit()
    _status.update({"last_run": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "errors": report["errors"], "updated": report["updated"]})
    if not report["errors"]:
        _status["last_ok_day"] = today
    return report


def first_invested() -> str | None:
    """The day of the first trade, or of the first listed security tracked by value."""
    dates = list(symbols_held().values())
    dates += [a.acquired_date for a in Asset.query.filter(Asset.category.in_(LIQUID_ASSET_KINDS)).all()
              if a.acquired_date and a.cost_basis]
    return min(dates, default=None)


def update_index_funds(today: str | None = None, fetch=None) -> dict:
    """Bring each index fund's history up to date, from the first investment on.

    Returns {updated, errors: {symbol: message}}. The last week is fetched again each time: a price
    fetched during the day wasn't the close yet, and an old close that changed means the fund
    split and its whole history was restated.
    """
    fetch = fetch or fetch_fund
    today = today or date.today().isoformat()
    report = {"updated": 0, "errors": {}}
    first = first_invested()
    if not first:
        return report
    with _lock:
        for fund in FUNDS:
            sym = fund["symbol"]
            begin = (date.fromisoformat(first) - timedelta(days=HISTORY_PAD_DAYS)).isoformat()
            if first < fund["since"]:
                continue  # can't be compared: it didn't exist when the money went in
            stored = dict(db.session.query(IndexPrice.date, IndexPrice.close).filter_by(symbol=sym).all())
            try:
                rows = []
                since = begin
                # Starts a few days late at most (weekends, the fund's first days): history is complete.
                late = (date.fromisoformat(max(begin, fund["since"])) + timedelta(days=HISTORY_PAD_DAYS)).isoformat()
                if stored and min(stored) <= late:
                    since = (date.fromisoformat(max(stored)) - timedelta(days=7)).isoformat()
                    rows = fetch(sym, since, today)
                    settled = [(c, stored[d]) for d, c, _ in rows if d in stored and d != max(stored)]
                    if any(abs(new / old - 1) > 0.01 for new, old in settled):
                        since, rows = begin, []
                rows = rows or fetch(sym, since, today)
            except PriceError as e:
                report["errors"][sym] = str(e)
                continue
            if not rows:
                continue
            db.session.execute(delete(IndexPrice).where(IndexPrice.symbol == sym, IndexPrice.date >= since))
            db.session.execute(insert(IndexPrice),
                               [{"symbol": sym, "date": d, "close": c, "dividend": v} for d, c, v in rows])
            report["updated"] += sum(1 for d, _, _ in rows if d not in stored)
        db.session.commit()
    return report


def update_all() -> dict:
    """Held symbols and index funds. The report is update_prices' own, plus {index_updated}."""
    report = update_prices()
    funds = update_index_funds()
    report["index_updated"] = funds["updated"]
    if funds["errors"]:
        report["errors"] = {**funds["errors"], **report["errors"]}
        _status.update({"errors": report["errors"], "last_ok_day": None})  # try again at the next check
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
                    r = update_all()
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
    r = update_all()
    click.echo(f"{r['updated']} price(s) saved for {', '.join(r['symbols']) or 'no symbols'}")
    for sym in r["skipped"]:
        click.echo(f"skipped {sym}: not a ticker symbol (a CUSIP can't be looked up)")
    for sym, err in r["errors"].items():
        click.echo(f"{sym}: {err}", err=True)
