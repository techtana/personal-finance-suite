"""Run an import: read -> classify -> extract -> categorize -> check -> stage for review.

Then, on the user's say-so, commit the reviewed rows to the ledger, or undo a
commit. The AI is only ever called through importer.ai_tools, and nothing it
returns reaches the database without the user's review.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime

from flask import current_app

from importer import ai_tools, documents, equity, statements, stockplan
from importer.categorize import categorize
from importer.core import REVIEW_FLAGS, Ctx, ImportFailure, Proposal
from importer.extract import UnsupportedFile, load_document
from importer.llm import LLMError, get_client
from importer.matching import refresh_matches, suggest_account
from importer.parsing import parse_date
from importer.taxonomy import STARTER_CATEGORIES, allowed_categories, fits_direction

log = logging.getLogger(__name__)

MAPPING_KEYS = ("date_col", "description_col", "amount_col", "debit_col", "credit_col", "balance_col",
                "category_col", "direction_col", "id_col", "memo_col", "date_format", "sign_convention")
FREQUENCIES = ("weekly", "biweekly", "monthly", "quarterly", "annually")


class ImportWaiting(Exception):
    """The file needs AI, and the only AI that can read it is a home computer that is off."""


class CommitError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _models():
    import models

    return models


# ── processing ─────────────────────────────────────────────────────────────────

def process_batch(batch_id: str) -> None:
    m = _models()
    db = m.db
    batch = db.session.get(m.ImportBatch, batch_id)
    if batch is None:
        return
    app = current_app._get_current_object()
    llm = get_client(app, "batch")
    status = llm.status() if llm.enabled else {"ok": False, "error": llm.blocked_reason}
    settings = m.Settings.query.first()
    locale = (settings.locale if settings else "en-US") or "en-US"
    accounts = m.Account.query.filter_by(is_active=True).all()
    previous = batch.extracted or {}
    overrides = (batch.mapping or {}).get("override") or {}

    def stage(text):
        batch.stage = text
        db.session.commit()

    ctx = Ctx(llm=llm, ai_ok=bool(status.get("ok")), prefer_dayfirst=not locale.lower().startswith("en-us"),
              accounts=accounts, account=db.session.get(m.Account, batch.account_id) if batch.account_id else None,
              filename=batch.filename, stage=stage, overrides=overrides)
    ctx.ai_reason = status.get("error")
    ctx.warnings = [w for w in (batch.warnings or []) if w.get("sticky")]  # notes made at upload time
    batch.rows = []  # re-reading replaces earlier proposals
    batch.status, batch.error, batch.created = "processing", None, None
    db.session.flush()
    try:
        stage("Reading the file")
        if not batch.stored_path or not os.path.exists(batch.stored_path):
            raise ImportFailure("The uploaded file is no longer on disk; drop it again.")
        with open(batch.stored_path, "rb") as f:
            doc = load_document(f.read(), batch.filename)
        batch.file_kind = doc.kind
        from_photo = False
        if doc.images and not doc.text:
            if not ctx.ai_ok and status.get("waiting"):
                raise ImportWaiting()
            if not ctx.ai_ok:
                raise ImportFailure("Reading photos and scanned PDFs needs the local AI, which isn't available: "
                                    f"{ctx.ai_reason}")
            texts = []
            for i, img in enumerate(doc.images):
                stage("Reading the photo with the local AI" +
                      (f" (page {i + 1} of {len(doc.images)})" if len(doc.images) > 1 else ""))
                try:
                    texts.append(ai_tools.transcribe(llm, img))
                except LLMError as e:
                    raise ImportFailure(f"The local AI couldn't read the photo: {e}")
            doc.text = "\n\n".join(texts)
            from_photo = True
            ctx.extracted["transcript"] = doc.text
        elif doc.text and doc.kind in ("text", "pdf"):
            ctx.extracted["text_preview"] = doc.text[:8000]

        stage("Working out what kind of document this is")
        doc_type = batch.doc_type if batch.doc_type_forced and batch.doc_type else documents.classify(doc, ctx)
        batch.doc_type = doc_type
        allowed = allowed_categories(m.Category.query.all())
        rules = m.Rule.query.filter_by(is_active=True).all()

        if doc_type == "statement":
            stage("Reading transactions")
            if doc.ofx:
                proposals = statements.from_ofx(doc.ofx, ctx)
            elif doc.tables:
                proposals = statements.from_table(doc.tables[0], ctx)
            elif stockplan.is_plan_statement(doc.text or ""):
                proposals = stockplan.from_statement(doc.text, ctx, m.Rule.query.filter_by(rule_type="rsu").all())
            else:
                proposals = statements.from_text(doc.text, ctx)
        elif doc_type == "receipt":
            proposals = documents.from_receipt(doc.text, ctx, allowed)
        elif doc_type == "payslip":
            proposals = documents.from_payslip(doc.text, ctx, rules)
        elif doc_type == "equity":
            stage("Reading the grant notice")
            proposals = equity.from_grant_notice(doc.text, ctx, m.Rule.query.filter_by(rule_type="rsu").all())
        else:
            proposals = []
            ctx.warn("Couldn't tell whether this is a statement, a receipt or a pay stub. Pick the type above and "
                     "re-read.")

        if overrides.get("flip_signs"):
            for p in proposals:
                if p.target in ("change_event", "rule") and p.amount is not None:
                    p.amount = -p.amount
        if from_photo:
            for p in proposals:
                p.flag("from_photo", 0.9)

        learned = {r.merchant_key: r.category for r in m.ImportMerchantRule.query.all()}
        cache = dict(previous.get("category_cache") or {})
        categorize(proposals, ctx, allowed, learned, cache)
        if doc_type == "statement":
            proposals += statements.suggest_rules(proposals, rules, batch.account_id)
        ctx.extracted["category_cache"] = cache

        if not batch.account_id:
            _suggest_account(batch, doc, ctx, accounts)

        batch.rows = [_to_row(p, i) for i, p in enumerate(proposals)]
        db.session.flush()
        stage("Checking for duplicates and transfers")
        refresh_matches(batch)
        batch.status = "review"
    except ImportWaiting:
        # Not a failure: api/ai.py reads the file as soon as the home computer connects.
        batch.status, batch.error = "waiting", None
    except (ImportFailure, UnsupportedFile) as e:
        batch.status, batch.error = "failed", str(e)
    except Exception as e:  # keep the batch visible with a message instead of a stuck spinner
        log.exception("import %s failed", batch_id)
        batch.status, batch.error = "failed", f"Unexpected error while reading the file: {e}"
    finally:
        batch.mapping = {**(ctx.mapping or {}), "override": overrides or None}
        batch.extracted = ctx.extracted
        batch.warnings = ctx.warnings
        batch.ai_usage = llm.usage()
        batch.stage = None
        db.session.commit()


def _suggest_account(batch, doc, ctx, accounts):
    m = _models()
    acct, why = None, None
    if ctx.suggested_account_id:
        acct = m.db.session.get(m.Account, ctx.suggested_account_id)
        why = "you picked it last time for this kind of file"
    elif doc.ofx:
        acct, why = suggest_account(accounts, last4=(doc.ofx.get("account_id") or "")[-4:] or None,
                                    institution=doc.ofx.get("org"), filename=batch.filename)
    else:
        acct, why = suggest_account(accounts, last4=ctx.extracted.get("account_hint"),
                                    institution=ctx.extracted.get("account_text"), filename=batch.filename)
    if acct and acct.is_active:
        batch.account_id = acct.id
        ctx.info(f"Account set to {acct.name} because {why}. Change it above if that's wrong.")


def _to_row(p: Proposal, i: int):
    m = _models()
    raw = {}
    if isinstance(p.raw, dict):
        raw = {k: v for k, v in p.raw.items() if k in ("cells", "line", "n", "fitid", "trntype", "card", "trade")}
        if p.raw.get("kind") == "rsu_grant":
            raw = dict(p.raw)
    if p.explicit_account:
        raw["explicit_account"] = True
    return m.ImportRow(
        position=i, target=p.target, date=p.date, description=(p.description or "")[:200], amount=p.amount,
        category=p.category, category_source=p.category_source, account_id=p.account_id, frequency=p.frequency,
        confidence=round(p.confidence, 2), flags=list(p.flags), merchant_key=(p.merchant_key or "")[:100] or None,
        external_id=(p.external_id or None), note=p.note, raw=raw or None,
    )


# ── review edits ───────────────────────────────────────────────────────────────

def _update_grant_row(row, data: dict) -> None:
    """A grant row: the ticker (never in the document), its name, and whether to import it."""
    raw = dict(row.raw or {})
    if "ticker" in data:
        ticker = re.sub(r"[^A-Z0-9.\-]", "", str(data["ticker"] or "").upper())[:12]
        raw["ticker"] = ticker
    if "description" in data:
        row.description = str(data["description"] or "")[:200] or row.description
    if "action" in data:
        if data["action"] not in ("import", "skip"):
            raise CommitError("action must be import or skip")
        row.action = data["action"]
    row.raw = raw
    row.user_edited = True


def _set_symbol(batch, row, value) -> int:
    """The ticker of a row that moves shares, which a stock-plan statement doesn't print.

    It goes on every row of the same company in the import that has none yet (or had the same one),
    since one statement is one company's shares. Returns how many other rows took it.
    """
    trade = (row.raw or {}).get("trade")
    if row.target != "change_event" or not trade:
        raise CommitError("Only rows that move shares or pay a dividend have a ticker.")
    symbol = re.sub(r"[^A-Z0-9.\-]", "", str(value or "").upper())[:12] or None
    old, issuer = trade.get("symbol"), trade.get("issuer")
    also = 0
    for r in batch.rows:
        t = (r.raw or {}).get("trade")
        if not t or r.target != "change_event":
            continue
        if r.id != row.id and not (issuer and t.get("issuer") == issuer and t.get("symbol") in (None, old)):
            continue
        r.raw = {**r.raw, "trade": {**t, "symbol": symbol}}
        r.flags = [f for f in (r.flags or []) if f != "needs_ticker"] + ([] if symbol or not t.get("quantity")
                                                                         else ["needs_ticker"])
        also += r.id != row.id
    return also


def update_row(batch, row, data: dict) -> int:
    """Edit one row. Returns how many other rows from the same merchant took the new category too."""
    m = _models()
    if batch.status != "review":
        raise CommitError("Rows can only be changed while the import is in review.", 409)
    allowed = allowed_categories(m.Category.query.all())
    also = 0
    if "symbol" in data:
        also = _set_symbol(batch, row, data["symbol"])
        refresh_matches(batch)
        m.db.session.commit()
        return also
    if row.target == "rsu_grant":
        _update_grant_row(row, data)
        refresh_matches(batch)
        m.db.session.commit()
        return also
    if "amount" in data:
        try:
            row.amount = int(data["amount"]) if data["amount"] is not None else None
        except (TypeError, ValueError):
            raise CommitError("amount must be whole cents")
        row.flags = [f for f in row.flags if f not in ("unparsed_amount", "missing_amount", "zero_amount")]
        if row.amount == 0:
            row.flags = row.flags + ["zero_amount"]
    if "date" in data:
        iso = parse_date(data["date"], "%Y-%m-%d") if data["date"] else None
        if data["date"] and not iso:
            raise CommitError("date must be YYYY-MM-DD")
        row.date = iso
        row.flags = [f for f in row.flags if f not in ("unparsed_date", "missing_date", "ambiguous_date")]
        if not iso:
            row.flags = row.flags + ["missing_date"]
    if "description" in data:
        row.description = str(data["description"] or "")[:200]
    if "category" in data:
        cat = data["category"] or None
        if cat is not None and cat not in allowed:
            raise CommitError(f"unknown category {cat!r}")
        if cat is not None and not fits_direction(cat, row.amount, allowed):
            raise CommitError(f"{allowed[cat]['label']} is an income category; this row is money out")
        row.category, row.category_source = cat, "user"
        row.flags = [f for f in row.flags if f not in ("uncategorized", "low_confidence")]
        if data.get("apply_to_merchant") and row.merchant_key:
            for other in batch.rows:
                if other.id != row.id and other.merchant_key == row.merchant_key and other.target == row.target \
                        and other.category_source != "user" and fits_direction(cat or "misc", other.amount, allowed):
                    other.category, other.category_source = cat, "user"
                    other.flags = [f for f in other.flags if f not in ("uncategorized", "low_confidence")]
                    also += 1
    if "account_id" in data:
        acct = data["account_id"] or None
        if acct and not m.db.session.get(m.Account, acct):
            raise CommitError("unknown account")
        row.account_id = acct
    if "frequency" in data:
        if data["frequency"] not in FREQUENCIES:
            raise CommitError("frequency must be one of " + ", ".join(FREQUENCIES))
        row.frequency = data["frequency"]
    if "action" in data:
        if data["action"] not in ("import", "skip"):
            raise CommitError("action must be import or skip")
        row.action = data["action"]
        row.user_edited = True
    refresh_matches(batch)
    m.db.session.commit()
    return also


BULK_FIELDS = ("action", "category", "account_id", "date", "flip_sign")


def bulk_update(batch, rows, changes: dict) -> dict:
    """Apply the same change to many rows. Rows a change can't apply to are left alone and counted.

    changes: any of action (import|skip), category (slug or None), account_id, date (YYYY-MM-DD), flip_sign (true).
    """
    m = _models()
    if batch.status != "review":
        raise CommitError("Rows can only be changed while the import is in review.", 409)
    changes = {k: v for k, v in (changes or {}).items() if k in BULK_FIELDS}
    if not changes.get("flip_sign"):
        changes.pop("flip_sign", None)
    if not changes:
        raise CommitError("Nothing to change. Give one of: " + ", ".join(BULK_FIELDS))
    allowed = allowed_categories(m.Category.query.all())
    if "action" in changes and changes["action"] not in ("import", "skip"):
        raise CommitError("action must be import or skip")
    cat = changes.get("category") or None
    if cat is not None and cat not in allowed:
        raise CommitError(f"unknown category {cat!r}")
    acct = changes.get("account_id") or None
    if acct and not m.db.session.get(m.Account, acct):
        raise CommitError("unknown account")
    iso = None
    if "date" in changes:
        iso = parse_date(changes["date"], "%Y-%m-%d") if changes["date"] else None
        if not iso:
            raise CommitError("date must be YYYY-MM-DD")

    changed = skipped = 0
    for r in rows:
        touched = False
        if "flip_sign" in changes and r.target != "snapshot" and r.amount:
            r.amount = -r.amount
            r.flags = [f for f in r.flags if f not in ("direction_unknown", "sign_guessed")]
            if r.category and not fits_direction(r.category, r.amount, allowed):
                r.category, r.category_source = None, None  # an income category can't stay on money out
                r.flags = r.flags + ["uncategorized"]
            touched = True
        if "date" in changes:
            r.date = iso
            r.flags = [f for f in r.flags if f not in ("unparsed_date", "missing_date", "ambiguous_date")]
            touched = True
        if "category" in changes and r.target != "snapshot" and (cat is None or fits_direction(cat, r.amount, allowed)):
            r.category, r.category_source = cat, "user"
            r.flags = [f for f in r.flags if f not in ("uncategorized", "low_confidence")]
            touched = True
        if "account_id" in changes and r.target == "change_event":
            r.account_id = acct
            touched = True
        if "action" in changes:
            r.action, r.user_edited = changes["action"], True
            touched = True
        changed += touched
        skipped += not touched
    refresh_matches(batch)
    m.db.session.commit()
    return {"changed": changed, "skipped": skipped}


# ── picking rows for the review screen ─────────────────────────────────────────

ROW_FILTERS = ("all", "import", "review", "ai", "dup", "transfer", "skip")
ROW_TARGETS = ("change_event", "snapshot", "rule", "rsu_grant")
MAX_PAGE = 200


def _in_filter(r, name: str) -> bool:
    flags = set(r.flags or [])
    if name == "import":
        return r.action == "import"
    if name == "skip":
        return r.action == "skip"
    if name == "review":
        return bool(flags & REVIEW_FLAGS)
    if name == "ai":
        return r.category_source == "ai" or bool(flags & {"ai_extracted", "from_photo"})
    if name == "dup":
        return bool(flags & {"duplicate", "possible_duplicate"})
    if name == "transfer":
        return "transfer" in flags
    return True


def select_rows(batch, *, filter: str = "all", q: str = "", target: str | None = None, ids=None) -> list:
    """The batch's rows that match a review filter, a search in the description and a section, in file order.

    With ids, only those rows (the filter and search are ignored: the user picked them by hand).
    """
    if ids is not None:
        wanted = set(ids)
        return [r for r in batch.rows if r.id in wanted]
    _check_filters(filter, target)
    words = (q or "").lower().split()
    return [r for r in batch.rows if _row_matches(r, filter, target, words)]


def _light_rows(batch) -> list:
    """Just the columns the filters and counts read, for every row of the batch, in file order.

    Plain tuples, not ORM rows, so a big import isn't built into thousands of objects (with their
    source cells) only to count them or to show one page.
    """
    m = _models()
    R = m.ImportRow
    return m.db.session.query(R.id, R.action, R.target, R.flags, R.category_source, R.description, R.note) \
        .filter(R.batch_id == batch.id).order_by(R.position).all()


def _check_filters(filter, target):
    if filter not in ROW_FILTERS:
        raise CommitError("filter must be one of " + ", ".join(ROW_FILTERS))
    if target is not None and target not in ROW_TARGETS:
        raise CommitError("target must be one of " + ", ".join(ROW_TARGETS))


def _row_matches(r, filter, target, words) -> bool:
    if target is not None and r.target != target:
        return False
    if not _in_filter(r, filter):
        return False
    if words:
        text = f"{r.description or ''} {r.note or ''}".lower()
        return all(w in text for w in words)
    return True


def rows_page(batch, *, filter="all", q="", target=None, offset=0, limit=50) -> dict:
    _check_filters(filter, target)
    words = (q or "").lower().split()
    ids = [r.id for r in _light_rows(batch) if _row_matches(r, filter, target, words)]
    limit = max(1, min(int(limit), MAX_PAGE))
    offset = max(0, int(offset))
    if offset >= len(ids) and ids:
        offset = ((len(ids) - 1) // limit) * limit  # rows left this filter after an edit: show the last page
    page = ids[offset:offset + limit]
    m = _models()
    by_id = {r.id: r for r in m.ImportRow.query.filter(m.ImportRow.id.in_(page))} if page else {}
    return {"rows": [row_dict(by_id[i]) for i in page], "total": len(ids), "offset": offset, "limit": limit}


def row_counts(batch, rows=None) -> dict:
    """How many rows each filter and section holds, so the screen can show totals without holding the rows."""
    rows = _light_rows(batch) if rows is None else rows
    return {
        "filters": {k: sum(1 for r in rows if _in_filter(r, k)) for k in ROW_FILTERS},
        "targets": {t: sum(1 for r in rows if r.target == t) for t in ROW_TARGETS},
        "import_targets": {t: sum(1 for r in rows if r.target == t and r.action == "import") for t in ROW_TARGETS},
    }


def set_batch_account(batch, account_id):
    m = _models()
    if batch.status not in ("review", "failed"):
        raise CommitError("The account can only be changed before the import is committed.", 409)
    if account_id and not m.db.session.get(m.Account, account_id):
        raise CommitError("unknown account")
    batch.account_id = account_id or None
    refresh_matches(batch)
    m.db.session.commit()


def prepare_reprocess(batch, *, doc_type=None, mapping=None, flip_signs=None) -> None:
    """Store the user's corrections; the caller then queues process_batch."""
    m = _models()
    if batch.status == "committed":
        raise CommitError("Undo the import before re-reading the file.", 409)
    override = dict((batch.mapping or {}).get("override") or {})
    if doc_type:
        if doc_type not in ("statement", "receipt", "payslip", "equity"):
            raise CommitError("doc_type must be statement, receipt, payslip or equity")
        batch.doc_type, batch.doc_type_forced = doc_type, True
    if mapping is not None:
        clean = {}
        for k in MAPPING_KEYS:
            v = mapping.get(k)
            if k in ("date_format", "sign_convention"):
                clean[k] = v or None
            else:
                clean[k] = int(v) if v not in (None, "", -1, "-1") else None
        override["mapping"] = clean
    if flip_signs:
        override["flip_signs"] = not override.get("flip_signs", False)
    batch.mapping = {**(batch.mapping or {}), "override": override or None}
    batch.status, batch.stage = "processing", "Waiting to start"
    m.db.session.commit()


# ── commit / undo ──────────────────────────────────────────────────────────────

def commit_batch(batch, force: bool = False) -> dict:
    m = _models()
    db = m.db
    if batch.status != "review":
        raise CommitError("This import isn't waiting for review.", 409)
    if batch.doc_type == "statement" and not batch.account_id:
        raise CommitError("Choose which account this statement belongs to.")
    newly = refresh_matches(batch)
    if newly and not force:
        db.session.commit()
        raise CommitError(f"{newly} row(s) now match entries already in your data, probably from another import. "
                          "They've been unticked; check them and import again.", 409)
    created = {"change_events": [], "snapshots": [], "rules": [], "categories": [], "learned": 0}
    bad = []
    no_ticker = [r for r in batch.rows if r.action == "import" and r.target == "change_event"
                 and ((r.raw or {}).get("trade") or {}).get("quantity") and not (r.raw or {})["trade"].get("symbol")]
    if no_ticker:
        raise CommitError(f"{len(no_ticker)} ticked row(s) move shares but have no ticker. Type the ticker on one "
                          "of them, or untick them.")
    for r in batch.rows:
        if r.action != "import":
            continue
        acct = r.account_id or batch.account_id
        if r.target == "change_event":
            trade = (r.raw or {}).get("trade") or {}
            if not r.date or r.amount is None or (r.amount == 0 and not trade.get("quantity")):
                bad.append(r)
                continue
            category = r.category
            if "transfer" in (r.flags or []) and r.category_source != "user":
                # Kept so the account's balance adds up; the category keeps it out of income and spending.
                category = "transfer"
            obj = m.ChangeEvent(date=r.date, description=r.description or "(imported)", amount=r.amount,
                                account_id=acct, category=category, change_type="imported",
                                note=_note(r, batch), symbol=trade.get("symbol"), quantity=trade.get("quantity"),
                                tax_treatment=trade.get("tax_treatment") if category != "transfer" else None)
            key = "change_events"
        elif r.target == "snapshot":
            if not acct or not r.date or r.amount is None or r.amount < 0:
                bad.append(r)
                continue
            obj = m.Snapshot(entity_type="cash", entity_id=acct, date=r.date, value=r.amount,
                             note=f"Balance from {batch.filename}"[:500])
            key = "snapshots"
        elif r.target == "rsu_grant":
            g = r.raw or {}
            if not g.get("ticker"):
                raise CommitError("Enter the stock's ticker for the RSU grant (it isn't in the document).")
            if not g.get("vests"):
                bad.append(r)
                continue
            settings = m.Settings.query.first()
            rule = m.Rule(
                name=r.description, rule_type="rsu", start_date=g.get("grant_date") or r.date,
                end_date=None, schedule=[{"date": v["date"], "shares": v["shares"]} for v in g["vests"]],
                config={"ticker": g["ticker"], "total_shares": g.get("total_shares"), "grant_date": g.get("grant_date"),
                        "grant_number": g.get("grant_number"), "company": g.get("company"), "price_at_grant": 0,
                        "withholding_rate": settings.default_withholding_rate if settings else 2200,
                        "schedule_source": "document"},
                note=_note(r, batch),
            )
            db.session.add(rule)
            db.session.flush()
            r.created_id = rule.id
            created["rules"].append(rule.id)
            continue
        elif r.target == "rule":
            if not r.date or not r.amount or r.frequency not in FREQUENCIES:
                bad.append(r)
                continue
            obj = m.Rule(name=(r.description or "Imported rule")[:100], rule_type="income" if r.amount > 0 else "expense",
                         account_id=acct, amount=abs(r.amount), frequency=r.frequency, start_date=r.date,
                         category=r.category, note=r.note)
            key = "rules"
        else:
            continue
        db.session.add(obj)
        db.session.flush()
        r.created_id = obj.id
        created[key].append(obj.id)
    if bad:
        db.session.rollback()
        raise CommitError(f"{len(bad)} ticked row(s) are missing a date, an amount or an account. Fix or untick them.")

    existing = {c.slug for c in m.Category.query.all()}
    starter = {s: (label, typ, color) for s, label, typ, color in STARTER_CATEGORIES}
    used = {r.category for r in batch.rows if r.action == "import" and r.category} - existing
    if any(r.action == "import" and "transfer" in (r.flags or []) for r in batch.rows) and "transfer" not in existing:
        used.add("transfer")
    for slug in sorted(used):
        if slug in starter:
            label, typ, color = starter[slug]
            db.session.add(m.Category(slug=slug, label=label, type=typ, color=color))
            created["categories"].append(slug)

    learned = {}
    for r in batch.rows:
        if r.target == "change_event" and r.category_source == "user" and r.category and r.merchant_key:
            learned[r.merchant_key] = r.category
    for key, cat in learned.items():
        rule = m.ImportMerchantRule.query.filter_by(merchant_key=key).first()
        if rule:
            rule.category, rule.hits = cat, rule.hits + 1
        else:
            db.session.add(m.ImportMerchantRule(merchant_key=key, category=cat, hits=1))
    created["learned"] = len(learned)

    mp = batch.mapping or {}
    if mp.get("signature") and mp.get("source") in ("rules", "ai", "user", "saved"):
        saved = {k: mp.get(k) for k in MAPPING_KEYS}
        if (mp.get("override") or {}).get("flip_signs") and saved.get("amount_col") is not None:
            saved["sign_convention"] = ("positive_is_money_out" if saved.get("sign_convention") != "positive_is_money_out"
                                        else "negative_is_money_out")
        prof = m.ImportProfile.query.filter_by(signature=mp["signature"]).first()
        if prof:
            prof.mapping, prof.uses, prof.account_id = saved, prof.uses + 1, batch.account_id or prof.account_id
        else:
            db.session.add(m.ImportProfile(signature=mp["signature"], headers=mp.get("headers") or [], mapping=saved,
                                           account_id=batch.account_id, uses=1))

    batch.status = "committed"
    batch.committed_at = datetime.utcnow().isoformat(timespec="seconds")
    batch.created = created
    db.session.commit()
    return created


def _note(r, batch) -> str:
    base = f"Imported from {batch.filename}"
    return f"{r.note} · {base}"[:1000] if r.note else base


def undo_batch(batch) -> dict:
    m = _models()
    if batch.status != "committed":
        raise CommitError("Only a committed import can be undone.", 409)
    kinds = {"change_event": m.ChangeEvent, "snapshot": m.Snapshot, "rule": m.Rule, "rsu_grant": m.Rule}
    removed = 0
    for r in batch.rows:
        if r.created_id and r.target in kinds:
            obj = m.db.session.get(kinds[r.target], r.created_id)
            if obj is not None:
                m.db.session.delete(obj)
                removed += 1
            r.created_id = None
    batch.status, batch.committed_at, batch.created = "review", None, None
    m.db.session.commit()
    return {"removed": removed}


def discard_batch(batch) -> None:
    m = _models()
    if batch.status == "committed":
        raise CommitError("Undo the import before deleting it.", 409)
    path = batch.stored_path
    m.db.session.delete(batch)
    m.db.session.commit()
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


# ── serialization ──────────────────────────────────────────────────────────────

def row_dict(r) -> dict:
    raw = r.raw or {}
    return {
        "id": r.id, "position": r.position, "target": r.target, "action": r.action, "date": r.date,
        "description": r.description, "amount": r.amount, "category": r.category,
        "category_source": r.category_source, "account_id": r.account_id, "frequency": r.frequency,
        "confidence": r.confidence, "flags": r.flags or [], "match": r.match, "merchant_key": r.merchant_key,
        "note": r.note, "source": raw.get("cells") or raw.get("line"), "created_id": r.created_id,
        "needs_review": bool(set(r.flags or []) & REVIEW_FLAGS),
        "grant": raw if r.target == "rsu_grant" else None,
        "trade": raw.get("trade") if r.target == "change_event" else None,
    }


def batch_summary(b, rows=None) -> dict:
    rows = _light_rows(b) if rows is None else rows
    return {
        "id": b.id, "filename": b.filename, "file_kind": b.file_kind, "doc_type": b.doc_type, "status": b.status,
        "stage": b.stage, "account_id": b.account_id, "created_at": b.created_at, "committed_at": b.committed_at,
        "error": b.error,
        "counts": {
            "rows": len(rows),
            "to_import": sum(1 for r in rows if r.action == "import"),
            "needs_review": sum(1 for r in rows if set(r.flags or []) & REVIEW_FLAGS),
            "duplicates": sum(1 for r in rows if {"duplicate", "possible_duplicate"} & set(r.flags or [])),
        },
    }


def batch_detail(b, with_rows: bool = True) -> dict:
    """One import in full. with_rows=False leaves the rows out; the review screen pages them with rows_page."""
    m = _models()
    light = _light_rows(b)
    out = batch_summary(b, light)
    mapping = dict(b.mapping or {})
    extracted = {k: v for k, v in (b.extracted or {}).items() if k != "category_cache"}
    if with_rows:
        out["rows"] = [row_dict(r) for r in b.rows]
    out.update({
        "mapping": mapping, "extracted": extracted, "warnings": b.warnings or [], "ai_usage": b.ai_usage or {},
        "created": b.created, "row_counts": row_counts(b, light),
        "categories": [{"slug": k, **v} for k, v in sorted(allowed_categories(m.Category.query.all()).items(),
                                                            key=lambda kv: kv[1]["label"].lower())],
        "has_file": bool(b.stored_path and os.path.exists(b.stored_path)),
        "is_image": b.file_kind == "image",
        "doc_type_forced": b.doc_type_forced,
        "balance_check": balance_check(b),
        "gap_effect": gap_effect(b),
    })
    return out


def balance_check(b) -> dict | None:
    """Does the statement's closing balance match the balance before it plus the transactions since?

    The balance before it is the statement's own opening balance when it has one,
    else the account's latest earlier record. The transactions are the ones
    already in your data and the ones ticked in this import. None when the file has
    no closing balance or no account is chosen.
    status: first (no earlier balance to start from) | ok | gap
    """
    from api._data import account_points, thresholds
    from engine import ledger

    m = _models()
    mine_snaps = sorted((r for r in b.rows if r.target == "snapshot" and r.action == "import" and r.date
                         and r.amount is not None), key=lambda r: r.date)
    account = m.db.session.get(m.Account, b.account_id) if b.account_id else None
    if not mine_snaps or account is None:
        return None
    close = mine_snaps[-1]
    owed = ledger.is_owed(account.type)
    out = {"date": close.date, "actual": close.amount, "owed": owed, "account": account.name}
    by_date = dict(account_points(account, before=close.date))
    opening = {r.date: r.amount for r in mine_snaps[:-1]}
    by_date.update(opening)
    if not by_date:
        return {**out, "status": "first"}
    since_date = max(by_date)
    since_value = by_date[since_date]
    mine_ids = {r.created_id for r in b.rows if r.created_id}
    existing = [c for c in m.ChangeEvent.query.filter(
        m.ChangeEvent.account_id == account.id, m.ChangeEvent.date > since_date, m.ChangeEvent.date <= close.date).all()
        if c.id not in mine_ids and ledger.is_actual({"change_type": c.change_type}) and c.amount]
    mine = [r for r in b.rows if r.target == "change_event" and r.action == "import" and r.amount and r.date
            and (r.account_id or b.account_id) == account.id and since_date < r.date <= close.date]
    flow = sum(c.amount for c in existing) + sum(r.amount for r in mine)
    expected = since_value + ledger.sign(owed) * flow
    gap = close.amount - expected
    limits = thresholds()
    ok = abs(gap) <= ledger.tolerance(close.amount, limits["gap_abs_cents"], limits["gap_bps"])
    return {**out, "status": "ok" if ok else "gap", "expected": expected, "gap": gap,
            "since_date": since_date, "since_value": since_value, "since_opening": since_date in opening,
            "count_existing": len(existing), "count_here": len(mine)}


def gap_effect(b) -> list[dict] | None:
    """What a committed import did to the accounts' balance checks: the differences it shrank, grew or added.

    Each item is a balance check (engine.ledger.balance_checks) plus before_gap and
    before_status: the same record's check without this import (None for a balance
    this import recorded). Newest first, at most 8.
    """
    if b.status != "committed":
        return None
    from api._data import balance_checks

    accounts = {r.account_id or b.account_id for r in b.rows if r.created_id and r.target in ("change_event", "snapshot")}
    accounts.discard(None)
    if not accounts:
        return None
    after = balance_checks(account_ids=accounts)
    before = balance_checks(account_ids=accounts, exclude_batch=b.id)
    out = []
    for acct, checks in after.items():
        prior = {c["date"]: c for c in before.get(acct, [])}
        for c in checks:
            p = prior.get(c["date"])
            if p and p["gap"] == c["gap"] and p["status"] == c["status"]:
                continue
            if c["status"] == "untracked" and (p is None or p["status"] == "untracked"):
                continue
            out.append({**c, "before_gap": p["gap"] if p else None, "before_status": p["status"] if p else None})
    out.sort(key=lambda c: c["date"], reverse=True)
    return out[:8]

