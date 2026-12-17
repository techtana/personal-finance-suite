"""REST API for the financial independence page, and for which optional analyses the menu lists."""

from flask import Blueprint, jsonify, request

from api import _data
from engine import independence as fi
from models import Settings, db

bp = Blueprint("api_independence", __name__)

SHOW = ("auto", "on", "off")


def _stored() -> tuple[str, dict, dict, str]:
    """(show, saved inputs, tax profile, currency). Read-only: a fresh database has no settings row yet."""
    s = Settings.query.first()
    raw = (s.independence if s else None) or {}
    if not isinstance(raw, dict):
        raw = {}
    show = raw.get("show") if raw.get("show") in SHOW else "auto"
    return show, fi.clean_inputs(raw.get("inputs"))[0], (s.tax_profile if s else None) or {}, (s.currency if s else "USD")


def _user(today: str) -> dict:
    """What the user's own records say: suggested inputs, savings so far, and whether the page fits them."""
    from api.overview import position_summary

    show, saved, tax_profile, currency = _stored()
    entities, rules = _data.load_entities(today=today), _data.rule_dicts()
    position = position_summary(today, entities)
    auto = fi.relevance(currency, fi.invests(entities, rules), position["runway"]["liquid_months"])
    defaults, sources = fi.suggested(entities, rules, position["cost_of_living"], tax_profile)
    age = tax_profile.get("age")
    return {"show": show, "auto": auto, "shown": auto["shown"] if show == "auto" else show == "on",
            "saved": saved, "defaults": defaults, "sources": sources, "age": int(age) if age else None,
            "savings": fi.savings(entities, position["net_worth"]["liquid"]["net"]),
            "family": fi.likely_supports_family(rules, tax_profile)}


def _answer(user: dict, inputs: dict) -> dict:
    p = fi.with_defaults(inputs, user["defaults"])
    result = fi.calculate(p)
    warnings, basis = fi.notes(p, result)
    if user["sources"].get("base_self_spending") and "base_self_spending" not in inputs \
            and p["num_children"] + p["num_adult_dependents"]:
        warnings.insert(0, "Yearly spending comes from your own records, which may already include what you spend on the "
                           "people you support. Enter your spending without them, or they count twice.")
    target = result.get("required_principal")
    wait = max(0, p["target_retirement_age"] - user["age"]) if user["age"] else None
    return {
        "inputs": p, "saved": user["saved"], "sources": {k: v for k, v in user["sources"].items() if k not in inputs},
        "result": result, "warnings": warnings, "basis": basis,
        "accounts": fi.compare_accounts(p), "households": fi.household_table(p),
        "savings": user["savings"], "progress": user["savings"] / target if target else None,
        # The same target in the money of the year withdrawals start
        "years_until": wait, "target_then": round(target * (1 + p["inflation_rate"]) ** wait) if target and wait else None,
        "family": user["family"], "show": user["show"], "shown": user["shown"], "auto": user["auto"],
        "regions": fi.REGIONS, "care_costs": fi.CARE_COSTS,
    }


@bp.route("/analyses", methods=["GET"])
def analyses():
    """Which optional analyses the menu lists, and why: the user's choice, or what their data suggests."""
    user = _user(_data.today_iso())
    return jsonify({"independence": {k: user[k] for k in ("show", "shown", "auto")}})


@bp.route("/independence", methods=["GET"])
def independence():
    """The target and projection from the saved inputs, filled in from the user's own records."""
    user = _user(_data.today_iso())
    return jsonify(_answer(user, user["saved"]))


@bp.route("/independence/calculate", methods=["POST"])
def what_if():
    """The same answer for inputs that are not saved. Body: {"inputs": {...}}"""
    inputs, errors = fi.clean_inputs((request.get_json(silent=True) or {}).get("inputs"))
    if errors:
        return jsonify({"error": ". ".join(errors) + "."}), 422
    return jsonify(_answer(_user(_data.today_iso()), inputs))


@bp.route("/independence/profile", methods=["PATCH"])
def update_profile():
    """Body: {"show": "auto|on|off"} and/or {"inputs": {...}} (replaces the saved inputs; {} forgets them)."""
    data = request.get_json(silent=True) or {}
    settings = Settings.query.first()
    if not settings:
        settings = Settings()
        db.session.add(settings)
    stored = dict(settings.independence or {})
    if "show" in data:
        if data["show"] not in SHOW:
            return jsonify({"error": "show must be auto, on or off"}), 422
        stored["show"] = data["show"]
    if "inputs" in data:
        inputs, errors = fi.clean_inputs(data["inputs"])
        if errors:
            return jsonify({"error": ". ".join(errors) + "."}), 422
        stored["inputs"] = inputs
    settings.independence = stored
    db.session.commit()
    return jsonify({"show": stored.get("show", "auto"), "inputs": stored.get("inputs", {})})
