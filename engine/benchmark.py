"""Your investments against an index fund: the same money, on the same days, never sold.

Money in
    What you paid for shares, on the day you paid it, less what earlier sales and dividends
    had already put in your hand: selling one stock to buy another moves the same money, it
    doesn't add any. Shares moved in from elsewhere count at their market value that day.
Yours
    What the shares are worth, plus sale money and dividends not put back into shares, at
    face value. Leaving those out would make every sale look like a loss.
The index fund
    Each amount of money in buys the fund at that day's close. Its dividends buy more of it,
    and nothing is ever sold.

Shares are counted in today's units (after every split). The quote service restates old
prices after a split, but prices fetched before the split stay as they were, so each split
is checked against the stored prices to see which of the two they are.

Pure functions, money in cents.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from math import log

from engine.holdings import EPS, price_on

FUNDS = [
    {"symbol": "SPY", "label": "S&P 500 (SPY)", "since": "1993-01-29"},
    {"symbol": "VTI", "label": "Total US market (VTI)", "since": "2001-06-15"},
    {"symbol": "VT", "label": "Whole world (VT)", "since": "2008-06-26"},
]
START_SLACK_DAYS = 10  # fetched history may start a few days late: weekends, holidays
SAME_WITHIN = 0.01     # closer than this counts as about the same


def _shift(iso: str, days: int) -> str:
    return (date.fromisoformat(iso) + timedelta(days=days)).isoformat()


def income_events(changes, today: str) -> list[dict]:
    """Dividends and other cash a holding paid: imported, with a symbol and no shares."""
    return [{"account_id": c["account_id"], "date": c["date"], "symbol": c["symbol"].upper(), "amount": c["amount"]}
            for c in changes
            if c.get("account_id") and c.get("symbol") and not c.get("quantity") and len(c.get("date") or "") == 10
            and c["date"] <= today and c.get("change_type") == "imported" and (c.get("amount") or 0) > 0]


def _is_split(factor: float) -> bool:
    """2:1, 3:2, 1:10 and the like. Shares moved between brokers rarely land on such a ratio."""
    f = factor if factor >= 1 else 1 / factor
    if f > 100 or f < 1.2:
        return False
    return any(abs(f * m - round(f * m)) <= 0.01 * m for m in (1, 2, 3, 4))


def _steps(trades: list, series: dict):
    """One account's trades in one symbol -> (steps, splits, sold shares never seen bought?, unpriced?).

    step = {date, shares (signed, today's units), cash (signed; None: at that day's market price)}
    """
    steps, splits, unseen, unpriced, held = [], [], False, False, 0.0
    for t in trades:
        q, amt, d = t["quantity"], t["amount"], t["date"]
        if amt == 0 and held > EPS and held + q > EPS and _is_split((held + q) / held):
            f = (held + q) / held
            splits.append((d, f))
            for s in steps:
                s["shares"] *= f
            held += q
        elif q > 0:
            if amt >= 0 and price_on(series, t["symbol"], d)[0] is None:
                unpriced = True  # moved in, and nothing says what it was worth
                continue
            steps.append({"date": d, "shares": q, "cash": amt if amt < 0 else None})
            held += q
        else:
            take = min(held, -q)
            if -q - take > max(EPS, 1e-4 * -q):
                unseen = True
            if take > EPS:
                steps.append({"date": d, "shares": -take, "cash": amt * take / -q if amt else None})
                held -= take
    return steps, splits, unseen, unpriced


class _Prices:
    """Prices in today's share units."""

    def __init__(self, series: dict):
        self.series, self.unadjusted, self.traded = series, defaultdict(list), defaultdict(list)

    def add_split(self, symbol: str, day: str, factor: float):
        if any(abs((date.fromisoformat(day) - date.fromisoformat(d)).days) <= 10 for d, _, _ in self.unadjusted[symbol]):
            return  # the same split, seen in another account
        before, _ = price_on(self.series, symbol, _shift(day, -7))
        after, _ = price_on(self.series, symbol, _shift(day, 7))
        # A stored price that itself fell by the split's factor was never restated.
        raw = bool(before and after) and abs(log(before / after / factor)) < abs(log(before / after))
        self.unadjusted[symbol].append((day, factor, raw))

    def on(self, symbol: str, iso: str) -> tuple[float | None, bool]:
        """(cents per share, estimated from your own trades?)"""
        cents, when = price_on(self.series, symbol, iso)
        if cents is not None:
            for day, factor, raw in self.unadjusted[symbol]:
                if raw and when < day:
                    cents /= factor
            return cents, False
        past = [p for d, p in self.traded[symbol] if d <= iso]
        return (past[-1] if past else None), True


def growth(points: list) -> tuple[list, list]:
    """([dates], [value of one share bought at the start, dividends reinvested]) from [(date, close, dividend)]."""
    dates, values, units = [], [], 1.0
    for d, close, dividend in sorted(points):
        units *= 1 + (dividend or 0) / close
        dates.append(d)
        values.append(units * close)
    return dates, values


def _at(curve, iso: str):
    i = bisect_right(curve[0], iso)
    return curve[1][i - 1] if i else None


def yearly_return(flows: list, value: float, today: str) -> float | None:
    """The steady yearly rate that turns the flows into value. None under a year: it would mislead."""
    if not flows or value <= 0:
        return None
    ages = [((date.fromisoformat(today) - date.fromisoformat(d)).days / 365.25, m) for d, m in flows]
    if ages[0][0] < 1:
        return None
    low, high = -0.99, 10.0
    for _ in range(80):
        mid = (low + high) / 2
        low, high = (mid, high) if sum(m * (1 + mid) ** a for a, m in ages) < value else (low, mid)
    return round((low + high) / 2, 5)


def _month_ends(start: str, today: str) -> list[str]:
    y, m, out = int(start[:4]), int(start[5:7]), []
    while True:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        end = _shift(f"{y:04d}-{m:02d}-01", -1)
        if end >= today:
            return out + [today]
        out.append(end)


def compare(trades: dict, income: list, assets: list, series: dict, funds: dict, today: str) -> dict | None:
    """None when no purchase is on record.

    trades  {account_id: [trade]} from engine.holdings.account_trades
    assets  [{name, date, cost, value_on: iso -> cents}] securities tracked by value, not by trades
    funds   {symbol: [(date, close, dividend)]}
    """
    prices, steps, held_in, unseen, unpriced = _Prices(series), [], {}, set(), set()
    for account, rows in trades.items():
        by_symbol = defaultdict(list)
        for t in rows:
            by_symbol[t["symbol"]].append(t)
        for symbol, ts in by_symbol.items():
            mine, splits, missing, no_price = _steps(ts, series)
            for day, factor in splits:
                prices.add_split(symbol, day, factor)
            (unseen.add(symbol) if missing else None), (unpriced.add(symbol) if no_price else None)
            if mine:
                held_in[(account, symbol)] = mine[0]["date"]
            for s in mine:
                if s["cash"]:
                    prices.traded[symbol].append((s["date"], abs(s["cash"] / s["shares"])))
                steps.append({**s, "symbol": symbol})
    for past in prices.traded.values():
        past.sort()

    # What came back and what was paid, day by day (so a sale and a purchase the same day are one move).
    came, paid, moves = defaultdict(float), defaultdict(float), defaultdict(list)
    for s in steps:
        cash = s["cash"] if s["cash"] is not None else -s["shares"] * (prices.on(s["symbol"], s["date"])[0] or 0)
        (came if cash > 0 else paid)[s["date"]] += abs(cash)
        moves[s["date"]].append((s["symbol"], s["shares"]))
    for i in income:
        if held_in.get((i["account_id"], i["symbol"]), "9999") <= i["date"]:
            came[i["date"]] += i["amount"]

    flows, idle, idle_on = [], 0.0, []
    for day in sorted(set(came) | set(paid)):
        idle += came[day] - paid[day]
        if idle < 0:
            flows.append((day, -idle))
            idle = 0.0
        idle_on.append((day, idle))
    flows = sorted(flows + [(a["date"], a["cost"]) for a in assets])
    if not flows:
        return None
    start = flows[0][0]

    curves, out_funds = {}, []
    for f in FUNDS:
        curve = growth(funds.get(f["symbol"]) or [])
        row = {"symbol": f["symbol"], "label": f["label"], "available": False, "reason": None}
        if start < f["since"]:
            row["reason"] = f"This fund didn't exist yet when you first invested ({start})."
        elif not curve[0] or curve[0][0] > _shift(start, START_SLACK_DAYS):
            row["reason"] = "Its price history hasn't been fetched yet."
        else:
            first = curve[1][0]  # money put in during the slack days buys at the first price there is
            curves[f["symbol"]] = (curve, [(d, m / (_at(curve, d) or first)) for d, m in flows])
            row.update(available=True, as_of=curve[0][-1])
        out_funds.append(row)

    # Walk the months once, carrying shares, idle cash, money in and fund units forward.
    shares, estimated, points = defaultdict(float), set(), []
    move_days, m_i, i_i, f_i, money, cash = sorted(moves), 0, 0, 0, 0.0, 0.0
    units = dict.fromkeys(curves, 0.0)
    for iso in _month_ends(start, today):
        while m_i < len(move_days) and move_days[m_i] <= iso:
            for symbol, n in moves[move_days[m_i]]:
                shares[symbol] += n
            m_i += 1
        while i_i < len(idle_on) and idle_on[i_i][0] <= iso:
            cash = idle_on[i_i][1]
            i_i += 1
        while f_i < len(flows) and flows[f_i][0] <= iso:
            money += flows[f_i][1]
            for symbol, (_, bought) in curves.items():
                units[symbol] += bought[f_i][1]
            f_i += 1
        worth, estimated = 0.0, set()
        for symbol, n in shares.items():
            if n > EPS:
                price, guess = prices.on(symbol, iso)
                worth += n * (price or 0)
                if guess:
                    estimated.add(symbol)
        others = sum(a["value_on"](iso) or 0 for a in assets if a["date"] <= iso)
        points.append({"date": iso, "money_in": round(money), "yours": round(worth + cash + others),
                       "funds": {s: round(units[s] * (_at(c, iso) or c[1][0])) for s, (c, _) in curves.items()}})

    value = points[-1]["yours"]
    for row in out_funds:
        if row["available"]:
            v = points[-1]["funds"][row["symbol"]]
            gap = value - v
            row.update(value=v, gain=v - round(money), yearly=yearly_return(flows, v, today), difference=gap,
                       verdict="same" if abs(gap) <= SAME_WITHIN * max(v, 1) else "ahead" if gap > 0 else "behind")
    return {"start": start, "today": today, "money_in": round(money),
            "yours": {"value": value, "gain": value - round(money), "yearly": yearly_return(flows, value, today),
                      "shares": round(worth), "idle": round(cash), "assets": round(others)},
            "funds": out_funds, "series": points, "unseen": sorted(unseen), "unpriced": sorted(unpriced),
            "estimated": sorted(estimated)}
