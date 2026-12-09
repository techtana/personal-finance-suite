"""Stock-plan account statements (a quarterly statement of the account an employer's stock plan
keeps): read as a statement of a brokerage-style account, not turned away as a grant notice."""

import pytest

from importer import documents, stockplan
from importer.core import Ctx
from importer.extract import load_document
from models import Account, ChangeEvent, Rule, Snapshot, db
from tests.conftest import sample_bytes, upload

TEXT = sample_bytes("stock-plan-statement.txt").decode()


class NoAI:
    def stage(self, text):
        pass

    def ask(self, *args, **kwargs):
        return None

    def info(self, text):
        pass


@pytest.fixture
def plan_account(app):
    a = Account(name="Stock plan", type="brokerage", institution="Example Stock Plan Services", current_balance=0,
                last_updated_date="2025-12-31")
    db.session.add(a)
    db.session.commit()
    return a


def change_rows(batch):
    return [r for r in batch["rows"] if r["target"] == "change_event"]


def test_it_is_a_statement_without_asking_the_ai():
    assert stockplan.is_plan_statement(TEXT)
    assert documents.classify(load_document(TEXT.encode(), "q.txt"), NoAI()) == "statement"


def test_grant_and_release_paperwork_is_still_equity():
    assert not stockplan.is_plan_statement(sample_bytes("rsu-release.txt").decode())
    assert not stockplan.is_plan_statement(sample_bytes("rsu-grant-notice.txt").decode())
    assert not stockplan.is_plan_statement(sample_bytes("card-statement.txt").decode())


def test_every_activity_row_and_both_balances_are_read():
    ctx = Ctx(llm=None, ai_ok=False)
    props = stockplan.from_statement(TEXT, ctx)
    trades = [(p.date, p.raw["trade"]["kind"], p.raw["trade"]["quantity"], p.amount) for p in props
              if p.target == "change_event"]
    assert trades == [
        ("2025-12-31", "shares_in", 100.0, 0),          # the starting position
        ("2026-01-15", "dividend", None, 1250),
        ("2026-02-01", "shares_in", 20.0, 0),           # release: shares, no cash
        ("2026-02-01", "shares_out", -6.5, 0),          # withheld for taxes
        ("2026-03-02", "sell", -5.0, 21475),            # net of fees
        ("2026-03-10", "shares_in", 10.0, 0),           # ESPP purchase, paid from payroll
        ("2026-03-20", "dividend", None, 20650),
    ]
    snaps = {(p.date, p.amount) for p in props if p.target == "snapshot"}
    assert snaps == {("2025-12-31", 1000), ("2026-03-31", 44375)}
    assert ctx.extracted["checks"] and not [w for w in ctx.warnings if w["level"] == "warn"
                                             and "add up" in w["text"]]
    assert all(p.raw["trade"]["issuer"] == "Example Widgets, Inc" for p in props if p.target == "change_event")


def test_plain_text_without_column_layout_is_read_by_number_format():
    text = ("STATEMENT For the Period April 1 - June 30, 2026\nPlan Details:\nCompany Name: Example Widgets, Inc\n"
            "Share Purchase and Holdings Summary\nNumber of Shares 10.000 13.000\nCash Value $0.00 $5.00\n"
            "Total Account Value $400.00 $577.00\n"
            "Transaction Date Activity Type Quantity Price Gross Amount Total Taxes and Fees Total Net Amount\n"
            "4/16/26 Dividend Credit $5.00 $5.00\n5/1/26 Release 3.000 $41.2500\n")
    ctx = Ctx(llm=None, ai_ok=False)
    props = [p for p in stockplan.from_statement(text, ctx) if p.target == "change_event"]
    assert [(p.date, p.amount, p.raw["trade"]["quantity"], p.raw["trade"]["price"]) for p in props] == [
        ("2026-03-31", 0, 10.0, None), ("2026-04-16", 500, None, None), ("2026-05-01", 0, 3.0, 41.25)]


def test_review_asks_for_the_ticker_once_then_imports_shares_and_cash(client, accounts, plan_account):
    batch = upload(client, "stock-plan-statement.txt")
    assert batch["status"] == "review" and batch["doc_type"] == "statement", batch.get("error")
    client.patch(f"/api/imports/{batch['id']}", json={"account_id": plan_account.id})
    rows = change_rows(client.get(f"/api/imports/{batch['id']}").get_json())
    shares = [r for r in rows if r["trade"]["quantity"]]
    assert all("needs_ticker" in r["flags"] for r in shares)

    res = client.post(f"/api/imports/{batch['id']}/commit", json={})
    assert res.status_code == 400 and "ticker" in res.get_json()["error"]

    res = client.patch(f"/api/imports/{batch['id']}/rows/{shares[0]['id']}", json={"symbol": " exw "})
    assert res.status_code == 200 and res.get_json()["also_changed"] == len(rows) - 1
    res = client.post(f"/api/imports/{batch['id']}/commit", json={})
    assert res.status_code == 200, res.get_json()

    held = ChangeEvent.query.filter(ChangeEvent.quantity.isnot(None)).all()
    assert {c.symbol for c in held} == {"EXW"} and round(sum(c.quantity for c in held), 3) == 118.5
    div = ChangeEvent.query.filter_by(date="2026-03-20").one()
    assert (div.amount, div.symbol, div.tax_treatment, div.category) == (20650, "EXW", "dividend_ordinary",
                                                                         "interest")
    assert Snapshot.query.filter_by(entity_id=plan_account.id, date="2026-03-31").one().value == 44375


def test_the_ticker_comes_from_an_rsu_grant_for_the_same_company(client, accounts, plan_account):
    db.session.add(Rule(name="Widgets RSU", rule_type="rsu", start_date="2024-01-01",
                        config={"ticker": "EXW", "company": "EXAMPLE WIDGETS, INC."}))
    db.session.commit()
    batch = upload(client, "stock-plan-statement.txt")
    rows = change_rows(batch)
    assert {r["trade"]["symbol"] for r in rows} == {"EXW"}
    assert not any("needs_ticker" in r["flags"] for r in rows)


def test_the_next_statement_does_not_add_the_starting_shares_again(client, accounts, plan_account):
    first = upload(client, "stock-plan-statement.txt")
    client.patch(f"/api/imports/{first['id']}", json={"account_id": plan_account.id})
    row = change_rows(client.get(f"/api/imports/{first['id']}").get_json())[0]
    client.patch(f"/api/imports/{first['id']}/rows/{row['id']}", json={"symbol": "EXW"})
    assert client.post(f"/api/imports/{first['id']}/commit", json={}).status_code == 200

    nxt = TEXT.replace("January 1", "April 1").replace("March 31, 2026", "June 30, 2026") \
        .replace("1/1/26", "4/1/26").replace("3/31/26", "6/30/26").replace("1/15/26", "4/15/26") \
        .replace("2/1/26", "5/1/26").replace("3/2/26", "6/2/26").replace("3/10/26", "6/10/26") \
        .replace("3/20/26", "6/20/26")
    second = upload(client, "q2.txt", nxt.encode())
    client.patch(f"/api/imports/{second['id']}", json={"account_id": plan_account.id})
    row = change_rows(client.get(f"/api/imports/{second['id']}").get_json())[0]
    client.patch(f"/api/imports/{second['id']}/rows/{row['id']}", json={"symbol": "EXW"})
    opening = change_rows(client.get(f"/api/imports/{second['id']}").get_json())[0]
    assert opening["trade"]["opening"] and "position_known" in opening["flags"] and opening["action"] == "skip"
