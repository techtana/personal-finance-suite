"""Where you stand: what living costs, what you own, and how long it would last.

Cost of living
    Spending is money out that isn't a transfer between your own accounts (see
    engine.plan_actual) and isn't saved or invested (buying shares swaps cash for
    shares; it doesn't cost anything): imported transactions, plus what the
    recorded balances say left that the imports don't show. Only complete months count, so a month the
    imports only partly cover doesn't look cheap. With no imported history the plan's
    expected spending stands in, and `basis` says so.

Projection
    Each of the next 12 months costs what the same month cost last year (so the
    December that has the holidays stays expensive), or the average complete month
    when last year's is missing.

Net worth, by how fast it can be spent
    liquid     checking, savings, brokerage cash and shares, listed securities and
               crypto, less what's owed on cards
    long-term  retirement accounts, property, vehicles, private holdings, anything
               else, less loans
Runway = net worth / a year of spending, for the liquid part and for all of it.
"""

from __future__ import annotations

# Money out in these categories is kept, not spent (importer.taxonomy: "Savings & investing").
NOT_SPENDING = frozenset({"investment"})

LIQUID_ACCOUNT_TYPES = frozenset({"checking", "savings", "brokerage", "cash", "money_market", "credit_card"})
LIQUID_ASSET_KINDS = frozenset({"stock", "etf", "bond", "treasury", "reit", "crypto"})


def is_liquid(entity: dict) -> bool:
    """Can this be spent within days without a penalty or a sale of something you live in?"""
    if entity["type"] == "cash":
        return (entity.get("kind") or "") in LIQUID_ACCOUNT_TYPES
    if entity["type"] == "asset":
        return (entity.get("kind") or "") in LIQUID_ASSET_KINDS
    return False  # loans are paid off over years


def split_net_worth(entities: list[dict]) -> dict:
    """{liquid, long_term, net_worth} in cents, with what each is made of."""
    out = {"liquid": {"have": 0, "owe": 0, "items": []}, "long_term": {"have": 0, "owe": 0, "items": []}}
    for e in entities:
        part = out["liquid" if is_liquid(e) else "long_term"]
        owed = e.get("negative", e["type"] == "liability")
        part["owe" if owed else "have"] += e["current"]
        part["items"].append({"name": e["name"], "kind": e.get("kind"), "type": e["type"],
                              "value": -e["current"] if owed else e["current"]})
    for part in out.values():
        part["net"] = part["have"] - part["owe"]
        part["items"].sort(key=lambda i: -abs(i["value"]))
    return {**out, "net_worth": out["liquid"]["net"] + out["long_term"]["net"]}


def living_totals(pva: dict, leave_out=NOT_SPENDING) -> list[dict]:
    """engine.plan_actual's per-month totals, recounted without the categories that aren't spending."""
    rows = [r for r in pva["rows"] if r["category"] not in leave_out]
    out = []
    for i, t in enumerate(pva["totals"]):
        t = dict(t)
        for side in ("planned", "actual"):
            if side == "actual" and t.get("actual_spending") is None:
                continue
            vals = [r["months"][i][side] or 0 for r in rows]
            t[f"{side}_income"] = sum(v for v in vals if v > 0)
            t[f"{side}_spending"] = -sum(v for v in vals if v < 0)
            t[f"{side}_net"] = sum(vals)
        out.append(t)
    return out


def _next_months(month: str, count: int) -> list[str]:
    y, m = int(month[:4]), int(month[5:7])
    out = []
    for _ in range(count):
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        out.append(f"{y:04d}-{m:02d}")
    return out


def cost_of_living(totals: list[dict], this_month: str) -> dict:
    """Recent monthly spending and the next 12 months projected from it.

    totals: engine.plan_actual's per-month totals, oldest first, ending with this month.
    """
    past = [t for t in totals if t["month"] < this_month]
    complete = [t for t in past if t.get("complete") and t.get("actual_spending") is not None]
    if complete:
        basis = "actual"
        spent = {t["month"]: t["actual_spending"] for t in complete}
    else:
        basis = "plan" if any(t.get("planned_spending") for t in past) else "none"
        spent = {t["month"]: t["planned_spending"] for t in past if t.get("planned_spending")}
    average = round(sum(spent.values()) / len(spent)) if spent else 0

    recent = [{"month": t["month"],
               "spending": spent.get(t["month"]),
               "income": (t.get("actual_income") if basis == "actual" else t.get("planned_income"))
               if t["month"] in spent else None,
               "complete": t["month"] in spent}
              for t in past]

    projected = []
    for month in _next_months(this_month, 12):
        last_year = f"{int(month[:4]) - 1:04d}{month[4:]}"
        same = spent.get(last_year)
        projected.append({"month": month, "spending": same if same is not None else average,
                          "from": "last_year" if same is not None else "average"})
    year = sum(p["spending"] for p in projected)
    last12 = [spent[m] for m in sorted(spent)[-12:]]
    return {"basis": basis, "months_counted": len(spent), "monthly_average": average,
            "last_12_months": sum(last12) if len(last12) == 12 else None,
            "recent": recent, "projected": projected, "projected_year": year,
            "projected_monthly": round(year / 12) if year else 0}


def runway(net: int, year_cost: int) -> float | None:
    """Years of spending a net worth covers; None when there's no spending to measure against."""
    if year_cost <= 0:
        return None
    return round(max(net, 0) / year_cost, 2)


LEVELS = [  # (years of runway at least, level, what it means); the page labels the last one "Free"
    (0, "thin", "Less than three months of spending on hand: an unexpected bill or a gap in pay would hurt."),
    (0.25, "cushion", "An emergency fund: a few months of spending you could reach this week."),
    (1, "secure", "A year or more of spending you can reach: room for a job change or a big surprise."),
    (5, "strong", "Five years or more on hand: work is becoming a choice for stretches of time."),
    (25, "independent", "About 25 years or more: at a 4% yearly draw this could pay for your life as it is now."),
]


def level(years: float | None) -> dict | None:
    if years is None:
        return None
    found = LEVELS[0]
    for row in LEVELS:
        if years >= row[0]:
            found = row
    return {"key": found[1], "text": found[2]}


def summary(entities: list[dict], totals: list[dict], this_month: str) -> dict:
    col = cost_of_living(totals, this_month)
    nw = split_net_worth(entities)
    year = col["projected_year"]
    liquid_years = runway(nw["liquid"]["net"], year)
    total_years = runway(nw["net_worth"], year)
    return {"cost_of_living": col, "net_worth": nw,
            "runway": {"liquid_years": liquid_years, "total_years": total_years,
                       "liquid_months": None if liquid_years is None else round(liquid_years * 12, 1),
                       "level": level(liquid_years), "independence_level": level(total_years)}}
