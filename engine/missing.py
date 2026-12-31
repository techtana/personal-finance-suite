"""Recurring items the statements should show, but don't.

A recurring rule says money moves on certain dates. When the imported statements cover
those dates for the rule's account and nothing like it is in them, the rule may be out of
date: the subscription was cancelled, the rent moved to another account. This module finds
those rules so the app can ask. It never decides: the user says whether the item still applies.

Three answers for each expected date:

    seen     a transaction in the statements looks like the item
    missed   the statements cover the days around the date, and nothing does
    unknown  they don't cover them, so nothing can be said (never counted as missed)

What looks like the item, in the item's account and direction:

    name      a meaningful word of its name is in the description, at a broadly similar amount
    amount    practically the same amount, whatever the description says
    category  the same category at a similar amount, or several transactions in the category
              that add up (a "Groceries" budget is many purchases, never one)

Once an item is known by name in the statements, only its name or its exact amount counts:
otherwise another subscription would stand in for a cancelled one. A transaction that names
one item is never taken for another.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from statistics import median

from engine.ledger import TRANSFER_CATEGORY, TXN_REACH_DAYS
from engine.recurrence import expand_recurring_dates
from engine.tax_tables import TRANSFER_KEYS

# window     a payment this many days from its date still belongs to it (about half a period)
# grace      days either side of the usual payment day the statements must cover to call it missed
# ask_after  missed dates in a row before asking (reasons: docs/design/DECISIONS.md, 2026-12-31)
FREQUENCIES = {
    "weekly": {"window": 3, "grace": 3, "ask_after": 3},
    "biweekly": {"window": 7, "grace": 4, "ask_after": 2},
    "monthly": {"window": 15, "grace": 7, "ask_after": 2},
    "quarterly": {"window": 45, "grace": 14, "ask_after": 1},
    "annually": {"window": 90, "grace": 30, "ask_after": 1},
}
LOOKBACK_DAYS = 3 * 366
BRIDGE_DAYS = 2 * TXN_REACH_DAYS  # a hole this short between two statements is a quiet spell, not a missing file

# Usually taken out of pay before it reaches an account, so a bank statement never shows them.
PAYROLL_KEYS = frozenset({"pretax_401k", "roth_401k", "hsa", "fsa_health", "fsa_limited", "fsa_dependent_care"})

# Words that say what kind of entry it is, not who is paid.
_GENERIC = frozenset(
    "THE AND FOR FROM WITH PAYMENT PAYMENTS PMT BILL BILLS AUTOPAY MONTHLY WEEKLY BIWEEKLY QUARTERLY ANNUAL ANNUALLY "
    "YEARLY SUBSCRIPTION MEMBERSHIP SERVICE SERVICES ACCOUNT PLAN FEE FEES DUES INCOME EXPENSE EXPENSES TRANSFER "
    "DEPOSIT DEBIT CREDIT CARD PURCHASE ONLINE RECURRING ACH WEB POS COM WWW INC LLC LTD".split())


def _day(iso: str) -> date:
    return date.fromisoformat(iso)


def _shift(iso: str, days: int) -> str:
    return (_day(iso) + timedelta(days=days)).isoformat()


def _apart(a: str, b: str) -> int:
    return (_day(b) - _day(a)).days


def words(text: str | None) -> frozenset:
    """The meaningful words of a name or description."""
    found = {w for w in re.split(r"[^A-Z]+", (text or "").upper().replace("'", "")) if len(w) >= 3}
    return frozenset(found - _GENERIC or found)


def _same_word(a: str, b: str) -> bool:
    """Equal, or one is the other cut short, as banks do (INSURANCE / INSUR)."""
    return a == b or (a[:4] == b[:4] and min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)))


def merge_spans(spans, today: str) -> list[tuple[str, str]]:
    """Statement periods joined where they touch or nearly touch, none past today."""
    out: list = []
    for a, b in sorted((a, min(b, today)) for a, b in spans if a and b and a <= today):
        if out and _apart(out[-1][1], a) - 1 <= BRIDGE_DAYS:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _covered(spans, start: str, end: str) -> bool:
    return any(a <= start and end <= b for a, b in spans)


def _is_transfer(item) -> bool:
    return item.get("category") == TRANSFER_CATEGORY or item.get("tax_treatment") in TRANSFER_KEYS


def _right_way(item, amount: int) -> bool:
    # A transfer shows as money out of one account and into the other.
    return _is_transfer(item) or (amount > 0) == (item["rule_type"] == "income")


def _by_name(item, item_words, txn, txn_words) -> bool:
    # The whole name leaves room for a bill that varies; one shared word needs a closer amount.
    planned, paid = item["amount"], abs(txn["amount"])
    if planned > paid * 4 or paid > planned * 4:  # first, because comparing words is the slow part
        return False
    hits = sum(any(_same_word(w, t) for t in txn_words) for w in item_words)
    return hits == len(item_words) or (hits > 0 and planned <= paid * 2 and paid <= planned * 2)


def _by_amount(item, txn, exact: bool) -> bool:
    return abs(abs(txn["amount"]) - item["amount"]) <= (0 if exact else item["amount"] * 0.02)


def _by_category(item, txn) -> bool:
    if not item.get("category") or txn.get("category") != item["category"]:
        return False
    # Pay is planned before tax and arrives after it.
    low = 0.4 if item["rule_type"] == "income" else 0.6
    return low * item["amount"] <= abs(txn["amount"]) <= 1.6 * item["amount"]


def _assign(dues, txns, window: int) -> dict:
    """{expected date: transaction}, each transaction used once. Both are oldest first.

    Taking the earliest unused transaction in reach gives the most dates a match.
    """
    out, i = {}, 0
    for due in dues:
        lo, hi = _shift(due, -window), _shift(due, window)
        while i < len(txns) and txns[i]["date"] < lo:
            i += 1
        if i < len(txns) and txns[i]["date"] <= hi:
            out[due] = txns[i]
            i += 1
    return out


def _spread(item, due: str, category_txns, window: int):
    """The last of several transactions in the item's category that together make up its amount, or None."""
    near = [t for t in category_txns if abs(_apart(due, t["date"])) <= window]
    if len(near) >= 2 and sum(abs(t["amount"]) for t in near) >= item["amount"] / 2:
        return near[-1]
    return None


def _check(item, names, others, spans, today: str) -> dict:
    """One item. names: transactions that name it; others: the rest that go its way and name no other item."""
    f = FREQUENCIES[item["frequency"]]
    window = f["window"]
    earliest = max(item["start_date"], _shift(today, -LOOKBACK_DAYS))
    dues = expand_recurring_dates(item["start_date"], item.get("end_date"), item["frequency"], earliest, today)

    # Known by name: the name was there for at least half the checkable dates up to the last time it was.
    by_name = _assign(dues, names, window)
    known = bool(names)
    if by_name:
        until = [d for d in dues if d <= max(by_name) and (d in by_name or _covered(
            spans, _shift(d, -f["grace"]), _shift(d, f["grace"])))]
        known = len(by_name) * 2 >= len(until)

    like = names + [t for t in others if _by_amount(item, t, exact=known) or (not known and _by_category(item, t))]
    like.sort(key=lambda t: t["date"])
    seen = _assign(dues, like, window)
    if not known:
        in_category = [t for t in names + others if item.get("category") and t.get("category") == item["category"]]
        in_category.sort(key=lambda t: t["date"])
        for due in dues:
            if due not in seen and (t := _spread(item, due, in_category, window)):
                seen[due] = t

    # The day it is usually paid can sit well away from the date typed in ("the 1st", paid on the 12th).
    # With no payment to learn that from, the whole window has to be covered.
    usual = round(median(_apart(d, t["date"]) for d, t in seen.items())) if seen else 0
    reach = f["grace"] if seen else window
    missed = [d for d in dues if d not in seen
              and _covered(spans, _shift(d, usual - reach), _shift(d, usual + reach))]

    last = max([*seen.values(), *names], key=lambda t: t["date"], default=None)
    through = max([*seen, *([last["date"]] if last else [])], default=None)  # nothing before this is in question
    run = [d for d in missed if through is None or d > through]

    answered = item.get("missing_ok")
    if last is None and item.get("tax_treatment") in PAYROLL_KEYS:
        status = "unknown"
    elif len(run) >= f["ask_after"]:
        # "It still applies" holds until the item turns up again and then goes missing again.
        status = "kept" if answered and answered >= run[0] else "missing"
    elif run:
        status = "late"
    else:
        status = "seen" if seen else "unknown"
    return {"status": status, "missed": run,
            "last_seen": {k: last[k] for k in ("date", "description", "amount")} if last else None,
            "suggested_end": through}


def check_items(items, txns: dict, spans: dict, today: str) -> list[dict]:
    """Every income and expense item against the statements of its account.

    items  rules as dicts: id, name, rule_type, account_id, amount (cents, positive), frequency, start_date,
           end_date, category, tax_treatment, missing_ok (the last missed date the user has answered for)
    txns   {account_id: [{date, description, amount (signed), category}]} what the statements show
    spans  {account_id: [(from, to)]} the periods the statements cover

    One result per item: {id, status, missed, last_seen, suggested_end}
      status         missing  not there often enough in a row to ask about
                     kept     the same, but the user already said it still applies
                     late     missed, but not yet often enough to ask
                     seen     nothing missed since it was last there
                     unknown  can't be checked: no account, no statements for its dates, already ended, equity
      missed         expected dates missed since it was last seen, oldest first
      last_seen      {date, description, amount}, or None when the statements never showed it
      suggested_end  the date it was good through, or None
    """
    blank = {"status": "unknown", "missed": [], "last_seen": None, "suggested_end": None}
    out = {i["id"]: dict(blank) for i in items}
    by_account: dict = {}
    for i in items:
        if i.get("rule_type") not in ("income", "expense") or i.get("frequency") not in FREQUENCIES:
            continue
        if not i.get("account_id") or not i.get("amount") or not i.get("start_date"):
            continue
        if i.get("end_date") and i["end_date"] < today:
            continue
        if spans.get(i["account_id"]):
            by_account.setdefault(i["account_id"], []).append(i)

    since = _shift(today, -LOOKBACK_DAYS - max(f["window"] for f in FREQUENCIES.values()))
    for account_id, mine in by_account.items():
        shown = sorted((t for t in txns.get(account_id, []) if t["amount"] and since <= (t["date"] or "") <= today),
                       key=lambda t: t["date"])
        cover = merge_spans(spans[account_id], today)
        name_words = {i["id"]: words(i["name"]) for i in mine}
        # Two words can only match when they start alike (_same_word), so most items need no comparing.
        starts: dict = {}
        for n, i in enumerate(mine):
            for w in name_words[i["id"]]:
                starts.setdefault(w[:4], set()).add(n)
        seen_words: dict = {}
        names: dict = {i["id"]: [] for i in mine}
        unnamed = []
        for t in shown:
            text = t.get("description") or ""
            if text not in seen_words:
                seen_words[text] = words(text)
            maybe = {n for w in seen_words[text] for n in starts.get(w[:4], ())}
            hit = [i for i in (mine[n] for n in sorted(maybe)) if _right_way(i, t["amount"])
                   and _by_name(i, name_words[i["id"]], t, seen_words[text])]
            for i in hit:
                names[i["id"]].append(t)
            if not hit:
                unnamed.append(t)
        for i in mine:
            others = [t for t in unnamed if _right_way(i, t["amount"])]
            out[i["id"]] = _check(i, names[i["id"]], others, cover, today)
    return [{"id": i["id"], **out[i["id"]]} for i in items]
