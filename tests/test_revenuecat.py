"""RevenueCat (analyst connectors, Phase 2): the app's subscriptions and
revenue, read-only, in `hive revenue`, the router, Telegram and the morning
brief, with a nightly snapshot for day-over-day change. No model, $0."""

import io
import json
import urllib.error
import urllib.request
from datetime import date, datetime

import pytest

from hive.actions import revenuecat
from hive.actions.revenuecat import (NOT_SET_UP, RevenueCatClient, RevenueCatError, check_revenue,
                                     format_report, parse_overview)
from hive.adapter import load_adapter
from hive.agents.model import StubModelClient
from hive.config import HiveConfig
from hive.governance.morning import build_morning_brief
from hive.router import parse_route, router_prompt, rule_route
from hive.runtime import Runtime
from tests.conftest import REPO_ROOT

STATURA = REPO_ROOT / "adapters" / "statura"
KEY = "sk_secret_v2_abcdef"
PROJECT = "proj_1a2b3c4d"


def overview(subs=42, trials=7, mrr=310, revenue=1180, currency="USD", extra=()) -> dict:
    """The documented response shape (RevenueCat API v2, overview_metrics)."""
    def metric(id_, name, value, unit, period="P0D"):
        return {"object": "overview_metric", "id": id_, "name": name, "description": "",
                "unit": unit, "period": period, "value": value,
                "last_updated_at": 1765180800000, "last_updated_at_iso8601": "2026-12-08 09:00:00+00:00"}
    return {"object": "overview_metrics", "currency": currency, "metrics": [
        metric("revenue", "Revenue", revenue, "$", "P28D"),
        metric("active_trials", "Active Trials", trials, "#"),
        metric("mrr", "MRR", mrr, "$"),
        metric("active_subscriptions", "Active Subscriptions", subs, "#"),
        *extra,
    ]}


class FakeRevenueCat:
    def __init__(self, *responses):
        self.responses = list(responses) or [overview()]
        self.requests = []

    def __call__(self, url, headers):
        self.requests.append((url, headers))
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


class Store:
    """Just kv_state."""

    def __init__(self):
        self.state = {}

    def load_state(self, key):
        return self.state.get(key)

    def save_state(self, key, value):
        self.state[key] = value


def client(*responses) -> RevenueCatClient:
    return RevenueCatClient(KEY, http=FakeRevenueCat(*responses))


# -- the client ------------------------------------------------------------------------

def test_one_read_call_with_the_key_in_a_header():
    fake = FakeRevenueCat()
    RevenueCatClient(KEY, http=fake).overview(PROJECT, "inr")
    [(url, headers)] = fake.requests
    assert url == f"https://api.revenuecat.com/v2/projects/{PROJECT}/metrics/overview?currency=INR"
    assert headers["Authorization"] == f"Bearer {KEY}" and KEY not in url


@pytest.mark.parametrize("project, currency", [("proj/../x", "USD"), ("", "USD"), (PROJECT, "rupees")])
def test_odd_project_ids_and_currencies_are_refused(project, currency):
    with pytest.raises(ValueError):
        client().overview(project, currency)


@pytest.mark.parametrize("code, hint", [
    (401, "v2 secret key"), (403, "charts_metrics:overview:read"), (404, "HIVE_REVENUECAT_PROJECT_ID"),
    (429, "rate limited")])
def test_http_errors_say_what_to_fix_and_never_show_the_key(monkeypatch, code, hint):
    def refuse(request, timeout):
        body = io.BytesIO(json.dumps({"message": f"bad key {KEY}"}).encode())
        raise urllib.error.HTTPError(request.full_url, code, "no", {}, body)

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(RevenueCatError) as caught:
        RevenueCatClient(KEY).overview(PROJECT)
    assert f"HTTP {code}" in str(caught.value) and hint in str(caught.value)
    assert KEY not in str(caught.value)


# -- the report ------------------------------------------------------------------------

def test_metrics_come_in_report_order_and_new_ones_keep_their_name():
    data = overview(extra=[{"id": "churn_rate", "name": "Churn Rate", "value": 2.5, "unit": "%", "period": "P28D"},
                           {"id": "broken", "value": "n/a"}, "not a metric"])
    currency, metrics = parse_overview(data)
    assert currency == "USD"
    assert [m.id for m in metrics] == ["active_subscriptions", "active_trials", "mrr", "revenue", "churn_rate"]
    assert [m.label for m in metrics][-2:] == ["Revenue (28 days)", "Churn Rate (28 days)"]


def test_the_first_report():
    report = check_revenue(client(), PROJECT, store=Store(), founding_places=500, today=date(2026, 12, 8))
    assert format_report(report) == (
        f"RevenueCat: {PROJECT} (USD)\n"
        "  Active subscriptions: 42\n"
        "  Active trials: 7\n"
        "  MRR: $310\n"
        "  Revenue (28 days): $1,180\n"
        "First check, so changes show from the next check on another day.\n"
        "Founding price: at least 42 of 500 places taken (active subscriptions; "
        "anyone who cancelled took a place too).")


def test_changes_since_the_last_day_checked():
    store, rc = Store(), client(overview(), overview(subs=45, trials=5, mrr=334.5))
    check_revenue(rc, PROJECT, store=store, today=date(2026, 12, 7))
    report = check_revenue(rc, PROJECT, store=store, today=date(2026, 12, 8))
    text = format_report(report)
    assert "Active subscriptions: 45 (+3)" in text and "Active trials: 5 (-2)" in text
    assert "MRR: $334.50 (+$24.50)" in text and "Revenue (28 days): $1,180\n" in text  # unchanged: no bracket
    assert "Changes in brackets are since 2026-12-07." in text


def test_one_snapshot_a_day_and_the_baseline_is_an_earlier_day():
    store = Store()
    rc = client(overview(subs=40), overview(subs=42), overview(subs=44))
    check_revenue(rc, PROJECT, store=store, today=date(2026, 12, 7))
    check_revenue(rc, PROJECT, store=store, today=date(2026, 12, 8))
    again = check_revenue(rc, PROJECT, store=store, today=date(2026, 12, 8))  # a second check the same day
    history = json.loads(store.state[f"revenuecat_history:{PROJECT}"])
    assert [(h["date"], h["metrics"]["active_subscriptions"]) for h in history] == [
        ("2026-12-07", 40), ("2026-12-08", 44)]
    assert again.baseline["date"] == "2026-12-07"


def test_another_currency_is_kept_but_not_compared():
    store = Store()
    check_revenue(client(overview(mrr=310)), PROJECT, store=store, today=date(2026, 12, 7))
    report = check_revenue(client(overview(mrr=25900, currency="INR")), PROJECT, currency="INR",
                           store=store, today=date(2026, 12, 8))
    assert report.baseline is None
    assert "MRR: ₹25,900\n" in format_report(report)


def test_all_founding_places_taken_and_no_metrics_yet():
    report = check_revenue(client(overview(subs=612)), PROJECT, founding_places=500)
    assert "Founding price: all 500 places are taken. Switch new subscribers to the regular price." \
        in format_report(report)
    assert report.founding_taken() == 500
    empty = check_revenue(client({"object": "overview_metrics", "metrics": []}), PROJECT)
    assert "RevenueCat returned no metrics yet." in format_report(empty)


def test_founding_places_come_from_the_adapter():
    assert revenuecat.founding_places(load_adapter(STATURA)) == 500

    class Adapter:
        metrics = {"founding_places": "500"}

    assert revenuecat.founding_places(Adapter()) is None


# -- the router, the CLI's text, the API and Telegram -----------------------------------------

@pytest.mark.parametrize("message, route", [
    ("how's revenue?", "revenue"),
    ("what's the mrr?", "revenue"),
    ("how many trials did we get?", "revenue"),
    ("how many paying subscribers do we have?", "revenue"),
    ("revenue", "revenue"),
    ("mrr", "revenue"),
    ("how many founding places are left?", "revenue"),
    ("how many subs did we gain this week", "channel"),           # plain "subs" is the channel
    ("how many subscribers on youtube?", "channel"),
    ("how's the youtube channel revenue?", "channel"),             # YouTube words win
])
def test_revenue_questions_are_answered_by_rules(message, route):
    assert rule_route(message, ["post_pack", "creator_outreach", "support"]) == (route, None)


@pytest.mark.parametrize("message", ["how much is the subscription?", "is the founding price ₹1,499?"])
def test_price_questions_still_go_to_the_profile(message):
    assert rule_route(message, ["post_pack", "creator_outreach", "support"]) is None  # Haiku answers


def test_haiku_can_route_to_revenue_too():
    assert '"revenue": a question about the app\'s own numbers' in router_prompt("hi", load_adapter(STATURA).workflows)
    assert parse_route('{"route": "revenue"}', ["post_pack"])["route"] == "revenue"


def runtime(tmp_path, **config) -> Runtime:
    return Runtime(HiveConfig(adapter_dir=STATURA, data_dir=tmp_path / ".hive", **config),
                   model=StubModelClient())


def connected(tmp_path, monkeypatch, *responses) -> Runtime:
    fake = FakeRevenueCat(*responses)
    monkeypatch.setattr(RevenueCatClient, "overview",
                        lambda self, project, currency="USD": fake(f"{project}?{currency}", {}))
    return runtime(tmp_path, revenuecat_api_key=KEY, revenuecat_project=PROJECT)


def test_without_keys_it_says_what_to_set_up(tmp_path):
    rt = runtime(tmp_path)
    routed = rt.ask("how's revenue?")
    assert (routed.route, routed.tier, routed.text) == ("revenue", "rules", NOT_SET_UP)
    assert "HIVE_REVENUECAT_API_KEY" in NOT_SET_UP and "charts_metrics:overview:read" in NOT_SET_UP


def test_with_keys_the_router_reports_and_saves_the_day(tmp_path, monkeypatch):
    rt = connected(tmp_path, monkeypatch)
    routed = rt.ask("what's the mrr?")
    assert routed.text.startswith(f"RevenueCat: {PROJECT} (USD)") and "MRR: $310" in routed.text
    assert "at least 42 of 500 places taken" in routed.text
    assert rt.store.load_state(f"revenuecat_history:{PROJECT}")
    assert not rt.model.calls  # no model call


def test_a_failed_call_is_said_plainly(tmp_path, monkeypatch):
    def refuse(self, project, currency="USD"):
        raise RevenueCatError("RevenueCat overview: HTTP 403 (the key needs the charts_metrics:overview:read permission)")

    monkeypatch.setattr(RevenueCatClient, "overview", refuse)
    rt = runtime(tmp_path, revenuecat_api_key=KEY, revenuecat_project=PROJECT)
    assert rt.ask("revenue").text.startswith("I couldn't read RevenueCat: RevenueCat overview: HTTP 403")


def test_api_and_telegram(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from hive.api import create_app
    from tests.test_telegram_ask import make

    assert TestClient(create_app(runtime(tmp_path / "api"))).get("/revenue").json()["text"] == NOT_SET_UP
    rt, fake, bot, _ = make(tmp_path / "tg")
    fake.message("/revenue")
    fake.message("/help")
    assert bot.poll_once() == ["revenue", "help"]
    answer, help_text = fake.replies()
    assert answer.startswith(NOT_SET_UP) and "/revenue  subscriptions and revenue" in help_text


# -- the morning brief and the nightly snapshot ------------------------------------------------

NOW = datetime(2026, 12, 8, 9, 0)


def test_the_brief_has_a_revenue_section(tmp_path, monkeypatch):
    rt = connected(tmp_path, monkeypatch, overview(subs=39), overview(subs=42))
    revenuecat.report_for(rt)  # yesterday's snapshot, from the nightly schedule
    history = json.loads(rt.store.load_state(f"revenuecat_history:{PROJECT}"))
    history[0]["date"] = "2026-12-07"
    rt.store.save_state(f"revenuecat_history:{PROJECT}", json.dumps(history))

    brief = build_morning_brief(rt, NOW, channel=None)
    section = brief.text.split("\nRevenue")[1].split("\n\n")[0]
    assert section.startswith(" (changes since 7 Dec)\n")
    assert "• Active subscriptions: 42 (+3)" in section and "• MRR: $310" in section
    assert "• Founding places: at least 42 of 500 taken" in section
    assert "• Nothing is waiting on you." in brief.text
    assert "The app has 42 active subscriptions, up 3 since 7 Dec, and monthly recurring revenue is 310 dollars." \
        in brief.spoken


def test_most_founding_places_taken_needs_you(tmp_path, monkeypatch):
    rt = connected(tmp_path, monkeypatch, overview(subs=430))
    brief = build_morning_brief(rt, NOW, channel=None)
    needs_you = brief.text.split("Needs you\n")[1].split("\n\n")[0]
    assert needs_you == "• Founding price: at least 430 of 500 places taken. Plan the switch to the regular price."
    assert "Founding price: at least 430 of 500 places taken." in brief.spoken


def test_the_brief_goes_out_without_revenuecat(tmp_path):
    rt = runtime(tmp_path)
    assert "\nRevenue" not in build_morning_brief(rt, NOW, channel=None).text  # not set up: no section

    def down(rt):
        raise RevenueCatError("RevenueCat overview: timed out")

    text = build_morning_brief(rt, NOW, channel=None, revenue=down).text
    assert "\nRevenue\n• Couldn't check RevenueCat: RevenueCat overview: timed out" in text
    assert "\nRevenue" not in build_morning_brief(rt, NOW, channel=None, revenue=None).text


def test_the_nightly_snapshot(tmp_path, monkeypatch):
    from hive.schedules import TASKS

    assert TASKS["revenue"](runtime(tmp_path / "off")).startswith("skipped: RevenueCat isn't set up")
    rt = connected(tmp_path / "on", monkeypatch)
    assert TASKS["revenue"](rt) == "snapshot saved: 4 metrics, 42 active subscriptions"
    assert rt.store.load_state(f"revenuecat_history:{PROJECT}")
