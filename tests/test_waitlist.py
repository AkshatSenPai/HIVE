"""'Comment STATURA' -> one private reply with the waitlist link (HIVE build
plan, Phase 1 item 9). A fake Instagram Graph API; nothing touches the network."""

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from hive.actions.waitlist import InstagramClient, WaitlistReplier, make_waitlist
from hive.agents.model import StubModelClient
from hive.config import HiveConfig
from hive.governance.approvals import ApprovalStatus
from hive.runtime import Runtime
from tests.conftest import EXAMPLE_ADAPTER, REPO_ROOT

STATURA = REPO_ROOT / "adapters" / "statura"
ME = "1784000"          # the owner's IG professional account id
NOW = datetime.now(timezone.utc)


def ts(**ago) -> str:
    return (NOW - timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%S+0000")


def comment(cid, text, user="fan1", uid=None, **ago):
    return {"id": cid, "text": text, "timestamp": ts(**(ago or {"minutes": 5})),
            "from": {"id": uid or f"igsid_{user}", "username": user}, "username": user}


class FakeInstagram:
    def __init__(self) -> None:
        self.media = [{"id": "m1", "timestamp": ts(days=1)}, {"id": "m2", "timestamp": ts(days=40)}]
        self.comments = {"m1": [], "m2": []}
        self.sent: list[dict] = []
        self.fail_for: set[str] = set()
        self.requests: list[tuple[str, str]] = []

    def __call__(self, method: str, url: str, body: dict | None) -> dict:
        parts = urlparse(url)
        path = parts.path.strip("/").split("/")[1:]  # drop the version
        query = parse_qs(parts.query)
        self.requests.append((method, "/".join(path)))
        if method == "POST" and path == [ME, "messages"]:
            comment_id = body["recipient"]["comment_id"]
            if comment_id in self.fail_for:
                raise OSError(f"HTTP 400 for {comment_id}")
            self.sent.append({"comment_id": comment_id, "text": body["message"]["text"]})
            return {"recipient_id": "r", "message_id": f"msg_{comment_id}"}
        if path == [ME, "media"]:
            return {"data": self.media[: int(query.get("limit", ["25"])[0])]}
        if len(path) == 2 and path[1] == "comments":
            return {"data": self.comments.get(path[0], [])}
        if path == [ME]:
            return {"id": ME, "username": "statura"}
        raise AssertionError(f"unexpected call {method} {url}")


def make(tmp_path, adapter=STATURA):
    rt = Runtime(HiveConfig(adapter_dir=adapter, data_dir=tmp_path / ".hive"), model=StubModelClient())
    fake = FakeInstagram()
    replier = WaitlistReplier(rt, InstagramClient("TOKEN", ME, http=fake))
    return rt, fake, replier


def approve_text(rt, replier) -> None:
    replier.run_once()  # raises the approval card
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value)
                if c.step_key == "waitlist.reply")
    rt.coordinator.resolve_approval(card.id, ApprovalStatus.APPROVED)


# -- approve once ----------------------------------------------------------------

def test_first_run_asks_for_approval_and_sends_nothing(tmp_path):
    rt, fake, replier = make(tmp_path)
    fake.comments["m1"] = [comment("c1", "STATURA")]
    result = replier.run_once()
    assert result["approval"] == "pending" and result["sent"] == []
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value)
                if c.step_key == "waitlist.reply")
    assert "https://getstatura.app" in card.artifact_preview  # the exact text to approve
    assert card.action_kind == "standing_send"
    assert fake.sent == []
    assert replier.run_once()["approval"] == "pending"  # no duplicate card
    assert len([c for c in rt.store.list_cards() if c.step_key == "waitlist.reply"]) == 1


def test_after_approval_matching_comments_get_one_reply_each(tmp_path):
    rt, fake, replier = make(tmp_path)
    fake.comments["m1"] = [
        comment("c1", "STATURA", user="fan1"),
        comment("c2", "statura!! 🔥", user="fan2"),
        comment("c3", "nice lifts", user="fan3"),              # no keyword
        comment("c4", "staturaxyz", user="fan4"),              # not the whole word
        comment("c5", "STATURA", user="statura", uid=ME),      # the owner's own comment
        comment("c6", "STATURA", user="fan6", days=8),         # past Instagram's 7-day window
    ]
    approve_text(rt, replier)
    result = replier.run_once()
    assert result["approval"] == "active"
    assert sorted(result["sent"]) == ["c1", "c2"]
    assert {s["comment_id"] for s in fake.sent} == {"c1", "c2"}
    assert "https://getstatura.app" in fake.sent[0]["text"]
    assert replier.run_once()["sent"] == []  # never twice
    log = [e for e in rt.trace.read("waitlist") if e["type"] == "waitlist_reply_sent"]
    assert {e["payload"]["comment_id"] for e in log} == {"c1", "c2"}


def test_comments_that_waited_for_approval_are_answered_after_it(tmp_path):
    rt, fake, replier = make(tmp_path)
    fake.comments["m1"] = [comment("c1", "STATURA", hours=30)]
    replier.run_once()          # pending: nothing sent
    assert fake.sent == []
    approve_text(rt, replier)
    assert replier.run_once()["sent"] == ["c1"]


def test_changed_text_needs_a_fresh_approval(tmp_path):
    rt, fake, replier = make(tmp_path)
    approve_text(rt, replier)
    replier.config["reply"] = "New wording: {link}"
    fake.comments["m1"] = [comment("c1", "STATURA")]
    result = replier.run_once()
    assert result["approval"] == "pending" and fake.sent == []
    pending = [c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.step_key == "waitlist.reply"]
    assert len(pending) == 1 and "New wording" in pending[0].artifact_preview


def test_rejected_text_stays_off(tmp_path):
    rt, fake, replier = make(tmp_path)
    replier.run_once()
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.step_key == "waitlist.reply")
    rt.coordinator.resolve_approval(card.id, ApprovalStatus.REJECTED)
    fake.comments["m1"] = [comment("c1", "STATURA")]
    assert replier.run_once()["approval"] == "rejected"
    assert fake.sent == []
    assert not [c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.step_key == "waitlist.reply"]


# -- sending rules ---------------------------------------------------------------

def test_one_reply_per_person(tmp_path):
    rt, fake, replier = make(tmp_path)
    fake.comments["m1"] = [comment("c1", "STATURA", user="fan1"), comment("c2", "STATURA again", user="fan1")]
    approve_text(rt, replier)
    assert len(replier.run_once()["sent"]) == 1
    assert len(fake.sent) == 1


def test_kill_switch_pauses_replies(tmp_path):
    rt, fake, replier = make(tmp_path)
    approve_text(rt, replier)
    fake.comments["m1"] = [comment("c1", "STATURA")]
    rt.kill_switch.engage()
    assert replier.run_once()["approval"] == "paused" and fake.sent == []
    rt.kill_switch.release()
    assert replier.run_once()["sent"] == ["c1"]


def test_failed_reply_is_retried_then_given_up(tmp_path):
    rt, fake, replier = make(tmp_path)
    approve_text(rt, replier)
    fake.comments["m1"] = [comment("c1", "STATURA", user="fan1"), comment("c2", "STATURA", user="fan2")]
    fake.fail_for = {"c1"}
    first = replier.run_once()
    assert first["sent"] == ["c2"] and first["failed"] == ["c1"]
    replier.run_once()
    replier.run_once()
    assert replier.run_once()["failed"] == []  # 3 attempts, then it stops trying
    attempts = [e for e in rt.trace.read("waitlist") if e["type"] == "waitlist_reply_failed"]
    assert len(attempts) == 3


def test_burst_limit_carries_the_rest_to_the_next_check(tmp_path):
    rt, fake, replier = make(tmp_path)
    approve_text(rt, replier)
    replier.config["max_replies_per_run"] = 2
    fake.comments["m1"] = [comment(f"c{i}", "STATURA", user=f"fan{i}") for i in range(5)]
    assert len(replier.run_once()["sent"]) == 2
    assert len(replier.run_once()["sent"]) == 2
    assert len(replier.run_once()["sent"]) == 1


def test_only_recent_media_is_watched(tmp_path):
    rt, fake, replier = make(tmp_path)
    approve_text(rt, replier)
    replier.config["recent_media"] = 1
    fake.comments["m2"] = [comment("c9", "STATURA")]
    replier.run_once()
    assert ("GET", "m2/comments") not in fake.requests


def test_network_failure_never_raises(tmp_path):
    rt, fake, replier = make(tmp_path)
    approve_text(rt, replier)

    def broken(method, url, body):
        raise OSError("network down")

    replier.client = InstagramClient("TOKEN", ME, http=broken)
    result = replier.run_once()
    assert result["error"] and "network down" in result["error"]


# -- setup -----------------------------------------------------------------------

def test_off_unless_configured_and_the_adapter_has_a_waitlist(tmp_path):
    rt = Runtime(HiveConfig(adapter_dir=STATURA, data_dir=tmp_path / ".hive"))
    assert make_waitlist(rt) is None  # no Instagram token
    rt.config = rt.config.model_copy(update={"instagram_token": "T", "instagram_user_id": ME})
    assert isinstance(make_waitlist(rt), WaitlistReplier)
    other = Runtime(HiveConfig(adapter_dir=EXAMPLE_ADAPTER, data_dir=tmp_path / ".other",
                               instagram_token="T", instagram_user_id=ME))
    assert make_waitlist(other) is None  # no waitlist.yaml in this adapter


def test_reply_must_include_the_link(tmp_path):
    rt, fake, replier = make(tmp_path)
    replier.config["reply"] = "Thanks for commenting!"  # forgot {link}
    result = replier.run_once()
    assert result["approval"] == "invalid" and "{link}" in result["error"]


def test_phone_approval_of_the_text_takes_two_taps(tmp_path):
    """The standing approval is consequential: Telegram asks to confirm it."""
    from hive.governance.telegram import TelegramApprovals, TelegramClient
    from tests.test_telegram_approvals import OWNER, FakeTelegram

    rt, fake_ig, replier = make(tmp_path)
    replier.run_once()
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.step_key == "waitlist.reply")
    tg = FakeTelegram()
    bot = TelegramApprovals(rt, TelegramClient("T", http=tg), chat_id=OWNER)
    tg.tap(f"a:{card.id}")
    assert bot.poll_once() == ["confirm_requested"]
    label = tg.sent("editMessageReplyMarkup")[-1]["reply_markup"]["inline_keyboard"][0][0]["text"]
    assert label == "Yes, turn it on"
    tg.tap(f"c:{card.id}")
    assert bot.poll_once() == ["approved"]
    fake_ig.comments["m1"] = [comment("c1", "STATURA")]
    assert replier.run_once()["sent"] == ["c1"]
