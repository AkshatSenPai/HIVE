"""Approval cards on the owner's phone (HIVE build plan, Phase 1 item 7).

A fake Telegram stands in for the Bot API: nothing here touches the network.
"""

import json

import pytest

from hive.agents.model import StubModelClient
from hive.config import HiveConfig
from hive.events.bus import Event
from hive.governance.approvals import ApprovalStatus
from hive.governance.telegram import TelegramApprovals, TelegramClient
from hive.jobs.models import JobState
from hive.runtime import Runtime
from tests.conftest import EXAMPLE_ADAPTER, REPO_ROOT

OWNER = "424242"
STRANGER = "999"


class FakeTelegram:
    """Records Bot API calls; getUpdates returns whatever was queued."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.updates: list[dict] = []
        self.next_message_id = 100
        self.next_update_id = 1
        self.fail = fail

    def __call__(self, method: str, params: dict) -> dict:
        if self.fail:
            raise OSError("network down")
        self.calls.append((method, params))
        if method == "sendMessage":
            self.next_message_id += 1
            return {"ok": True, "result": {"message_id": self.next_message_id}}
        if method == "getUpdates":
            offset = params.get("offset", 0)
            return {"ok": True, "result": [u for u in self.updates if u["update_id"] >= offset]}
        return {"ok": True, "result": True}

    def tap(self, data: str, user: str = OWNER, chat: str = OWNER, text: str = "card text") -> None:
        self.updates.append({"update_id": self.next_update_id, "callback_query": {
            "id": f"cb{self.next_update_id}", "data": data, "from": {"id": int(user)},
            "message": {"message_id": 101, "chat": {"id": int(chat)}, "text": text},
        }})
        self.next_update_id += 1

    def sent(self, method: str) -> list[dict]:
        return [params for name, params in self.calls if name == method]


def make(tmp_path, adapter="statura"):
    adapter_dir = REPO_ROOT / "adapters" / adapter if adapter != "example" else EXAMPLE_ADAPTER
    rt = Runtime(HiveConfig(adapter_dir=adapter_dir, data_dir=tmp_path / ".hive"),
                 model=StubModelClient())
    fake = FakeTelegram()
    bot = TelegramApprovals(rt, TelegramClient("TOKEN", http=fake), chat_id=OWNER)
    return rt, fake, bot


def post_pack(rt):
    job = rt.trigger(Event(type="owner.request", metadata={"subject": "Bench 70kg x 5, day 34"}))
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.job_id == job.id)
    return job, card


def test_new_card_is_pushed_once_with_buttons(tmp_path):
    rt, fake, bot = make(tmp_path)
    job, card = post_pack(rt)
    assert bot.push_pending() == [card.id]
    message = fake.sent("sendMessage")[0]
    assert message["chat_id"] == OWNER and card.title in message["text"]
    buttons = [b["callback_data"] for row in message["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons == [f"a:{card.id}", f"r:{card.id}"]
    # pushed state survives a restart: a new bot over the same store sends nothing
    again = TelegramApprovals(rt, TelegramClient("TOKEN", http=fake), chat_id=OWNER)
    assert again.push_pending() == [] and len(fake.sent("sendMessage")) == 1


def test_approve_tap_decides_the_card(tmp_path):
    rt, fake, bot = make(tmp_path)
    job, card = post_pack(rt)
    bot.push_pending()
    fake.tap(f"a:{card.id}")
    assert bot.poll_once() == ["approved"]
    assert rt.store.get_job(job.id).state is JobState.DONE
    assert fake.sent("answerCallbackQuery")[0]["text"].startswith("Approved")
    edited = fake.sent("editMessageText")[0]
    assert "Approved on Telegram" in edited["text"] and "reply_markup" not in edited
    assert "decided_on_telegram" in [e["type"] for e in rt.trace.read(job.id)]
    assert bot.poll_once() == []  # the update offset moved on: no double handling


def test_reject_tap(tmp_path):
    rt, fake, bot = make(tmp_path)
    job, card = post_pack(rt)
    fake.tap(f"r:{card.id}")
    assert bot.poll_once() == ["rejected"]
    assert rt.store.get_job(job.id).state is JobState.CANCELLED


def test_send_card_needs_a_second_confirming_tap(tmp_path):
    rt, fake, bot = make(tmp_path, adapter="example")
    job = rt.trigger(Event(type="lead.new", metadata={
        "subject": "Acme", "raw_context": "2400 sq yd", "reply_to": "buyer@acme.example"}))
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.job_id == job.id)
    assert card.action_kind == "send"

    fake.tap(f"a:{card.id}")
    assert bot.poll_once() == ["confirm_requested"]
    assert rt.store.get_card(card.id).status is ApprovalStatus.PENDING  # nothing sent yet
    confirm = fake.sent("editMessageReplyMarkup")[-1]["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in confirm] == [f"c:{card.id}", f"x:{card.id}"]

    fake.tap(f"c:{card.id}")
    assert bot.poll_once() == ["approved"]
    assert rt.store.get_job(job.id).state is JobState.DONE  # the email went out at the gate


def test_cancel_on_the_confirm_step_restores_the_buttons(tmp_path):
    rt, fake, bot = make(tmp_path, adapter="example")
    job = rt.trigger(Event(type="lead.new", metadata={
        "subject": "Acme", "raw_context": "x", "reply_to": "buyer@acme.example"}))
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.job_id == job.id)
    fake.tap(f"a:{card.id}")
    fake.tap(f"x:{card.id}")
    assert bot.poll_once() == ["confirm_requested", "cancelled"]
    assert rt.store.get_card(card.id).status is ApprovalStatus.PENDING
    restored = fake.sent("editMessageReplyMarkup")[-1]["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in restored] == [f"a:{card.id}", f"r:{card.id}"]


def test_only_the_owner_can_decide(tmp_path):
    rt, fake, bot = make(tmp_path)
    job, card = post_pack(rt)
    fake.tap(f"a:{card.id}", user=STRANGER, chat=STRANGER)
    fake.tap(f"a:{card.id}", user=STRANGER, chat=OWNER)  # someone else in the owner's chat
    assert bot.poll_once() == ["refused", "refused"]
    assert rt.store.get_card(card.id).status is ApprovalStatus.PENDING


def test_card_decided_elsewhere_is_answered_not_crashed(tmp_path):
    rt, fake, bot = make(tmp_path)
    job, card = post_pack(rt)
    bot.push_pending()
    rt.coordinator.resolve_approval(card.id, ApprovalStatus.REJECTED)  # e.g. on the dashboard
    bot.push_pending()  # tidies the phone message: buttons removed, outcome shown
    tidy = fake.sent("editMessageText")[-1]
    assert "Already rejected" in tidy["text"] and "reply_markup" not in tidy
    fake.tap(f"a:{card.id}")
    assert bot.poll_once() == ["refused"]
    assert "already rejected" in fake.sent("answerCallbackQuery")[-1]["text"]


def test_kill_switch_holds_phone_decisions(tmp_path):
    rt, fake, bot = make(tmp_path)
    job, card = post_pack(rt)
    rt.kill_switch.engage()
    fake.tap(f"a:{card.id}")
    assert bot.poll_once() == ["refused"]
    assert "kill switch" in fake.sent("answerCallbackQuery")[-1]["text"]
    assert rt.store.get_card(card.id).status is ApprovalStatus.PENDING


def test_unknown_or_malformed_taps_are_ignored(tmp_path):
    rt, fake, bot = make(tmp_path)
    fake.tap("a:card_doesnotexist")
    fake.tap("garbage")
    assert bot.poll_once() == ["refused", "refused"]


def test_network_failure_never_kills_the_loop(tmp_path):
    rt, _, _ = make(tmp_path)
    post_pack(rt)
    down = TelegramApprovals(rt, TelegramClient("TOKEN", http=FakeTelegram(fail=True)), chat_id=OWNER)
    result = down.run_once()
    assert result["error"] and "network down" in result["error"]


def test_long_preview_is_cut_to_fit_telegram(tmp_path):
    from hive.governance.telegram import card_text

    rt, fake, bot = make(tmp_path)
    job, card = post_pack(rt)
    card.artifact_preview = "x" * 10_000
    text = card_text(card)
    assert len(text) < 4096 and "full text: dashboard" in text


def test_serve_starts_the_bot_only_when_configured(monkeypatch, tmp_path):
    from hive.governance.telegram import make_telegram_approvals

    rt = Runtime(HiveConfig(adapter_dir=EXAMPLE_ADAPTER, data_dir=tmp_path / ".hive"))
    assert make_telegram_approvals(rt) is None
    configured = rt.config.model_copy(update={"telegram_bot_token": "T", "telegram_chat_id": OWNER})
    rt.config = configured
    assert isinstance(make_telegram_approvals(rt), TelegramApprovals)
