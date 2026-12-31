"""Speed on a small server and a slow link: the database, compression and caching.

  SQLite      Write-ahead logging, so the import worker, the backup timer and page reads
              don't wait on each other, plus a bigger page cache. Set on every connection.

  Answers     The costliest reads (insights, position, projection, history, ...) are kept,
              compressed, and handed out again until the data changes. "Changes" means any
              commit in this process or any write to the database file by another process,
              so a cached answer is never older than the data it was computed from. The
              date is part of the key, so nothing carries over into a new day.
              Pages revalidate with ETag, so an unchanged answer costs a 304 and no download.

  Precompute  After a change, and at startup, the answers pages asked for lately are
              computed again in the background, so the next page view finds them ready.
              Two requests for the same answer at once share one computation.

  Transfer    Text answers (HTML, JSON, CSS, JS, SVG) are gzip-compressed. Versioned static
              files (/static/...?v=<hash>) are cached by the browser for a year: the address
              changes whenever the file does.
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
import threading
from collections import OrderedDict
from datetime import date

from flask import Response, current_app, request
from sqlalchemy import event
from sqlalchemy.engine import Engine

from models import db

log = logging.getLogger(__name__)

COMPRESSIBLE = ("text/", "application/json", "application/javascript", "application/manifest+json", "image/svg+xml")
MIN_COMPRESS = 1024
YEAR = 365 * 24 * 3600

# GET answers that are computed from the whole database and are safe to share between
# requests: they depend only on the data, the address and the date.
CACHEABLE = ("/api/balances", "/api/insights", "/api/position", "/api/projection", "/api/net-worth/history",
             "/api/plan-vs-actual", "/api/then-vs-now", "/api/taxes/summary", "/api/changes", "/api/prices",
             "/api/independence", "/api/analyses", "/api/index-comparison", "/api/rules/missing")
# ...except these, which report state kept in memory (the price fetcher's last run), not data.
NOT_CACHEABLE_SUFFIXES = ("/status", "/holdings")
MAX_ENTRIES = 64
MAX_BYTES = 24 * 1024 * 1024  # of compressed bodies; a 4 MB answer is ~300 KB gzipped


# ── SQLite ────────────────────────────────────────────────────────────────────

@event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_conn, _record):
    if type(dbapi_conn).__module__.split(".")[0] not in ("sqlite3", "pysqlite2"):
        return
    cur = dbapi_conn.cursor()
    try:
        cur.execute("PRAGMA busy_timeout=5000")
        if cur.execute("PRAGMA database_list").fetchone()[2]:  # a file, not :memory:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")  # safe with WAL: a power cut can lose the last commit, never corrupt
            cur.execute("PRAGMA mmap_size=67108864")
        cur.execute("PRAGMA cache_size=-16000")  # 16 MB
        cur.execute("PRAGMA temp_store=MEMORY")
    finally:
        cur.close()


# ── data generation ───────────────────────────────────────────────────────────

_generation = [0]


def bump() -> None:
    """The data changed: every cached answer is out of date."""
    _generation[0] += 1
    cache.clear()


def _db_stamp() -> tuple:
    """The database files' size and time, which change when another process writes."""
    path = current_app.config.get("FINANCE_DB_PATH") if ":memory:" not in current_app.config.get(
        "SQLALCHEMY_DATABASE_URI", "") else None
    out = []
    for p in (path, path and path + "-wal") if path else ():
        try:
            st = os.stat(p)
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


# ── answer cache ──────────────────────────────────────────────────────────────

class _Entry:
    """One answer. Big ones are kept only compressed; the rare client without gzip gets it unpacked."""
    __slots__ = ("_body", "gz", "mimetype", "etag", "headers")

    def __init__(self, body: bytes, mimetype: str, headers: dict):
        self.gz = gzip.compress(body, 6) if len(body) >= MIN_COMPRESS else None
        self._body = None if self.gz is not None else body
        self.mimetype = mimetype
        self.etag = 'W/"' + hashlib.sha1(body).hexdigest()[:20] + '"'
        self.headers = headers

    @property
    def body(self) -> bytes:
        return self._body if self._body is not None else gzip.decompress(self.gz)

    @property
    def size(self) -> int:
        """Every byte the entry holds."""
        return len(self.gz) if self.gz is not None else len(self._body)


class AnswerCache:
    def __init__(self):
        self._items: OrderedDict = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def get(self, key):
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                self.misses += 1
                return None
            self._items.move_to_end(key)
            self.hits += 1
            return entry

    def put(self, key, entry: _Entry) -> None:
        if entry.size > MAX_BYTES // 4:
            return
        with self._lock:
            if key[0] != _generation[0]:
                return  # computed before the latest change: already out of date, and newer answers stay
            old = self._items.pop(key, None)
            if old is not None:
                self._bytes -= old.size
            # Anything keyed to an older generation can never be served again.
            for k in [k for k in self._items if k[0] < key[0]]:
                self._bytes -= self._items.pop(k).size
            self._items[key] = entry
            self._bytes += entry.size
            while len(self._items) > MAX_ENTRIES or self._bytes > MAX_BYTES:
                _, gone = self._items.popitem(last=False)
                self._bytes -= gone.size

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0


cache = AnswerCache()


def _cacheable() -> bool:
    if request.method != "GET" or not current_app.config.get("RESPONSE_CACHE", True):
        return False
    if request.path.endswith(NOT_CACHEABLE_SUFFIXES):
        return False
    return any(request.path == p or request.path.startswith(p + "/") for p in CACHEABLE)


def _key():
    return (_generation[0], id(db.engine), _db_stamp(), date.today().isoformat(), request.full_path)


def _accepts_gzip() -> bool:
    return "gzip" in (request.headers.get("Accept-Encoding") or "").lower()


def _from_entry(entry: _Entry, hit: bool = True) -> Response:
    if entry.etag in (request.headers.get("If-None-Match") or ""):
        resp = Response(status=304)
        resp.headers["ETag"] = entry.etag
    elif entry.gz is not None and _accepts_gzip():
        resp = Response(entry.gz, mimetype=entry.mimetype)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["ETag"] = entry.etag
    else:
        resp = Response(entry.body, mimetype=entry.mimetype)
        resp.headers["ETag"] = entry.etag
    for k, v in entry.headers.items():
        resp.headers.setdefault(k, v)
    resp.headers["Cache-Control"] = "no-cache"  # keep, but ask every time (ETag makes that cheap)
    resp.headers["Vary"] = "Accept-Encoding"
    resp.headers["X-Cache"] = "hit" if hit else "miss"
    request.environ["perf.done"] = True
    return resp


# ── static files ──────────────────────────────────────────────────────────────

_static_gz: dict = {}
_static_lock = threading.Lock()


def _gzip_static(resp: Response) -> Response:
    filename = (request.view_args or {}).get("filename")
    if not filename:
        return resp
    path = os.path.join(current_app.static_folder, filename)
    try:
        st = os.stat(path)
    except OSError:
        return resp
    stamp = (st.st_size, st.st_mtime_ns)
    with _static_lock:
        hit = _static_gz.get(path)
    if hit is None or hit[0] != stamp:
        with open(path, "rb") as f:
            raw = f.read()
        hit = (stamp, gzip.compress(raw, 9))
        with _static_lock:
            _static_gz[path] = hit
    if hasattr(resp.response, "close"):
        resp.response.close()  # the open file send_file would have streamed
    resp.direct_passthrough = False
    resp.response = [hit[1]]
    resp.headers.pop("Accept-Ranges", None)
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Content-Length"] = str(len(hit[1]))
    if resp.headers.get("ETag"):
        resp.headers["ETag"] = resp.headers["ETag"].rstrip('"') + '-gz"'
    return resp.make_conditional(request)  # send_file compared the plain ETag; compare the -gz one


# ── precomputing ──────────────────────────────────────────────────────────────
# After the data changes, the answers pages asked for lately are computed again in the
# background, so the next page view finds them ready. Changes in quick succession (an
# import commits many times) wait for a quiet moment first. Only one request computes
# a given answer at a time: a second one for the same answer waits and shares it.

WARM_DELAY = 1.5          # seconds of quiet after the last change
WARM_PATHS = 24           # how many recently asked-for answers are kept ready
# Asked for by every page or by Overview with no date in the address; ready from startup.
STARTUP_PATHS = ("/api/insights?", "/api/balances?", "/api/position?", "/api/net-worth/history?months=12",
                 "/api/analyses?")
INTERNAL = "finance.internal"  # a WSGI environ key: set by the app itself, never by a browser
FOR_PAGE = "finance.for_page"  # ...when building a page's first answers into it (pages/boot.py)

_recent: OrderedDict = OrderedDict()
_recent_lock = threading.Lock()
_inflight: dict = {}
_inflight_lock = threading.Lock()
_warm = {"app": None, "timer": None, "lock": threading.Lock(), "runs": 0}
_warming = threading.local()


def _note_path(path: str) -> None:
    with _recent_lock:
        _recent.pop(path, None)
        _recent[path] = True
        while len(_recent) > WARM_PATHS:
            _recent.popitem(last=False)


def recent_paths() -> list[str]:
    """Most recently asked for first."""
    with _recent_lock:
        return list(reversed(_recent))


def warm_now(app, paths=None) -> int:
    """Compute the given (default: recently asked for) answers into the cache. Returns how many."""
    paths = list(paths if paths is not None else (recent_paths() or STARTUP_PATHS))
    start, done = _generation[0], 0
    _warming.on = True
    try:
        client = app.test_client()
        for path in paths:
            if _generation[0] != start:
                break  # the data changed again; the next run will pick these up
            try:
                client.get(path, headers={"Accept-Encoding": "gzip"}, environ_base={INTERNAL: True})
                done += 1
            except Exception:  # a broken answer is the page's problem, not the precompute's
                log.exception("Precomputing %s failed", path)
    finally:
        _warming.on = False
    _warm["runs"] += 1
    return done


def _schedule_warm(delay: float = WARM_DELAY, paths=None) -> None:
    app = _warm["app"]
    if app is None or getattr(_warming, "on", False):
        return  # not enabled here, or a commit made by the precompute itself

    def run():
        with _warm["lock"]:
            warm_now(app, paths)

    with _inflight_lock:
        if _warm["timer"] is not None:
            _warm["timer"].cancel()
        t = threading.Timer(delay, run)
        t.daemon = True
        t.name = "answer-precompute"
        _warm["timer"] = t
        t.start()


# ── wiring ────────────────────────────────────────────────────────────────────

def init_app(app) -> None:
    app.config.setdefault("RESPONSE_CACHE", True)

    if not event.contains(db.session, "after_commit", _on_commit):
        event.listen(db.session, "after_flush", _on_flush)
        event.listen(db.session, "do_orm_execute", _on_execute)
        event.listen(db.session, "after_commit", _on_commit)

    @app.before_request
    def _serve_cached():
        if not _cacheable():
            return None
        key = _key()
        request.environ["perf.key"] = key
        if not request.environ.get(INTERNAL) or request.environ.get(FOR_PAGE):
            _note_path(request.full_path)  # what pages need: kept ready after each change
        entry = cache.get(key)
        if entry is not None:
            return _from_entry(entry)
        # Someone is already computing this answer: wait for theirs instead of doing it twice.
        with _inflight_lock:
            ev = _inflight.get(key)
            if ev is None:
                _inflight[key] = threading.Event()
                request.environ["perf.owner"] = True
        if ev is not None:
            ev.wait(60)
            entry = cache.get(key)
            if entry is not None:
                return _from_entry(entry)
        return None

    @app.teardown_request
    def _release(_exc=None):
        if request.environ.pop("perf.owner", None):
            with _inflight_lock:
                ev = _inflight.pop(request.environ.get("perf.key"), None)
            if ev is not None:
                ev.set()

    @app.after_request
    def _finish(resp: Response):
        if "Accept-Encoding" not in resp.headers.get("Vary", ""):
            resp.headers.add("Vary", "Accept-Encoding")

        if request.endpoint == "static":
            if request.args.get("v"):
                resp.headers["Cache-Control"] = f"public, max-age={YEAR}, immutable"
            if (resp.status_code == 200 and _accepts_gzip() and resp.mimetype.startswith(COMPRESSIBLE)
                    and (resp.content_length or 0) >= MIN_COMPRESS and "Content-Encoding" not in resp.headers):
                resp = _gzip_static(resp)
            return resp

        if request.environ.get("perf.done"):
            return resp

        key = request.environ.get("perf.key")
        if key is not None and resp.status_code == 200 and not resp.direct_passthrough \
                and resp.mimetype == "application/json":
            extra = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-") and k != "X-Data-Rev"}
            entry = _Entry(resp.get_data(), resp.mimetype, extra)
            cache.put(key, entry)
            return _from_entry(entry, hit=False)

        if (resp.status_code == 200 and not resp.direct_passthrough and _accepts_gzip()
                and resp.mimetype.startswith(COMPRESSIBLE) and "Content-Encoding" not in resp.headers
                and not resp.is_streamed):
            body = resp.get_data()
            if len(body) >= MIN_COMPRESS:
                resp.set_data(gzip.compress(body, 6))
                resp.headers["Content-Encoding"] = "gzip"
        return resp


def start_precompute(app) -> None:
    """Keep answers ready in the background. Called only by what serves pages (wsgi.py, the
    desktop tray), never by CLI commands, whose short-lived app would do the work for nothing."""
    if app.config.get("RESPONSE_CACHE") and app.config.get("PRECOMPUTE", True) and not app.testing:
        _warm["app"] = app
        _schedule_warm(5.0, STARTUP_PATHS)


# Only a commit that wrote something makes answers out of date: the price fetcher, for one,
# commits on every run even when there was nothing new.
def _on_flush(session, _ctx):
    session.info["perf.wrote"] = True


def _on_execute(state):
    if state.is_insert or state.is_update or state.is_delete:  # bulk writes skip the flush
        state.session.info["perf.wrote"] = True


def _on_commit(session):
    if session.info.pop("perf.wrote", False):
        bump()
        _schedule_warm()
