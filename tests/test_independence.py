"""Financial independence: the target, who the page is shown to, and the API."""

import pytest

from engine import independence as fi
from models import Account, Rule, Settings, db


def calc(**inputs):
    return fi.calculate(fi.with_defaults(inputs))


def usd(cents):
    return round(cents / 100)


# ── The calculation ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("children, parents, tier, net, target", [
    (0, 0, "baseline", 50_000, 1_428_571), (1, 0, "baseline", 78_000, 2_228_571),
    (2, 0, "upper_middle", 146_000, 4_171_429), (1, 1, "baseline", 120_000, 3_428_571),
    (2, 2, "baseline", 190_000, 5_428_571), (2, 2, "upper_middle", 314_000, 8_971_429),
])
def test_tax_free_targets_match_the_specification(children, parents, tier, net, target):
    r = calc(num_children=children, num_adult_dependents=parents, care_tier=tier)
    assert usd(r["year_1_net_spending"]) == net and usd(r["required_principal"]) == target


def test_pretax_target_is_close_to_the_specification_with_a_state_rate():
    r = calc(account_type="traditional", state_rate=0.024)  # the spec's table doesn't say which rate it used
    assert usd(r["required_principal"]) == pytest.approx(1_596_286, rel=0.001)


def test_pretax_withdrawal_worked_by_hand():
    p = fi.with_defaults({"account_type": "traditional"})
    # $54,340.91: less the $16,100 deduction, 10% to $12,400 and 12% above = $4,340.91
    assert usd(fi.tax_on(5_434_091, "traditional", p, fi.NOBODY)) == 4_341
    assert usd(fi.gross_for(5_000_000, p, fi.NOBODY)) == 54_341


@pytest.mark.parametrize("account", ["traditional", "taxable_brokerage"])
@pytest.mark.parametrize("net", [10_000_00, 80_000_00, 250_000_00, 2_000_000_00])
def test_the_withdrawal_leaves_exactly_the_spending(account, net):
    p = fi.with_defaults({"account_type": account, "state_rate": 0.093, "cost_basis_ratio": 0.0, "num_children": 2})
    dep = fi.dependents_in(p, 0)
    gross = fi.gross_for(net, p, dep)
    assert 0 <= gross - fi.tax_on(gross, account, p, dep) - net <= 1


def test_credits_and_head_of_household():
    p = fi.with_defaults({"account_type": "traditional", "num_children": 2, "children_ages": [5, 18]})
    dep = fi.dependents_in(p, 0)
    assert fi.status_for(p, dep) == "hoh" and (dep["under_17"], dep["other"]) == (1, 1)
    married = {**p, "filing_status": "mfj"}
    assert fi.status_for(married, dep) == "mfj"

    def tax(amount, who):
        return fi.tax_on(amount, "traditional", married, who)

    # $2,200 + $500 off, never below zero, gone once income is far enough over the threshold
    assert tax(100_000_00, fi.NOBODY) - tax(100_000_00, dep) == 2_700_00
    assert tax(33_000_00, dep) == 0
    assert tax(600_000_00, fi.NOBODY) == tax(600_000_00, dep)


def test_limited_support_ends_on_time_and_keeps_the_safe_rate():
    inputs = {"num_children": 1, "children_ages": [20], "num_adult_dependents": 1, "adult_support_years": 5}
    r = calc(dependent_horizon_mode="finite", **inputs)
    assert [(q["children"], q["adults"]) for q in r["projection"][:6]] == [(1, 1)] * 3 + [(0, 1)] * 2 + [(0, 0)]
    alone, for_good = calc()["required_principal"], calc(**inputs)["required_principal"]
    assert alone < r["required_principal"] < for_good
    assert r["at_expected_return"] < r["required_principal"]
    assert r["projection"][-1]["real_balance"] >= alone  # what's left still carries you


@pytest.mark.parametrize("horizon, rate", [("perpetual", 0.035), ("30_year", 0.04)])
def test_a_high_return_never_lowers_the_target(horizon, rate):
    for mode in ("perpetual", "finite"):
        r = calc(nominal_return=0.12, horizon_type=horizon, dependent_horizon_mode=mode)
        assert r["required_principal"] == round(5_000_000 / rate)


def test_cash_taxes_all_interest_before_inflation():
    p = fi.with_defaults({"asset_class": "cash", "account_type": "taxable_brokerage"})
    r = fi.calculate(p)
    assert p["nominal_return"] == 0.045
    target, interest = r["required_principal"], r["required_principal"] * 0.045
    left = interest - fi.tax_on(round(interest), "interest", p, fi.NOBODY) - target * 0.025
    assert left == pytest.approx(5_000_000, abs=200)
    assert r["swr_real"] < 0.02
    assert calc(asset_class="cash", nominal_return=0.02)["status"] == "unsustainable"
    assert calc(asset_class="cash", account_type="taxable_brokerage", nominal_return=0.025)["status"] == "unsustainable"


def test_a_low_return_is_said_to_run_out():
    p = fi.with_defaults({"nominal_return": 0.03})
    r = fi.calculate(p)
    assert 20 < r["runs_out_year"] < 50 and r["projection"][-1]["real_balance"] == 0
    assert any("runs out in year" in w for w in fi.notes(p, r)[0])


@pytest.mark.parametrize("bad", [{"num_children": -1}, {"nominal_return": "nan"}, {"account_type": "x"},
                                 {"children_ages": [40]}, {"children_ages": 5}, {"base_self_spending": 0}])
def test_bad_inputs_are_named(bad):
    cleaned, errors = fi.clean_inputs(bad)
    assert errors and not cleaned


# ── Who it is for ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("currency, investing, months, shown", [
    ("USD", True, 12, True), ("USD", True, None, True), ("USD", True, 1, False), ("USD", False, 12, False),
    ("THB", True, 12, False),
])
def test_relevance(currency, investing, months, shown):
    assert fi.relevance(currency, investing, months)["shown"] is shown


def menu(client, path="/overview"):
    return 'href="/independence"' in client.get(path).get_data(as_text=True)


def test_menu_follows_the_data_until_the_user_chooses(client, accounts):
    assert menu(client)  # the sample accounts include a 401(k)
    assert client.patch("/api/independence/profile", json={"show": "off"}).status_code == 200
    assert not menu(client)
    assert client.get("/independence").status_code == 200  # still opens
    client.patch("/api/independence/profile", json={"show": "auto"})
    assert menu(client)


def test_hidden_without_investments_but_can_be_switched_on(client):
    auto = client.get("/api/analyses").get_json()["independence"]
    assert auto["shown"] is False and auto["auto"]["reason"]
    assert not menu(client)
    client.patch("/api/independence/profile", json={"show": "on"})
    assert menu(client)


def test_hidden_while_a_cushion_is_being_built(client):
    db.session.add_all([
        Account(name="Checking", type="checking", institution="B", current_balance=100_000, last_updated_date="2026-11-01"),
        Account(name="401k", type="retirement_401k", institution="E", current_balance=900_000, last_updated_date="2026-11-01"),
        Rule(name="Rent", rule_type="expense", amount=200_000, frequency="monthly", start_date="2024-01-01"),
    ])
    db.session.commit()
    body = client.get("/api/analyses").get_json()["independence"]
    assert not body["shown"] and "three months" in body["auto"]["reason"]


# ── API ───────────────────────────────────────────────────────────────────────

def test_defaults_come_from_the_users_records(client, accounts):
    client.patch("/api/taxes/profile", json={"filing_status": "mfj", "state_rate": 500, "age": 40})
    d = client.get("/api/independence").get_json()
    assert d["inputs"]["account_type"] == "traditional" and d["inputs"]["filing_status"] == "mfj"
    assert d["inputs"]["state_rate"] == 0.05 and d["sources"]["state_rate"] == "your tax profile"
    assert d["savings"] == 400000 + 1800000 + 4500000
    assert d["years_until"] == 20 and d["target_then"] > d["result"]["required_principal"]


def test_what_if_is_not_saved_and_saving_is(client):
    body = {"inputs": {"base_self_spending": 80_000_00, "num_children": 1}}
    what_if = client.post("/api/independence/calculate", json=body).get_json()
    assert what_if["result"]["year_1_net_spending"] == 108_000_00
    assert client.get("/api/independence").get_json()["saved"] == {}
    client.patch("/api/independence/profile", json={"show": "on"})
    assert client.patch("/api/independence/profile", json=body).status_code == 200
    saved = client.get("/api/independence").get_json()
    assert saved["result"] == what_if["result"] and saved["show"] == "on"
    # ...and it travels in an exported backup
    exported = client.get("/api/export").get_json()
    Settings.query.first().independence = {}
    db.session.commit()
    assert client.post("/api/import", json=exported).status_code == 200
    assert client.get("/api/independence").get_json()["saved"] == body["inputs"]


def test_bad_input_is_refused(client):
    r = client.post("/api/independence/calculate", json={"inputs": {"num_children": 99}})
    assert r.status_code == 422 and "Children" in r.get_json()["error"]
    assert client.patch("/api/independence/profile", json={"show": "maybe"}).status_code == 422
