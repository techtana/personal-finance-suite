"""Brokerage accounts: cash plus the shares its trades hold, valued at fetched prices."""

import pytest

import prices
from engine import holdings, ledger
from models import Account, ChangeEvent, ImportBatch, PricePoint, db
from tests.conftest import upload


def t(d, sym, q, amt):
    return {"id": f"{d}-{sym}-{q}", "date": d, "symbol": sym, "quantity": q, "amount": amt, "description": ""}


# ── engine ────────────────────────────────────────────────────────────────────

def test_sales_use_the_oldest_shares_first_and_split_by_holding_period():
    trades = [t("2025-01-10", "X", 10, -10000), t("2026-06-01", "X", 10, -20000), t("2026-07-01", "X", -15, 45000)]
    lots, sales = holdings.replay(trades)
    assert [(s["quantity"], s["basis"], s["gain"], s["term"]) for s in sales] == [
        (10, 10000, 20000, "long"), (5, 10000, 5000, "short")]
    assert lots["X"] == [{"date": "2026-06-01", "qty": 5, "cost": 10000}]


def test_a_split_keeps_the_cost_and_the_purchase_date():
    trades = [t("2025-01-10", "X", 5, -20000), t("2025-06-01", "X", 5, 0), t("2026-02-01", "X", -4, 12000)]
    lots, sales = holdings.replay(trades)
    assert sales[0]["basis"] == 8000 and sales[0]["term"] == "long" and sales[0]["acquired"] == "2025-01-10"
    assert lots["X"][0]["qty"] == pytest.approx(6) and lots["X"][0]["cost"] == pytest.approx(12000)


def test_shares_sold_beyond_the_history_have_no_basis_rather_than_a_guess():
    _, sales = holdings.replay([t("2026-01-02", "X", 2, -2000), t("2026-03-02", "X", -5, 6000)])
    assert sales[0]["gain"] == 400 and sales[1] == {**sales[1], "quantity": 3, "basis": None, "gain": None,
                                                     "basis_known": False, "proceeds": 3600}


def test_positions_value_at_the_price_on_file_or_the_last_trade_price():
    trades = [t("2026-01-02", "X", 10, -10000), t("2026-01-02", "Y", 2, -5000)]
    series = holdings.price_series([("X", "2026-02-01", 1500), ("X", "2026-03-01", 1800)])
    pos = {p["symbol"]: p for p in holdings.positions(trades, series, "2026-02-15")}
    assert pos["X"]["value"] == 15000 and pos["X"]["unrealized"] == 5000 and pos["X"]["price_date"] == "2026-02-01"
    assert pos["Y"]["price"] == 2500 and pos["Y"]["price_estimated"]
    assert holdings.value_on(trades, series, "2026-03-05") == 18000 + 5000
    assert holdings.value_on(trades, series, "2025-12-31") == 0


def test_money_in_comes_first_on_a_day_so_the_running_balance_does_not_dip():
    rows = ledger.build_ledger([{"id": "s", "date": "2026-11-01", "value": 0, "note": None}], [
        {"id": "buy", "date": "2026-11-06", "amount": -2763_92},
        {"id": "dep", "date": "2026-11-06", "amount": 5000_00}])
    txns = [r for r in rows if r["kind"] == "txn"]
    assert [r["id"] for r in txns] == ["dep", "buy"] and min(r["balance"] for r in txns) >= 0


# ── import, balances, taxes ───────────────────────────────────────────────────

@pytest.fixture
def broker(app):
    a = Account(name="Individual Brokerage", type="brokerage", institution="Example Broker", current_balance=0,
                last_updated_date="2025-01-01")
    db.session.add(a)
    db.session.commit()
    return a


def _import(client, broker):
    b = upload(client, "brokerage-activity.csv")
    assert b["status"] == "review", b.get("error")
    client.patch(f"/api/imports/{b['id']}", json={"account_id": broker.id})
    b = client.get(f"/api/imports/{b['id']}").get_json()
    res = client.post(f"/api/imports/{b['id']}/commit", json={})
    assert res.status_code == 200, res.get_json()
    return b


def test_a_broker_export_reads_trades_dividends_and_transfers(client, broker):
    b = _import(client, broker)
    rows = [r for r in b["rows"] if r["target"] == "change_event"]
    by = {(r["date"], r["trade"]["kind"] if r["trade"] else None): r for r in rows}
    assert by[("2026-11-06", "transfer")]["category"] == "transfer"          # ACH: from your bank, not income
    assert by[("2026-11-20", "dividend")]["category"] == "interest"
    assert by[("2025-06-02", "shares_in")]["amount"] == 0 and by[("2025-06-02", "shares_in")]["action"] == "import"
    assert all(r["action"] == "import" for r in rows)

    buys = ChangeEvent.query.filter(ChangeEvent.quantity.isnot(None)).order_by(ChangeEvent.date).all()
    assert [(c.date, c.symbol, c.quantity, c.amount) for c in buys] == [
        ("2025-03-03", "ACME", 5, -20000), ("2025-06-02", "ACME", 5, 0),
        ("2026-11-06", "ACME", 4, -10000), ("2026-11-24", "ACME", -4, 12000)]
    div = ChangeEvent.query.filter_by(date="2026-11-20").one()
    assert (div.symbol, div.quantity, div.tax_treatment) == ("ACME", None, "dividend_ordinary")


def test_the_account_is_worth_its_cash_plus_its_shares(client, broker):
    _import(client, broker)
    db.session.add(PricePoint(ticker="ACME", date="2026-12-05", price=3000, source="fetched"))
    db.session.commit()
    data = client.get("/api/balances?today=2026-12-08").get_json()
    row = next(r for r in data["rows"] if r["id"] == broker.id)
    cash = 500_00 - 200_00 + 1000_00 - 100_00 + 2_50 + 2 + 120_00
    assert row["cash"] == cash and row["holdings_value"] == 300_00 and row["value"] == cash + 300_00
    assert row["has_holdings"]
    assert data["totals"]["cash"] == cash and data["totals"]["assets"] == 300_00

    h = client.get(f"/api/balances/{broker.id}/holdings?today=2026-12-08").get_json()
    acme = h["positions"][0]
    assert (acme["symbol"], acme["shares"], acme["cost"], acme["value"], acme["unrealized"]) == \
        ("ACME", 10, 220_00, 300_00, 80_00)
    assert h["realized"] == 40_00 and h["income"] == 2_50 and h["total"] == cash + 300_00
    assert h["sales"][0]["term"] == "long" and h["sales"][0]["acquired"] == "2025-03-03"

    led = client.get(f"/api/balances/{broker.id}/ledger?today=2026-12-08").get_json()
    sell = next(e for e in led["entries"] if e["kind"] == "txn" and e.get("quantity") == -4)
    assert sell["symbol"] == "ACME" and led["current"] == cash



def test_net_worth_history_counts_the_shares_as_assets_like_the_totals(client, broker):
    _import(client, broker)
    db.session.add(PricePoint(ticker="ACME", date="2026-12-05", price=3000, source="fetched"))
    db.session.commit()
    totals = client.get("/api/balances?today=2026-12-08").get_json()["totals"]
    last = client.get("/api/net-worth/history?months=2&today=2026-12-08").get_json()["series"][-1]
    assert (last["cash"], last["assets"]) == (totals["cash"], totals["assets"]) == (totals["cash"], 300_00)
    assert last["net_worth"] == totals["net_worth"]
    # Each box on the chart keeps its own part of the account.
    only_cash = client.get("/api/net-worth/history?months=2&types=cash&today=2026-12-08").get_json()["series"][-1]
    only_assets = client.get("/api/net-worth/history?months=2&types=asset&today=2026-12-08").get_json()["series"][-1]
    assert (only_cash["cash"], only_cash["assets"]) == (totals["cash"], 0)
    assert (only_assets["cash"], only_assets["assets"]) == (0, 300_00)

def test_sales_and_dividends_count_on_taxes(client, broker):
    _import(client, broker)
    s = client.get("/api/taxes/summary?year=2026").get_json()
    labels = {g["label"]: g for g in s["item_groups"]}
    assert labels["Sell 4 ACME"]["total"] == 40_00 and labels["Sell 4 ACME"]["treatment_label"].endswith("long-term gain")
    assert any(g["total"] == 2_50 and "ordinary" in g["treatment_label"] for g in s["item_groups"])
    assert not any("ACH" in g["label"] for g in s["item_groups"])


def test_earlier_imports_get_their_shares_read_once(client, broker, app):
    _import(client, broker)
    # As if imported before the broker reader: no shares, keyword categories, no marker.
    for c in ChangeEvent.query.all():
        c.symbol, c.quantity, c.tax_treatment = None, None, None
        if c.description == "ACH Deposit":
            c.category = "other_income"
    batch = ImportBatch.query.one()
    mp = dict(batch.mapping)
    mp.pop("broker", None)
    batch.mapping = mp
    db.session.commit()

    from importer.brokerage import backfill
    assert backfill() == 8
    assert {c.category for c in ChangeEvent.query.filter_by(description="ACH Deposit")} == {"transfer"}
    assert ChangeEvent.query.filter(ChangeEvent.quantity.isnot(None)).count() == 4
    assert backfill() == 0  # done once


# ── prices ────────────────────────────────────────────────────────────────────

def test_prices_are_fetched_from_the_first_trade_and_never_replace_a_typed_in_one(client, broker):
    _import(client, broker)
    db.session.add(PricePoint(ticker="ACME", date="2026-12-01", price=9999))  # typed in
    db.session.commit()
    asked = []

    def fake(sym, start, end):
        asked.append((sym, start, end))
        return [("2025-03-03", 4000), ("2026-12-01", 2900), ("2026-12-04", 3100)]

    r = prices.update_prices("2026-12-08", fetch=fake)
    assert r["updated"] == 2 and r["symbols"] == ["ACME"] and asked == [("ACME", "2025-02-24", "2026-12-08")]
    assert PricePoint.query.filter_by(ticker="ACME", date="2026-12-01").one().price == 9999
    # Next run asks only for what's missing.
    asked.clear()
    prices.update_prices("2026-12-08", fetch=lambda s, a, b: asked.append((a, b)) or [])
    assert asked == [("2025-02-24", "2025-03-02"), ("2026-12-05", "2026-12-08")]


def test_a_cusip_is_not_sent_to_the_quote_service(app, broker):
    db.session.add(ChangeEvent(date="2026-01-02", description="x", amount=-100, account_id=broker.id,
                               change_type="imported", symbol="458140100", quantity=1))
    db.session.commit()
    r = prices.update_prices("2026-01-05", fetch=lambda *a: pytest.fail("should not fetch"))
    assert r["skipped"] == ["458140100"]
