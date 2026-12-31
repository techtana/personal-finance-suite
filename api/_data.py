"""Shared loaders that turn database rows into the plain dicts the engines take.

Every page that shows a balance, a forecast or an insight goes through these, so
"current value" and "net worth" mean the same thing everywhere.
"""

import threading
from datetime import date

from flask import has_request_context, request
from sqlalchemy import event, func

from engine import holdings, ledger, missing
from importer.taxonomy import keyword_category
from models import Account, Asset, ChangeEvent, ImportBatch, ImportRow, Loan, PricePoint, Rule, Settings, Snapshot, db

DEFAULT_STALE_DAYS = 35
DEFAULT_DIVERGENCE_BPS = 500  # 5%


def today_iso(value=None) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return date.today().isoformat()


def snapshot_history() -> dict:
    """{(entity_type, entity_id): [(date, value), ...]} oldest first."""
    snaps: dict = {}
    for s in Snapshot.query.order_by(Snapshot.date.asc(), Snapshot.created_at.asc()).all():
        snaps.setdefault((s.entity_type, s.entity_id), []).append((s.date, s.value))
    return snaps


def current_value(field_value, field_date, history) -> tuple[int, str | None]:
    """(value, as-of date). The newer of the entity's own field and its last snapshot wins."""
    if history:
        snap_date, snap_value = history[-1]
        if not field_date or snap_date >= field_date:
            return snap_value, snap_date
    return field_value or 0, field_date


def account_points(account, before: str | None = None) -> list:
    """[(date, value)] recorded balances of one cash account, oldest first.

    The value typed in with the account counts as a record on its date when no
    snapshot is as new. `before` keeps only records dated before that day.
    """
    points = [(s.date, s.value) for s in Snapshot.query.filter_by(entity_type="cash", entity_id=account.id)
              .order_by(Snapshot.date.asc(), Snapshot.created_at.asc()).all()]
    if account.last_updated_date and not any(p[0] >= account.last_updated_date for p in points):
        points.append((account.last_updated_date, account.current_balance or 0))
        points.sort(key=lambda p: p[0])
    return [p for p in points if before is None or p[0] < before]


def balance_txns(today: str | None = None) -> dict:
    """{account_id: [(date, amount)]}: the imported transactions and adjustments that move balances."""
    return ledger.account_txns(change_dicts(), today or date.today().isoformat())


def load_entities(snaps=None, txns=None, today: str | None = None) -> list[dict]:
    """Every tracked cash account, asset and liability in one shape.

    type: cash | asset | liability. `current` is always positive; `negative` says
    whether net worth subtracts it (liabilities, and owed accounts such as credit
    cards). first_date / first_value let history start before the first recorded
    balance (cost basis for assets, original balance for loans).

    For cash accounts `current` is the newest recorded balance (`recorded`, on
    `recorded_date`) plus the transactions since (see engine.ledger), and
    `current_date` is the newer of that record and the last transaction. A brokerage
    account adds the market value of its shares (`holdings_value`, engine.holdings) to
    that cash (`cash`).
    """
    today = today or date.today().isoformat()
    snaps = snapshot_history() if snaps is None else snaps
    txns = balance_txns(today) if txns is None else txns
    trades = holdings.account_trades(change_dicts(), today)
    series = price_history() if trades else {}
    out = []
    for a in Account.query.filter_by(is_active=True).all():
        history = snaps.get(("cash", a.id))
        recorded, rec_date = current_value(a.current_balance, a.last_updated_date, history)
        owed = ledger.is_owed(a.type)
        t = txns.get(a.id, [])
        now = ledger.current(recorded, rec_date, t, today, owed)
        held = trades.get(a.id) or []
        shares_value = holdings.value_on(held, series, today) if held and not owed else 0
        as_of = max(filter(None, [now["as_of"], held[-1]["date"] if held else None]), default=None)
        out.append({"type": "cash", "id": a.id, "name": a.name, "kind": a.type, "institution": a.institution or "",
                    "current": now["value"] + shares_value, "current_date": as_of, "first_date": None,
                    "first_value": None, "recorded": recorded, "recorded_date": rec_date, "txns": t, "owed": owed,
                    "negative": owed, "since_count": now["since_count"], "since_flow": now["since_flow"],
                    "txn_count": len(t), "has_snapshots": bool(history), "note": a.note,
                    # Brokerage accounts: cash plus the market value of the shares (engine.holdings)
                    "cash": now["value"], "holdings_value": shares_value,
                    "trades": held if not owed else [], "price_series": series if held else None})
    for a in Asset.query.all():
        value, as_of = current_value(a.current_value, a.last_updated_date, snaps.get(("asset", a.id)))
        out.append({"type": "asset", "id": a.id, "name": a.name, "kind": a.category, "institution": a.ticker or "",
                    "current": value, "current_date": as_of, "first_date": a.acquired_date,
                    "first_value": a.cost_basis, "negative": False, "note": a.note})
    for l in Loan.query.all():
        value, as_of = current_value(l.current_balance, l.last_updated_date, snaps.get(("liability", l.id)))
        out.append({"type": "liability", "id": l.id, "name": l.name, "kind": l.type,
                    "institution": l.institution or "", "current": value, "current_date": as_of,
                    "first_date": l.start_date, "first_value": l.original_balance, "negative": True, "note": l.note})
    return out


def bucket(entity: dict) -> str:
    """Which total an entity adds to: cash, asset or liability (owed accounts count as liabilities)."""
    return "liability" if entity.get("owed") else entity["type"]


def signed(entity: dict) -> int:
    return -entity["current"] if entity.get("negative", entity["type"] == "liability") else entity["current"]


def totals(entities: list[dict]) -> dict:
    t = {"cash": 0, "asset": 0, "liability": 0}
    for e in entities:
        shares = e.get("holdings_value") or 0  # a brokerage account's shares count as assets, its cash as cash
        t[bucket(e)] += e["current"] - shares
        t["asset"] += shares
    return {"cash": t["cash"], "assets": t["asset"], "liabilities": t["liability"],
            "net_worth": t["cash"] + t["asset"] - t["liability"]}


def rule_dicts(active_only=True) -> list[dict]:
    q = Rule.query.filter_by(is_active=True) if active_only else Rule.query
    return [
        {"id": r.id, "name": r.name, "rule_type": r.rule_type, "account_id": r.account_id, "amount": r.amount,
         "frequency": r.frequency, "start_date": r.start_date, "end_date": r.end_date, "category": r.category,
         "schedule": r.schedule, "config": r.config, "is_active": r.is_active, "tax_treatment": r.tax_treatment,
         "missing_ok": r.missing_ok}
        for r in q.all()
    ]


_CHANGE_COLUMNS = ("id", "date", "description", "amount", "category", "account_id", "change_type",
                   "tax_treatment", "snapshot_id", "symbol", "quantity")


def change_dicts() -> list[dict]:
    """Every one-off entry and imported transaction as a plain dict.

    This is the biggest table (years of imported transactions), so it is read as
    plain columns rather than ORM objects, and read once per GET request however
    many engines ask for it. Callers get their own list but share the dicts:
    treat them as read-only.
    """
    memo = _request_memo()
    if memo is not None and "changes" in memo:
        return list(memo["changes"])
    cols = [getattr(ChangeEvent, c) for c in _CHANGE_COLUMNS]
    rows = [dict(zip(_CHANGE_COLUMNS, r)) for r in db.session.query(*cols).all()]
    if memo is not None:
        memo["changes"] = rows
    return list(rows)


def _request_memo():
    """A per-request cache, only for reads: a GET never writes, so nothing it loaded goes stale."""
    if not has_request_context() or request.method != "GET":
        return None
    # Kept on the request itself (not flask.g, which can outlive one request).
    return request.environ.setdefault("finance.data_memo", {})


def loan_dicts() -> list[dict]:
    return [
        {"id": l.id, "name": l.name, "type": l.type, "current_balance": l.current_balance,
         "original_balance": l.original_balance, "interest_rate": l.interest_rate,
         "monthly_payment": l.monthly_payment, "start_date": l.start_date, "payoff_date": l.payoff_date}
        for l in Loan.query.all()
    ]


def latest_prices(today: str | None = None) -> dict:
    """{ticker: cents per share}, the most recent price on file on or before today."""
    today = today or date.today().isoformat()
    out: dict = {}
    for sym in (series := price_history()):
        cents, _ = holdings.price_on(series, sym, today)
        if cents is not None:
            out[sym] = cents
    return out


# Every price on file, built once per process and shared by every request and thread.
# Fetched daily closes can run to hundreds of thousands of rows; building them per
# request, several requests at once, is what ran a small server out of memory.
# It is rebuilt when the price table changes: a write through the ORM bumps
# _price_writes, and the key's counts and sums catch bulk deletes and restores.
_price_cache: dict = {"key": None, "series": None}
_price_lock = threading.Lock()
_price_writes = [0]


@event.listens_for(PricePoint, "after_insert")
@event.listens_for(PricePoint, "after_update")
@event.listens_for(PricePoint, "after_delete")
def _price_written(*_):
    _price_writes[0] += 1


def _price_key() -> tuple:
    counts = db.session.query(func.count(PricePoint.id), func.min(PricePoint.date), func.max(PricePoint.date),
                              func.total(PricePoint.price), func.total(func.length(PricePoint.ticker))).one()
    return (id(db.engine), _price_writes[0], *counts)


def price_history() -> dict:
    """Every price on file as {symbol: ([dates], [cents])} (see engine.holdings.price_series).

    Shared between requests: treat it as read-only.
    """
    memo = _request_memo()
    if memo is not None and "price_series" in memo:
        return memo["price_series"]
    key = _price_key()
    with _price_lock:
        if _price_cache["key"] != key:
            _price_cache["series"] = holdings.price_series(
                db.session.query(PricePoint.ticker, PricePoint.date, PricePoint.price).all())
            _price_cache["key"] = key
        series = _price_cache["series"]
    if memo is not None:
        memo["price_series"] = series
    return series


def holdings_of(account_id: str, today: str | None = None) -> dict:
    """One account's shares on a date: positions, realized gains and totals (see engine.holdings)."""
    today = today or date.today().isoformat()
    changes = [c for c in change_dicts() if c.get("account_id") == account_id]
    trades = holdings.account_trades(changes, today).get(account_id, [])
    income = holdings.account_income(changes, today).get(account_id, {})
    series = price_history() if trades else {}
    pos = holdings.positions(trades, series, today, income) if trades else []
    _, sales = holdings.replay(trades, today)
    held = [p for p in pos if p["shares"] > 0]
    return {
        "positions": pos,
        "sales": sorted(sales, key=lambda s: s["date"], reverse=True),
        "value": sum(p["value"] or 0 for p in held),
        "cost": sum(p["cost"] for p in held),
        "unrealized": sum(p["unrealized"] or 0 for p in held),
        "realized": sum(s["gain"] or 0 for s in sales),
        "income": sum(income.values()),
        "estimated_prices": [p["symbol"] for p in held if p["price_estimated"]],
        "unknown_basis": [p["symbol"] for p in held if not p["cost_known"]]
                         + sorted({s["symbol"] for s in sales if not s["basis_known"]}),
        "stale_prices": [p["symbol"] for p in held if p["price_date"] and not p["price_estimated"]
                         and (date.fromisoformat(today) - date.fromisoformat(p["price_date"])).days > 5],
    }


def thresholds() -> dict:
    # Read-only on purpose: several requests arrive at once on a fresh database,
    # and creating the settings row here would race.
    settings = Settings.query.first()
    raw = (settings.divergence_thresholds if settings else None) or {}

    def _int(key, default):
        try:
            return max(1, int(raw.get(key, default)))
        except (TypeError, ValueError):
            return default

    return {"stale_days": _int("stale_days", DEFAULT_STALE_DAYS),
            "net_worth_bps": _int("net_worth_bps", DEFAULT_DIVERGENCE_BPS),
            "gap_abs_cents": _int("gap_abs_cents", ledger.GAP_ABS_CENTS),
            "gap_bps": _int("gap_bps", ledger.GAP_BPS)}


# ── Balance checks: recorded balances against the imported transactions ──────

def import_spans(exclude_batch: str | None = None) -> dict:
    """{account_id: [(from, to)]}: the dates each committed import covered, first to last dated row."""
    q = (db.session.query(ImportRow.batch_id, ImportRow.account_id, ImportBatch.account_id, ImportRow.date)
         .join(ImportBatch, ImportRow.batch_id == ImportBatch.id)
         .filter(ImportBatch.status == "committed", ImportRow.date.isnot(None),
                 ImportRow.target.in_(("change_event", "snapshot"))))
    spans: dict = {}
    for batch_id, row_acct, batch_acct, d in q:
        acct = row_acct or batch_acct
        if not acct or len(d) != 10 or batch_id == exclude_batch:
            continue
        a, b = spans.get((batch_id, acct), (d, d))
        spans[(batch_id, acct)] = (min(a, d), max(b, d))
    out: dict = {}
    for (_, acct), span in spans.items():
        out.setdefault(acct, []).append(span)
    return out


# ── Recurring items the statements don't show (engine/missing.py) ─────────────

def statement_spans() -> dict:
    """{account_id: [(from, to)]}: the periods the committed statements cover.

    Statements only: a receipt or a pay stub says nothing about what else happened. A statement's
    own printed period counts where it has one, else its first to last dated row.
    """
    acct = func.coalesce(ImportRow.account_id, ImportBatch.account_id)
    q = (db.session.query(ImportBatch.id, ImportBatch.account_id, acct, func.min(ImportRow.date), func.max(ImportRow.date))
         .join(ImportBatch, ImportRow.batch_id == ImportBatch.id)
         .filter(ImportBatch.status == "committed", ImportBatch.doc_type == "statement",
                 func.length(ImportRow.date) == 10, ImportRow.target.in_(("change_event", "snapshot")))
         .group_by(ImportBatch.id, ImportBatch.account_id, acct))
    rows = [r for r in q if r[2]]
    if not rows:
        return {}
    mappings = dict(db.session.query(ImportBatch.id, ImportBatch.mapping)
                    .filter(ImportBatch.status == "committed", ImportBatch.doc_type == "statement"))
    out: dict = {}
    for batch_id, own_acct, account_id, first, last in rows:
        period = (mappings.get(batch_id) or {}).get("period") or {}
        if account_id == own_acct and period.get("start") and period.get("end"):
            first, last = min(first, period["start"]), max(last, period["end"])
        out.setdefault(account_id, []).append((first, last))
    return out


def statement_txns() -> dict:
    """{account_id: [{date, description, amount, category}]}: everything the imported files show.

    Rows you left unticked count too: they were on the statement. Only the ones that repeat a
    transaction already imported are left out.
    """
    out: dict = {}
    for c in change_dicts():
        if c["change_type"] == "imported" and c["account_id"] and c["amount"]:
            out.setdefault(c["account_id"], []).append(c)
    acct = func.coalesce(ImportRow.account_id, ImportBatch.account_id)
    q = (db.session.query(acct, ImportRow.date, ImportRow.description, ImportRow.amount, ImportRow.category, ImportRow.match)
         .join(ImportBatch, ImportRow.batch_id == ImportBatch.id)
         .filter(ImportBatch.status == "committed", ImportBatch.doc_type == "statement",
                 ImportRow.target == "change_event", ImportRow.action == "skip",
                 ImportRow.amount.isnot(None), func.length(ImportRow.date) == 10))
    for account_id, d, description, amount, category, match in q:
        if account_id and amount and (match or {}).get("kind") != "imported":
            out.setdefault(account_id, []).append(
                {"date": d, "description": description, "amount": amount, "category": category})
    return out


def missing_items(today: str | None = None) -> list[dict]:
    """Recurring items the statements stopped showing: status missing (ask) or kept (you said it still applies)."""
    today = today or date.today().isoformat()
    spans = statement_spans()
    names = dict(db.session.query(Account.id, Account.name).filter(Account.is_active.is_(True))) if spans else {}
    rules = [r for r in rule_dicts() if r["account_id"] in names and r["account_id"] in spans]
    if not rules:
        return []
    by_id = {r["id"]: r for r in rules}
    for r in rules:
        # An item with no category of its own gets the one an import would give that name.
        sign = 1 if r["rule_type"] == "income" else -1
        r["category"] = r["category"] or keyword_category(r["name"], sign * (r["amount"] or 0))
    out = []
    for c in missing.check_items(rules, statement_txns(), spans, today):
        if c["status"] in ("missing", "kept"):
            r = by_id[c["id"]]
            out.append({**c, "name": r["name"], "rule_type": r["rule_type"], "amount": r["amount"],
                        "frequency": r["frequency"], "account_id": r["account_id"], "account": names[r["account_id"]]})
    out.sort(key=lambda c: (c["missed"][0], c["name"]))
    return out


def snapshot_files() -> dict:
    """{snapshot_id: filename} for balances that came from an imported statement."""
    q = (db.session.query(ImportRow.created_id, ImportBatch.filename)
         .join(ImportBatch, ImportRow.batch_id == ImportBatch.id)
         .filter(ImportRow.target == "snapshot", ImportRow.created_id.isnot(None)))
    return {sid: fn for sid, fn in q}


def cash_records(account, snaps, files: dict, today: str) -> list[dict]:
    """One account's recorded balances, one per date (the last one entered wins), oldest first.

    source: statement (from an import) | entered (typed in, or the value the account was added with)
    """
    by_date: dict = {}
    for s in sorted(snaps, key=lambda s: (s.date, s.created_at or "")):
        if s.date <= today:
            by_date[s.date] = {"id": s.id, "date": s.date, "value": s.value, "note": s.note,
                               "source": "statement" if s.id in files else "entered", "file": files.get(s.id),
                               "gap_ok": s.gap_ok, "gap_ok_at": s.gap_ok_at, "gap_note": s.gap_note}
    when = account.last_updated_date
    if when and when <= today and not any(d >= when for d in by_date):
        by_date[when] = {"id": None, "date": when, "value": account.current_balance or 0,
                         "note": "Value entered with the account", "source": "entered", "file": None,
                         "gap_ok": None, "gap_ok_at": None, "gap_note": None}
    return [by_date[d] for d in sorted(by_date)]


def balance_checks(today: str | None = None, account_ids=None, exclude_batch: str | None = None) -> dict:
    """{account_id: [check]} for cash accounts: each recorded balance against the transactions.

    exclude_batch leaves one import out, as if it had never happened (to show what it changed).
    See engine.ledger.balance_checks for what a check holds.
    """
    today = today or date.today().isoformat()
    memo = _request_memo() if account_ids is None and exclude_batch is None else None
    if memo is not None and ("checks", today) in memo:
        return memo[("checks", today)]
    accounts = Account.query.filter(Account.id.in_(list(account_ids))).all() if account_ids is not None         else Account.query.filter_by(is_active=True).all()
    if not accounts:
        return {}
    changes = change_dicts()
    skip: set = set()
    if exclude_batch:
        skip = {cid for (cid,) in db.session.query(ImportRow.created_id)
                .filter(ImportRow.batch_id == exclude_batch, ImportRow.created_id.isnot(None))}
        changes = [c for c in changes if c["id"] not in skip]
    txns = ledger.account_txns(changes, today)
    spans = import_spans(exclude_batch)
    files = snapshot_files()
    snaps: dict = {}
    for s in Snapshot.query.filter(Snapshot.entity_type == "cash",
                                   Snapshot.entity_id.in_([a.id for a in accounts])).all():
        if s.id not in skip:
            snaps.setdefault(s.entity_id, []).append(s)
    limits = thresholds()
    out = {}
    for a in accounts:
        records = cash_records(a, snaps.get(a.id, []), files, today)
        checks = ledger.balance_checks(records, txns.get(a.id, []), ledger.is_owed(a.type), spans.get(a.id, []),
                                       limits["gap_abs_cents"], limits["gap_bps"])
        by_date = {r["date"]: r for r in records}
        for c in checks:
            c.update({"account_id": a.id, "account": a.name, "file": by_date[c["date"]]["file"],
                      "since_file": by_date[c["since_date"]]["file"]})
        out[a.id] = checks
    if memo is not None:
        memo[("checks", today)] = out  # shared within one GET request: treat as read-only
    return out
