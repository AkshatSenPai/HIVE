"""Approval cards on the owner's phone (HIVE build plan, Phase 1: "Approvals on
your phone"). A free Telegram bot; stdlib only.

One loop, no public server:
- **Push:** every pending card not yet sent goes to the owner's chat with
  Approve and Reject buttons. Cards decided elsewhere (dashboard, CLI, voice)
  get their phone message tidied: buttons removed, outcome shown.
- **Poll:** `getUpdates` is checked every few seconds for button taps, and
  for the owner's messages, which hive.governance.telegram_ask routes like
  `hive ask` (one poller, so no update is taken by the wrong reader).

Safety:
- Only taps from the configured chat's own user count, so use a private chat
  with the bot. Anyone else is refused.
- A card that would act on the world (anything not `internal`: send, spend,
  publish...) needs a second "Yes, <action> it" tap.
- Decisions go through `Coordinator.resolve_approval`, so the kill switch and
  decide-once rules hold here exactly as on the dashboard.

Telegram text is external data: callback payloads are parsed, never executed.
Failures (network, a bad token) are reported, never fatal to `hive serve`.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
import uuid
from typing import TYPE_CHECKING, Any, Callable

from hive.governance.approvals import ApprovalCard, ApprovalStatus

if TYPE_CHECKING:
    from hive.runtime import Runtime

_PUSHED_KEY = "telegram_pushed_cards"     # {card_id: message_id}
_OFFSET_KEY = "telegram_update_offset"
_PREVIEW_CHARS = 3_000                    # Telegram caps a message at 4,096 characters
_DEFAULT_POLL_SECONDS = 5.0
_FILE_PATH = re.compile(r"[A-Za-z0-9_./-]{1,256}")
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024    # the Bot API's own getFile limit


class TelegramError(RuntimeError):
    pass


class TelegramClient:
    """Minimal Bot API client. `http(method, params) -> body` can be injected
    (tests); the default POSTs JSON to api.telegram.org."""

    def __init__(self, bot_token: str, timeout: float = 15.0,
                 http: Callable[[str, dict], dict] | None = None) -> None:
        self.bot_token, self.timeout, self._http = bot_token, timeout, http

    def call(self, method: str, **params: Any) -> Any:
        body = self._http(method, params) if self._http else self._post(method, params)
        return self._result(method, body)

    def upload(self, method: str, field: str, filename: str, data: bytes,
               content_type: str, **params: Any) -> Any:
        """A call with one file attached (sendVoice, sendDocument...). The
        injected `http` gets the file as `(filename, data)` under `field`."""
        if self._http:
            return self._result(method, self._http(method, {**params, field: (filename, data)}))
        boundary = f"hive-{uuid.uuid4().hex}"
        body = bytearray()
        for key, value in params.items():
            text = value if isinstance(value, str) else json.dumps(value)
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n"
                     f"{text}\r\n").encode("utf-8")
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
                 f"filename=\"{filename}\"\r\nContent-Type: {content_type}\r\n\r\n").encode("utf-8")
        body += data + f"\r\n--{boundary}--\r\n".encode("utf-8")
        return self._result(method, self._send(method, bytes(body),
                                               f"multipart/form-data; boundary={boundary}"))

    def download(self, file_path: str) -> bytes:
        """A file named by getFile's `file_path` (a voice note). The injected
        `http` gets method "download"."""
        if not _FILE_PATH.fullmatch(file_path or "") or ".." in file_path:
            raise TelegramError(f"telegram download refused: odd file path {file_path!r}")
        if self._http:
            return self._result("download", self._http("download", {"file_path": file_path}))
        request = urllib.request.Request(f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as raw:
                data = raw.read(MAX_DOWNLOAD_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise TelegramError(f"telegram download failed: HTTP {exc.code}") from None
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise TelegramError("telegram download refused: the file is over 20 MB")
        return data

    @staticmethod
    def _result(method: str, body: dict) -> Any:
        if not body.get("ok"):
            raise TelegramError(f"telegram {method} failed: {body.get('description', body)}")
        return body.get("result")

    def _post(self, method: str, params: dict) -> dict:
        return self._send(method, json.dumps(params).encode("utf-8"), "application/json")

    def _send(self, method: str, data: bytes, content_type: str) -> dict:
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.bot_token}/{method}",
            data=data, headers={"Content-Type": content_type},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as raw:
                return json.loads(raw.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # Telegram explains a 400 in the body
            try:
                return json.loads(exc.read().decode("utf-8"))
            except (ValueError, OSError):
                raise TelegramError(f"telegram {method} failed: HTTP {exc.code}") from None


def card_text(card: ApprovalCard) -> str:
    """The card as a phone message: plain text, cut to fit Telegram."""
    preview = card.artifact_preview.strip()
    if len(preview) > _PREVIEW_CHARS:
        preview = (preview[:_PREVIEW_CHARS]
                   + "\n… (full text: dashboard or `hive approvals`)")
    return (
        f"HIVE approval: {card.title}\n"
        f"Step: {card.step_key} ({card.action_kind})\n"
        f"Cost so far: ${card.cost_so_far_usd:.2f}\n\n"
        f"{preview}\n\n"
        f"Card {card.id}"
    )


def _decision_buttons(card_id: str) -> dict:
    return {"inline_keyboard": [[
        {"text": "Approve", "callback_data": f"a:{card_id}"},
        {"text": "Reject", "callback_data": f"r:{card_id}"},
    ]]}


# What the second, confirming tap says, per action kind.
_CONFIRM = {
    "send": ("Yes, send it", "approving will send it"),
    "spend": ("Yes, spend it", "approving will spend money"),
    "publish": ("Yes, publish it", "approving will publish it"),
    "standing_send": ("Yes, turn it on", "approving turns on automatic replies with this exact text"),
}


def _confirm_buttons(card: ApprovalCard) -> dict:
    label = _CONFIRM.get(card.action_kind, ("Yes, I'm sure", ""))[0]
    return {"inline_keyboard": [[
        {"text": label, "callback_data": f"c:{card.id}"},
        {"text": "Cancel", "callback_data": f"x:{card.id}"},
    ]]}


class TelegramApprovals:
    def __init__(self, runtime: "Runtime", client: TelegramClient, chat_id: str,
                 poll_seconds: float = _DEFAULT_POLL_SECONDS,
                 on_message: Callable[[dict], str] | None = None) -> None:
        self.runtime, self.client = runtime, client
        self.chat_id = str(chat_id)
        self.poll_seconds = poll_seconds
        self.on_message = on_message  # the owner's messages (hive.governance.telegram_ask)

    # -- push -------------------------------------------------------------------

    def _pushed(self) -> dict[str, int]:
        raw = self.runtime.store.load_state(_PUSHED_KEY)
        return json.loads(raw) if raw else {}

    def push_pending(self) -> list[str]:
        """Send each new pending card; tidy messages for cards decided elsewhere.
        Returns the ids of cards sent this round."""
        with self.runtime.lock:
            pending = self.runtime.store.list_cards(ApprovalStatus.PENDING.value)
            pushed = self._pushed()
        sent: list[str] = []
        for card in pending:
            if card.id in pushed:
                continue
            result = self.client.call("sendMessage", chat_id=self.chat_id,
                                      text=card_text(card),
                                      reply_markup=_decision_buttons(card.id))
            pushed[card.id] = int(result["message_id"])
            sent.append(card.id)
            self._save_pushed(pushed)  # after each send: a crash never re-sends
        pending_ids = {card.id for card in pending}
        for card_id, message_id in list(pushed.items()):
            if card_id in pending_ids:
                continue
            card = self.runtime.store.get_card(card_id)
            if card is not None:
                self.client.call("editMessageText", chat_id=self.chat_id, message_id=message_id,
                                 text=f"{card_text(card)}\n\nAlready {card.status.value}.")
            del pushed[card_id]
            self._save_pushed(pushed)
        return sent

    def _save_pushed(self, pushed: dict[str, int]) -> None:
        with self.runtime.lock:
            self.runtime.store.save_state(_PUSHED_KEY, json.dumps(pushed))

    # -- poll -------------------------------------------------------------------

    def poll_once(self) -> list[str]:
        """Handle new button taps (and messages, with `on_message`). Returns
        one outcome per update."""
        offset = int(self.runtime.store.load_state(_OFFSET_KEY) or 0)
        kinds = ["callback_query", "message"] if self.on_message else ["callback_query"]
        updates = self.client.call("getUpdates", offset=offset, timeout=0, allowed_updates=kinds)
        outcomes = []
        for update in updates or []:
            offset = max(offset, int(update["update_id"]) + 1)
            with self.runtime.lock:
                self.runtime.store.save_state(_OFFSET_KEY, str(offset))  # never handle twice
            if callback := update.get("callback_query"):
                outcomes.append(self.handle(callback))
            elif (message := update.get("message")) and self.on_message:
                outcomes.append(self.on_message(message))
        return outcomes

    def handle(self, callback: dict) -> str:
        user = str((callback.get("from") or {}).get("id", ""))
        message = callback.get("message") or {}
        chat = str((message.get("chat") or {}).get("id", ""))
        if user != self.chat_id or chat != self.chat_id:
            self._answer(callback, "Only the owner can decide HIVE cards.")
            return "refused"

        action, _, card_id = str(callback.get("data", "")).partition(":")
        card = self.runtime.store.get_card(card_id) if card_id else None
        if card is None or action not in {"a", "c", "r", "x"}:
            self._answer(callback, "That card isn't in HIVE any more.")
            return "refused"

        if action == "a" and card.action_kind != "internal":
            self._set_buttons(message, _confirm_buttons(card))
            effect = _CONFIRM.get(card.action_kind, ("", f"approving will {card.action_kind}"))[1]
            self._answer(callback, f"Confirm: {effect}.")
            return "confirm_requested"
        if action == "x":
            self._set_buttons(message, _decision_buttons(card.id))
            self._answer(callback, "Cancelled. Nothing was decided.")
            return "cancelled"

        status = ApprovalStatus.REJECTED if action == "r" else ApprovalStatus.APPROVED
        try:
            with self.runtime.lock:
                job = self.runtime.coordinator.resolve_approval(card.id, status)
                self.runtime.trace.record(job.id, "decided_on_telegram", agent="telegram",
                                          payload={"card": card.id, "status": status.value})
        except Exception as exc:  # DecisionRefused (kill switch, decided already) and failures
            self._answer(callback, str(exc)[:190])
            return "refused"
        word = "Approved" if status is ApprovalStatus.APPROVED else "Rejected"
        self._answer(callback, f"{word}. Job is {job.state.value}.")
        self.client.call("editMessageText", chat_id=self.chat_id,
                         message_id=message.get("message_id"),
                         text=f"{message.get('text', '')}\n\n{word} on Telegram. Job {job.id}: {job.state.value}.")
        return status.value

    def _answer(self, callback: dict, text: str) -> None:
        self.client.call("answerCallbackQuery", callback_query_id=callback.get("id"), text=text)

    def _set_buttons(self, message: dict, markup: dict) -> None:
        self.client.call("editMessageReplyMarkup", chat_id=self.chat_id,
                         message_id=message.get("message_id"), reply_markup=markup)

    # -- loop -------------------------------------------------------------------

    def run_once(self) -> dict[str, Any]:
        """One push-and-poll pass. Errors are returned, never raised."""
        try:
            return {"pushed": self.push_pending(), "handled": self.poll_once(), "error": None}
        except Exception as exc:
            return {"pushed": [], "handled": [], "error": f"{type(exc).__name__}: {exc}"}

    def watch(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        while not stop.is_set():
            self.run_once()
            stop.wait(self.poll_seconds)


def make_telegram_approvals(runtime: "Runtime") -> TelegramApprovals | None:
    """The bot, if HIVE_TELEGRAM_BOT_TOKEN and HIVE_TELEGRAM_CHAT_ID are set:
    approval cards, plus the owner's messages routed like `hive ask`."""
    from hive.governance.telegram_ask import TelegramAsk

    config = runtime.config
    if not (config.telegram_bot_token and config.telegram_chat_id):
        return None
    client = TelegramClient(config.telegram_bot_token)
    ask = TelegramAsk(runtime, client, chat_id=config.telegram_chat_id)
    return TelegramApprovals(runtime, client, chat_id=config.telegram_chat_id, on_message=ask.handle)
