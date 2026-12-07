"""Ask HIVE from Telegram: the owner's messages go through the router and the
reply comes back in the chat; strangers get nothing; voice notes are heard."""

import io
import urllib.request
import wave

import pytest

from hive.agents.model import StubModelClient
from hive.config import HiveConfig
from hive.governance.approvals import ApprovalStatus
from hive.governance.telegram import TelegramApprovals, TelegramClient, TelegramError, make_telegram_approvals
from hive.governance.telegram_ask import TelegramAsk
from hive.jobs.models import JobState
from hive.router import Router
from hive.runtime import Runtime
from tests.conftest import REPO_ROOT

OWNER = "424242"
STRANGER = "999"
STATURA = REPO_ROOT / "adapters" / "statura"


class FakeTelegram:
    """Records Bot API calls; getUpdates returns the queued updates."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.updates: list[dict] = []
        self.next_id = 1
        self.files = {"voice/file_1.oga": b"OggS-voice-note"}

    def __call__(self, method: str, params: dict) -> dict:
        self.calls.append((method, params))
        if method == "getUpdates":
            return {"ok": True, "result": [u for u in self.updates if u["update_id"] >= params.get("offset", 0)]}
        if method == "getFile":
            return {"ok": True, "result": {"file_id": params["file_id"], "file_path": "voice/file_1.oga"}}
        if method == "download":
            return {"ok": True, "result": self.files[params["file_path"]]}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 500 + len(self.calls)}}
        return {"ok": True, "result": True}

    def message(self, text=None, user=OWNER, chat=OWNER, chat_type="private", **extra) -> dict:
        message = {"message_id": 70 + self.next_id, "from": {"id": int(user)},
                   "chat": {"id": int(chat), "type": chat_type}, **extra}
        if text is not None:
            message["text"] = text
        self.updates.append({"update_id": self.next_id, "message": message})
        self.next_id += 1
        return message

    def sent(self, method: str) -> list[dict]:
        return [params for name, params in self.calls if name == method]

    def replies(self) -> list[str]:
        return [params["text"] for params in self.sent("sendMessage")]


def make(tmp_path, transcribe=None, **config):
    rt = Runtime(HiveConfig(adapter_dir=STATURA, data_dir=tmp_path / ".hive", **config), model=StubModelClient())
    fake = FakeTelegram()
    client = TelegramClient("TOKEN", http=fake)
    ask = TelegramAsk(rt, client, chat_id=OWNER, transcribe=transcribe)
    bot = TelegramApprovals(rt, client, chat_id=OWNER, on_message=ask.handle)
    return rt, fake, bot, ask


# -- text ----------------------------------------------------------------------------------

def test_a_question_is_answered_in_the_chat(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    question = fake.message("status")
    assert bot.poll_once() == ["status"]
    reply = fake.sent("sendMessage")[0]
    assert reply["chat_id"] == OWNER
    assert reply["reply_parameters"] == {"message_id": question["message_id"], "allow_sending_without_reply": True}
    assert "Nothing is waiting on you" in reply["text"] or "All clear" in reply["text"]
    assert reply["text"].endswith("(answered by rules, $0)")


def test_a_gym_note_starts_a_post_pack_and_its_card_follows(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    fake.message("Push day. Bench 70kg x 5 x 3. Day 34.")
    assert bot.poll_once() == ["workflow"]
    assert fake.sent("sendChatAction")[0] == {"chat_id": OWNER, "action": "typing"}
    reply = fake.replies()[0]
    assert reply.startswith("Started post_pack (job job_") and "waiting for your approval" in reply
    assert "(routed by Haiku, $" in reply
    job = next(j for j in rt.store.list_jobs() if j.workflow == "post_pack")
    assert job.context["source"] == "owner:telegram"
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.job_id == job.id)
    assert bot.push_pending() == [card.id]  # the next pass sends the card to the same chat


def test_in_hive_serve_the_job_is_queued(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    rt.queue_jobs = True
    fake.message("Leg day. Squat 100kg x 5. Day 35.")
    bot.poll_once()
    assert "queued. Its approval card will come here when it's ready." in fake.replies()[0]
    assert [j.state for j in rt.store.list_jobs() if j.workflow == "post_pack"] == [JobState.QUEUED]


def test_each_message_is_handled_once(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    fake.message("status")
    bot.poll_once()
    assert bot.poll_once() == []
    assert len(fake.replies()) == 1


def test_messages_are_asked_for_only_with_a_handler(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    bot.poll_once()
    assert fake.sent("getUpdates")[0]["allowed_updates"] == ["callback_query", "message"]
    plain = TelegramApprovals(rt, TelegramClient("TOKEN", http=fake), chat_id=OWNER)
    fake.message("status")
    assert plain.poll_once() == []  # without a handler, a message is skipped, not answered
    assert fake.sent("getUpdates")[1]["allowed_updates"] == ["callback_query"]
    assert fake.replies() == []


def test_the_kill_switch_stops_routing_by_model(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    rt.kill_switch.engage()
    fake.message("Push day. Bench 70kg x 5 x 3.")
    assert bot.poll_once() == ["unclear"]
    assert "kill switch is on" in fake.replies()[0]
    assert not [j for j in rt.store.list_jobs() if j.workflow == "post_pack"]


# -- only the owner -------------------------------------------------------------------------

def test_strangers_and_groups_get_nothing(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    fake.message("status", user=STRANGER, chat=STRANGER)
    fake.message("Push day. Day 34.", user=OWNER, chat="-100123", chat_type="group")
    fake.message("status", user=STRANGER, chat=OWNER)
    assert bot.poll_once() == ["ignored", "ignored", "ignored"]
    assert fake.sent("sendMessage") == [] and fake.sent("sendChatAction") == []
    assert rt.store.list_jobs() == []


# -- commands -------------------------------------------------------------------------------

def test_start_and_help_list_the_commands(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    fake.message("/start")
    fake.message("/help")
    assert bot.poll_once() == ["help", "help"]
    text = fake.replies()[0]
    for command in ("/morning", "/status", "/channel", "/post_pack <request>", "/creator_outreach <request>"):
        assert command in text


def test_morning_sends_the_brief(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    fake.message("/morning")
    assert bot.poll_once() == ["morning"]
    assert fake.replies()[0].startswith("HIVE morning brief: statura")


def test_a_workflow_command_skips_routing(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    fake.message("/post_pack Pull day. Rows 60kg x 8. Day 36.")
    fake.message("/post_pack")
    assert bot.poll_once() == ["workflow", "unclear"]
    first, second = fake.replies()
    assert first.startswith("Started post_pack") and first.endswith("(workflow named by you)")
    assert "What should post_pack work on?" in second
    job = next(j for j in rt.store.list_jobs() if j.workflow == "post_pack")
    assert job.context["subject"] == "Pull day. Rows 60kg x 8. Day 36."
    assert not [j for j in rt.store.list_jobs() if j.workflow == "router"]  # no Haiku call


def test_status_with_the_bot_name_and_unknown_commands(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    fake.message("/status@StaturaHiveBot")
    fake.message("/deploy now")
    assert bot.poll_once() == ["status", "unknown_command"]
    assert fake.replies()[1].startswith("I don't know /deploy.")


def test_stickers_and_photos_get_a_hint(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    fake.message(sticker={"file_id": "s1"})
    assert bot.poll_once() == ["unsupported"]
    assert "I can read text and voice notes" in fake.replies()[0]


def test_a_crash_is_answered_and_the_next_message_still_runs(tmp_path, monkeypatch):
    rt, fake, bot, _ = make(tmp_path)

    def boom(self, message, source="owner:cli", workflow=None):
        if message == "explode":
            raise RuntimeError("router fell over")
        return original(self, message, source=source, workflow=workflow)

    original = Router.ask
    monkeypatch.setattr(Router, "ask", boom)
    fake.message("explode")
    fake.message("status")
    assert bot.poll_once() == ["error", "status"]
    assert fake.replies()[0] == "Something went wrong: RuntimeError: router fell over"


# -- voice notes ----------------------------------------------------------------------------

def test_a_voice_note_is_heard_then_routed(tmp_path):
    heard = []

    def transcribe(ogg):
        heard.append(ogg)
        return "Push day. Bench 70 kilos for 5 sets of 3. Day 34."

    rt, fake, bot, _ = make(tmp_path, transcribe=transcribe)
    fake.message(voice={"file_id": "v1", "duration": 9, "mime_type": "audio/ogg"})
    assert bot.poll_once() == ["workflow"]
    assert fake.sent("getFile") == [{"file_id": "v1"}]
    assert heard == [b"OggS-voice-note"]
    reply = fake.replies()[0]
    assert reply.startswith('Heard: "Push day. Bench 70 kilos for 5 sets of 3. Day 34."\n\nStarted post_pack')


def test_voice_notes_need_local_voice(tmp_path):
    rt, fake, bot, ask = make(tmp_path, transcribe="auto")  # the stub voice backend
    assert ask.transcribe is None
    fake.message(voice={"file_id": "v1", "duration": 5})
    assert bot.poll_once() == ["unheard"]
    assert "HIVE_VOICE_BACKEND=local" in fake.replies()[0]
    assert fake.sent("getFile") == []


def test_long_or_silent_voice_notes(tmp_path):
    rt, fake, bot, _ = make(tmp_path, transcribe=lambda ogg: "  ")
    fake.message(voice={"file_id": "v1", "duration": 600})
    fake.message(voice={"file_id": "v2", "duration": 4})
    assert bot.poll_once() == ["unheard", "unheard"]
    assert "over 5 minutes" in fake.replies()[0]
    assert fake.replies()[1] == "I couldn't hear any words in that voice note."
    assert fake.sent("getFile") == [{"file_id": "v2"}]  # the long one is never downloaded


def test_downloads_use_the_file_url_and_refuse_odd_paths(monkeypatch):
    seen = {}

    class Response:
        def read(self, limit=None):
            return b"OggS"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert TelegramClient("TOK").download("voice/file_1.oga") == b"OggS"
    assert seen["url"] == "https://api.telegram.org/file/botTOK/voice/file_1.oga"
    for odd in ("../secrets", "https://evil.example/x", "voice/a b.oga", ""):
        with pytest.raises(TelegramError, match="odd file path"):
            TelegramClient("TOK").download(odd)


def test_ogg_voice_notes_become_wav_for_whisper():
    pytest.importorskip("soundfile")
    from hive.voice.backends import ogg_opus, ogg_to_wav, pcm16_wav

    tone = pcm16_wav([int(6000 * ((i // 30) % 2 * 2 - 1)) for i in range(24000)], 24000)
    wav = ogg_to_wav(ogg_opus(tone))
    with wave.open(io.BytesIO(wav)) as w:
        assert w.getsampwidth() == 2 and w.getnchannels() == 1
        assert 0.9 < w.getnframes() / w.getframerate() < 1.2  # about the second that went in


# -- wiring ---------------------------------------------------------------------------------

def test_the_bot_answers_messages_once_configured(tmp_path):
    rt = Runtime(HiveConfig(adapter_dir=STATURA, data_dir=tmp_path / ".hive", telegram_bot_token="TOK",
                            telegram_chat_id=OWNER), model=StubModelClient())
    bot = make_telegram_approvals(rt)
    assert bot.on_message is not None and bot.on_message.__self__.chat_id == OWNER


def test_router_replies_name_both_ways_to_skip_routing(tmp_path):
    rt, fake, bot, _ = make(tmp_path)
    text = Router(rt)._options()
    assert "hive ask -w NAME, or /NAME on Telegram" in text and "--workflow" not in text
