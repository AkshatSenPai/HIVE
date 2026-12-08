"""The morning brief: what's waiting, the last 24 hours, today's schedules and
the channel, sent as one Telegram message with an optional voice note."""

import io
import json
import urllib.error
import urllib.request
import wave
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from hive.actions.youtube import ChannelReport, Video
from hive.agents.model import StubModelClient
from hive.api import create_app
from hive.config import HiveConfig
from hive.governance.approvals import ApprovalCard
from hive.governance.delivery import DigestScheduler, TelegramSink, VaultSink, default_sinks, kokoro_speaker
from hive.governance.morning import MorningBrief, build_morning_brief
from hive.governance.telegram import TelegramClient, TelegramError
from hive.jobs.models import Job, JobState
from hive.runtime import Runtime
from hive.voice.backends import kokoro_lang_for, ogg_opus, pcm16_wav
from tests.conftest import REPO_ROOT

STATURA = REPO_ROOT / "adapters" / "statura"
NOW = datetime(2026, 12, 2, 9, 0)  # a Wednesday morning, owner's local time


def runtime(tmp_path, adapter=STATURA, **config) -> Runtime:
    return Runtime(HiveConfig(adapter_dir=adapter, data_dir=tmp_path / ".hive", **config),
                   model=StubModelClient())


def ago(hours: float, now: datetime = NOW) -> datetime:
    """A UTC job time `hours` before the local `now`, whatever this machine's zone."""
    return (now.astimezone() - timedelta(hours=hours)).astimezone(timezone.utc)


def add_job(rt, workflow="post_pack", state=JobState.DONE, hours=2.0, usd=0.0, error="",
            adapter=None) -> Job:
    when = ago(hours)
    job = Job(workflow=workflow, adapter=adapter or rt.adapter.name, state=state, spend_usd=usd,
              error=error, created_at=when, updated_at=when)
    rt.store.save_job(job)
    return job


def add_card(rt, job: Job, title="post_pack — Day 34 push day", hours=14.0, usd=0.12) -> ApprovalCard:
    card = ApprovalCard(job_id=job.id, step_key="post_pack.publish", action_kind="publish", title=title,
                        artifact_id="a1", artifact_preview="the pack", reasoning="ready",
                        cost_so_far_usd=usd, created_at=ago(hours))
    rt.store.save_card(card)
    return card


def report(subscribers=1230, baseline=None) -> ChannelReport:
    video = Video(id="v2", title="Why your bench stalls", published=datetime(2026, 11, 29, tzinfo=timezone.utc),
                  seconds=65, views=12340, likes=10, comments=2)
    return ChannelReport(channel_id="UC" + "x" * 22, title="Bits Explained", handle="@bitsexplained",
                         subscribers=subscribers, views=120456, videos=46, latest=[video], baseline=baseline)


# -- what the brief says ---------------------------------------------------------------

def test_a_quiet_morning(tmp_path):
    brief = build_morning_brief(runtime(tmp_path), NOW, channel=None)
    assert brief.text.startswith("HIVE morning brief: statura, Wed 2 Dec")
    assert "Nothing is waiting on you." in brief.text
    assert "Quiet: no jobs ran." in brief.text
    assert "YouTube" not in brief.text  # channel=None: no section, no network
    assert brief.spoken.startswith("Good morning. Nothing is waiting on you.")
    assert "HIVE DAILY DIGEST" in brief.digest  # archived with it


def test_what_needs_the_owner_comes_first(tmp_path):
    rt = runtime(tmp_path)
    waiting = add_job(rt, state=JobState.AWAITING_APPROVAL, usd=0.12)
    add_card(rt, waiting)
    stuck = add_job(rt, workflow="creator_outreach", state=JobState.ESCALATED, hours=60,
                    error="budget exceeded: usd spent=0.41 cap=0.32")
    brief = build_morning_brief(rt, NOW, channel=None)
    needs = brief.text.split("Last 24 hours")[0]
    assert "1 approval waiting:" in needs
    assert "post_pack — Day 34 push day ($0.12, waiting 14 h)" in needs
    assert "1 job escalated to you:" in needs
    assert f"creator_outreach {stuck.id}: budget exceeded" in needs
    assert "1 approval is waiting for you: post pack, Day 34 push day." in brief.spoken
    assert "1 job is stuck and needs you." in brief.spoken


def test_long_lists_are_cut_to_three(tmp_path):
    rt = runtime(tmp_path)
    for n in range(5):
        add_card(rt, add_job(rt, state=JobState.AWAITING_APPROVAL), title=f"pack {n}")
    text = build_morning_brief(rt, NOW, channel=None).text
    assert "5 approvals waiting:" in text and "and 2 more (hive approvals)" in text
    assert "pack 3" not in text


def test_titles_read_cleanly_aloud(tmp_path):
    rt = runtime(tmp_path)
    add_card(rt, add_job(rt, state=JobState.AWAITING_APPROVAL), title="post_pack — Push day. Day 34.", hours=0)
    brief = build_morning_brief(rt, NOW, channel=None)
    assert "waiting 1 min" in brief.text
    assert "waiting for you: post pack, Push day. Day 34." in brief.spoken
    assert ".." not in brief.spoken


def test_another_business_stays_out(tmp_path):
    rt = runtime(tmp_path)
    other = add_job(rt, adapter="venture-studio", state=JobState.ESCALATED, usd=0.9, error="cap")
    add_card(rt, add_job(rt, adapter="venture-studio", state=JobState.AWAITING_APPROVAL))
    brief = build_morning_brief(rt, NOW, channel=None)
    assert other.id not in brief.text
    assert "Nothing is waiting on you." in brief.text
    assert "Spent $0.00" in brief.text
    assert other.id in brief.digest  # the full digest still has everything


def test_the_last_24_hours(tmp_path):
    rt = runtime(tmp_path)
    add_job(rt, "post_pack", usd=0.10, hours=3)
    add_job(rt, "post_pack", usd=0.15, hours=20)
    add_job(rt, "creator_outreach", usd=0.20, hours=23)
    add_job(rt, "router", usd=0.0003, hours=1)
    add_job(rt, "router", usd=0.0003, hours=2)
    add_job(rt, "router", state=JobState.FAILED, hours=4, error="5-hour limit")
    add_job(rt, "post_pack", state=JobState.FAILED, usd=0.01, hours=5, error="model unavailable")
    add_job(rt, "post_pack", usd=5.00, hours=25)  # yesterday morning: outside the window
    text = build_morning_brief(rt, NOW, channel=None).text
    day = text.split("Last 24 hours")[1]
    assert "Finished 3 jobs: 2 post_pack, 1 creator_outreach" in day
    assert "Answered 2 questions through the router; 1 couldn't be routed" in day
    assert "0 escalated, 1 failed (last: post_pack, model unavailable)" in day
    assert "Spent $0.46 (daily cap $" in day
    assert "$5.46 so far in December" in day


def test_tiny_spend_isnt_shown_as_nothing(tmp_path):
    rt = runtime(tmp_path)
    add_job(rt, "router", usd=0.0004)
    assert "Spent <$0.01" in build_morning_brief(rt, NOW, channel=None).text


def test_running_and_queued_jobs(tmp_path):
    rt = runtime(tmp_path)
    add_job(rt, state=JobState.EXECUTING)
    add_job(rt, state=JobState.QUEUED)
    add_job(rt, state=JobState.QUEUED)
    assert "Right now: 1 running, 2 queued" in build_morning_brief(rt, NOW, channel=None).text


def test_todays_schedules(tmp_path):
    rt = runtime(tmp_path)
    monday = datetime(2026, 11, 30, 6, 0)
    brief = build_morning_brief(rt, monday, channel=None)
    today = brief.text.split("Today")[1]
    assert "• 07:00 reel_library (task reels)" in today
    assert "• 23:30 channel_snapshot (task channel)" in today
    assert today.index("reel_library") < today.index("channel_snapshot")
    assert "• 23:40 revenue_snapshot (task revenue)" in today
    assert ("Today: reel library at 7 am, channel snapshot at 11:30 pm, revenue snapshot at 11:40 pm."
            in brief.spoken)
    wednesday = build_morning_brief(rt, NOW, channel=None).text
    assert "reel_library" not in wednesday and "23:30 channel_snapshot" in wednesday


def test_the_channel(tmp_path):
    rt = runtime(tmp_path)
    baseline = {"date": "2026-11-25", "subscribers": 1080, "views": 100000, "videos": 44}
    brief = build_morning_brief(rt, NOW, channel=lambda _rt: report(baseline=baseline))
    youtube = brief.text.split("YouTube")[1]
    assert "1,230 subscribers (+150 since 25 Nov), 46 videos, 120,456 views (+20,456 since 25 Nov)" in youtube
    assert "Latest: \"Why your bench stalls\" (29 Nov), 12,340 views" in youtube
    assert "The channel has 1230 subscribers, up 150 this week." in brief.spoken


def test_a_first_channel_check_and_hidden_subscribers(tmp_path):
    rt = runtime(tmp_path)
    text = build_morning_brief(rt, NOW, channel=lambda _rt: report()).text
    assert "1,230 subscribers, 46 videos, 120,456 views" in text
    hidden = build_morning_brief(rt, NOW, channel=lambda _rt: report(subscribers=None))
    assert "Subscribers hidden, 46 videos" in hidden.text
    assert "subscribers" not in hidden.spoken


def test_channel_not_set_up_leaves_the_section_out(tmp_path):
    text = build_morning_brief(runtime(tmp_path), NOW).text  # the real fetcher, no key set
    assert "YouTube" not in text


def test_youtube_down_still_sends_the_brief(tmp_path):
    def broken(_rt):
        raise OSError("YouTube timed out")

    text = build_morning_brief(runtime(tmp_path), NOW, channel=broken).text
    assert "Couldn't check the channel: YouTube timed out" in text
    assert "Needs you" in text


def test_the_voice_script_has_no_ids_or_symbols(tmp_path):
    rt = runtime(tmp_path)
    add_card(rt, add_job(rt, state=JobState.AWAITING_APPROVAL, usd=0.31))
    add_job(rt, state=JobState.ESCALATED, error="budget exceeded")
    add_job(rt, usd=0.31)
    spoken = build_morning_brief(rt, NOW, channel=lambda _rt: report()).spoken
    assert "job_" not in spoken and "card_" not in spoken and "$" not in spoken and "_" not in spoken
    assert "spent 62 cents" in spoken  # the waiting job's 31 cents count too


# -- delivery --------------------------------------------------------------------------

BRIEF = MorningBrief(text="HIVE morning brief: statura", spoken="Good morning.", digest="=== HIVE DAILY DIGEST ===")


class FakeTelegram:
    def __init__(self, fail_on: str = "") -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail_on = fail_on

    def __call__(self, method: str, params: dict) -> dict:
        self.calls.append((method, params))
        if method == self.fail_on:
            return {"ok": False, "description": "Bad Request: wrong file type"}
        return {"ok": True, "result": {"message_id": 7}}


def test_telegram_gets_the_text_then_the_voice_note():
    fake = FakeTelegram()
    sink = TelegramSink("TOK", "42", voice=lambda text: b"OggS" + text.encode(),
                        client=TelegramClient("TOK", http=fake))
    detail = sink.send(BRIEF, "2026-12-02")
    assert detail == "sent to chat 42, with a voice note"
    assert fake.calls[0] == ("sendMessage", {"chat_id": "42", "text": BRIEF.text})
    method, params = fake.calls[1]
    assert method == "sendVoice" and params["chat_id"] == "42"
    assert params["voice"] == ("hive-brief-2026-12-02.ogg", b"OggSGood morning.")


def test_no_voice_means_text_only():
    fake = FakeTelegram()
    detail = TelegramSink("TOK", "42", client=TelegramClient("TOK", http=fake)).send(BRIEF, "2026-12-02")
    assert detail == "sent to chat 42" and [m for m, _ in fake.calls] == ["sendMessage"]


def test_a_failed_voice_note_keeps_the_text():
    def no_kokoro(text):
        raise RuntimeError("the voice note needs the [voice] extra (kokoro missing)")

    fake = FakeTelegram()
    detail = TelegramSink("TOK", "42", voice=no_kokoro, client=TelegramClient("TOK", http=fake)).send(
        BRIEF, "2026-12-02")
    assert detail.startswith("sent to chat 42; the voice note failed: RuntimeError: the voice note needs")
    rejected = FakeTelegram(fail_on="sendVoice")
    detail = TelegramSink("TOK", "42", voice=lambda t: b"x", client=TelegramClient("TOK", http=rejected)).send(
        BRIEF, "2026-12-02")
    assert "the voice note failed: TelegramError: telegram sendVoice failed: Bad Request" in detail


def test_the_vault_keeps_the_brief_and_the_digest(tmp_path):
    rt = runtime(tmp_path)
    results = DigestScheduler(rt, channel=None).deliver(NOW)
    assert results[0]["sink"] == "vault" and results[0]["ok"]
    note = rt.vault.read("digests/2026-12-02.md")
    assert note.startswith("HIVE morning brief: statura") and "HIVE DAILY DIGEST" in note


def test_the_scheduler_sends_the_brief_to_every_sink(tmp_path):
    class Recorder:
        name = "recorder"

        def __init__(self):
            self.got = []

        def send(self, brief, date_str):
            self.got.append((brief, date_str))
            return "ok"

    rt = runtime(tmp_path)
    recorder = Recorder()
    DigestScheduler(rt, sinks=[VaultSink(rt.vault), recorder], channel=None).deliver(NOW)
    brief, date_str = recorder.got[0]
    assert date_str == "2026-12-02" and brief.text.startswith("HIVE morning brief")


def test_voice_is_on_only_with_hive_brief_voice(tmp_path):
    rt = runtime(tmp_path, telegram_bot_token="TOK", telegram_chat_id="42")
    assert default_sinks(rt)[1].voice is None
    rt = runtime(tmp_path, telegram_bot_token="TOK", telegram_chat_id="42", brief_voice="bf_emma")
    assert callable(default_sinks(rt)[1].voice)
    assert kokoro_speaker(HiveConfig()) is None


def test_hive_brief_voice_from_the_environment(monkeypatch):
    monkeypatch.setenv("HIVE_BRIEF_VOICE", "BF_Emma")
    assert HiveConfig.from_env().brief_voice == "bf_emma"
    monkeypatch.setenv("HIVE_BRIEF_VOICE", "off")
    assert HiveConfig.from_env().brief_voice is None
    monkeypatch.setenv("HIVE_BRIEF_VOICE", "emma")
    with pytest.raises(ValueError, match="HIVE_BRIEF_VOICE must be a Kokoro voice"):
        HiveConfig.from_env()
    assert kokoro_lang_for("bf_emma") == "b" and kokoro_lang_for("am_michael") == "a"


def test_morning_endpoint(tmp_path):
    rt = runtime(tmp_path)
    body = TestClient(create_app(rt)).get("/morning", params={"channel": "false"}).json()
    assert body["text"].startswith("HIVE morning brief: statura")
    assert body["spoken"].startswith("Good morning.")


# -- the Telegram client's file upload and errors ------------------------------------------

class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_upload_sends_multipart(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"], seen["type"], seen["body"] = request.full_url, request.get_header("Content-type"), request.data
        return FakeResponse(b'{"ok": true, "result": {"message_id": 9}}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    result = TelegramClient("TOK").upload("sendVoice", "voice", "b.ogg", b"OggS-audio", "audio/ogg", chat_id="42")
    assert result == {"message_id": 9}
    assert seen["url"].endswith("/botTOK/sendVoice")
    boundary = seen["type"].split("boundary=")[1]
    assert seen["type"].startswith("multipart/form-data")
    assert b'name="chat_id"\r\n\r\n42\r\n' in seen["body"]
    assert b'name="voice"; filename="b.ogg"\r\nContent-Type: audio/ogg\r\n\r\nOggS-audio\r\n' in seen["body"]
    assert seen["body"].endswith(f"--{boundary}--\r\n".encode())


def test_a_telegram_400_says_why(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {},
                                     io.BytesIO(b'{"ok": false, "description": "Bad Request: chat not found"}'))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(TelegramError, match="chat not found") as err:
        TelegramClient("SECRET").call("sendMessage", chat_id="1", text="hi")
    assert "SECRET" not in str(err.value)


# -- audio -------------------------------------------------------------------------------

def test_wav_becomes_ogg_opus():
    pytest.importorskip("soundfile")
    tone = pcm16_wav([int(8000 * ((i // 40) % 2 * 2 - 1)) for i in range(24000)], 24000)
    audio = ogg_opus(tone)
    assert audio.startswith(b"OggS") and b"OpusHead" in audio
    odd_rate = pcm16_wav([0] * 22050, 22050)  # Opus can't take 22.05 kHz: resampled
    assert b"OpusHead" in ogg_opus(odd_rate)
    with wave.open(io.BytesIO(tone)) as w:
        assert w.getframerate() == 24000


def test_brief_text_fits_a_telegram_message(tmp_path):
    rt = runtime(tmp_path)
    for n in range(40):
        add_card(rt, add_job(rt, state=JobState.AWAITING_APPROVAL), title="x" * 300)
    fake = FakeTelegram()
    TelegramSink("TOK", "42", client=TelegramClient("TOK", http=fake)).send(
        build_morning_brief(rt, NOW, channel=None), "2026-12-02")
    assert len(fake.calls[0][1]["text"]) <= 4000
    assert json.dumps(fake.calls[0][1])  # plain JSON, nothing exotic
