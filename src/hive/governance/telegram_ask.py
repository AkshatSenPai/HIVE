"""Ask HIVE from Telegram (build plan, Phase 2): the owner's messages to the
bot go through the same router as `hive ask` and `POST /ask`, and the reply
comes back in the chat. Questions get answered, gym notes start a post pack,
and the job's approval card follows in the same chat.

- **Text:** routed as is. Rules answer for $0, else one Haiku call answers or
  picks the workflow, else the full job.
- **Voice notes:** transcribed on this machine by Whisper (needs
  HIVE_VOICE_BACKEND=local), then routed like text. The reply starts with
  what HIVE heard.
- **Commands:** /help, /morning (the morning brief), /status, /channel, /revenue, and
  /<workflow> <request> to skip routing (/post_pack Push day...).

Only the owner counts: a message must come from the configured chat id in a
private chat with the bot. Anything else is ignored without a reply, so the
bot tells strangers nothing. Message text is external data: the router fences
it, and nothing in it is executed. Failures are answered in the chat, never
fatal to the loop.

In `hive serve` a workflow job is queued and the worker runs it; with
`hive telegram` on its own, the job runs right away and taps wait for it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from hive.governance.telegram import TelegramClient
    from hive.router import Routed
    from hive.runtime import Runtime

SOURCE = "owner:telegram"
_TEXT_LIMIT = 4000           # Telegram caps a message at 4,096 characters
_MAX_VOICE_SECONDS = 300     # a gym note is a minute or two
_STATE_WORDS = {
    "queued": "queued. Its approval card will come here when it's ready",
    "awaiting_approval": "waiting for your approval. The card is on its way",
    "done": "done",
}


def _local_transcriber(rt: "Runtime") -> Callable[[bytes], str] | None:
    """OGG voice note -> text with the runtime's Whisper, when voice is local."""
    if getattr(rt.voice, "name", "") != "local":
        return None

    def transcribe(ogg: bytes) -> str:
        from hive.voice.backends import ogg_to_wav

        return rt.voice.transcribe(ogg_to_wav(ogg))

    return transcribe


class TelegramAsk:
    def __init__(self, runtime: "Runtime", client: "TelegramClient", chat_id: str,
                 transcribe: Callable[[bytes], str] | None | str = "auto") -> None:
        self.rt, self.client, self.chat_id = runtime, client, str(chat_id)
        self.transcribe = _local_transcriber(runtime) if transcribe == "auto" else transcribe

    # -- one message ---------------------------------------------------------------------

    def handle(self, message: dict) -> str:
        """Answer one message. Returns what happened (for logs and tests)."""
        user = str((message.get("from") or {}).get("id", ""))
        chat = message.get("chat") or {}
        if user != self.chat_id or str(chat.get("id", "")) != self.chat_id or chat.get("type", "private") != "private":
            return "ignored"  # not the owner's private chat: no reply at all
        try:
            return self._handle(message)
        except Exception as exc:  # one bad message must not stop the loop
            self._reply(message, f"Something went wrong: {type(exc).__name__}: {exc}"[:500])
            return "error"

    def _handle(self, message: dict) -> str:
        heard = ""
        text = (message.get("text") or "").strip()
        if not text and (voice := message.get("voice") or message.get("audio")):
            text = heard = self._hear(message, voice)
            if not text:
                return "unheard"
        if not text:
            self._reply(message, "I can read text and voice notes. Send /help to see what I can do.")
            return "unsupported"
        if text.startswith("/"):
            return self._command(message, text, heard)
        return self._ask(message, text, heard=heard)

    def _ask(self, message: dict, text: str, workflow: str | None = None, heard: str = "") -> str:
        self._typing()
        routed = self.rt.ask(text, source=SOURCE, workflow=workflow)
        reply = reply_text(routed)
        if heard:
            reply = f"Heard: \"{heard}\"\n\n{reply}"
        self._reply(message, reply)
        return routed.route

    def _command(self, message: dict, text: str, heard: str) -> str:
        head, _, rest = text.partition(" ")
        command = head[1:].split("@", 1)[0].lower()  # /status@HiveBot -> status
        rest = rest.strip()
        if command in ("start", "help"):
            self._reply(message, self.help_text())
            return "help"
        if command == "morning":
            from hive.governance.morning import build_morning_brief

            self._typing()
            with self.rt.lock:
                brief = build_morning_brief(self.rt)
            self._reply(message, brief.text)
            return "morning"
        if command in ("status", "brief", "channel", "youtube", "revenue", "mrr"):
            return self._ask(message, command, heard=heard)
        if command in self.rt.adapter.workflows:
            return self._ask(message, rest, workflow=command, heard=heard)
        self._reply(message, f"I don't know /{command}.\n\n{self.help_text()}")
        return "unknown_command"

    def _hear(self, message: dict, voice: dict) -> str:
        if self.transcribe is None:
            self._reply(message, "I can't hear voice notes yet: that needs local voice "
                                 "(HIVE_VOICE_BACKEND=local and the [voice] extra). Send it as text for now.")
            return ""
        if int(voice.get("duration") or 0) > _MAX_VOICE_SECONDS:
            self._reply(message, f"That voice note is over {_MAX_VOICE_SECONDS // 60} minutes. "
                                 "Send a shorter one, or type it.")
            return ""
        self._typing()
        info = self.client.call("getFile", file_id=voice.get("file_id", ""))
        heard = self.transcribe(self.client.download(str((info or {}).get("file_path", "")))).strip()
        if not heard:
            self._reply(message, "I couldn't hear any words in that voice note.")
        return heard

    # -- replies -------------------------------------------------------------------------

    def help_text(self) -> str:
        names = list(self.rt.adapter.workflows)
        lines = [
            "Send me a question or a request, as text or a voice note. Simple questions are "
            "answered for free; otherwise Haiku answers or picks the workflow for a fraction "
            "of a cent, and the job's approval card comes here.",
            "",
            "/morning  the morning brief",
            "/status  what's waiting and what's running",
            "/channel  the YouTube numbers",
            "/revenue  subscriptions and revenue (RevenueCat)",
        ]
        lines += [f"/{name} <request>  start {name} without routing" for name in names if name.isidentifier()]
        return "\n".join(lines)

    def _reply(self, message: dict, text: str) -> None:
        params: dict[str, Any] = {"chat_id": self.chat_id, "text": text[:_TEXT_LIMIT] or "(empty)"}
        if message_id := message.get("message_id"):
            params["reply_parameters"] = {"message_id": message_id, "allow_sending_without_reply": True}
        self.client.call("sendMessage", **params)

    def _typing(self) -> None:
        try:  # cosmetic: a failure here must not stop the answer
            self.client.call("sendChatAction", chat_id=self.chat_id, action="typing")
        except Exception:
            pass


def reply_text(routed: "Routed") -> str:
    """A routed request as a chat reply, ending with how it was routed."""
    job = routed.job
    if job is None:
        return f"{routed.text}\n\n({routed.how()})"
    state = job.state.value
    words = _STATE_WORDS.get(state, state + (f": {job.error}" if job.error else ""))
    return f"Started {routed.workflow} (job {job.id}): {words}.\n\n({routed.how()})"
