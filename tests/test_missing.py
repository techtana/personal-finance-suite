"""Recurring items the statements should show but don't (engine/missing.py), and the user's answers."""

from datetime import date, timedelta

import pytest

from engine.missing import check_items, merge_spans
from models import Account, ChangeEvent, ImportBatch, ImportRow, Rule, db
from tests.conftest import upload

TODAY = "2026-12-20"
YEAR = [("2026-01-01", "2026-12-15")]


def item(**kw):
    return {"id": "i", "name": "Netflix", "rule_type": "expense", "account_id": "a", "amount": 1599,
            "frequency": "monthly", "start_date": "2026-01-05", "end_date": None, "category": "subscriptions",
            "tax_treatment": None, "missing_ok": None, **kw}


def t(d, amount=-1599, description="NETFLIX.COM 866-579", category="subscriptions"):
    return {"date": d, "description": description, "amount": amount, "category": category}


def monthly(first, last, day=5, **kw):
    return [t(f"2026-{m:02d}-{day:02d}", **kw) for m in range(first, last + 1)]


def check(it, txns, spans=YEAR, today=TODAY):
    return check_items([it], {"a": txns}, {"a": spans}, today)[0]


# ── the basic question ────────────────────────────────────────────────────────

def test_present_every_month_is_seen():
    r = check(item(), monthly(1, 12))
    assert r["status"] == "seen" and r["missed"] == []


def test_stopped_item_is_missing_with_last_seen_and_a_suggested_end():
    r = check(item(), monthly(1, 9))
    assert r["status"] == "missing"
    assert r["missed"] == ["2026-10-05", "2026-11-05", "2026-12-05"]
    assert r["last_seen"] == {"date": "2026-09-05", "description": "NETFLIX.COM 866-579", "amount": -1599}
    assert r["suggested_end"] == "2026-09-05"


def test_never_seen_is_missing_without_a_suggested_end():
    r = check(item(), [t("2026-03-03", -8000, "GROCER", "groceries")])
    assert r["status"] == "missing" and r["last_seen"] is None and r["suggested_end"] is None


def test_a_payment_that_came_back_clears_the_earlier_misses():
    assert check(item(), monthly(1, 6) + monthly(11, 12))["status"] == "seen"


def test_payments_before_the_items_start_date_count_as_last_seen():
    """An import suggests a rule that starts at the next payment; the statement's own payments came before it."""
    r = check(item(start_date="2026-10-05"), monthly(6, 9))
    assert r["status"] == "missing" and r["last_seen"]["date"] == "2026-09-05"


# ── only what the statements cover ────────────────────────────────────────────

def test_no_statement_for_the_account_is_unknown():
    r = check_items([item()], {"a": monthly(1, 9)}, {"other": YEAR}, TODAY)[0]
    assert r["status"] == "unknown" and r["missed"] == []


def test_dates_no_statement_covers_are_not_missed():
    r = check(item(), monthly(1, 9), spans=[("2026-01-01", "2026-09-30")])
    assert r["status"] == "seen" and r["missed"] == []


def test_a_hole_between_statements_is_unknown_but_does_not_hide_later_misses():
    spans = [("2026-01-01", "2026-04-30"), ("2026-09-20", "2026-12-15")]
    r = check(item(), monthly(1, 4), spans)
    assert r["missed"] == ["2026-10-05", "2026-11-05", "2026-12-05"]


def test_a_date_near_the_end_of_a_statement_waits_for_the_next_one():
    # Due on the 5th, statement ends on the 8th: it may still post.
    r = check(item(), monthly(1, 10), spans=[("2026-01-01", "2026-12-08")])
    assert r["missed"] == ["2026-11-05"] and r["status"] == "late"


def test_neighbouring_statements_join_and_never_reach_past_today():
    assert merge_spans([("2026-02-02", "2026-02-27"), ("2026-01-01", "2026-01-29")], TODAY) == [("2026-01-01", "2026-02-27")]
    assert len(merge_spans([("2026-01-01", "2026-01-20"), ("2026-02-02", "2026-02-27")], TODAY)) == 2
    assert merge_spans([("2026-12-01", "2027-01-31"), ("2027-02-01", "2027-02-28")], TODAY) == [("2026-12-01", TODAY)]


# ── dates, amounts and descriptions that vary ─────────────────────────────────

def test_a_few_days_either_side_still_match():
    days = [5, 7, 2, 9, 4, 5, 8, 1, 6, 5, 3, 7]
    assert check(item(), [t(f"2026-{m:02d}-{d:02d}") for m, d in enumerate(days, 1)])["status"] == "seen"


def test_paid_mid_month_though_entered_as_the_first():
    it = item(name="Rent", amount=200000, start_date="2026-01-01", category="rent")
    pays = monthly(1, 12, day=14, amount=-200000, description="RENT PORTAL", category="rent")
    assert check(it, pays)["status"] == "seen"
    # The usual day is learned: a statement that ends on the 10th says nothing about a payment due on the 14th.
    r = check(it, pays[:10], spans=[("2026-01-01", "2026-12-10")])
    assert r["missed"] == ["2026-11-01"] and r["status"] == "late"


def test_a_bill_that_varies_matches_by_name():
    it = item(name="City Light", amount=9000, category=None)
    amounts = [21000, 18000, 12000, 8000, 5000, 4000, 4500, 5000, 6000, 9000, 14000, 20000]
    pays = [t(f"2026-{m:02d}-06", -a, "SEATTLE CITY LIGHT AUTOPAY", "utilities") for m, a in enumerate(amounts, 1)]
    assert check(it, pays)["status"] == "seen"


@pytest.mark.parametrize("name,category,amount,txn", [
    ("Rent", None, 260000, dict(amount=-260000, description="ZELLE TO J SMITH", category="misc")),       # same amount
    ("Power", "utilities", 9000, dict(amount=-10800, description="PSE BILLPAY", category="utilities")),   # category
    ("Car insurance", None, 12000, dict(amount=-13100, description="ACME INSUR PREM", category="misc")),  # cut short
])
def test_descriptions_that_differ_from_the_name(name, category, amount, txn):
    it = item(name=name, category=category, amount=amount)
    assert check(it, monthly(1, 12, **txn))["status"] == "seen"
    assert check(it, monthly(1, 9, **txn))["status"] == "missing"


def test_salary_planned_before_tax_matches_the_smaller_deposit():
    it = item(name="Salary", rule_type="income", amount=1000000, category="salary")
    pay = dict(amount=680000, description="ACME CORP DIRECT DEP", category="salary")
    assert check(it, monthly(1, 12, **pay))["status"] == "seen"
    assert check(it, monthly(1, 9, **pay))["status"] == "missing"


def test_a_budget_is_many_purchases_not_one():
    it = item(name="Groceries", amount=60000, category="groceries")
    shops = [t(f"2026-{m:02d}-{d:02d}", -11000, "CORNER MARKET", "groceries") for m in range(1, 13) for d in (3, 10, 17, 24)]
    assert check(it, shops)["status"] == "seen"


def test_another_subscription_does_not_stand_in_for_a_cancelled_one():
    other = monthly(1, 12, day=6, amount=-1199, description="SPOTIFY USA")
    assert check(item(), monthly(1, 9) + other)["status"] == "missing"


def test_a_transaction_that_names_one_item_is_not_taken_for_another():
    tv, music = item(id="tv", name="Streaming TV"), item(id="music", name="Spotify", amount=1599)
    pays = monthly(1, 12, description="SPOTIFY USA")
    by_id = {r["id"]: r for r in check_items([tv, music], {"a": pays}, {"a": YEAR}, TODAY)}
    assert by_id["music"]["status"] == "seen" and by_id["tv"]["status"] == "missing"


def test_money_the_other_way_is_not_the_item_unless_it_is_a_transfer():
    refunds = monthly(1, 12, amount=1599)
    assert check(item(), refunds)["status"] == "missing"
    move = item(name="Move to savings", amount=50000, category="transfer")
    assert check(move, monthly(1, 12, amount=50000, description="ONLINE XFER", category="transfer"))["status"] == "seen"


# ── how many misses before asking ─────────────────────────────────────────────

@pytest.mark.parametrize("frequency,start,quiet_until,ask_from", [
    ("weekly", "2026-11-02", "2026-11-18", "2026-11-19"),
    ("biweekly", "2026-11-02", "2026-11-22", "2026-12-08"),
    ("monthly", "2026-10-05", "2026-10-25", "2026-11-25"),
    ("quarterly", "2026-06-15", "2026-07-01", "2026-08-05"),
    ("annually", "2025-06-15", "2025-08-01", "2025-09-20"),
])
def test_threshold_by_frequency(frequency, start, quiet_until, ask_from):
    it = item(frequency=frequency, start_date=start)
    spans = lambda end: [("2025-01-01", end)]
    assert check(it, [], spans(quiet_until))["status"] != "missing"
    assert check(it, [], spans(ask_from))["status"] == "missing"


def test_a_yearly_bill_is_not_missing_between_its_dates():
    it = item(name="Domain renewal", frequency="annually", start_date="2025-03-10", amount=2000)
    paid = [t("2025-03-11", -2000, "DOMAIN HOST"), t("2026-03-09", -2200, "DOMAIN HOST")]
    r = check(it, paid, spans=[("2025-01-01", "2026-12-15")])
    assert r["status"] == "seen" and r["missed"] == []


# ── what is left alone ────────────────────────────────────────────────────────

@pytest.mark.parametrize("change", [
    {"account_id": None}, {"rule_type": "rsu"}, {"rule_type": "espp"}, {"end_date": "2026-09-30"},
    {"start_date": "2027-02-01"}, {"amount": None}, {"frequency": None},
    {"name": "401(k)", "tax_treatment": "pretax_401k", "category": None},   # taken out of pay, never in a bank statement
])
def test_items_that_cannot_be_checked_are_unknown(change):
    assert check(item(**change), [])["status"] == "unknown"


def test_nothing_is_expected_after_a_future_end_date_or_before_the_start():
    assert check(item(start_date="2026-12-01"), [])["missed"] == []
    assert check(item(end_date="2026-12-31"), monthly(1, 9))["status"] == "missing"


# ── "it still applies" ────────────────────────────────────────────────────────

def test_still_applies_stays_quiet_until_seen_and_missed_anew():
    it = item(missing_ok="2026-06-05")
    assert check(it, monthly(1, 4))["status"] == "kept"            # missed ever since: already answered
    assert check(it, monthly(1, 4) + monthly(8, 12))["status"] == "seen"
    again = check(it, monthly(1, 4) + monthly(8, 9))
    assert again["status"] == "missing" and again["missed"][0] == "2026-10-05"


# ── through the app ───────────────────────────────────────────────────────────

@pytest.fixture
def gym(app, accounts):
    """A gym paid January to September; the statements run to mid-December."""
    chk = accounts["chk"].id
    rule = Rule(name="Gym", rule_type="expense", account_id=chk, amount=4500, frequency="monthly", start_date="2026-01-05")
    batch = ImportBatch(filename="year.csv", file_kind="csv", file_sha256="x", doc_type="statement", account_id=chk,
                        status="committed", mapping={"period": {"start": "2026-01-01", "end": "2026-12-15"}})
    db.session.add_all([rule, batch])
    db.session.flush()
    for m in range(1, 10):
        c = ChangeEvent(date=f"2026-{m:02d}-05", description="GYM CLUB", amount=-4500, account_id=chk, change_type="imported")
        db.session.add(c)
        db.session.flush()
        db.session.add(ImportRow(batch_id=batch.id, position=m, date=c.date, description=c.description, amount=c.amount,
                                 created_id=c.id))
    db.session.commit()
    return rule


URL = f"/api/rules/missing?today={TODAY}"


def test_missing_items_are_listed_and_raised_in_insights(client, gym):
    got = client.get(URL).get_json()
    assert [m["name"] for m in got["items"]] == ["Gym"] and got["kept"] == []
    assert got["items"][0]["account"] == "Everyday Checking"
    assert got["items"][0]["missed"] == ["2026-10-05", "2026-11-05", "2026-12-05"]
    ins = next(i for i in client.get(f"/api/insights?today={TODAY}").get_json()["insights"] if i["id"] == "missing-recurring")
    assert ins["severity"] == "attention" and ins["action"]["href"] == "/plan?missing=1"
    assert "Gym" in ins["title"] and "2026-09-05" in ins["detail"] and "2026-11-05" in ins["detail"]
    assert gym.end_date is None and gym.missing_ok is None  # looking changes nothing


def test_still_applies_is_saved_and_can_be_taken_back(client, gym):
    r = client.post(f"/api/rules/{gym.id}/missing", json={"answer": "applies", "today": TODAY})
    assert r.status_code == 200 and gym.missing_ok == "2026-12-05" and gym.end_date is None
    got = client.get(URL).get_json()
    assert got["items"] == [] and [m["name"] for m in got["kept"]] == ["Gym"]
    ids = [i["id"] for i in client.get(f"/api/insights?today={TODAY}").get_json()["insights"]]
    assert "missing-recurring" not in ids
    assert client.delete(f"/api/rules/{gym.id}/missing").status_code == 200
    assert len(client.get(URL).get_json()["items"]) == 1


def test_ended_sets_the_end_date(client, gym):
    r = client.post(f"/api/rules/{gym.id}/missing", json={"answer": "ended", "end_date": "2026-09-05", "today": TODAY})
    assert r.get_json()["end_date"] == "2026-09-05" and gym.end_date == "2026-09-05"
    assert client.get(URL).get_json() == {"items": [], "kept": []}


def test_answers_are_checked(client, gym):
    url = f"/api/rules/{gym.id}/missing"
    assert client.post(url, json={"answer": "maybe", "today": TODAY}).status_code == 422
    assert client.post(url, json={"answer": "ended", "today": TODAY}).status_code == 422
    assert client.post(url, json={"answer": "ended", "end_date": "soon", "today": TODAY}).status_code == 422
    assert client.post("/api/rules/none/missing", json={"answer": "applies"}).status_code == 404
    gym.end_date = "2026-09-30"
    db.session.commit()
    assert client.post(url, json={"answer": "applies", "today": TODAY}).status_code == 409


def test_a_row_left_out_of_the_import_was_still_on_the_statement(client, gym):
    batch = ImportBatch.query.one()
    for m in (10, 11, 12):
        db.session.add(ImportRow(batch_id=batch.id, position=m, date=f"2026-{m:02d}-05", description="GYM CLUB",
                                 amount=-4500, action="skip"))
    db.session.commit()
    assert client.get(URL).get_json()["items"] == []


@pytest.mark.parametrize("change", [{"status": "review"}, {"doc_type": "receipt"}])
def test_only_committed_statements_cover_a_period(client, gym, change):
    for k, v in change.items():
        setattr(ImportBatch.query.one(), k, v)
    db.session.commit()
    assert client.get(URL).get_json()["items"] == []


def test_a_closed_account_is_not_asked_about(client, gym):
    db.session.get(Account, gym.account_id).is_active = False
    db.session.commit()
    assert client.get(URL).get_json()["items"] == []


def test_the_answer_survives_an_export_and_restore(client, gym):
    client.post(f"/api/rules/{gym.id}/missing", json={"answer": "applies", "today": TODAY})
    dump = client.get("/api/export").get_json()
    assert client.post("/api/import", json=dump).status_code == 200
    assert Rule.query.one().missing_ok == "2026-12-05"


def test_from_a_real_import_to_the_flag_and_undo(client, accounts):
    """Three months of a checking export: one bill is in it, one isn't. Undoing the import removes the question."""
    chk = accounts["chk"].id
    start = date(2026, 8, 3)
    rows = ["Date,Description,Amount"]
    rows += [f"{(start + timedelta(days=7 * n)).isoformat()},CORNER MARKET {n},-{40 + n}.10" for n in range(17)]
    rows += [f"2026-{m:02d}-10,ACME INTERNET,-60.00" for m in (8, 9, 10, 11)]
    for name, amount in (("Acme Internet", 6000), ("Piano lessons", 13500)):
        db.session.add(Rule(name=name, rule_type="expense", account_id=chk, amount=amount, frequency="monthly",
                            start_date="2026-08-10"))
    db.session.commit()
    batch = upload(client, "export.csv", "\n".join(rows).encode(), account_id=chk, doc_type="statement")
    assert client.get(URL).get_json()["items"] == []  # nothing counts before it is accepted
    assert client.post(f"/api/imports/{batch['id']}/commit", json={}).status_code == 200
    assert [m["name"] for m in client.get(URL).get_json()["items"]] == ["Piano lessons"]
    assert client.post(f"/api/imports/{batch['id']}/undo").status_code == 200
    assert client.get(URL).get_json()["items"] == []
