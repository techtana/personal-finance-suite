"""Your investments against an index fund: money in, both values, fetching and the API."""

import io
import urllib.error

import pytest

import prices
from engine import benchmark as B
from engine.holdings import account_trades, price_series
from models import Account, Asset, ChangeEvent, IndexPrice, PricePoint, db

TODAY = "2026-12-30"


def ch(day, symbol, quantity, dollars, account="a"):
    return {"id": f"{day}{symbol}{quantity}{dollars}", "date": day, "symbol": symbol, "quantity": quantity,
            "amount": round(dollars * 100), "account_id": account, "change_type": "imported"}


def fund(*points):
    return {"SPY": [(d, c, v) for d, c, v in points]}


FLAT = fund(("2024-01-01", 100.0, 0), (TODAY, 100.0, 0))
DOUBLED = fund(("2024-01-01", 100.0, 0), ("2025-01-01", 100.0, 0), (TODAY, 200.0, 0))


def run(changes, points, funds=FLAT, assets=()):
    return B.compare(account_trades(changes, TODAY), B.income_events(changes, TODAY), list(assets),
                     price_series(points), funds, TODAY)


def spy(r):
    return next(f for f in r["funds"] if f["symbol"] == "SPY")


def test_same_money_same_days():
    r = run([ch("2024-01-02", "ABC", 10, -1000), ch("2025-06-02", "ABC", 10, -2000)], [("ABC", TODAY, 150_00)], DOUBLED)
    assert r["money_in"] == 3000_00 and r["yours"]["value"] == 3000_00
    assert spy(r)["value"] == 6000_00 and spy(r)["difference"] == -3000_00 and spy(r)["verdict"] == "behind"
    assert r["yours"]["yearly"] == pytest.approx(0, abs=1e-4) and spy(r)["yearly"] > 0.3
    assert r["series"][0]["date"] == "2024-01-31" and r["series"][-1]["date"] == TODAY


def test_the_index_itself_ties_with_the_index():
    changes = [ch("2024-01-02", "SPY", 10, -1000)]
    r = run(changes, [("SPY", "2024-01-02", 100_00), ("SPY", TODAY, 200_00)], DOUBLED)
    assert spy(r)["difference"] == 0 and spy(r)["verdict"] == "same"


def test_switching_stocks_adds_no_money_and_a_sale_is_not_a_loss():
    changes = [ch("2024-01-02", "ABC", 10, -1000), ch("2025-01-02", "ABC", -10, 1500), ch("2025-01-02", "XYZ", 5, -1200)]
    r = run(changes, [("XYZ", TODAY, 300_00)])
    assert r["money_in"] == 1000_00
    assert r["yours"]["shares"] == 1500_00 and r["yours"]["idle"] == 300_00 and r["yours"]["value"] == 1800_00


def test_dividends_count_on_both_sides():
    changes = [ch("2024-01-02", "ABC", 10, -1000), ch("2024-06-02", "ABC", None, 50), ch("2024-06-03", "ABC", 0.5, -50),
               ch("2024-06-02", "NEVER", None, 999)]  # paid by shares whose purchase isn't known: left out
    r = run(changes, [("ABC", TODAY, 100_00)],
            fund(("2024-01-01", 100.0, 0), ("2024-06-01", 100.0, 5.0), (TODAY, 100.0, 0)))
    assert r["money_in"] == 1000_00 and r["yours"]["value"] == 1050_00 and r["yours"]["idle"] == 0
    assert spy(r)["value"] == 1050_00


@pytest.mark.parametrize("before", [100_00, 50_00], ids=["prices from before the split", "restated prices"])
def test_splits_with_either_kind_of_stored_price(before):
    changes = [ch("2024-01-02", "ABC", 10, -1000), ch("2025-01-15", "ABC", 10, 0)]
    r = run(changes, [("ABC", "2024-01-02", before), ("ABC", "2025-01-14", before), ("ABC", "2025-01-15", 50_00),
                      ("ABC", TODAY, 60_00)])
    assert r["money_in"] == 1000_00 and r["yours"]["value"] == 1200_00
    assert next(p for p in r["series"] if p["date"] == "2024-12-31")["yours"] == 1000_00


def test_moving_shares_between_brokers_is_not_new_money():
    changes = [ch("2024-01-02", "ABC", 10, -1000), ch("2025-01-02", "ABC", -10, 0), ch("2025-01-03", "ABC", 10, 0, "b")]
    r = run(changes, [("ABC", "2025-01-02", 130_00), ("ABC", TODAY, 140_00)])
    assert r["money_in"] == 1000_00 and r["yours"]["value"] == 1400_00 and not r["unseen"]


def test_what_is_not_known_is_left_out_and_named():
    changes = [ch("2024-01-02", "ABC", 1, -100), ch("2024-02-02", "OLD", -5, 5000), ch("2024-03-01", "GIFT", 3, 0)]
    r = run(changes, [])
    assert r["money_in"] == 100_00 and r["yours"]["value"] == 100_00
    assert r["unseen"] == ["OLD"] and r["unpriced"] == ["GIFT"] and r["estimated"] == ["ABC"]


def test_a_sale_of_more_than_was_seen_counts_only_the_known_part():
    r = run([ch("2024-01-02", "ABC", 5, -500), ch("2024-02-02", "ABC", -10, 1200)], [])
    assert r["yours"]["value"] == 600_00 and r["unseen"] == ["ABC"]


def test_funds_without_enough_history_say_why():
    r = run([ch("2005-01-03", "ABC", 1, -100)], [("ABC", TODAY, 100_00)], {})
    by = {f["symbol"]: f for f in r["funds"]}
    assert not any(f["available"] for f in r["funds"])
    assert "didn't exist" in by["VT"]["reason"] and "fetched" in by["SPY"]["reason"]


def test_securities_tracked_by_value_and_nothing_at_all():
    asset = {"name": "Bond fund", "date": "2024-01-02", "cost": 1000_00, "value_on": lambda iso: 1100_00}
    r = run([], [], DOUBLED, [asset])
    assert r["money_in"] == 1000_00 and r["yours"]["assets"] == 1100_00 and spy(r)["value"] == 2000_00
    assert run([], []) is None


def test_no_yearly_figure_under_a_year():
    r = run([ch("2026-10-01", "ABC", 1, -100)], [("ABC", TODAY, 150_00)])
    assert r["yours"]["yearly"] is None


# ── Fetching and the API ──────────────────────────────────────────────────────

@pytest.fixture
def broker(app):
    a = Account(name="Broker", type="brokerage", institution="X", current_balance=0, last_updated_date="2024-01-01")
    db.session.add_all([a, Account(name="401k", type="retirement_401k", institution="E", current_balance=5000_00,
                                   last_updated_date="2024-01-01")])
    db.session.flush()
    db.session.add(ChangeEvent(date="2024-01-02", description="Buy", amount=-1000_00, account_id=a.id,
                               change_type="imported", symbol="ABC", quantity=10.0))
    db.session.commit()
    return a


def test_fetch_is_complete_then_incremental_then_restated_after_a_split(broker):
    asked = []

    def fake(scale=1.0):
        def fetch(sym, a, b):
            asked.append((sym, a, b))
            return [(d, c * scale, 0.0) for d, c in (("2023-12-29", 100.0), ("2024-01-02", 101.0), ("2024-01-03", 102.0),
                                                     ("2024-01-04", 103.0)) if a <= d <= b]
        return fetch

    assert prices.update_index_funds("2024-01-03", fake())["updated"] == 9
    assert asked[0] == ("SPY", "2023-12-26", "2024-01-03")
    asked.clear()
    assert prices.update_index_funds("2024-01-04", fake())["updated"] == 3
    assert len(asked) == 3 and asked[0][1] == "2023-12-27"
    asked.clear()
    prices.update_index_funds("2024-01-04", fake(0.5))
    assert len(asked) == 6
    assert db.session.get(IndexPrice, ("SPY", "2023-12-29")).close == 50.0


def test_nothing_is_fetched_without_investments(app):
    assert prices.update_index_funds(TODAY, lambda *a: pytest.fail("should not fetch"))["updated"] == 0


def test_api(client, broker):
    before = client.get("/api/index-comparison?today=" + TODAY).get_json()["comparison"]
    assert before["left_out"] == ["401k"] and not before["funds"][0]["available"]
    db.session.add_all([IndexPrice(symbol="SPY", date="2024-01-02", close=100.0, dividend=0.0),
                        IndexPrice(symbol="SPY", date=TODAY, close=150.0, dividend=0.0)])
    db.session.commit()
    after = client.get("/api/index-comparison?today=" + TODAY).get_json()["comparison"]
    assert after["funds"][0]["value"] == 1500_00 and after["yours"]["value"] == 1000_00
    assert "/index-comparison" in client.get("/then-vs-now").get_data(as_text=True)


def test_api_without_investments(client):
    db.session.add(Asset(name="House", category="property", current_value=1, cost_basis=1, acquired_date="2020-01-01"))
    db.session.commit()
    assert client.get("/api/index-comparison").get_json() == {"comparison": None}


# ── Share prices of a stock bought right after it was listed ──────────────────

def test_a_failing_early_range_does_not_hold_back_new_prices(broker):
    db.session.add(PricePoint(ticker="ABC", date="2024-01-02", price=100, source="fetched"))
    db.session.commit()

    def fetch(sym, a, b):
        if b < "2024-01-02":
            raise prices.PriceError("quote service answered 500")
        return [("2024-01-03", 120)]

    r = prices.update_prices("2024-01-03", fetch=fetch)
    assert r["updated"] == 1 and "ABC" in r["errors"] and r["symbols"] == []
    assert PricePoint.query.filter_by(ticker="ABC", date="2024-01-03").one().price == 120


@pytest.mark.parametrize("body, empty", [(b"Data doesn't exist for startDate = 1, endDate = 2", True), (b"Bad range", False)])
def test_days_before_a_listing_are_no_prices_not_an_error(monkeypatch, body, empty):
    def refuse(*a, **k):
        raise urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr(prices.urllib.request, "urlopen", refuse)
    if empty:
        assert prices.fetch_closes("HOOD", "2021-07-23", "2021-07-28") == []
    else:
        with pytest.raises(prices.PriceError):
            prices.fetch_closes("HOOD", "2021-07-23", "2021-07-28")


def test_a_price_saved_before_the_close_is_corrected_once(broker):
    def point(day, price, created, source="fetched"):
        db.session.add(PricePoint(ticker="ABC", date=day, price=price, source=source, created_at=created))

    point("2023-12-26", 90, "2024-01-09")   # the start of the history, already there
    point("2024-01-03", 100, "2024-01-03")  # saved that day: may not be the close
    point("2024-01-04", 100, "2024-01-04", None)  # typed in
    point("2024-01-05", 100, "2024-01-06")  # saved the day after: is the close
    point("2024-01-08", 100, "2024-01-08")  # the stock split since: the service halved it
    point("2024-01-09", 100, "2024-01-09")  # no close yet
    db.session.commit()
    asked = []

    def fetch(sym, a, b):
        asked.append((a, b))
        return [(d, c) for d, c in (("2024-01-03", 103), ("2024-01-04", 104), ("2024-01-05", 105), ("2024-01-08", 50))
                if a <= d <= b]

    assert prices.update_prices("2024-01-09", fetch=fetch)["updated"] == 1
    assert asked == [("2024-01-03", "2024-01-09")]
    db.session.expire_all()
    saved = {p.date: p.price for p in PricePoint.query.filter_by(ticker="ABC")}
    assert saved == {"2023-12-26": 90, "2024-01-03": 103, "2024-01-04": 100, "2024-01-05": 100, "2024-01-08": 100,
                     "2024-01-09": 100}
    asked.clear()
    prices.update_prices("2024-01-09", fetch=fetch)
    assert asked == [("2024-01-09", "2024-01-09")]  # only the one still without a close


@pytest.mark.parametrize("old, new", [(0, 1), (1, 0)])
def test_a_price_that_rounds_to_nothing_is_corrected_too(broker, old, new):
    db.session.add(PricePoint(ticker="ABC", date="2024-01-03", price=old, source="fetched", created_at="2024-01-03"))
    db.session.commit()
    assert prices.update_prices("2024-01-03", fetch=lambda *a: [("2024-01-03", new)])["updated"] == 1


@pytest.mark.parametrize("saved, service, kept", [
    (21, 624, True), (23, 237, True), (7210, 3650, True), (9000, 6200, True),   # 1:30, 1:10, 2:1, 3:2 with that day's moves
    (545, 669, False), (27610, 24205, False)])                                    # just a volatile day
def test_a_split_after_the_price_was_saved_is_not_a_correction(broker, saved, service, kept):
    db.session.add(PricePoint(ticker="ABC", date="2024-01-03", price=saved, source="fetched", created_at="2024-01-03"))
    db.session.commit()
    prices.update_prices("2024-01-03", fetch=lambda *a: [("2024-01-03", service)])
    assert PricePoint.query.filter_by(ticker="ABC").one().price == (saved if kept else service)
