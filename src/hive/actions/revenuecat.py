"""App subscriptions and revenue from RevenueCat, read-only (analyst
connectors, Phase 2).

One call: RevenueCat API v2 `GET /projects/{project_id}/metrics/overview`,
the numbers on the dashboard's Overview: active subscriptions and trials, MRR,
revenue, new and active customers. Give HIVE a v2 secret key with only the
`charts_metrics:overview:read` permission, so it can read these numbers and
nothing else. The key travels in the Authorization header, never in a URL,
and never appears in an error.

Metrics are read by id, and any the API adds later are listed under their own
name, so a new metric never breaks the report. One snapshot a day is kept in
kv_state, so each report shows the change since the last day checked. No
model call, so $0. The API allows 25 calls a minute; HIVE makes a few a day.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from urllib.parse import quote, urlencode

BASE = "https://api.revenuecat.com/v2"
HISTORY_KEY = "revenuecat_history:{project}"  # kv_state: one snapshot a day
KEEP_DAYS = 400
_PROJECT = re.compile(r"^[A-Za-z0-9_-]{1,255}$")  # e.g. proj_1a2b3c4d, from the dashboard URL
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹", "JPY": "¥"}
# Report order and short labels for the ids RevenueCat documents; any other
# metric follows under the name the API gives it.
LABELS = {
    "active_subscriptions": "Active subscriptions",
    "active_trials": "Active trials",
    "mrr": "MRR",
    "revenue": "Revenue",
    "new_customers": "New customers",
    "active_users": "Active users",
}
_HINTS = {
    401: "check HIVE_REVENUECAT_API_KEY is a v2 secret key",
    403: "the key needs the charts_metrics:overview:read permission",
    404: "check HIVE_REVENUECAT_PROJECT_ID (proj_..., from the dashboard URL)",
    429: "rate limited; try again in a minute",
}


class RevenueCatError(Exception):
    """The API refused or failed. The message never includes the key."""


class RevenueCatClient:
    """The one read call a report needs. `http(url, headers)` can be injected
    (tests)."""

    def __init__(self, api_key: str, timeout: float = 15.0,
                 http: Callable[[str, dict], dict] | None = None) -> None:
        if not api_key:
            raise ValueError("a RevenueCat API key is required")
        self.api_key, self.timeout, self._http = api_key, timeout, http

    def overview(self, project_id: str, currency: str = "USD") -> dict:
        project_id, currency = project_id.strip(), currency.strip().upper()
        if not _PROJECT.match(project_id):
            raise ValueError(f"not a RevenueCat project id: {project_id!r}")
        if not _CURRENCY.match(currency):
            raise ValueError(f"not a currency code: {currency!r}")
        url = f"{BASE}/projects/{quote(project_id)}/metrics/overview?{urlencode({'currency': currency})}"
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        if self._http:
            return self._http(url, headers)
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as raw:
                return json.loads(raw.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300].replace(self.api_key, "[key]")
            hint = _HINTS.get(exc.code, "")
            raise RevenueCatError(f"RevenueCat overview: HTTP {exc.code}"
                                  + (f" ({hint})" if hint else "") + f" {detail}".rstrip()) from None
        except urllib.error.URLError as exc:
            raise RevenueCatError(f"RevenueCat overview: {exc.reason}") from None


@dataclass
class Metric:
    id: str
    name: str
    value: float
    unit: str     # "#" for a count, "%" for a rate, else money in the report's currency
    period: str   # "P0D": right now; "P28D": the last 28 days

    @property
    def label(self) -> str:
        label = LABELS.get(self.id) or self.name or self.id.replace("_", " ").capitalize()
        return label + (" (28 days)" if self.period == "P28D" else "")

    @property
    def is_money(self) -> bool:
        return self.unit not in ("#", "%", "")


@dataclass
class RevenueReport:
    project: str
    currency: str
    metrics: list[Metric] = field(default_factory=list)
    baseline: dict | None = None  # the last earlier day's snapshot, for change
    founding_places: int | None = None  # the adapter's founding offer size, if it has one
    checked_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def get(self, metric_id: str) -> Metric | None:
        return next((m for m in self.metrics if m.id == metric_id), None)

    def value(self, metric_id: str) -> float | None:
        metric = self.get(metric_id)
        return None if metric is None else metric.value

    def founding_taken(self) -> int | None:
        """A lower bound on founding places taken: everyone subscribed now held
        one, and anyone who cancelled took one too, so the real number is at
        least this. Capped at the number of places."""
        subs = self.value("active_subscriptions")
        if self.founding_places is None or subs is None:
            return None
        return min(int(subs), self.founding_places)


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # NaN is not a number here


def parse_overview(data: dict) -> tuple[str, list[Metric]]:
    """(currency, metrics in report order). Malformed entries are skipped."""
    currency = str((data or {}).get("currency") or "USD").upper()
    metrics = []
    for item in (data or {}).get("metrics") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        value = _number(item.get("value"))
        if value is None:
            continue
        metrics.append(Metric(id=str(item["id"]), name=str(item.get("name") or ""), value=value,
                              unit=str(item.get("unit") or "#"), period=str(item.get("period") or "")))
    order = list(LABELS)
    metrics.sort(key=lambda m: order.index(m.id) if m.id in order else len(order))
    return currency, metrics


def check_revenue(client: RevenueCatClient, project: str, currency: str = "USD", store=None,
                  founding_places: int | None = None, today: date | None = None) -> RevenueReport:
    """Fetch the overview. With a store, keep one snapshot a day and attach
    the last earlier day's, for the change since then."""
    got_currency, metrics = parse_overview(client.overview(project, currency))
    report = RevenueReport(project=project, currency=got_currency, metrics=metrics,
                           founding_places=founding_places)
    if store is not None:
        report.baseline = _remember(store, report, today or datetime.now(timezone.utc).date())
    return report


def _remember(store, report: RevenueReport, today: date) -> dict | None:
    key = HISTORY_KEY.format(project=report.project)
    try:
        history = json.loads(store.load_state(key) or "[]")
    except json.JSONDecodeError:
        history = []
    earlier = [h for h in history if isinstance(h, dict) and h.get("date", "") < today.isoformat()]
    # Compare like with like: a snapshot in another currency is kept, not used.
    baseline = next((h for h in reversed(earlier) if h.get("currency") == report.currency), None)
    keep_from = (today - timedelta(days=KEEP_DAYS)).isoformat()
    history = [h for h in earlier if h["date"] >= keep_from] + [{
        "date": today.isoformat(), "currency": report.currency,
        "metrics": {m.id: m.value for m in report.metrics}}]
    store.save_state(key, json.dumps(history))
    return baseline


NOT_SET_UP = ("RevenueCat isn't set up yet. Add HIVE_REVENUECAT_API_KEY (a v2 secret key with only "
              "the charts_metrics:overview:read permission) and HIVE_REVENUECAT_PROJECT_ID (proj_..., "
              "from the dashboard URL) to .env. The README's \"RevenueCat\" section has the steps.")


def founding_places(adapter) -> int | None:
    """metrics.yaml `founding_places`: how many subscribers get the founding
    price. Anything but a positive whole number means none."""
    places = (getattr(adapter, "metrics", None) or {}).get("founding_places")
    return places if isinstance(places, int) and not isinstance(places, bool) and places > 0 else None


def report_for(rt) -> RevenueReport | None:
    """Today's numbers for a runtime (saves the day's snapshot), or None when
    RevenueCat isn't set up. Raises RevenueCatError when it can't be reached."""
    config = rt.config
    if not (config.revenuecat_api_key and config.revenuecat_project):
        return None
    return check_revenue(RevenueCatClient(config.revenuecat_api_key), config.revenuecat_project,
                         currency=config.revenuecat_currency, store=rt.store,
                         founding_places=founding_places(rt.adapter))


# -- formatting ------------------------------------------------------------------------

def amount(metric: Metric, currency: str) -> str:
    if metric.unit == "%":
        return f"{metric.value:.1f}%"
    if not metric.is_money:
        return f"{metric.value:,.0f}"
    symbol = _SYMBOLS.get(currency)
    digits = 0 if metric.value == int(metric.value) else 2
    number = f"{metric.value:,.{digits}f}"
    return f"{symbol}{number}" if symbol else f"{number} {currency}"


def change(metric: Metric, baseline: dict | None, currency: str) -> str:
    """" (+3)" against the baseline, or "" when there's nothing to compare."""
    before = _number(((baseline or {}).get("metrics") or {}).get(metric.id))
    if before is None or before == metric.value:
        return ""
    diff = Metric(metric.id, metric.name, abs(metric.value - before), metric.unit, metric.period)
    sign = "+" if metric.value > before else "-"
    return f" ({sign}{amount(diff, currency)})"


def founding_line(report: RevenueReport) -> str:
    taken = report.founding_taken()
    if taken is None:
        return ""
    places = report.founding_places
    if taken >= places:
        return (f"Founding price: all {places} places are taken. Switch new subscribers "
                "to the regular price.")
    return (f"Founding price: at least {taken} of {places} places taken (active subscriptions; "
            "anyone who cancelled took a place too).")


def format_report(report: RevenueReport) -> str:
    """Plain text for the CLI, the API, the router and Telegram."""
    lines = [f"RevenueCat: {report.project} ({report.currency})"]
    if not report.metrics:
        lines.append("RevenueCat returned no metrics yet.")
        return "\n".join(lines)
    for metric in report.metrics:
        lines.append(f"  {metric.label}: {amount(metric, report.currency)}"
                     f"{change(metric, report.baseline, report.currency)}")
    if report.baseline:
        lines.append(f"Changes in brackets are since {report.baseline['date']}.")
    else:
        lines.append("First check, so changes show from the next check on another day.")
    if line := founding_line(report):
        lines.append(line)
    return "\n".join(lines)
