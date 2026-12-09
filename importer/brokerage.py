"""Brokerage exports: the trades, dividends and transfers in a broker's activity file.

A bank export has a date, a description and an amount. A broker's activity export
(Robinhood, Fidelity, Schwab, Vanguard, E*Trade and the like) also has the security,
the number of shares, the price and an action or transaction code. With those columns
each row becomes the cash side (the amount, which moves the account's cash balance as
before) plus, for a trade, the shares it moved, so the account's holdings can be
valued at market prices (see engine/holdings.py).

The action also settles what a row is better than its description can:

    Buy / Sell              shares in or out; category "investment" (cash swapped for shares)
    dividend, interest,     income from a holding, with a tax treatment, so it counts on Taxes
    stock lending
    ACH, wire, journal      money moved from or to your own bank: a transfer, not income
    fees, foreign tax       spending
    split, shares moved     shares with no cash
    options                 cash only: a contract's value can't be read from a share price
"""

from __future__ import annotations

import re

SYMBOL_HEADERS = ["instrument", "symbol", "ticker", "security symbol", "symbol/cusip"]
QUANTITY_HEADERS = ["quantity", "qty", "shares", "units", "share quantity", "number of shares"]
PRICE_HEADERS = ["price", "share price", "unit price", "execution price", "price per share"]
ACTION_HEADERS = ["trans code", "transaction code", "action", "transaction type", "transactiontype",
                  "activity type", "activity", "type"]

# (kind, pattern on the action cell). First match wins, so the specific codes come first.
_ACTIONS = [
    ("option", r"^(?:bto|sto|btc|stc|oexp|oasgn|oexcs|option)\b|\b(?:call|put)\b.*\b(?:open|close)"),
    ("buy", r"^(?:buy|bought|you bought|purchase|reinvest(?:ment)?|dividend reinvest(?:ment)?|drip)\b|^buy\b"),
    ("sell", r"^(?:sell|sold|you sold|sale)\b"),
    ("dividend_q", r"qualified div"),
    ("dividend", r"^(?:cdiv|mdiv|div|dividend|cash div|ordinary div|non-qualified div)"),
    ("interest", r"^(?:int|slip|interest|bank interest|credit interest|stock lending|lending)\b"),
    ("fee", r"^(?:gold|afee|dfee|fee|mint|margin interest|adr fee|service fee)\b"),
    ("tax", r"^(?:dtax|foreign tax|nra tax|tax withheld)"),
    ("transfer", r"^(?:ach|achs|achw|wire|journal|jnl|moneylink|transfer|xent|rtp|electronic funds|funds received|"
                 r"cash in|cash out|deposit|withdrawal|contribution)"),
    ("shares_out", r"^(?:acato|delivered|shares out|security transfer out|transfer of security out)"),
    ("shares_in", r"^(?:spl|spr|rec|acati|sxch|conv|stock split|split|shares in|received|security transfer in|"
                  r"transfer of security in|spin ?off|merger|mrgs)"),
]
_COMPILED = [(k, re.compile(rx, re.I)) for k, rx in _ACTIONS]

# kind -> (category, tax treatment)
_CATEGORY = {
    "buy": ("investment", None), "sell": ("investment", None),
    "dividend": ("interest", "dividend_ordinary"), "dividend_q": ("interest", "dividend_qualified"),
    "interest": ("interest", "interest"), "fee": ("fees", None), "tax": ("taxes", None),
    "transfer": ("transfer", None),
}

_CUSIP = re.compile(r"\b(?:CUSIP:?\s*)?([0-9]{3}[0-9A-Z]{5}[0-9])\b")
_OPTION_DESC = re.compile(r"\b(?:call|put)\b\s*\$?\d", re.I)


def _rank(header: str, vocab: list[str]):
    h = re.sub(r"\(.*?\)", "", header.lower())
    h = re.sub(r"[^a-z/ ]+", " ", h)
    h = re.sub(r"\s+", " ", h).strip()
    if h in vocab:
        return vocab.index(h)
    return None


def detect(headers: list[str], taken=()) -> dict | None:
    """{symbol_col, quantity_col, price_col, action_col} when the table looks like a broker's export."""
    def find(vocab):
        ranked = [(r, i) for i, h in enumerate(headers) if i not in taken and (r := _rank(h, vocab)) is not None]
        return min(ranked)[1] if ranked else None

    cols = {"symbol_col": find(SYMBOL_HEADERS), "quantity_col": find(QUANTITY_HEADERS),
            "price_col": find(PRICE_HEADERS), "action_col": find(ACTION_HEADERS)}
    if cols["symbol_col"] is None or cols["quantity_col"] is None:
        return None
    return cols


def parse_quantity(value) -> float | None:
    s = str(value or "").strip().replace(",", "").replace("−", "-")
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").rstrip("Ss").strip()  # Robinhood marks some quantities "12S"
    try:
        q = float(s)
    except ValueError:
        return None
    return -abs(q) if neg else q


def action_kind(action: str, amount: int | None, quantity: float | None) -> str | None:
    a = (action or "").strip()
    for kind, rx in _COMPILED:
        if a and rx.search(a):
            return kind
    if quantity:
        if amount is None or amount == 0:
            return "shares_out" if quantity < 0 else "shares_in"
        return "buy" if amount < 0 else "sell"
    return None


def read_row(cells: list[str], cols: dict, amount: int | None, description: str) -> dict | None:
    """What one row of a broker export is: {kind, symbol, quantity, price, category, tax_treatment, action}.

    quantity is signed (+ in, - out) and set only for rows that move shares.
    None when the row carries nothing beyond its cash amount.
    """
    def cell(key):
        i = cols.get(key)
        return cells[i].strip() if i is not None and i < len(cells) else ""

    symbol = cell("symbol_col").upper()
    if not symbol:
        m = _CUSIP.search(description or "")
        symbol = m.group(1) if m and re.search(r"(?i)cusip", description or "") else ""
    symbol = re.sub(r"[^A-Z0-9.\-]", "", symbol)[:20]
    qty = parse_quantity(cell("quantity_col"))
    action = cell("action_col")
    kind = action_kind(action, amount, qty)
    if kind is None:
        return None
    if kind != "option" and _OPTION_DESC.search(description or "") and qty:
        kind = "option"
    category, treatment = _CATEGORY.get(kind, (None, None))
    out = {"kind": kind, "action": action[:40] or None, "symbol": symbol or None, "quantity": None,
           "price": None, "category": category, "tax_treatment": treatment}
    if kind in ("buy", "sell", "shares_in", "shares_out") and qty and symbol:
        q = abs(qty)
        if kind == "sell" or kind == "shares_out":
            q = -q
        elif kind == "shares_in" and qty < 0:
            q = qty  # a split or merger row can take shares away
        out["quantity"] = q
        price_cell = cell("price_col")
        if price_cell:
            from importer.parsing import parse_amount
            p = parse_amount(price_cell)
            out["price"] = abs(p) if p is not None else None
    elif kind in ("buy", "sell") and not symbol:
        out["kind"] = "unknown_security"
    return out


# ── Earlier imports ────────────────────────────────────────────────────────────

_MAPPED = ("date_col", "description_col", "amount_col", "debit_col", "credit_col", "balance_col")


def backfill() -> int:
    """Read the shares, symbols and actions of broker exports imported before this reader existed.

    Each committed import keeps its rows' original cells, so the trades can be read again
    without the file: the entries it made get their symbol and shares, and a category the
    broker's action settles (an ACH deposit is a transfer, not income) unless you picked
    the category yourself. Each import is done once and marked in its stored layout.
    Returns how many entries changed.
    """
    from importer.taxonomy import STARTER_CATEGORIES
    from models import Category, ChangeEvent, ImportBatch, db

    changed = 0
    starter = {s: (label, typ, color) for s, label, typ, color in STARTER_CATEGORIES}
    have = {c.slug for c in Category.query.all()}
    for batch in ImportBatch.query.filter_by(status="committed").all():
        mp = dict(batch.mapping or {})
        headers = mp.get("headers") or []
        if mp.get("broker_read") or not headers or not mp.get("has_header"):
            continue
        cols = mp.get("broker") or detect(headers, {mp[k] for k in _MAPPED if isinstance(mp.get(k), int)})
        mp["broker_read"] = True
        if cols:
            mp["broker"] = cols
            for row in batch.rows:
                if row.target != "change_event" or not row.created_id:
                    continue
                ce = db.session.get(ChangeEvent, row.created_id)
                raw = dict(row.raw or {})
                if ce is None or ce.symbol or not raw.get("cells"):
                    continue
                trade = read_row(raw["cells"], cols, ce.amount, ce.description)
                if not trade:
                    continue
                raw["trade"] = trade
                row.raw = raw
                ce.symbol, ce.quantity = trade["symbol"], trade["quantity"]
                cat = trade["category"]
                if cat and row.category_source != "user" and ce.category != cat:
                    ce.category = cat
                    if cat not in have and cat in starter:
                        label, typ, color = starter[cat]
                        db.session.add(Category(slug=cat, label=label, type=typ, color=color))
                        have.add(cat)
                if trade["tax_treatment"] and not ce.tax_treatment and ce.category != "transfer":
                    ce.tax_treatment = trade["tax_treatment"]
                changed += 1
        batch.mapping = mp
    db.session.commit()
    return changed
