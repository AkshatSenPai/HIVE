"""Morning delivery (PRD §3.2; build plan, Phase 2): once a day at
`digest_time` (HIVE_DIGEST_TIME, default 09:00) the owner gets the morning
brief (hive.governance.morning).

Sinks (both free):
- **VaultSink** (always on): the brief and the full ops digest are archived to
  the semantic vault at `digests/YYYY-MM-DD.md`, visible in Obsidian and on
  the dashboard Memory page.
- **TelegramSink** (dormant until configured): the brief lands in the owner's
  chat. With HIVE_BRIEF_VOICE set (a Kokoro voice such as bf_emma), a voice
  note of it follows, made on this machine. Create the bot via @BotFather and
  set HIVE_TELEGRAM_BOT_TOKEN + HIVE_TELEGRAM_CHAT_ID. stdlib only.

The scheduler guards against double sends across restarts via kv_state. Sink
failures are reported, never fatal: a broken Telegram token must not kill the
server, and a failed voice note doesn't stop the text.
"""

from __future__ import annotations

import importlib.util
import threading
from datetime import datetime, time as dtime
from typing import TYPE_CHECKING, Any, Callable, Protocol

from hive.governance.morning import MorningBrief, build_morning_brief, channel_report
from hive.governance.telegram import TelegramClient

if TYPE_CHECKING:
    from hive.config import HiveConfig
    from hive.memory.semantic import Vault
    from hive.runtime import Runtime

_STATE_KEY = "digest_last_date"
_TEXT_LIMIT = 4000  # Telegram caps a message at 4,096 characters


class DigestSink(Protocol):
    name: str

    def send(self, brief: MorningBrief, date_str: str) -> str: ...


class VaultSink:
    """Archive into semantic memory: Obsidian-visible, Memory-page-visible."""

    name = "vault"

    def __init__(self, vault: "Vault") -> None:
        self.vault = vault

    def send(self, brief: MorningBrief, date_str: str) -> str:
        path = self.vault.write(f"digests/{date_str}.md", f"{brief.text}\n\n---\n\n{brief.digest}\n")
        return str(path)


class TelegramSink:
    """The brief as a message, then (optionally) as a voice note.
    `voice(text) -> OGG/Opus bytes`; None means text only."""

    name = "telegram"

    def __init__(self, bot_token: str, chat_id: str, voice: Callable[[str], bytes] | None = None,
                 timeout: float = 15.0, client: TelegramClient | None = None) -> None:
        self.client = client or TelegramClient(bot_token, timeout=timeout)
        self.chat_id, self.voice = str(chat_id), voice

    def send(self, brief: MorningBrief, date_str: str) -> str:
        self.client.call("sendMessage", chat_id=self.chat_id, text=brief.text[:_TEXT_LIMIT])
        detail = f"sent to chat {self.chat_id}"
        if self.voice is None or not brief.spoken:
            return detail
        try:
            audio = self.voice(brief.spoken)
            self.client.upload("sendVoice", "voice", f"hive-brief-{date_str}.ogg", audio, "audio/ogg",
                               chat_id=self.chat_id)
        except Exception as exc:  # the text already went; say why the voice didn't
            return f"{detail}; the voice note failed: {type(exc).__name__}: {exc}"[:400]
        return f"{detail}, with a voice note"


def kokoro_speaker(config: "HiveConfig") -> Callable[[str], bytes] | None:
    """The brief's voice: HIVE_BRIEF_VOICE read by a local Kokoro, as OGG/Opus.
    A fresh pipeline per brief, so the model isn't held in memory all day."""
    voice = config.brief_voice
    if not voice:
        return None

    def speak(text: str) -> bytes:
        from hive.voice.backends import LocalVoiceBackend, kokoro_lang_for, ogg_opus

        missing = [pkg for pkg in ("kokoro", "soundfile") if importlib.util.find_spec(pkg) is None]
        if missing:
            raise RuntimeError(f"the voice note needs the [voice] extra ({', '.join(missing)} missing)")
        model_dir = config.voice_model_dir
        backend = LocalVoiceBackend(kokoro_voice=voice, kokoro_lang=kokoro_lang_for(voice),
                                    model_dir=str(model_dir) if model_dir else "")
        return ogg_opus(backend.speak(text))

    return speak


def default_sinks(runtime: "Runtime") -> list[Any]:
    sinks: list[Any] = [VaultSink(runtime.vault)]
    config = runtime.config
    if config.telegram_bot_token and config.telegram_chat_id:
        sinks.append(TelegramSink(config.telegram_bot_token, config.telegram_chat_id,
                                  voice=kokoro_speaker(config)))
    return sinks


class DigestScheduler:
    """Once-per-day delivery of the morning brief at config.digest_time
    (owner-local clock). `channel=None` leaves the YouTube section out."""

    def __init__(self, runtime: "Runtime", sinks: list[Any] | None = None,
                 check_seconds: float = 30.0,
                 channel: Callable[["Runtime"], Any] | None = channel_report) -> None:
        self.runtime = runtime
        self.sinks = sinks if sinks is not None else default_sinks(runtime)
        self.check_seconds = check_seconds
        self.channel = channel

    def due(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        if self.runtime.store.load_state(_STATE_KEY) == now.date().isoformat():
            return False  # already delivered today (survives restarts)
        hour, minute = (int(part) for part in self.runtime.config.digest_time.split(":"))
        return now.time() >= dtime(hour, minute)

    def deliver(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Send through every sink; per-sink failures reported, never raised.
        Manual sends count as the day's brief (no scheduled double-send)."""
        now = now or datetime.now()
        date_str = now.date().isoformat()
        with self.runtime.lock:  # store reads plus a few seconds of YouTube
            brief = build_morning_brief(self.runtime, now, channel=self.channel)
        results = []
        for sink in self.sinks:  # outside the lock: a voice note takes a while
            try:
                results.append({"sink": sink.name, "ok": True, "detail": sink.send(brief, date_str)})
            except Exception as exc:
                results.append({"sink": sink.name, "ok": False, "detail": str(exc)})
        with self.runtime.lock:
            self.runtime.store.save_state(_STATE_KEY, date_str)
        return results

    def run_if_due(self, now: datetime | None = None) -> list[dict[str, Any]] | None:
        return self.deliver(now) if self.due(now) else None

    def watch(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        while not stop.is_set():
            self.run_if_due()
            stop.wait(self.check_seconds)
