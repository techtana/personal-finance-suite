"""Shares held in brokerage accounts, what they are worth, and what they gained.

A brokerage account has two parts:

    cash      the account's balance, exactly as engine/ledger.py works it out: recorded
              balances plus the transactions since. Buying shares is cash out, selling is
              cash in, dividends and deposits are cash in.
    holdings  the shares those trades bought and sold, valued at the latest price.

    account value = cash + holdings

A trade is an imported transaction with a `symbol` and a signed `quantity` (+ shares in,
- shares out). Its `amount` is the cash side, so a buy of $500 is amount -50000 with
quantity +10. An entry with a symbol and an amount but no quantity (a dividend) is
income from that holding. An entry with shares but no cash (amount 0) is a share-only
move: a split, or shares moved in or out from another broker.

Cost basis follows first in, first out (the IRS default for shares): a sale uses up the
oldest shares first, and each part is long-term when those shares were held over a year.
Splits keep the total cost and the purchase dates and spread them over more shares.
Shares that arrived with no cost (moved in from elsewhere, or sold before the history
starts) have an unknown basis, and their gain is left out rather than guessed.

Everything is worked out afresh from the transactions each time, like balances: import
an older statement and the lots, the basis and the gains all update.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date

EPS = 1e-6           # shares below this count as none (fractional-share rounding)
LONG_TERM_DAYS = 365  # held more than a year


def is_trade(change: dict) -> bool:
    return bool(change.get("symbol")) and change.get("quantity") not in (None, 0)


def account_trades(changes, today: str | None = None) -> dict:
    """{account_id: [trade]} oldest first; same day, shares in before shares out.

    trade = {id, date, symbol, quantity, amount, description}
    """
    out: dict = {}
    for c in changes:
        d = c.get("date") or ""
        if not c.get("account_id") or len(d) != 10 or not is_trade(c) or (today and d > today):
            continue
        if c.get("change_type") not in ("imported", "adjustment"):
            continue
        out.setdefault(c["account_id"], []).append({
            "id": c.get("id"), "date": d, "symbol": c["symbol"].upper(), "quantity": float(c["quantity"]),
            "amount": c.get("amount") or 0, "description": c.get("description") or ""})
    for t in out.values():
        t.sort(key=lambda x: (x["date"], 0 if x["quantity"] > 0 else 1))
    return out


def account_income(changes, today: str | None = None) -> dict:
    """{account_id: {symbol: cents}}: dividends and other cash a holding paid (symbol, no shares)."""
    out: dict = {}
    for c in changes:
        d = c.get("date") or ""
        if not c.get("account_id") or not c.get("symbol") or c.get("quantity") or len(d) != 10:
            continue
        if (today and d > today) or c.get("change_type") != "imported" or (c.get("amount") or 0) <= 0:
            continue
        acct = out.setdefault(c["account_id"], {})
        acct[c["symbol"].upper()] = acct.get(c["symbol"].upper(), 0) + c["amount"]
    return out


def _held_days(acquired: str, sold: str) -> int:
    return (date.fromisoformat(sold) - date.fromisoformat(acquired)).days


def replay(trades: list, until: str | None = None):
    """Walk one account's trades in order. Returns (lots, sales).

    lots   {symbol: [{date, qty, cost}]} the shares still held, oldest first;
           cost is cents for the whole lot, or None when unknown
    sales  [{id, date, symbol, quantity, proceeds, basis, gain, term, acquired, basis_known}]
           one entry per lot a sale used up, so a sale spanning a year boundary gives
           a short-term part and a long-term part. Shares sold beyond what the history
           shows held give a part with basis_known False and gain None.
    """
    lots: dict = {}
    sales: list = []
    for t in trades:
        if until and t["date"] > until:
            break
        sym, q, amt = t["symbol"], t["quantity"], t["amount"]
        held = lots.setdefault(sym, [])
        total = sum(l["qty"] for l in held)
        if q > 0:
            if amt == 0 and total > EPS:
                # A split: more shares, same cost and dates.
                f = (total + q) / total
                for l in held:
                    l["qty"] *= f
            else:
                # A buy costs the cash it took; shares moved in from elsewhere have no known cost.
                held.append({"date": t["date"], "qty": q, "cost": -amt if amt < 0 else None})
            continue
        out = -q
        if amt == 0:
            if total - out > EPS:
                # A reverse split (or a part moved out): fewer shares, the cost stays with what is left.
                f = (total - out) / total
                for l in held:
                    l["qty"] *= f
            else:
                held.clear()  # all of it moved out to another account
            continue
        proceeds_left, left = float(amt), out
        while left > EPS:
            if not held:
                sales.append({"id": t["id"], "date": t["date"], "symbol": sym, "quantity": left,
                              "proceeds": round(proceeds_left), "basis": None, "gain": None, "term": None,
                              "acquired": None, "basis_known": False})
                break
            lot = held[0]
            take = min(lot["qty"], left)
            share = take / out
            proceeds = amt * share
            basis = None if lot["cost"] is None else lot["cost"] * take / lot["qty"]
            term = "long" if _held_days(lot["date"], t["date"]) > LONG_TERM_DAYS else "short"
            sales.append({"id": t["id"], "date": t["date"], "symbol": sym, "quantity": take,
                          "proceeds": round(proceeds), "basis": None if basis is None else round(basis),
                          "gain": None if basis is None else round(proceeds - basis), "term": term,
                          "acquired": lot["date"], "basis_known": basis is not None})
            proceeds_left -= proceeds
            if lot["cost"] is not None:
                lot["cost"] -= basis
            lot["qty"] -= take
            left -= take
            if lot["qty"] <= EPS:
                held.pop(0)
    return {s: ls for s, ls in lots.items() if ls}, sales


# ── prices ─────────────────────────────────────────────────────────────────────

def price_series(points) -> dict:
    """{symbol: ([dates], [cents])} from [(symbol, date, cents)], for fast lookups."""
    tmp: dict = {}
    for sym, d, cents in points:
        tmp.setdefault(sym.upper(), []).append((d, cents))
    out = {}
    for sym, pts in tmp.items():
        pts.sort()
        out[sym] = ([d for d, _ in pts], [c for _, c in pts])
    return out


def price_on(series: dict, symbol: str, iso: str):
    """(cents, date) of the latest price on or before iso, or (None, None)."""
    s = series.get(symbol.upper())
    if not s:
        return None, None
    i = bisect_right(s[0], iso)
    return (s[1][i - 1], s[0][i - 1]) if i else (None, None)


def _trade_price(trades: list, symbol: str, iso: str):
    """The price paid or received in the newest trade on or before iso: a stand-in when no price is on file."""
    for t in reversed(trades):
        if t["symbol"] == symbol and t["date"] <= iso and t["amount"]:
            return round(abs(t["amount"]) / abs(t["quantity"])), t["date"]
    return None, None


def positions(trades: list, series: dict, iso: str, income: dict | None = None) -> list[dict]:
    """What one account held on a date, valued at the price on file for that date.

    [{symbol, shares, cost, cost_known, price, price_date, price_estimated, value,
      unrealized, realized, income}] largest value first. `cost` covers only the shares
    with a known basis; `unrealized` is None when none of the shares has one.
    price_estimated: no price on file, so the last trade's price is used instead.
    """
    lots, sales = replay(trades, iso)
    realized: dict = {}
    for s in sales:
        if s["gain"] is not None:
            realized[s["symbol"]] = realized.get(s["symbol"], 0) + s["gain"]
    out = []
    for sym, held in lots.items():
        shares = sum(l["qty"] for l in held)
        if shares <= EPS:
            continue
        price, when = price_on(series, sym, iso)
        estimated = price is None
        if estimated:
            price, when = _trade_price(trades, sym, iso)
        known = [l for l in held if l["cost"] is not None]
        cost = round(sum(l["cost"] for l in known))
        known_qty = sum(l["qty"] for l in known)
        value = round(shares * price) if price is not None else None
        unrealized = None
        if value is not None and known_qty > EPS:
            unrealized = round(known_qty * price) - cost
        out.append({"symbol": sym, "shares": round(shares, 6), "cost": cost, "cost_known": len(known) == len(held),
                    "price": price, "price_date": when, "price_estimated": estimated, "value": value,
                    "unrealized": unrealized, "realized": realized.pop(sym, 0),
                    "income": (income or {}).get(sym, 0), "first_date": held[0]["date"]})
    # Symbols sold out completely still show what they made.
    for sym, gain in realized.items():
        out.append({"symbol": sym, "shares": 0, "cost": 0, "cost_known": True, "price": None, "price_date": None,
                    "price_estimated": False, "value": 0, "unrealized": None, "realized": gain,
                    "income": (income or {}).get(sym, 0), "first_date": None})
    out.sort(key=lambda p: -(p["value"] or 0))
    return out


def value_on(trades: list, series: dict, iso: str) -> int:
    """Market value of one account's shares on a date (0 when it held none)."""
    if not trades or trades[0]["date"] > iso:
        return 0
    return sum(p["value"] or 0 for p in positions(trades, series, iso))


def realized_in(trades: list, start: str, end: str) -> list[dict]:
    """The sale parts dated within [start, end], for the tax estimate."""
    _, sales = replay(trades, end)
    return [s for s in sales if start <= s["date"] <= end]
