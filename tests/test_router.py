"""Request router (Phase 2): rules answer for $0, one Haiku call answers or
picks the workflow, and only real work becomes a full job."""

import json
from datetime import date

import pytest

from hive.actions import youtube
from hive.actions.youtube import YouTubeClient, YouTubeError, check_channel, format_report
from hive.agents.model import ROUTER_PROMPT_PREFIX, ModelUnavailable, StubModelClient
from hive.config import HiveConfig
from hive.jobs.models import JobState
from hive.router import ROUTER_JOB, parse_route, router_prompt, rule_route
from hive.runtime import Runtime
from tests.conftest import EXAMPLE_ADAPTER, REPO_ROOT

STATURA = REPO_ROOT / "adapters" / "statura"
NOTES = "Push day. Bench 70kg x 5 x 3, a 2.5kg PR. Bodyweight 72.4kg. Day 34 of the arc."


class ScriptedRouter(StubModelClient):
    """Answers router prompts with a fixed reply; everything else as the stub."""

    def __init__(self, reply: str | Exception) -> None:
        super().__init__()
        self.reply = reply

    def complete(self, tier, system, prompt, tools=None, images=None, max_searches=None):
        response = super().complete(tier, system, prompt, tools, images, max_searches)
        if prompt.startswith(ROUTER_PROMPT_PREFIX):
            if isinstance(self.reply, Exception):
                raise self.reply
            return response.model_copy(update={"text": self.reply})
        return response


def runtime(tmp_path, adapter=STATURA, model=None, **config) -> Runtime:
    cfg = HiveConfig(adapter_dir=adapter, data_dir=tmp_path / ".hive", **config)
    return Runtime(cfg, model=model or StubModelClient())


def router_calls(rt) -> list[str]:
    return [p for _, p in rt.model.calls if p.startswith(ROUTER_PROMPT_PREFIX)]


# -- tier 1: rules, no model -----------------------------------------------------

@pytest.mark.parametrize("message, route", [
    ("status", "status"),
    ("What's pending?", "status"),
    ("how are my approvals looking", "status"),
    ("How's the faceless channel going?", "channel"),
    ("what's the progress on the youtube channel", "channel"),
    ("how many subs did we gain this week", "channel"),
    ("channel", "channel"),
])
def test_rules_answer_without_a_model(tmp_path, message, route):
    rt = runtime(tmp_path)
    routed = rt.ask(message)
    assert (routed.route, routed.tier) == (route, "rules")
    assert rt.model.calls == [] and routed.job is None and routed.usd == 0
    assert routed.text


def test_status_is_the_brief(tmp_path):
    rt = runtime(tmp_path)
    assert "nothing is waiting on you" in rt.ask("status").text


def test_channel_says_what_to_set_up(tmp_path):
    text = runtime(tmp_path).ask("How's the channel going?").text
    assert "HIVE_YOUTUBE_API_KEY" in text and "HIVE_YOUTUBE_CHANNEL" in text


def test_gym_notes_starting_with_did_are_not_a_question():
    """'Did' starts statements too, so it doesn't make a question on its own."""
    assert rule_route("Did 5x5 squats, progress on bench", ["post_pack", "creator_outreach"]) is None
    assert rule_route("Did 5x5 squats", ["lead_to_proposal"]) == ("workflow", "lead_to_proposal")


def test_one_workflow_takes_statements_without_a_routing_call(tmp_path):
    rt = runtime(tmp_path, adapter=EXAMPLE_ADAPTER)
    routed = rt.ask("Acme wants a 2,400 sq yd fit-out proposal")
    assert (routed.route, routed.tier, routed.workflow) == ("workflow", "rules", "lead_to_proposal")
    assert routed.job.state is JobState.AWAITING_APPROVAL
    assert router_calls(rt) == []


# -- tier 2: one Haiku call --------------------------------------------------------

def test_haiku_answers_a_simple_question_and_the_call_is_a_router_job(tmp_path):
    rt = runtime(tmp_path, model=ScriptedRouter(json.dumps(
        {"route": "answer", "answer": "The founding offer is Rs 1,499 a year."})))
    routed = rt.ask("Is the founding offer still Rs 1,499?")
    assert (routed.route, routed.tier) == ("answer", "haiku")
    assert routed.text == "The founding offer is Rs 1,499 a year." and routed.job is None
    assert [tier for tier, _ in rt.model.calls] == ["extractor"]
    job = rt.store.get_job(routed.router_job)
    assert job.workflow == ROUTER_JOB and job.state is JobState.DONE
    assert job.spend_usd > 0 and routed.usd == job.spend_usd
    events = [e["type"] for e in rt.trace.read(job.id)]
    assert events == ["job_opened", "model_call", "routed"]


def test_haiku_can_pick_a_workflow_with_another_trigger(tmp_path):
    """creator_outreach is triggered by outreach.batch, not owner.request."""
    rt = runtime(tmp_path, model=ScriptedRouter('{"route": "workflow", "workflow": "creator_outreach"}'))
    routed = rt.ask("Find 10 small fitness creators for January")
    assert (routed.route, routed.workflow) == ("workflow", "creator_outreach")
    assert routed.job.workflow == "creator_outreach"
    assert routed.job.state is JobState.AWAITING_APPROVAL


def test_haiku_sends_status_questions_to_the_brief(tmp_path):
    rt = runtime(tmp_path, model=ScriptedRouter('{"route": "status"}'))
    routed = rt.ask("Is HIVE keeping up?")
    assert (routed.route, routed.tier) == ("status", "haiku")
    assert "spent" in routed.text


@pytest.mark.parametrize("reply", [
    "no json here",
    '{"route": "workflow", "workflow": "ship_rocket"}',
    '{"route": "answer", "answer": ""}',
    '{"route": "publish"}',
    "[1, 2]",
])
def test_a_bad_routing_reply_asks_the_owner_and_starts_nothing(tmp_path, reply):
    rt = runtime(tmp_path, model=ScriptedRouter(reply))
    routed = rt.ask("Sort out the thing from yesterday")
    assert routed.route == "unclear" and routed.job is None
    assert "post_pack" in routed.text and "creator_outreach" in routed.text
    assert [j.workflow for j in rt.store.list_jobs()] == [ROUTER_JOB]


def test_unclear_passes_on_haikus_question(tmp_path):
    rt = runtime(tmp_path, model=ScriptedRouter('{"route": "unclear", "question": "Which notes?"}'))
    assert rt.ask("Make one from the notes").text == "Which notes?"


def test_the_stub_routes_gym_notes_to_the_post_pack(tmp_path):
    rt = runtime(tmp_path)
    routed = rt.ask(NOTES)
    assert (routed.tier, routed.workflow) == ("haiku", "post_pack")
    assert routed.job.state is JobState.AWAITING_APPROVAL
    prompt = router_calls(rt)[0]
    assert prompt.index("- workflow post_pack:") < prompt.index("- workflow creator_outreach:")
    assert "<<<\n" + NOTES + "\n>>>" in prompt


def test_a_model_failure_fails_the_router_job_and_starts_nothing(tmp_path):
    rt = runtime(tmp_path, model=ScriptedRouter(ModelUnavailable("You've hit your 5-hour limit")))
    routed = rt.ask(NOTES)
    assert routed.route == "unclear" and routed.job is None
    assert "5-hour limit" in routed.text and "/NAME on Telegram" in routed.text
    job = rt.store.get_job(routed.router_job)
    assert job.state is JobState.FAILED and "5-hour limit" in job.error


def test_the_kill_switch_stops_routing_calls(tmp_path):
    rt = runtime(tmp_path)
    rt.kill_switch.engage()
    routed = rt.ask(NOTES)
    assert "kill switch" in routed.text and rt.model.calls == [] and rt.store.list_jobs() == []


def test_a_spent_day_stops_routing_calls(tmp_path):
    from hive.jobs.models import Job

    rt = runtime(tmp_path)
    rt.store.save_job(Job(workflow="post_pack", adapter="statura", spend_usd=1.0))
    routed = rt.ask(NOTES)
    assert "cap is spent" in routed.text and rt.model.calls == []


# -- tier 3: the owner names the workflow ---------------------------------------------

def test_naming_the_workflow_skips_routing(tmp_path):
    rt = runtime(tmp_path)
    routed = rt.ask(NOTES, workflow="post_pack")
    assert (routed.tier, routed.workflow) == ("owner", "post_pack")
    assert routed.job.state is JobState.AWAITING_APPROVAL and router_calls(rt) == []


def test_naming_an_unknown_workflow_starts_nothing(tmp_path):
    routed = runtime(tmp_path).ask(NOTES, workflow="nope")
    assert routed.route == "unclear" and routed.job is None and "nope" in routed.text


# -- the routing reply parser ------------------------------------------------------------

def test_parse_route_reads_json_inside_prose():
    text = 'Sure.\n{"route": "workflow", "workflow": "post_pack"}\nDone.'
    assert parse_route(text, ["post_pack"])["workflow"] == "post_pack"


def test_router_prompt_lists_every_route():
    from hive.adapter import load_adapter

    prompt = router_prompt("hello", load_adapter(STATURA).workflows)
    for route in ('"answer"', '"status"', '"channel"', '"workflow"', '"unclear"'):
        assert route in prompt


# -- YouTube channel status (read-only, $0) --------------------------------------------------

CHANNEL_ID = "UC" + "a" * 22


class FakeYouTube:
    def __init__(self, subscribers="1230", hidden=False, videos=None):
        self.requests = []
        self.subscribers, self.hidden = subscribers, hidden
        self.videos = videos if videos is not None else [
            ("v1", "2026-11-20T10:00:00Z", "PT58S", "1000"),
            ("v2", "2026-11-29T10:00:00Z", "PT1M5S", "12340"),
            ("v3", "2026-11-25T10:00:00Z", "PT45S", "3400"),
        ]

    def __call__(self, url, headers):
        self.requests.append((url, headers))
        if "/channels?" in url:
            return {"items": [{"id": CHANNEL_ID,
                               "snippet": {"title": "Bits Explained", "customUrl": "@bitsexplained"},
                               "statistics": {"subscriberCount": self.subscribers, "viewCount": "120456",
                                              "videoCount": "46", "hiddenSubscriberCount": self.hidden},
                               "contentDetails": {"relatedPlaylists": {"uploads": "UU" + "a" * 22}}}]}
        if "/playlistItems?" in url:
            return {"items": [{"contentDetails": {"videoId": v[0]}} for v in self.videos]}
        if "/videos?" in url:
            return {"items": [{"id": v[0], "snippet": {"title": f"Video {v[0]}", "publishedAt": v[1]},
                               "contentDetails": {"duration": v[2]},
                               "statistics": {"viewCount": v[3], "likeCount": "10", "commentCount": "2"}}
                              for v in self.videos]}
        raise AssertionError(url)


def test_the_key_goes_in_a_header_never_the_url():
    fake = FakeYouTube()
    check_channel(YouTubeClient("SECRET-KEY", http=fake), "bitsexplained")
    assert len(fake.requests) == 3
    for url, headers in fake.requests:
        assert "SECRET-KEY" not in url and headers["X-goog-api-key"] == "SECRET-KEY"
    assert "forHandle=%40bitsexplained" in fake.requests[0][0]


def test_a_channel_id_is_looked_up_by_id():
    fake = FakeYouTube()
    check_channel(YouTubeClient("k", http=fake), CHANNEL_ID)
    assert f"id={CHANNEL_ID}" in fake.requests[0][0]


@pytest.mark.parametrize("bad", ["", "not a handle!", "https://youtube.com/@x"])
def test_a_bad_channel_is_refused_before_any_request(bad):
    fake = FakeYouTube()
    with pytest.raises(ValueError):
        YouTubeClient("k", http=fake).channel(bad)
    assert fake.requests == []


def test_the_report_lists_uploads_newest_first_with_the_best_one():
    report = check_channel(YouTubeClient("k", http=FakeYouTube()), "@bitsexplained")
    assert [v.id for v in report.latest] == ["v2", "v3", "v1"]
    text = format_report(report)
    assert "Subscribers 1,230 · Videos 46 · Views 120,456" in text
    assert "First check" in text
    assert 'Best: "Video v2" at 12,340, 3.6x the median' in text
    assert "1:05" in text and "58s" in text


def test_hidden_subscribers_and_no_uploads():
    report = check_channel(YouTubeClient("k", http=FakeYouTube(hidden=True, videos=[])), "@x_y")
    text = format_report(report)
    assert "Subscribers hidden" in text and "No uploads yet." in text


def test_growth_is_measured_against_a_snapshot_about_a_week_old(tmp_path):
    rt = runtime(tmp_path)
    client = lambda subs: YouTubeClient("k", http=FakeYouTube(subscribers=subs))  # noqa: E731
    first = check_channel(client("1000"), "@b_x", store=rt.store, today=date(2026, 11, 20))
    assert first.baseline is None
    check_channel(client("1100"), "@b_x", store=rt.store, today=date(2026, 11, 24))
    nextday = check_channel(client("1150"), "@b_x", store=rt.store, today=date(2026, 11, 25))
    assert nextday.baseline["date"] == "2026-11-20"  # nothing a week old yet: the oldest
    week = check_channel(client("1300"), "@b_x", store=rt.store, today=date(2026, 12, 2))
    assert week.baseline["date"] == "2026-11-25"  # the newest one at least 7 days old
    assert "Subscribers 1,300 (+150)" in format_report(week)
    again = check_channel(client("1310"), "@b_x", store=rt.store, today=date(2026, 12, 2))
    history = json.loads(rt.store.load_state(youtube.HISTORY_KEY.format(channel_id=CHANNEL_ID)))
    assert [h["date"] for h in history] == ["2026-11-20", "2026-11-24", "2026-11-25", "2026-12-02"]
    assert history[-1]["subscribers"] == 1310 and again.baseline["date"] == "2026-11-25"


def test_an_http_error_never_shows_the_key(monkeypatch):
    import io
    import urllib.error

    def refuse(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {},
                                     io.BytesIO(b'{"error": "quotaExceeded"}'))

    monkeypatch.setattr(youtube.urllib.request, "urlopen", refuse)
    with pytest.raises(YouTubeError) as caught:
        YouTubeClient("SECRET-KEY").channel("@bitsexplained")
    assert "403" in str(caught.value) and "SECRET-KEY" not in str(caught.value)


def test_the_channel_question_reads_youtube_when_set_up(tmp_path, monkeypatch):
    fake = FakeYouTube()
    monkeypatch.setattr(YouTubeClient, "_get", lambda self, path, params: fake(
        f"{youtube.BASE}/{path}?{youtube.urlencode(params)}", {}))
    rt = runtime(tmp_path, youtube_api_key="k", youtube_channel="@bitsexplained")
    routed = rt.ask("How's the faceless channel going?")
    assert routed.tier == "rules" and "YouTube: Bits Explained (@bitsexplained)" in routed.text
    assert rt.model.calls == []


# -- the API -----------------------------------------------------------------------------------

def test_api_ask_answers_and_starts_jobs(tmp_path):
    from fastapi.testclient import TestClient

    from hive.api import create_app

    client = TestClient(create_app(runtime(tmp_path)))
    body = client.post("/ask", json={"text": "status"}).json()
    assert (body["route"], body["tier"], body["job"]) == ("status", "rules", None)
    body = client.post("/ask", json={"text": NOTES}).json()
    assert body["workflow"] == "post_pack" and body["job"]["state"] == "awaiting_approval"
    assert len(body["pending_cards"]) == 1 and body["router_job"]
    assert "HIVE_YOUTUBE_API_KEY" in client.get("/channel").json()["text"]
