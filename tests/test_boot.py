"""A page's first answers built into the page (pages/boot.py)."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app import create_app
from config import TestingConfig
from models import db
from pages import boot


def _boot(resp) -> dict:
    html = resp.get_data(as_text=True)
    start = html.index('<script type="application/json" id="boot-data">') + len('<script type="application/json" id="boot-data">')
    return json.loads(html[start:html.index("</script>", start)])


def _add_account(client, name="Checking", balance=10000):
    r = client.post("/api/accounts", json={"name": name, "type": "checking", "institution": "Example Bank",
                                           "current_balance": balance, "last_updated_date": "2026-11-01"})
    assert r.status_code == 201, r.data


def test_overview_carries_its_first_answers(client):
    _add_account(client)
    page = client.get("/overview")
    data = _boot(page)
    assert set(data) == {"/insights", "/balances", "/position", "/net-worth/history?months=12"}
    assert data["/balances"]["body"] == client.get("/api/balances").get_json()
    assert data["/balances"]["rev"]  # the stale-save check still learns the revision
    assert page.headers["Cache-Control"] == "no-cache"


def test_date_ranges_follow_the_device_once_it_has_said_its_offset(client):
    client.set_cookie("tzo", "-420")  # UTC+7
    today = (datetime.now(timezone.utc) + timedelta(hours=7)).date()
    data = _boot(client.get("/overview"))
    key = f"/projection?from={today.isoformat()}&to={boot.add_months(today, 12).isoformat()}"
    assert key in data
    forecast = _boot(client.get("/forecast?range=5"))
    assert f"/projection?from={today.isoformat()}&to={boot.add_months(today, 60).isoformat()}&history=12" in forecast
    assert f"/taxes/summary?year={today.year}" in _boot(client.get("/taxes"))


@pytest.mark.parametrize("cookie", ["", "abc", "100000"])
def test_without_a_usable_offset_date_ranges_are_left_to_the_api(client, cookie):
    if cookie:
        client.set_cookie("tzo", cookie)
    data = _boot(client.get("/overview"))
    assert not any(k.startswith("/projection") for k in data)
    assert "/balances" in data


@pytest.mark.parametrize("start, n, expected", [
    (date(2026, 1, 31), 1, date(2026, 3, 3)),    # JavaScript's setMonth overflows the same way
    (date(2028, 1, 31), 1, date(2028, 3, 2)),    # leap year
    (date(2026, 12, 15), 12, date(2027, 12, 15)),
    (date(2026, 11, 30), 3, date(2027, 3, 2)),
    (date(2024, 2, 29), 12, date(2025, 3, 1)),
])
def test_add_months_matches_javascript(start, n, expected):
    assert boot.add_months(start, n) == expected


def test_every_page_carries_answers_that_load(client):
    client.set_cookie("tzo", "0")
    for path in ("/overview", "/forecast", "/then-vs-now", "/taxes", "/plan", "/balances", "/insights", "/settings", "/import"):
        data = _boot(client.get(path))
        assert "/insights" in data, path
        assert all(v["body"] is not None for v in data.values()), path


def test_built_in_answers_cannot_break_out_of_the_page(client):
    _add_account(client, name="</script><img src=x onerror=alert(1)>")
    html = client.get("/overview").get_data(as_text=True)
    assert "</script><img" not in html
    names = [r["name"] for r in _boot(client.get("/overview"))["/balances"]["body"]["rows"]]
    assert "</script><img src=x onerror=alert(1)>" in names


def test_the_login_lock_still_holds_and_answers_reach_the_allowed(tmp_path):
    class Cfg(TestingConfig):
        IMPORT_STORAGE_DIR = str(tmp_path / "imports")
        TRUST_TAILSCALE_HEADERS = True
        ALLOWED_LOGINS = ["me@example.com"]

    app = create_app(Cfg)
    with app.app_context():
        c = app.test_client()
        assert c.get("/overview").status_code == 403
        page = c.get("/overview", headers={"Tailscale-User-Login": "me@example.com"})
        assert page.status_code == 200 and "/balances" in _boot(page)
        db.session.remove()


def test_capabilities_carry_the_assistant_status(client):
    caps = client.get("/api/capabilities").get_json()
    assert caps["assistant"] == client.get("/api/assistant/status").get_json()
