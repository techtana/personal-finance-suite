"""Stock-plan account statements: the quarterly statement of the account an employer's stock plan
keeps for you (Morgan Stanley at Work, and others laid out the same way).

Unlike a grant notice (importer/equity.py), this is a statement of an account: a period, a summary
of shares and cash at the start and end, and an activity table:

    Transaction Date  Activity Type     Quantity   Price      Gross Amount  Taxes and Fees  Net Amount
    4/16/24           Dividend Credit                         $29.67                        $29.67
    5/1/24            Release           12.000     $112.9600

Each activity row becomes an entry on the account the same way a broker export's rows do
(importer/brokerage.py): the cash side is the amount, and shares in or out are a trade on the
account's holdings (engine/holdings.py). RSU releases and ESPP purchases bring shares in with no
cash from this account. The summary gives the cash balance at both ends (balance checks) and the
shares held when the period opened, offered as a starting position for the first statement you
import.

The ticker is never on these statements. It is taken from an RSU grant in the Plan for the same
company, or typed in during review.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from importer.core import Ctx, ImportFailure, Proposal
from importer.parsing import clean_description, find_dates, merchant_key, parse_amount, parse_date

# Activity type -> kind; first match wins. Kinds and their categories follow importer/brokerage.py.
_ACTIVITY = [
    ("buy", r"dividend reinvest|reinvest"),
    ("dividend", r"dividend"),
    ("interest", r"interest"),
    ("shares_out", r"withh(?:o|e)ld|shares? (?:sold )?(?:for|to cover) tax|transfer(?:red)? out|shares? out|deliver"),
    ("sell", r"\bsale\b|\bsell\b|\bsold\b"),
    ("shares_in", r"release|vest|lapse|purchase|deposit of shares|shares? (?:in|deposited|received)|transfer(?:red)? in|"
                  r"split|award"),
    ("fee", r"\bfee|commission"),
    ("tax", r"\btax"),
    ("transfer", r"withdraw|disburse|wire|check|\bach\b|transfer|cash out|payment to"),
]
_COMPILED = [(k, re.compile(rx, re.I)) for k, rx in _ACTIVITY]
_CATEGORY = {
    "buy": ("investment", None), "sell": ("investment", None), "dividend": ("interest", "dividend_ordinary"),
    "interest": ("interest", "interest"), "fee": ("fees", None), "tax": ("taxes", None),
    "transfer": ("transfer", None),
}
_CASH_IN = {"dividend", "interest", "sell"}
_SHARES = {"buy", "sell", "shares_in", "shares_out"}

_DASHES = re.compile("[–—‒\x96\x97]")
_ROW_DATE = r"\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\.? \d{1,2},? \d{4}"
_ROW = re.compile(rf"^\s*({_ROW_DATE})\s+(.+?)\s*$")
_NUM = re.compile(r"\(?-?\$?\d[\d,]*\.\d+\)?")
_PERIOD = re.compile(r"(?i)for the period\s+(.+?)\s+-\s+([A-Za-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2}/\d{1,2}/\d{2,4})")
_AS_OF = re.compile(r"(?i)\(as of\s+([0-9/]+)\)")
_HOLDINGS = re.compile(r"(?i)\b(?:total account value|holdings summary|share purchase and holdings|shares? held)\b")
_PLAN = re.compile(r"(?i)\bstock plan|\bplan (?:details|number)|\bissuer\b|\bat work\b|\bparticipant\b")
_HEADER = re.compile(r"(?i)\bactivity type|\btransaction type|\bactivity\b.*\bquantity\b")
_COMPANY = re.compile(r"(?im)^\s*(?:company name|issuer description|issuer|company)\s*:\s*(.+?)(?:\s{3,}|$)")


def _flat(text: str) -> str:
    return _DASHES.sub("-", text or "")


def _num(tok: str) -> float | None:
    s = tok.replace("$", "").replace(",", "")
    neg = s.startswith("(") or s.startswith("-")
    try:
        v = float(s.strip("()-"))
    except ValueError:
        return None
    return -v if neg else v


def _kind(activity: str) -> str | None:
    for kind, rx in _COMPILED:
        if rx.search(activity):
            return kind
    return None


def is_plan_statement(text: str) -> bool:
    """A stock-plan account statement: a period, a holdings summary and an activity table."""
    t = _flat(text)
    return bool(_PERIOD.search(t) or _AS_OF.search(t)) and bool(_HOLDINGS.search(t)) and bool(_PLAN.search(t)) \
        and bool(_HEADER.search(t))


def period(text: str) -> tuple[str | None, str | None]:
    t = _flat(text)
    if m := _PERIOD.search(t):
        end = parse_date(m.group(2))
        if end:
            start = parse_date(m.group(1)) or parse_date(f"{m.group(1).strip().rstrip(',')}, {end[:4]}")
            if start and start <= end:
                return start, end
            return None, end
    dates = [parse_date(d) for d in _AS_OF.findall(t)]
    dates = [d for d in dates if d]
    if len(dates) >= 2 and dates[0] <= dates[1]:
        return dates[0], dates[1]
    return None, None


def _summary(text: str, label: str) -> tuple[float | None, float | None]:
    """Opening and closing values on a summary line such as 'Number of Shares  919.816  943.816'."""
    m = re.search(rf"(?im)^\s*{label}\b[^\n\d$(-]*({_NUM.pattern})\s+({_NUM.pattern})\s*$", text)
    return (_num(m.group(1)), _num(m.group(2))) if m else (None, None)


def company(text: str) -> str | None:
    m = _COMPANY.search(text)
    return re.sub(r"\s+", " ", m.group(1)).strip().rstrip(",") if m else None


def _norm_company(name: str | None) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    s = re.sub(r"\b(?:inc|incorporated|corp|corporation|co|company|ltd|llc|plc|the)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def known_ticker(name: str | None, rsu_rules) -> str:
    """The ticker of an RSU grant in the Plan from the same company, if there is exactly one."""
    want = _norm_company(name)
    if not want:
        return ""
    tickers = {(r.config or {}).get("ticker", "").upper() for r in rsu_rules
               if _norm_company((r.config or {}).get("company")) == want and (r.config or {}).get("ticker")}
    return tickers.pop() if len(tickers) == 1 else ""


def _columns(header: str) -> dict[str, int]:
    """Right edge of each numeric column in a layout-preserving header line; {} for single-spaced text."""
    cols = {}
    if len(re.findall(r"\S {3,}\S", header)) < 3:
        return cols
    low = header.lower()
    for key, rx in (("quantity", r"quantity|shares"), ("price", r"price"), ("fees", r"fees"),
                    ("net", r"net amount")):
        if m := re.search(rx, low):
            cols[key] = m.end()
    for m in re.finditer(r"amount", low):
        if not low[:m.start()].rstrip().endswith("net"):
            cols["gross"] = m.end()
            break
    return cols


def _cells(rest: str, offset: int, cols: dict[str, int]) -> tuple[str, dict[str, float]]:
    """Split what follows the date into the activity text and its numbers, by column or by format."""
    nums = list(_NUM.finditer(rest))
    activity = rest[:nums[0].start()] if nums else rest
    vals: dict[str, float] = {}
    if cols and len(cols) >= 3:
        for m in nums:
            end = offset + m.end()
            key = min(cols, key=lambda k: abs(cols[k] - end))
            vals.setdefault(key, _num(m.group(0)))
        return activity, vals
    money = []
    for m in nums:
        tok = m.group(0)
        decimals = len(tok.rstrip(")").split(".")[-1])
        if decimals == 3 and "$" not in tok and "quantity" not in vals:
            vals["quantity"] = _num(tok)
        elif decimals >= 4 and "price" not in vals:
            vals["price"] = _num(tok)
        else:
            money.append(_num(tok))
    if money:
        vals["net"] = money[-1]
        if len(money) >= 2:
            vals["gross"] = money[0]
        if len(money) >= 3:
            vals["fees"] = money[1]
    return activity, vals


def _day_before(iso: str) -> str:
    return (date.fromisoformat(iso) - timedelta(days=1)).isoformat()


def from_statement(text: str, ctx: Ctx, rsu_rules=()) -> list[Proposal]:
    from importer.statements import balance_proposal, opening_proposal

    flat = _flat(text)
    lines = flat.splitlines()
    start, end = period(flat)
    issuer = company(flat)
    ticker = known_ticker(issuer, rsu_rules)

    proposals: list[Proposal] = []
    unknown: list[str] = []
    cols: dict[str, int] = {}
    in_table = False
    for n, line in enumerate(lines):
        if _HEADER.search(line) and re.search(r"(?i)amount|quantity", line):
            cols, in_table = _columns(line), True
            continue
        if not in_table:
            continue
        m = _ROW.match(line)
        if not m:
            continue
        iso = parse_date(m.group(1))
        if not iso:
            found = find_dates(m.group(1), ctx.prefer_dayfirst)
            iso = found[0][1] if found else None
        activity, vals = _cells(m.group(2), m.start(2), cols)
        activity = clean_description(activity)
        kind = _kind(activity)
        if not iso or kind is None or not activity:
            unknown.append(line.strip())
            continue

        qty = vals.get("quantity")
        price = vals.get("price")
        net = vals.get("net") if vals.get("net") is not None else vals.get("gross")
        if kind in ("shares_in", "shares_out") and not qty and net:
            kind = "transfer"  # "Transfer out" of cash, not of shares
        cents = int(round(abs(net) * 100)) if net is not None else 0
        if kind in _CASH_IN:
            amount = cents if (net is None or net >= 0) else -cents
        elif kind in ("shares_in", "shares_out"):
            amount = 0
        else:
            amount = -cents
        quantity = None
        if kind in _SHARES and qty:
            quantity = -abs(qty) if kind in ("sell", "shares_out") else abs(qty)
        if kind in _SHARES and not quantity:
            unknown.append(line.strip())
            continue
        if kind not in _SHARES and not cents:
            unknown.append(line.strip())
            continue

        category, treatment = _CATEGORY.get(kind, (None, None))
        desc = f"{issuer} {activity}" if issuer else activity
        p = Proposal(date=iso, description=desc[:200], amount=amount, merchant_key=merchant_key(desc),
                     raw={"line": line.strip(), "n": n, "trade": {
                         "kind": kind, "action": activity[:40], "symbol": ticker or None, "quantity": quantity,
                         "price": abs(price) if price else None, "category": category, "tax_treatment": treatment,
                         "issuer": issuer}},
                     confidence=0.9)
        if category:
            p.category, p.category_source = category, "broker"
        if quantity and not ticker:
            p.flag("needs_ticker", 0.7)
        proposals.append(p)

    shares0, shares1 = _summary(flat, "number of shares")
    cash0, cash1 = _summary(flat, "cash value")
    price0, _ = _summary(flat, "share price")
    if not proposals and shares1 is None and cash1 is None:
        raise ImportFailure("This looks like a stock-plan statement, but neither its activity nor its share and cash "
                            "totals could be read. If it's a scan, try the PDF downloaded from the plan's website.")

    checks = []
    moved = round(sum((p.raw["trade"]["quantity"] or 0) for p in proposals), 6)
    if shares0 is not None and shares1 is not None:
        if abs(shares0 + moved - shares1) < 0.0005:
            checks.append(f"The shares add up: {shares0:,.3f} at the start, {moved:+,.3f} in the activity, "
                          f"{shares1:,.3f} at the end.")
        else:
            ctx.warn(f"The shares don't add up: {shares0:,.3f} at the start and {moved:+,.3f} in the rows read, but "
                     f"{shares1:,.3f} at the end. Some activity may not have been read; check against the statement.")
    if cash0 is not None and cash1 is not None:
        cash_moved = sum(p.amount for p in proposals) / 100
        if abs(cash0 + cash_moved - cash1) < 0.005:
            checks.append(f"The cash adds up: ${cash0:,.2f} + ${cash_moved:,.2f} = ${cash1:,.2f}.")
        else:
            ctx.warn(f"The cash doesn't add up: ${cash0:,.2f} at the start and ${cash_moved:,.2f} in the rows read, "
                     f"but ${cash1:,.2f} at the end.")

    # The shares held when the period opened: the starting position, for the first statement imported.
    # matching.refresh_matches unticks it when the account already has trades in this ticker.
    if shares0 and start:
        iso = _day_before(start)
        p = Proposal(date=iso, description=f"{issuer or 'Stock plan'} shares held on {iso}"[:200], amount=0,
                     merchant_key=merchant_key(f"{issuer or ''} opening position"),
                     note="Starting position from the statement summary (cost unknown)",
                     raw={"line": f"Number of Shares {shares0:,.3f} (as of {start})", "trade": {
                         "kind": "shares_in", "action": "Opening position", "symbol": ticker or None,
                         "quantity": shares0, "price": price0, "category": None, "tax_treatment": None,
                         "issuer": issuer, "opening": True}},
                     confidence=0.9)
        if not ticker:
            p.flag("needs_ticker", 0.7)
        proposals.insert(0, p)

    # Cash is the account's balance; the shares are its holdings (engine/holdings.py).
    if cash1 is not None and end:
        proposals.append(balance_proposal(end, int(round(cash1 * 100)), "stock-plan statement cash value"))
    if cash0 is not None and start:
        proposals.append(opening_proposal(_day_before(start), int(round(cash0 * 100)), "stock-plan statement cash value"))

    if unknown:
        ctx.warn(f"{len(unknown)} activity line(s) weren't recognised and were left out: "
                 + "; ".join(u[:80] for u in unknown[:3]))
    if not ticker and any(p.raw and p.raw.get("trade", {}).get("quantity") for p in proposals):
        ctx.warn("The statement doesn't give the ticker. Type it on one of the share rows (it fills in the others) "
                 "so the shares can be valued; it is also taken from an RSU grant for the same company in Plan.")
    ctx.extracted.update({"kind": "stock_plan_statement", "checks": checks, "company": issuer,
                          "account_text": " ".join(lines[:6])[:400]})
    acct = re.search(r"(?i)account number:?\s*[A-Z]*\d*?(\d{4})\b", flat)
    if acct:
        ctx.extracted["account_hint"] = acct.group(1)
    ctx.mapping = {"source": "stock_plan_statement", "period": {"start": start, "end": end}}
    ctx.info(f"Read as a stock-plan account statement{f' for {issuer}' if issuer else ''}: cash entries change the "
             "account's balance, and shares released, bought or sold go into its holdings.")
    return proposals
