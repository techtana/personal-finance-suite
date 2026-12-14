"""Where you stand: cost of living, liquid vs long-term net worth, and runway (engine.security, /api/position)."""

from engine import security as S
from models import Account, Asset, ChangeEvent, Loan, db


def month_total(month, spending, complete=True, income=0):
    return {"month": month, "has_actuals": True, "complete": complete, "actual_spending": spending,
            "actual_income": income, "planned_spending": 0, "planned_income": 0}


def ent(type_, kind, current, negative=False, name="x"):
    return {"type": type_, "kind": kind, "current": current, "negative": negative, "name": name}


# ── Net worth split ──────────────────────────────────────────────────────────

def test_liquid_is_what_can_be_spent_soon_and_cards_come_off_it():
    nw = S.split_net_worth([
        ent("cash", "checking", 1_000_00), ent("cash", "brokerage", 5_000_00),
        ent("cash", "credit_card", 300_00, negative=True), ent("asset", "etf", 2_000_00),
        ent("cash", "retirement_401k", 50_000_00), ent("asset", "property", 400_000_00),
        ent("liability", "mortgage", 300_000_00, negative=True),
    ])
    assert nw["liquid"]["net"] == 1_000_00 + 5_000_00 + 2_000_00 - 300_00
    assert nw["liquid"]["owe"] == 300_00
    assert nw["long_term"]["net"] == 50_000_00 + 400_000_00 - 300_000_00
    assert nw["net_worth"] == nw["liquid"]["net"] + nw["long_term"]["net"]


# ── Cost of living ───────────────────────────────────────────────────────────

def test_projection_repeats_last_years_month_and_skips_partial_months():
    totals = [month_total(f"2026-{m:02d}", 3_000_00) for m in range(1, 12)]
    totals[0] = month_total("2026-01", 6_000_00)             # an expensive January
    totals[10] = month_total("2026-11", 100_00, complete=False)  # imports stop mid-November
    totals.append(month_total("2026-12", 50_00, complete=False))  # this month: never counted
    col = S.cost_of_living(totals, "2026-12")
    assert col["basis"] == "actual" and col["months_counted"] == 10
    proj = {p["month"]: p for p in col["projected"]}
    assert [p["month"] for p in col["projected"]][0] == "2027-01" and len(col["projected"]) == 12
    assert proj["2027-01"]["spending"] == 6_000_00 and proj["2027-01"]["from"] == "last_year"
    average = (6_000_00 + 9 * 3_000_00) // 10
    assert col["monthly_average"] == average
    assert proj["2027-11"] == {"month": "2027-11", "spending": average, "from": "average"}
    assert col["projected_year"] == 6_000_00 + 9 * 3_000_00 + 2 * average
    assert col["last_12_months"] is None  # only ten complete months
    assert not next(r for r in col["recent"] if r["month"] == "2026-11")["complete"]


def test_without_imports_the_plan_stands_in():
    totals = [{"month": f"2026-{m:02d}", "has_actuals": False, "complete": False, "actual_spending": None,
               "planned_spending": 2_000_00, "planned_income": 5_000_00} for m in range(1, 13)]
    col = S.cost_of_living(totals, "2026-12")
    assert col["basis"] == "plan" and col["monthly_average"] == 2_000_00 and col["projected_year"] == 24_000_00


def test_nothing_to_measure_gives_no_runway():
    out = S.summary([ent("cash", "checking", 1_000_00)], [], "2026-12")
    assert out["cost_of_living"]["basis"] == "none"
    assert out["runway"]["liquid_years"] is None and out["runway"]["level"] is None


# ── Runway ───────────────────────────────────────────────────────────────────

def test_runway_in_years_of_projected_spending_with_a_level():
    totals = [month_total(f"2026-{m:02d}", 4_000_00) for m in range(1, 13)]
    out = S.summary([ent("cash", "savings", 24_000_00), ent("cash", "retirement_ira", 120_000_00)], totals, "2026-12")
    # December 2026 is this month, so it's left out and replaced by the average.
    assert out["cost_of_living"]["projected_year"] == 48_000_00
    assert out["runway"]["liquid_years"] == 0.5 and out["runway"]["liquid_months"] == 6.0
    assert out["runway"]["total_years"] == 3.0
    assert out["runway"]["level"]["key"] == "cushion"
    assert S.level(0.1)["key"] == "thin" and S.level(1)["key"] == "secure" and S.level(30)["key"] == "independent"
    assert S.runway(-5, 100) == 0


# ── API ──────────────────────────────────────────────────────────────────────

def test_position_api_uses_imported_spending_and_leaves_transfers_out(app, client):
    chk = Account(name="Checking", type="checking", institution="Bank", current_balance=1_200_000,
                  last_updated_date="2026-12-01")
    k = Account(name="401k", type="retirement_401k", institution="Employer", current_balance=6_000_000,
                last_updated_date="2026-12-01")
    db.session.add_all([chk, k, Asset(name="House", category="property", current_value=50_000_000,
                                      last_updated_date="2026-12-01"),
                        Loan(name="Mortgage", type="mortgage", institution="Bank", original_balance=40_000_000,
                             current_balance=30_000_000, interest_rate=600, monthly_payment=200_000,
                             start_date="2020-01-01", payoff_date="2050-01-01")])
    db.session.flush()
    for m in range(1, 12):
        for day, amount, cat in ((2, -150_000, "housing"), (15, -50_000, "groceries"),
                                 (20, -500_000, "transfer"), (22, -300_000, "investment"), (28, 600_000, "salary")):
            db.session.add(ChangeEvent(date=f"2026-{m:02d}-{day:02d}", description="x", amount=amount, category=cat,
                                       account_id=chk.id, change_type="imported"))
    db.session.add(ChangeEvent(date="2026-12-02", description="x", amount=-1_000, category="groceries",
                               account_id=chk.id, change_type="imported"))
    db.session.commit()

    res = client.get("/api/position?today=2026-12-15")
    assert res.status_code == 200
    body = res.get_json()
    col = body["cost_of_living"]
    assert col["basis"] == "actual"
    assert col["monthly_average"] == 200_000  # rent + groceries; transfers and buying shares are not spending
    assert col["projected_year"] == 12 * 200_000
    nw = body["net_worth"]
    assert nw["liquid"]["net"] > 0 and nw["long_term"]["net"] == 6_000_000 + 50_000_000 - 30_000_000
    assert body["runway"]["liquid_years"] == round(nw["liquid"]["net"] / (12 * 200_000), 2)
    assert body["runway"]["level"]["key"] in {k for _, k, _ in S.LEVELS}


def test_position_api_on_an_empty_database(client):
    body = client.get("/api/position").get_json()
    assert body["cost_of_living"]["basis"] == "none" and body["net_worth"]["net_worth"] == 0
    assert body["runway"]["liquid_years"] is None


def test_overview_page_has_the_section(client):
    assert "Where you stand" in client.get("/overview").get_data(as_text=True)


# ── Shared price history ─────────────────────────────────────────────────────

def test_shared_price_history_follows_every_kind_of_change(app):
    """Each check is a new request: within one request the answer is memoized on purpose."""
    from api import _data
    from models import PricePoint

    def latest(today):
        with app.test_request_context("/"):
            return _data.latest_prices(today)

    db.session.add(PricePoint(ticker="ABC", date="2026-01-02", price=1000))
    db.session.commit()
    assert latest("2026-12-15") == {"ABC": 1000}
    with app.test_request_context("/"):
        first = _data.price_history()
    with app.test_request_context("/"):
        assert _data.price_history() is first  # built once, shared between requests

    p = PricePoint.query.first()
    p.price = 1250
    db.session.commit()
    assert latest("2026-12-15") == {"ABC": 1250}

    db.session.add(PricePoint(ticker="xyz", date="2026-03-01", price=500))
    db.session.commit()
    assert latest("2026-12-15") == {"ABC": 1250, "XYZ": 500}
    assert latest("2026-02-01") == {"ABC": 1250}  # nothing for XYZ yet

    PricePoint.query.filter_by(ticker="xyz").delete()  # bulk: no ORM events
    db.session.commit()
    assert latest("2026-12-15") == {"ABC": 1250}
