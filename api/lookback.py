"""REST API for the Then vs. Now page: the look-back payload and share prices."""

from datetime import date
from flask import Blueprint, request, jsonify
from sqlalchemy import func, or_
from models import db, Account, Loan, Asset, Rule, Snapshot, PricePoint
from api import _data
from engine import ledger
from engine.lookback import build_lookback

bp = Blueprint("api_lookback", __name__)


def _price_json(p: PricePoint) -> dict:
    return {"id": p.id, "ticker": p.ticker, "date": p.date, "price": p.price,
            "source": "fetched" if p.source == "fetched" else "manual"}


def _valid_date(value) -> bool:
    try:
        date.fromisoformat(value)
        return True
    except (TypeError, ValueError):
        return False


@bp.route("/then-vs-now", methods=["GET"])
def then_vs_now():
    today = request.args.get("today")
    if not _valid_date(today):
        today = date.today().isoformat()

    txns = _data.balance_txns(today)
    rules = [{"id": r.id, "name": r.name, "rule_type": r.rule_type, "start_date": r.start_date,
              "schedule": r.schedule, "config": r.config}
             for r in Rule.query.filter_by(is_active=True).all()]
    # Only the grants' own tickers are looked up: fetched brokerage prices can run to
    # hundreds of thousands of rows that this page never uses.
    tickers = {((r["config"] or {}).get("ticker") or "").upper() for r in rules if r["rule_type"] in ("rsu", "espp")}
    series = _data.price_history()
    payload = build_lookback(
        rules=rules,
        assets=[
            {"id": a.id, "name": a.name, "category": a.category, "ticker": a.ticker, "quantity": a.quantity,
             "current_value": a.current_value, "cost_basis": a.cost_basis, "acquired_date": a.acquired_date,
             "decided_date": a.decided_date, "last_updated_date": a.last_updated_date, "note": a.note}
            for a in Asset.query.all()
        ],
        accounts=[
            {"id": a.id, "current_balance": a.current_balance, "last_updated_date": a.last_updated_date,
             "txns": txns.get(a.id, []), "owed": ledger.is_owed(a.type)}
            for a in Account.query.filter_by(is_active=True).all()
        ],
        loans=[
            {"id": l.id, "current_balance": l.current_balance, "original_balance": l.original_balance,
             "start_date": l.start_date, "last_updated_date": l.last_updated_date}
            for l in Loan.query.all()
        ],
        snapshots=[
            {"entity_type": s.entity_type, "entity_id": s.entity_id, "date": s.date, "value": s.value}
            for s in Snapshot.query.all()
        ],
        prices=[{"ticker": t, "date": d, "price": c}
                for t in tickers if t in series for d, c in zip(*series[t])],
        today=today,
    )
    return jsonify(payload)


@bp.route("/index-comparison", methods=["GET"])
def index_comparison():
    """What the money put into shares would be worth in an index fund instead (engine/benchmark.py).

    {comparison: null} when no purchase is on record.
    """
    import prices
    from engine import benchmark, holdings
    from engine.lookback import entity_parts
    from engine.security import LIQUID_ASSET_KINDS
    from models import IndexPrice

    today = _data.today_iso(request.args.get("today"))
    changes = _data.change_dicts()
    snaps = _data.snapshot_history()
    entities = _data.load_entities(snaps, today=today)
    active = {e["id"]: e for e in entities if e["type"] == "cash"}
    trades = {a: t for a, t in holdings.account_trades(changes, today).items() if a in active}
    assets = [{"name": e["name"], "date": e["first_date"], "cost": e["first_value"],
               "value_on": lambda iso, e=e: entity_parts(e, snaps.get(("asset", e["id"]), []), iso)[0]}
              for e in entities if e["type"] == "asset" and e["kind"] in LIQUID_ASSET_KINDS
              and e["first_value"] and _valid_date(e["first_date"]) and e["first_date"] <= today]
    funds: dict = {}
    if trades or assets:
        for sym, day, close, dividend in db.session.query(IndexPrice.symbol, IndexPrice.date, IndexPrice.close,
                                                          IndexPrice.dividend).filter(IndexPrice.date <= today):
            funds.setdefault(sym, []).append((day, close, dividend))
    result = benchmark.compare(trades, benchmark.income_events(changes, today), assets,
                               _data.price_history() if trades else {}, funds, today)
    if result:
        # Money is invested there, but only the balance is known: not what was put in, or when.
        result["left_out"] = sorted(e["name"] for i, e in active.items() if i not in trades and e["current"] > 0
                                    and (e["kind"] == "brokerage" or (e["kind"] or "").startswith("retirement")))
        result["fetching"] = prices.enabled()
    return jsonify({"comparison": result})


MAX_LIMIT = 500
PRICE_SORTS = {"ticker": PricePoint.ticker, "date": PricePoint.date, "price": PricePoint.price,
               "source": func.coalesce(PricePoint.source, "manual")}
_PRICE_COLS = (PricePoint.id, PricePoint.ticker, PricePoint.date, PricePoint.price, PricePoint.source)


def _prices_filtered(args, skip=None):
    """The prices matching the query string. `skip` leaves one filter out (for its own dropdown)."""
    q = db.session.query(*_PRICE_COLS)
    if skip != "ticker" and args.get("ticker"):
        q = q.filter(PricePoint.ticker == args["ticker"].upper())
    source = args.get("source")
    if skip != "source" and source == "fetched":
        q = q.filter(PricePoint.source == "fetched")
    elif skip != "source" and source == "manual":
        q = q.filter(or_(PricePoint.source.is_(None), PricePoint.source != "fetched"))
    text = (args.get("q") or "").strip().upper()
    if text:
        q = q.filter(PricePoint.ticker.like(f"%{text}%"))
    if args.get("from"):
        q = q.filter(PricePoint.date >= args["from"])
    if args.get("to"):
        q = q.filter(PricePoint.date <= args["to"])
    return q


def _row_json(row) -> dict:
    pid, ticker, day, price, source = row
    return {"id": pid, "ticker": ticker, "date": day, "price": price,
            "source": "fetched" if source == "fetched" else "manual"}


@bp.route("/prices", methods=["GET"])
def list_prices():
    """Stored share prices. Fetched daily closes can run to hundreds of thousands, so pages ask for one screen.

    ?count=1: just {count}. Without ?limit: every matching price (the original list form).
    With ?limit (at most 500) and ?offset: {items, matched, total, offset, limit, sum, options}.
    Filters: ?q (part of a ticker), ?ticker, ?source=manual|fetched, ?from, ?to.
    Sort: ?sort=ticker|date|price|source and ?dir=asc|desc (default newest first).
    """
    args = request.args
    q = _prices_filtered(args)
    if args.get("count") == "1":  # just how many, for pages that only say so
        return jsonify({"count": q.count()})
    if "limit" not in args:
        return jsonify([_row_json(r) for r in q.order_by(PricePoint.ticker, PricePoint.date.desc()).all()])
    try:
        limit = min(MAX_LIMIT, max(1, int(args.get("limit"))))
        offset = max(0, int(args.get("offset", 0)))
    except ValueError:
        return jsonify({"error": "limit and offset must be whole numbers"}), 422
    sort = args.get("sort") if args.get("sort") in PRICE_SORTS else "date"
    desc = (args.get("dir") or ("desc" if sort == "date" else "asc")) == "desc"
    col = PRICE_SORTS[sort]
    page = q.order_by(col.desc() if desc else col.asc(), PricePoint.date.desc(), PricePoint.ticker) \
        .offset(offset).limit(limit).all()
    options = None
    if args.get("options", "1") != "0":
        tickers = _prices_filtered(args, skip="ticker").with_entities(PricePoint.ticker).distinct()
        options = {"ticker": [t for (t,) in tickers.order_by(PricePoint.ticker).all()],
                   "source": [{"value": s, "label": label} for s, label in (("manual", "Entered"), ("fetched", "Fetched"))
                              if _prices_filtered({**args, "source": s}).first()]}
    return jsonify({"items": [_row_json(r) for r in page], "matched": q.count(),
                    "total": db.session.query(func.count(PricePoint.id)).scalar(), "sum": 0,
                    "offset": offset, "limit": limit, "options": options})


@bp.route("/prices", methods=["POST"])
def save_prices():
    """Create or replace prices. Body: one {ticker, date, price} or {"prices": [...]}. Price in cents."""
    data = request.get_json() or {}
    rows = data.get("prices") if isinstance(data.get("prices"), list) else [data]

    cleaned = []
    for row in rows:
        ticker = str(row.get("ticker") or "").strip().upper()
        try:
            price = int(row.get("price"))
        except (TypeError, ValueError):
            price = 0
        if not ticker or not _valid_date(row.get("date")) or price <= 0:
            return jsonify({"error": "each price needs a ticker, a date (YYYY-MM-DD) and a price above zero"}), 422
        cleaned.append((ticker, row["date"], price))

    saved = []
    for ticker, day, price in cleaned:
        point = PricePoint.query.filter_by(ticker=ticker, date=day).first()
        if point:
            point.price = price
            point.source = None  # typed in: a daily fetch leaves it alone from now on
        else:
            point = PricePoint(ticker=ticker, date=day, price=price)
            db.session.add(point)
        saved.append(point)
    db.session.commit()
    return jsonify([_price_json(p) for p in saved]), 201


@bp.route("/prices/fetch", methods=["POST"])
def fetch_prices():
    """Fetch the daily closes the held symbols are missing, now rather than at the next daily run."""
    import prices
    if not prices.enabled():
        return jsonify({"error": "Price fetching is off on this server (PRICE_SOURCE=off)."}), 409
    return jsonify(prices.update_all())


@bp.route("/prices/status", methods=["GET"])
def price_status():
    import prices
    return jsonify(prices.status())


@bp.route("/prices/<price_id>", methods=["DELETE"])
def delete_price(price_id):
    point = db.session.get(PricePoint, price_id)
    if not point:
        return jsonify({"error": "not found"}), 404
    db.session.delete(point)
    db.session.commit()
    return "", 204
