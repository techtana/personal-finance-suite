"""Speed features (perf.py): compression, cached answers and long-lived static files."""

import gzip
import json

import pytest

from app import create_app
from config import TestingConfig
from models import db

GZ = {"Accept-Encoding": "gzip"}


@pytest.fixture
def app(tmp_path):
    class Cfg(TestingConfig):
        IMPORT_STORAGE_DIR = str(tmp_path / "imports")
        RESPONSE_CACHE = True

    app = create_app(Cfg)
    with app.app_context():
        yield app
        db.session.remove()


@pytest.fixture
def client(app):
    import perf
    perf.cache.clear()
    with perf._recent_lock:
        perf._recent.clear()  # other tests' pages ask for answers too
    return app.test_client()


def _json(resp):
    body = resp.data
    if resp.headers.get("Content-Encoding") == "gzip":
        body = gzip.decompress(body)
    return json.loads(body)


def _add_account(client, name, balance):
    r = client.post("/api/accounts", json={"name": name, "type": "checking", "institution": "Example Bank", "current_balance": balance,
                                           "last_updated_date": "2026-11-01"})
    assert r.status_code == 201, r.data


def test_a_repeated_read_is_served_from_the_cache(client):
    _add_account(client, "Checking", 10000)
    first = client.get("/api/balances")
    second = client.get("/api/balances")
    assert first.headers["X-Cache"] == "miss"
    assert second.headers["X-Cache"] == "hit"
    assert _json(first) == _json(second)
    assert second.headers.get("X-Data-Rev")  # the stale-save check still sees the revision


def test_a_change_is_seen_on_the_next_read(client):
    _add_account(client, "Checking", 10000)
    before = _json(client.get("/api/balances"))
    _add_account(client, "Savings", 50000)
    after = client.get("/api/balances")
    assert after.headers["X-Cache"] == "miss"
    assert _json(after)["totals"] != before["totals"]
    assert len(_json(after)["rows"]) == len(before["rows"]) + 1


def test_each_address_is_cached_on_its_own(client):
    _add_account(client, "Checking", 10000)
    a = _json(client.get("/api/projection?from=2026-01-01&to=2026-03-01"))
    b = _json(client.get("/api/projection?from=2026-01-01&to=2027-03-01"))
    assert a != b


def test_an_unchanged_answer_costs_a_304(client):
    _add_account(client, "Checking", 10000)
    r = client.get("/api/balances")
    etag = r.headers["ETag"]
    again = client.get("/api/balances", headers={"If-None-Match": etag})
    assert again.status_code == 304 and not again.data


def test_json_and_pages_are_compressed(client):
    for _ in range(40):
        _add_account(client, "Checking", 10000)
    r = client.get("/api/balances", headers=GZ)
    assert r.headers["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in r.headers.get("Vary", "")
    assert _json(r)["rows"]
    page = client.get("/overview", headers=GZ)
    assert page.headers["Content-Encoding"] == "gzip"
    assert b"<html" in gzip.decompress(page.data)


def test_without_gzip_the_answer_is_plain(client):
    _add_account(client, "Checking", 10000)
    client.get("/api/balances")
    r = client.get("/api/balances")
    assert "Content-Encoding" not in r.headers and json.loads(r.data)["rows"]


def test_writes_and_uncached_reads_are_never_cached(client):
    _add_account(client, "Checking", 10000)
    assert client.get("/api/accounts").headers.get("X-Cache") is None
    assert client.get("/api/accounts").headers.get("X-Cache") is None


def test_versioned_static_files_are_kept_for_a_year_and_compressed(client):
    page = client.get("/overview").get_data(as_text=True)
    url = next(part.split('"')[0] for part in page.split('href="') if "build/tailwind.css" in part.split('"')[0])
    r = client.get(url, headers=GZ)
    assert r.status_code == 200
    assert "immutable" in r.headers["Cache-Control"] and "max-age=31536000" in r.headers["Cache-Control"]
    assert r.headers["Content-Encoding"] == "gzip"
    css = gzip.decompress(r.data)
    assert css and int(r.headers["Content-Length"]) == len(r.data) < len(css)


def test_charts_load_only_where_they_are_drawn(client):
    assert "chart.umd.min.js" in client.get("/overview").get_data(as_text=True)
    assert "chart.umd.min.js" in client.get("/forecast").get_data(as_text=True)
    assert "chart.umd.min.js" not in client.get("/settings").get_data(as_text=True)
    assert "chart.umd.min.js" not in client.get("/plan").get_data(as_text=True)


def test_precompute_readies_the_answers_pages_asked_for(app, client):
    import perf
    _add_account(client, "Checking", 10000)
    client.get("/api/balances")
    client.get("/api/position")
    _add_account(client, "Savings", 50000)  # the data changed: nothing cached is current
    assert set(perf.recent_paths()) >= {"/api/balances?", "/api/position?"}
    assert perf.warm_now(app) >= 2
    r = client.get("/api/balances")
    assert r.headers["X-Cache"] == "hit"
    assert len(_json(r)["rows"]) == 2  # computed after the change, not before


def test_precompute_is_not_remembered_as_a_page_request(app, client):
    import perf
    client.get("/api/settings")  # the first read of settings creates its row: a change of its own
    with perf._recent_lock:
        perf._recent.clear()
    perf.warm_now(app, ["/api/insights?"])
    assert perf.recent_paths() == []
    assert client.get("/api/insights").headers["X-Cache"] == "hit"


def test_precompute_gets_past_the_allowed_logins_lock(tmp_path):
    import perf

    class Cfg(TestingConfig):
        IMPORT_STORAGE_DIR = str(tmp_path / "imports")
        RESPONSE_CACHE = True
        TRUST_TAILSCALE_HEADERS = True
        ALLOWED_LOGINS = ["me@example.com"]

    app = create_app(Cfg)
    with app.app_context():
        perf.cache.clear()
        c = app.test_client()
        assert c.get("/api/balances").status_code == 403  # a stranger still can't read
        perf.warm_now(app, ["/api/balances?"])
        r = c.get("/api/balances", headers={"Tailscale-User-Login": "me@example.com"})
        assert r.status_code == 200 and r.headers["X-Cache"] == "hit"
        db.session.remove()


def test_two_requests_for_the_same_answer_share_one_computation(app, client, monkeypatch):
    import threading
    import time

    import api.overview as overview
    _add_account(client, "Checking", 10000)
    calls = []
    real = overview._data.load_entities

    def slow(*a, **k):
        calls.append(1)
        time.sleep(0.3)
        return real(*a, **k)

    monkeypatch.setattr(overview._data, "load_entities", slow)
    results = []

    def get():
        results.append(app.test_client().get("/api/position").headers["X-Cache"])

    threads = [threading.Thread(target=get) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert sorted(results) == ["hit", "hit", "miss"]


def test_a_commit_that_wrote_nothing_keeps_the_cache(app, client):
    _add_account(client, "Checking", 10000)
    client.get("/api/balances")
    db.session.commit()  # nothing new, like the price fetcher's daily run
    assert client.get("/api/balances").headers["X-Cache"] == "hit"


def test_a_bulk_delete_clears_the_cache(app, client):
    from models import Account
    _add_account(client, "Checking", 10000)
    assert len(_json(client.get("/api/balances"))["rows"]) == 1
    db.session.query(Account).delete()
    db.session.commit()
    r = client.get("/api/balances")
    assert r.headers["X-Cache"] == "miss" and _json(r)["rows"] == []


def test_an_answer_computed_before_a_change_is_not_kept(app, client):
    import perf
    _add_account(client, "Checking", 10000)
    client.get("/api/balances")
    stale_key = (perf._generation[0] - 1,) + ("x",)
    perf.cache.put(stale_key, perf._Entry(b"{}", "application/json", {}))
    assert client.get("/api/balances").headers["X-Cache"] == "hit"  # the newer answer survived
    assert perf.cache.get(stale_key) is None


def test_in_memory_status_is_never_cached(client):
    client.get("/api/prices/status")
    assert client.get("/api/prices/status").headers.get("X-Cache") is None


def test_big_answers_are_held_only_compressed(client):
    import perf
    entry = perf._Entry(b'{"x": "' + b"a" * 50000 + b'"}', "application/json", {})
    assert entry.size == len(entry.gz) < 1000
    assert entry.body.startswith(b'{"x": "aaa')


def test_a_gzipped_static_file_can_be_revalidated(client):
    page = client.get("/overview").get_data(as_text=True)
    url = next(part.split('"')[0] for part in page.split('href="') if "build/tailwind.css" in part.split('"')[0])
    first = client.get(url, headers=GZ)
    again = client.get(url, headers={**GZ, "If-None-Match": first.headers["ETag"]})
    assert again.status_code == 304 and not again.data


def test_cli_apps_do_not_precompute(tmp_path, monkeypatch):
    import perf
    from config import ProductionConfig

    class Cfg(ProductionConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'cli.db'}"
        FINANCE_DB_PATH = str(tmp_path / "cli.db")
        IMPORT_STORAGE_DIR = str(tmp_path / "imports")
        BACKUP_SCHEDULER = False

    monkeypatch.setenv("PRICE_SOURCE", "off")
    monkeypatch.setitem(perf._warm, "app", None)
    create_app(Cfg)  # what `flask --app app:create_app ...` builds
    assert perf._warm["app"] is None
