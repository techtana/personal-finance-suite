from flask import make_response, redirect, render_template, request, url_for

from pages import boot, pages_bp

# Every page asks for insights (the nav badge). Capabilities and AI status are left to the
# page: checking an AI endpoint can take seconds, and nothing on screen waits for it.
EVERY_PAGE = ["/insights"]


def _analyses() -> dict:
    """Which optional analyses the menu lists: {"independence": True}. Their pages open either way."""
    found = boot.answers(["/analyses"]).get("/analyses")
    return {k: v["shown"] for k, v in found["body"].items()} if found else {}


def _page(path, template, endpoint, title, role, note, first=()):
    """first: the API addresses the page's scripts ask for on load, exactly as they write them
    ({today}, {in12m}, {to_range}, {year} are the device's dates; see pages/boot.py)."""
    def view():
        data = boot.answers(EVERY_PAGE + list(first))
        resp = make_response(render_template(template, page_title=title, role=role, role_note=note, boot=data,
                                             analyses=_analyses()))
        resp.headers["Cache-Control"] = "no-cache"  # the page carries data: never reuse an old copy unasked
        return resp

    pages_bp.add_url_rule(path, endpoint, view)


# Your picture (read-only)
_page("/overview", "overview.html", "overview", "Overview", "view",
      "Where you stand today. Everything here is computed from your Plan and Balances.",
      first=["/balances", "/position", "/net-worth/history?months=12", "/projection?from={today}&to={in12m}"])
_page("/forecast", "forecast.html", "forecast", "Forecast", "view",
      "Where your plan takes you. Computed from your Plan, starting at today's Balances.",
      first=["/projection?from={today}&to={to_range}&history=12"])
_page("/then-vs-now", "then_vs_now.html", "then_vs_now", "Then vs. Now", "view",
      "How past decisions turned out. Computed from your equity rules, assets and share prices.",
      first=["/then-vs-now", "/prices?count=1", "/index-comparison"])
_page("/taxes", "taxes.html", "taxes", "Taxes", "mixed",
      "An estimate from your Plan. The tax profile is yours to edit; the charts and findings are computed.",
      first=["/taxes/treatments", "/taxes/profile", "/taxes/summary?year={year}"])
_page("/independence", "independence.html", "independence", "Independence", "mixed",
      "What it would take to live on your savings, after tax. A planning estimate, not financial advice.",
      first=["/independence"])
# Your inputs
_page("/plan", "plan.html", "plan", "Plan", "manage",
      "What you expect to earn and spend. You enter and edit everything here; the Forecast is built from it.",
      first=["/rules", "/rules/missing", "/accounts", "/categories", "/taxes/treatments",
             "/changes?limit=50&offset=0&sort=date&dir=desc&today={today}"])
_page("/balances", "balances.html", "balances", "Balances", "manage",
      "What you have and owe right now. Record current values here; a quick monthly check keeps the rest accurate.",
      first=["/balances", "/then-vs-now", "/prices?limit=50&offset=0&sort=date&dir=desc"])
_page("/import", "import.html", "import_files", "Import", "manage",
      "Bring in statements, receipts and pay stubs. Nothing is saved until you review and accept it.",
      first=["/accounts", "/imports"])
# Guidance
_page("/insights", "insights.html", "insights", "Insights", "guidance",
      "What the app notices in your data. Observations with their basis, not advice.",
      first=["/plan-vs-actual?months=4"])
_page("/settings", "settings.html", "settings", "Settings", "",
      "Preferences, categories, backup and the AI assistant.",
      first=["/settings", "/categories", "/analyses", "/legacy"])


@pages_bp.route("/")
def index():
    return redirect(url_for("pages.overview"))


# Addresses from before the pages were regrouped by role.
OLD_PATHS = {
    "/dashboard": ("pages.overview", {}),
    "/timeline": ("pages.forecast", {}),
    "/transactions": ("pages.plan", {}),
    "/accounts": ("pages.balances", {"type": "cash"}),
    "/equity": ("pages.balances", {"type": "asset"}),
    "/loans": ("pages.balances", {"type": "liability"}),
}


def _redirect_old():
    endpoint, params = OLD_PATHS[request.path]
    return redirect(url_for(endpoint, **params))


for _old in OLD_PATHS:
    pages_bp.add_url_rule(_old, "old_" + _old.strip("/"), _redirect_old)
