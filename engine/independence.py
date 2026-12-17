"""Financial independence: how much would have to be invested to live on it, after tax.

From a spending target (you, plus any children and parents you support) to the
savings that would carry it:

  1. spending       your own costs grow with inflation, care and education costs faster
  2. withdrawal     what has to come out so that much is left after tax (tax_on)
  3. rate           what can be drawn each year: 3.5% for good, 4% over 30 years for
                    invested money; for cash, the yield after tax less inflation
  4. target         withdrawal / rate

People you support for a limited time (horizon "finite") don't need to be funded for good:
the target is your own costs / rate, plus what their years cost, discounted at that same
rate. Discounting at the expected return instead (`at_expected_return`) gives a smaller
number, but it only holds if markets return the average every single year, so it is shown
next to the target and never used as the target.

Everything is worked out in today's dollars; tax brackets and credits are assumed to keep
up with inflation, which is the same thing. Money is in cents, rates are fractions.
Pure functions: api/independence.py loads the user's data.
"""

from __future__ import annotations

from engine.security import LIQUID_ASSET_KINDS
from engine.tax import _bracket_tax, _preferential_tax
from engine.tax_tables import D, FILING_STATUSES, tables_for

TAX_YEAR = 2026

# What one person costs a year in a high-cost US metro (multiplier 1.00).
CARE_COSTS = {
    "baseline": {"child": 28_000 * D, "parent": 42_000 * D},
    "upper_middle": {"child": 48_000 * D, "parent": 84_000 * D},
}
REGIONS = [
    {"key": "high_cost_metro", "label": "High-cost US metro", "multiplier": 1.00,
     "examples": "San Francisco Bay Area, New York, Boston, Seattle, Honolulu"},
    {"key": "above_average_metro", "label": "Above-average US metro", "multiplier": 0.85,
     "examples": "Denver, Austin, Chicago, Washington D.C., Miami, San Diego"},
    {"key": "us_national_average", "label": "US average", "multiplier": 0.70,
     "examples": "Mid-sized cities and suburbs: Phoenix, Raleigh, Minneapolis"},
    {"key": "low_cost_us", "label": "Low-cost US", "multiplier": 0.55,
     "examples": "Rural areas and low-cost states"},
    {"key": "international_low_cost", "label": "Low-cost abroad", "multiplier": 0.45,
     "examples": "Portugal, Mexico, Thailand, Malaysia; add international health insurance"},
]
REGION_MULTIPLIER = {r["key"]: r["multiplier"] for r in REGIONS}
SAFE_RATE = {"perpetual": 0.035, "30_year": 0.040}
CHILD_LAST_AGE = 22
CASH_YIELD = 0.045
HOUSEHOLDS = [("Just you", 0, 0), ("1 child", 1, 0), ("2 children", 2, 0),
              ("1 child + 1 parent", 1, 1), ("2 children + 2 parents", 2, 2)]

CHOICES = {
    "asset_class": ("market", "cash"),
    "horizon_type": ("perpetual", "30_year"),
    "account_type": ("roth", "taxable_brokerage", "traditional"),
    "filing_status": tuple(FILING_STATUSES),
    "dependent_horizon_mode": ("perpetual", "finite"),
    "care_tier": tuple(CARE_COSTS),
    "region_preset": tuple(REGION_MULTIPLIER),
}
# name: (type, lowest, highest). Money in cents, rates as fractions.
NUMBERS = {
    "base_self_spending": (int, 1_000 * D, 10_000_000 * D),
    "nominal_return": (float, 0.0, 0.20),
    "inflation_rate": (float, 0.0, 0.15),
    "care_inflation_premium": (float, 0.0, 0.10),
    "cost_basis_ratio": (float, 0.0, 1.0),
    "state_rate": (float, 0.0, 0.15),
    "target_retirement_age": (int, 18, 100),
    "num_children": (int, 0, 12),
    "num_adult_dependents": (int, 0, 8),
    "adult_support_years": (int, 1, 50),
    "col_multiplier": (float, 0.1, 3.0),
    "custom_child_cost": (int, 0, 1_000_000 * D),
    "custom_parent_cost": (int, 0, 1_000_000 * D),
}
LABELS = {
    "base_self_spending": "Yearly spending", "nominal_return": "Yearly return", "inflation_rate": "Inflation",
    "care_inflation_premium": "Extra inflation for care", "cost_basis_ratio": "Share that is your own money",
    "state_rate": "State tax rate", "target_retirement_age": "Age when withdrawals start",
    "num_children": "Children", "num_adult_dependents": "Parents or other adults",
    "adult_support_years": "Years of support for adults", "col_multiplier": "Regional cost multiplier",
    "custom_child_cost": "Cost per child", "custom_parent_cost": "Cost per parent", "children_ages": "Children's ages",
}
DEFAULTS = {
    "base_self_spending": 50_000 * D, "nominal_return": None, "inflation_rate": 0.025, "asset_class": "market",
    "horizon_type": "perpetual", "account_type": "roth", "cost_basis_ratio": 0.50, "filing_status": "single",
    "state_rate": 0.0, "target_retirement_age": 60, "num_children": 0, "children_ages": [],
    "num_adult_dependents": 0, "adult_support_years": 20, "dependent_horizon_mode": "perpetual",
    "care_tier": "baseline", "region_preset": "high_cost_metro", "col_multiplier": None,
    "care_inflation_premium": 0.020, "custom_child_cost": None, "custom_parent_cost": None,
}


# ── Inputs ────────────────────────────────────────────────────────────────────

def clean_inputs(raw) -> tuple[dict, list[str]]:
    """(the recognised, valid inputs, what was wrong with the rest). Empty values mean "use the default"."""
    out, errors = {}, []
    for key, value in (raw if isinstance(raw, dict) else {}).items():
        if value is None or value == "" or key not in DEFAULTS:
            continue
        if key in CHOICES:
            if value in CHOICES[key]:
                out[key] = value
            else:
                errors.append(f"{key} must be one of: {', '.join(CHOICES[key])}")
        elif key == "children_ages":
            try:
                ages = [int(a) for a in value]
                if any(not 0 <= a <= CHILD_LAST_AGE for a in ages):
                    raise ValueError
                out[key] = ages[:NUMBERS["num_children"][2]]
            except (TypeError, ValueError):
                errors.append(f"{LABELS[key]} must be whole numbers from 0 to {CHILD_LAST_AGE}")
        else:
            kind, low, high = NUMBERS[key]
            try:
                number = kind(value)
                if not low <= number <= high:  # also false for NaN
                    raise ValueError
                out[key] = number
            except (TypeError, ValueError, OverflowError):
                unit = (lambda v: f"${v / 100:,.0f}") if high >= 1_000_000 * D else \
                    (lambda v: f"{v * 100:g}%") if kind is float and key != "col_multiplier" else (lambda v: f"{v:g}")
                errors.append(f"{LABELS[key]} must be between {unit(low)} and {unit(high)}")
    return out, errors


def with_defaults(inputs: dict, defaults: dict | None = None) -> dict:
    p = {**DEFAULTS, **(defaults or {}), **inputs}
    if p["nominal_return"] is None:
        p["nominal_return"] = CASH_YIELD if p["asset_class"] == "cash" else 0.08
    if p["col_multiplier"] is None:
        p["col_multiplier"] = REGION_MULTIPLIER[p["region_preset"]]
    n = p["num_children"]
    p["children_ages"] = (list(p["children_ages"]) + [0] * n)[:n]  # an age not given counts as a newborn
    return p


# ── Tax ───────────────────────────────────────────────────────────────────────

def dependents_in(p: dict, year: int) -> dict:
    """Who is supported in a year (0 = the first), and which credits they bring."""
    rolling = p["dependent_horizon_mode"] == "perpetual"  # someone is always that age
    ages = [a if rolling else a + year for a in p["children_ages"]]
    ages = [a for a in ages if a <= CHILD_LAST_AGE]
    adults = p["num_adult_dependents"] if rolling or year < p["adult_support_years"] else 0
    young = sum(1 for a in ages if a < 17)
    return {"children": len(ages), "adults": adults, "under_17": young, "other": len(ages) - young + adults}


NOBODY = {"children": 0, "adults": 0, "under_17": 0, "other": 0}


def status_for(p: dict, dep: dict) -> str:
    """Someone single who supports a dependent files as head of household."""
    return "hoh" if p["filing_status"] == "single" and dep["children"] + dep["adults"] else p["filing_status"]


def tax_on(amount: int, kind: str, p: dict, dep: dict) -> int:
    """Federal and state tax on one year's withdrawal (or, kind "interest", on one year's interest).

    The state rate is the flat effective rate from the tax profile, as on the Taxes page.
    """
    if kind == "roth" or amount <= 0:
        return 0
    t, _ = tables_for(TAX_YEAR)
    status = status_for(p, dep)
    income = round(amount * (1 - p["cost_basis_ratio"])) if kind == "taxable_brokerage" else amount
    taxable = max(0, income - t["standard_deduction"][status])
    if kind == "taxable_brokerage":
        federal, _ = _preferential_tax(0, taxable, t["ltcg"][status])
    else:
        federal, _, _ = _bracket_tax(taxable, t["brackets"][status])
    credit = dep["under_17"] * t["child_tax_credit"] + dep["other"] * t["other_dependent_credit"]
    over = max(0, income - t["dependent_credit_phase_start"][status])
    credit = max(0, credit - -(-over // (1_000 * D)) * 50 * D)  # $50 less per $1,000 over, or part of it
    federal = max(0, federal - credit)
    if kind != "traditional":  # retirement withdrawals aren't investment income
        federal += round(max(0, income - t["niit_threshold"][status]) * t["niit_rate"])
    return federal + round(income * p["state_rate"])


def gross_for(net: int, p: dict, dep: dict) -> int:
    """The withdrawal that leaves `net` after tax."""
    kind = p["account_type"]
    if kind == "roth" or net <= 0:
        return max(0, net)
    low, high = net, net
    while high - tax_on(high, kind, p, dep) < net:
        low, high = high, high * 2
    while high - low > 1:
        mid = (low + high) // 2
        if mid - tax_on(mid, kind, p, dep) < net:
            low = mid
        else:
            high = mid
    return high


def cash_target(net: int, p: dict, dep: dict) -> int | None:
    """Savings whose interest, after tax and after keeping up with inflation, pays `net`. None: never.

    Tax is due on the whole interest, including the part that only makes up for inflation.
    """
    r, i = p["nominal_return"], p["inflation_rate"]

    def left(principal):
        return principal * (r - i) - tax_on(round(principal * r), "interest", p, dep)

    low = high = net
    while left(high) < net:
        low, high = high, high * 1.05
        if high > net * 5_000:
            return None
    for _ in range(60):
        mid = (low + high) / 2
        low, high = (mid, high) if left(mid) < net else (low, mid)
    return round(high)


# ── The calculation ───────────────────────────────────────────────────────────

def unit_costs(p: dict) -> dict:
    tier = CARE_COSTS[p["care_tier"]]
    return {k: tier[k] if p[f"custom_{k}_cost"] is None else p[f"custom_{k}_cost"] for k in ("child", "parent")}


def spending_in(p: dict, year: int, dep: dict) -> int:
    """After-tax spending in a year, in today's dollars. Care costs outgrow general inflation."""
    unit = unit_costs(p)
    care = p["col_multiplier"] * (dep["children"] * unit["child"] + dep["adults"] * unit["parent"])
    ahead = (1 + p["inflation_rate"] + p["care_inflation_premium"]) / (1 + p["inflation_rate"])
    return round(p["base_self_spending"] + care * ahead ** year)


def calculate(p: dict) -> dict:
    """The target and its year-by-year projection, from complete inputs (with_defaults)."""
    inflation, nominal = p["inflation_rate"], p["nominal_return"]
    cash = p["asset_class"] == "cash"
    taxed_interest = cash and p["account_type"] == "taxable_brokerage"
    first = dependents_in(p, 0)
    net0 = spending_in(p, 0, first)
    common = {"year_1_net_spending": net0, "unit_costs": unit_costs(p), "col_multiplier": p["col_multiplier"],
              "filing_status_used": status_for(p, first)}

    # What can be drawn each year, and how fast what stays invested grows.
    growth = nominal
    if not cash:
        rate = SAFE_RATE[p["horizon_type"]]
    elif taxed_interest:
        principal = cash_target(net0, p, first)
        if principal is None:
            return {**common, "status": "unsustainable", "swr_real": None}
        growth = nominal - tax_on(round(principal * nominal), "interest", p, first) / principal
        rate = growth - inflation
    else:
        rate = nominal - inflation
    if rate <= 1e-9:
        return {**common, "status": "unsustainable", "swr_real": rate}

    def gross(net, dep):
        return net if taxed_interest else gross_for(net, p, dep)

    years = 30 if p["horizon_type"] == "30_year" else 50
    schedule = []
    for year in range(years):
        dep = dependents_in(p, year)
        net = spending_in(p, year, dep)
        schedule.append({"net": net, "gross": gross(net, dep), "dep": dep})

    own = gross(p["base_self_spending"], NOBODY)
    real_growth = (1 + growth) / (1 + inflation)
    expected = None
    if p["dependent_horizon_mode"] == "perpetual" or not (first["children"] or first["adults"]):
        target = schedule[0]["gross"] / rate
    else:
        target = own / rate + sum((s["gross"] - own) / (1 + rate) ** t for t, s in enumerate(schedule))
        floor = own / rate if p["horizon_type"] == "perpetual" else 0
        expected = round(sum(s["gross"] / real_growth ** t for t, s in enumerate(schedule))
                         + floor / real_growth ** years)
    target = round(target)

    balance, runs_out, projection = float(target), None, []
    for year, s in enumerate(schedule):
        start = balance
        balance = (start - s["gross"]) * real_growth
        if balance < 0:
            runs_out = runs_out or year + 1
            balance = 0.0
        lift = (1 + inflation) ** year
        projection.append({
            "year": year + 1, "net_spending": round(s["net"] * lift), "gross_withdrawal": round(s["gross"] * lift),
            "estimated_tax": round(start * (nominal - growth) * lift) if taxed_interest
            else round((s["gross"] - s["net"]) * lift),
            "nominal_balance": round(balance * lift * (1 + inflation)), "real_balance": round(balance),
            "real_spending": s["net"], "children": s["dep"]["children"], "adults": s["dep"]["adults"]})

    tax0 = tax_on(round(target * nominal), "interest", p, first) if taxed_interest else schedule[0]["gross"] - net0
    return {**common, "status": "ok", "required_principal": target, "swr_real": rate,
            "year_1_gross_withdrawal": net0 + tax0, "estimated_year_1_tax": tax0,
            "first_year_draw": schedule[0]["gross"] / target, "at_expected_return": expected,
            "runs_out_year": runs_out, "projection": projection}


def target_for(p: dict, **changes) -> int | None:
    return calculate({**p, **changes}).get("required_principal")


def compare_accounts(p: dict) -> dict:
    """The same spending, if the savings sat in each kind of account."""
    return {a: target_for(p, account_type=a) for a in CHOICES["account_type"]}


def household_table(p: dict) -> list[dict]:
    """Starting points for typical households, at your own spending, region and tax settings."""
    rows = []
    for label, children, adults in HOUSEHOLDS:
        row = {"label": label, "num_children": children, "num_adult_dependents": adults, "tiers": {}}
        for tier in CARE_COSTS:
            q = {**p, "num_children": children, "children_ages": [0] * children, "num_adult_dependents": adults,
                 "care_tier": tier, "dependent_horizon_mode": "perpetual", "custom_child_cost": None,
                 "custom_parent_cost": None}
            row["tiers"][tier] = {"net": spending_in(q, 0, dependents_in(q, 0)),
                                  "roth": target_for(q, account_type="roth"),
                                  "traditional": target_for(q, account_type="traditional")}
        rows.append(row)
    return rows


def notes(p: dict, r: dict) -> tuple[list[str], list[str]]:
    """(warnings, what the figure assumes), in plain words."""
    warn, basis = [], []
    unit, people = r["unit_costs"], p["num_children"] + p["num_adult_dependents"]
    if r["status"] != "ok":
        warn.append("After tax, this yield doesn't keep up with inflation, so no amount of savings would last at it. "
                    "Try a higher yield, or invested money instead of cash.")
        return warn, basis
    if r["runs_out_year"]:
        warn.append(f"At the return you entered the money runs out in year {r['runs_out_year']}: "
                    "the return is too low for this rate of withdrawal and these costs.")
    if r["first_year_draw"] > r["swr_real"] + 0.0005:
        warn.append(f"The first year draws {r['first_year_draw']:.1%} of the target, above the {r['swr_real']:.1%} "
                    "long-run rate, because support for others ends later. A market fall in the early years would hurt more.")
    if p["account_type"] != "taxable_brokerage" and p["target_retirement_age"] < 60:
        warn.append("Withdrawals from retirement accounts before 59½ usually cost an extra 10%. Common ways around it: "
                    "the rule of 55, 72(t) payments or a Roth conversion ladder. The extra 10% isn't included here.")
    if p["asset_class"] == "cash":
        basis.append(f"Cash at {p['nominal_return']:.2%}: tax is taken from all the interest first, then inflation."
                     if p["account_type"] == "taxable_brokerage" else f"Cash at {p['nominal_return']:.2%}, less inflation.")
    else:
        basis.append(f"A {r['swr_real']:.1%} yearly withdrawal, "
                     + ("meant to last indefinitely." if p["horizon_type"] == "perpetual" else "meant to last 30 years.")
                     + " Your expected return only shapes the chart, never the target, because returns don't arrive evenly.")
    if people:
        basis.append(f"${unit['child'] / 100:,.0f} a year per child and ${unit['parent'] / 100:,.0f} per parent or other adult, "
                     f"times {p['col_multiplier']:.2f} for your region. 1.00 is a high-cost US metro, the cautious end.")
        basis.append(f"Care and education costs grow {p['inflation_rate'] + p['care_inflation_premium']:.1%} a year, "
                     f"against {p['inflation_rate']:.1%} for everything else.")
    if r["filing_status_used"] != p["filing_status"]:
        basis.append("Files as head of household while supporting someone.")
    if p["account_type"] != "roth":
        basis.append(f"{TAX_YEAR} federal tax, assumed to keep up with inflation, and a flat {p['state_rate']:.1%} state rate.")
        if not p["state_rate"]:
            warn.append("State income tax is set to 0%. If your state taxes income, enter your rate or the target is too low.")
    if p["account_type"] == "roth":
        basis.append("Roth withdrawals are tax-free.")
    return warn, basis


# ── Who this is for ───────────────────────────────────────────────────────────

RETIREMENT_SAVING = {"pretax_401k", "roth_401k", "ira_traditional", "ira_roth"}
FAMILY_TREATMENTS = {"fsa_dependent_care"}


def _is_retirement(e: dict) -> bool:
    return e["type"] == "cash" and (e.get("kind") or "").startswith("retirement")


def _is_investment(e: dict) -> bool:
    return (e["type"] == "cash" and e.get("kind") == "brokerage") or \
        (e["type"] == "asset" and e.get("kind") in LIQUID_ASSET_KINDS)


def invests(entities: list[dict], rules: list[dict]) -> bool:
    return any((_is_retirement(e) or _is_investment(e)) and e["current"] > 0 for e in entities) \
        or any(r.get("tax_treatment") in RETIREMENT_SAVING for r in rules)


def relevance(currency: str, investing: bool, liquid_months: float | None) -> dict:
    """Whether the page is worth showing unasked: {shown, reason}. The user's own setting always wins.

    It speaks to someone already putting money away for the long run. To someone still
    building a cushion a seven-figure target is noise, and outside the US its tax is wrong.
    """
    if currency != "USD":
        return {"shown": False, "reason": "it uses US dollars and US tax rules, and your currency is " + currency}
    if not investing:
        return {"shown": False, "reason": "there are no retirement or investment savings in the app yet"}
    if liquid_months is not None and liquid_months < 3:
        return {"shown": False, "reason": "you have less than three months of spending within reach, and that comes first"}
    return {"shown": True, "reason": "you have retirement or investment savings"}


def suggested(entities: list[dict], rules: list[dict], cost_of_living: dict, tax_profile: dict) -> tuple[dict, dict]:
    """(defaults taken from the user's own records, where each came from)."""
    out, source = {}, {}
    if cost_of_living.get("months_counted", 0) >= 3 and cost_of_living.get("projected_year", 0) >= 1_000 * D:
        out["base_self_spending"] = round(cost_of_living["projected_year"], -4)  # to the nearest $100
        source["base_self_spending"] = "your recorded spending" if cost_of_living.get("basis") == "actual" else "your plan"
    held = {"roth": 0, "traditional": 0, "taxable_brokerage": 0}
    for e in entities:
        if _is_retirement(e):
            roth = "roth" in f"{e.get('kind')} {e.get('name')}".lower()
            held["roth" if roth else "traditional"] += max(0, e["current"])
        elif _is_investment(e):
            held["taxable_brokerage"] += max(0, e["current"])
    if any(held.values()):
        out["account_type"] = max(held, key=held.get)
        source["account_type"] = "where most of your savings are"
    if tax_profile.get("filing_status") in FILING_STATUSES:
        out["filing_status"] = tax_profile["filing_status"]
        source["filing_status"] = "your tax profile"
    if tax_profile.get("state_rate") is not None:
        out["state_rate"] = min(0.15, max(0, int(tax_profile["state_rate"])) / 10_000)
        source["state_rate"] = "your tax profile"
    return out, source


def likely_supports_family(rules: list[dict], tax_profile: dict) -> bool:
    """Open the family part of the form unasked? Never guesses how many people."""
    return tax_profile.get("filing_status") == "hoh" or tax_profile.get("hsa_coverage") == "family" \
        or any(r.get("tax_treatment") in FAMILY_TREATMENTS for r in rules)


def savings(entities: list[dict], liquid_net: int) -> int:
    """What could be drawn on: what is within reach, plus retirement accounts. Not a home or a car."""
    return max(0, liquid_net + sum(e["current"] for e in entities if _is_retirement(e)))
