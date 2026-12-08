"""Runtime configuration. Env vars override defaults; no secrets here —
credentials stay in the environment / OS keychain, referenced by tools.yaml.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from pydantic import BaseModel, Field


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


class HiveConfig(BaseModel):
    adapter_dir: Path = Field(default_factory=lambda: _repo_root() / "adapters" / "example")
    data_dir: Path = Field(default_factory=lambda: _repo_root() / ".hive")
    web_dir: Path = Field(default_factory=lambda: _repo_root() / "web")  # frontend served same-origin
    vault_override: Path | None = None  # point at an existing Obsidian vault folder
    # Model backend: "stub" (offline canned, $0) · "ollama" (local models, $0)
    # · "claude_code" (real Claude models through the local `claude` CLI, on the
    #   owner's Claude plan — no API key) · "anthropic" (live API, costs money,
    #   needs ANTHROPIC_API_KEY). claude_code and anthropic share the same model
    #   routing and effort, so moving from the plan to the API is one setting.
    model_backend: str = "stub"
    ollama_model: str = "mistral:7b-instruct-q4_K_M"
    ollama_url: str = "http://localhost:11434"
    claude_bin: str = "claude"            # the Claude Code CLI (name on PATH, or a full path)
    claude_timeout_seconds: float = 600.0  # per call; web-search research turns can be slow
    # Event sources
    inbox_event_type: str = "lead.new"  # event type for bare .txt/.md inbox drops
    inbox_poll_seconds: float = 5.0
    webhook_token: str | None = None  # unset => POST /events is disabled (secure by default)
    # Digest delivery
    digest_time: str = "09:00"  # local time, daily
    telegram_bot_token: str | None = None  # free via @BotFather; unset => sink dormant
    telegram_chat_id: str | None = None
    # Instagram (Instagram API with Instagram Login): the "Comment STATURA" waitlist
    # reply. Unset => the waitlist replier stays off.
    instagram_token: str | None = None      # Instagram User access token
    instagram_user_id: str | None = None    # the professional account's IG user id
    instagram_api_version: str = "v25.0"
    # Instagram Business Discovery (Instagram API with Facebook Login): the reel
    # library reads other creators' reels. It isn't offered with Instagram Login,
    # so it has its own Facebook User token. Unset => `hive reels` stays off.
    instagram_discovery_token: str | None = None
    instagram_discovery_user_id: str | None = None  # unset => instagram_user_id
    # YouTube channel status (read-only Data API key; no OAuth, so HIVE can't
    # change the channel). The channel is a handle (@name) or an id (UC...).
    # Unset => "how's the channel going?" says what to set up.
    youtube_api_key: str | None = None
    youtube_channel: str | None = None
    # RevenueCat (analyst connector): a v2 secret key with only the
    # charts_metrics:overview:read permission, and the project id (proj_...).
    # Unset => "how's revenue?" says what to set up. Currency: what money is
    # reported in (RevenueCat converts).
    revenuecat_api_key: str | None = None
    revenuecat_project: str | None = None
    revenuecat_currency: str = "USD"
    # Email send path: "outbox" writes .eml files to <data_dir>/outbox ($0, no
    # creds — you send them yourself); "smtp" sends for real via any provider.
    email_backend: str = "outbox"
    email_from: str = "hive@localhost"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    # Voice: "stub" (canned, no install, $0) · "local" (faster-whisper + kokoro,
    # local, $0 — Zenith's stack; models auto-download from HuggingFace on first
    # use). Owner-channel voice only. `local` needs the [voice] extra on Py 3.11.
    voice_backend: str = "stub"
    whisper_model: str = "small"       # faster-whisper size; small = Zenith's CPU default ("base is too weak")
    kokoro_voice: str = "af_heart"     # Kokoro voice (af_heart, am_michael, bm_george, …)
    kokoro_lang: str = "a"             # a=American, b=British English
    voice_model_override: Path | None = None  # optional dir for the voice models; unset => shared HF cache
    # The morning brief's voice note: a Kokoro voice such as bf_emma or bm_george
    # (British). Unset => the brief goes as text only. Needs the [voice] extra.
    brief_voice: str | None = None

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def voice_model_dir(self) -> Path | None:
        # Unset => faster-whisper + kokoro use the shared HuggingFace cache
        # (which reuses any weights Zenith already downloaded).
        return self.voice_model_override

    @property
    def use_llm(self) -> bool:  # kept for API/back-compat: "costs real money?"
        return self.model_backend == "anthropic"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.sqlite3"

    @property
    def trace_dir(self) -> Path:
        return self.data_dir / "traces"

    @property
    def vault_dir(self) -> Path:
        return self.vault_override or (self.data_dir / "vault")

    @property
    def inbox_dir(self) -> Path:
        return self.data_dir / "inbox"

    @classmethod
    def from_env(cls) -> "HiveConfig":
        kwargs = {}
        if adapter := os.environ.get("HIVE_ADAPTER_DIR"):
            kwargs["adapter_dir"] = Path(adapter)
        if data := os.environ.get("HIVE_DATA_DIR"):
            kwargs["data_dir"] = Path(data)
        if web := os.environ.get("HIVE_WEB_DIR"):
            kwargs["web_dir"] = Path(web)
        if vault := os.environ.get("HIVE_VAULT_DIR"):
            kwargs["vault_override"] = Path(vault)
        if backend := os.environ.get("HIVE_MODEL_BACKEND"):
            kwargs["model_backend"] = backend.lower().replace("-", "_")  # claude-code == claude_code
        elif os.environ.get("HIVE_USE_LLM", "").lower() in ("1", "true", "yes"):
            kwargs["model_backend"] = "anthropic"  # back-compat
        if om := os.environ.get("HIVE_OLLAMA_MODEL"):
            kwargs["ollama_model"] = om
        if ou := os.environ.get("HIVE_OLLAMA_URL"):
            kwargs["ollama_url"] = ou
        if cb := os.environ.get("HIVE_CLAUDE_BIN"):
            kwargs["claude_bin"] = cb
        if ct := os.environ.get("HIVE_CLAUDE_TIMEOUT"):
            kwargs["claude_timeout_seconds"] = float(ct)
        if iet := os.environ.get("HIVE_INBOX_EVENT_TYPE"):
            kwargs["inbox_event_type"] = iet
        if token := os.environ.get("HIVE_WEBHOOK_TOKEN"):
            kwargs["webhook_token"] = token
        if dt := os.environ.get("HIVE_DIGEST_TIME"):
            kwargs["digest_time"] = dt
        if tg := os.environ.get("HIVE_TELEGRAM_BOT_TOKEN"):
            kwargs["telegram_bot_token"] = tg
        if chat := os.environ.get("HIVE_TELEGRAM_CHAT_ID"):
            kwargs["telegram_chat_id"] = chat
        if igt := os.environ.get("HIVE_INSTAGRAM_TOKEN"):
            kwargs["instagram_token"] = igt
        if igu := os.environ.get("HIVE_INSTAGRAM_USER_ID"):
            kwargs["instagram_user_id"] = igu
        if igv := os.environ.get("HIVE_INSTAGRAM_API_VERSION"):
            kwargs["instagram_api_version"] = igv
        if igdt := os.environ.get("HIVE_INSTAGRAM_DISCOVERY_TOKEN"):
            kwargs["instagram_discovery_token"] = igdt
        if igdu := os.environ.get("HIVE_INSTAGRAM_DISCOVERY_USER_ID"):
            kwargs["instagram_discovery_user_id"] = igdu
        if ytk := os.environ.get("HIVE_YOUTUBE_API_KEY"):
            kwargs["youtube_api_key"] = ytk
        if ytc := os.environ.get("HIVE_YOUTUBE_CHANNEL"):
            kwargs["youtube_channel"] = ytc
        if rck := os.environ.get("HIVE_REVENUECAT_API_KEY"):
            kwargs["revenuecat_api_key"] = rck
        if rcp := os.environ.get("HIVE_REVENUECAT_PROJECT_ID"):
            kwargs["revenuecat_project"] = rcp
        if rcc := os.environ.get("HIVE_REVENUECAT_CURRENCY"):
            kwargs["revenuecat_currency"] = rcc.strip().upper()
        if eb := os.environ.get("HIVE_EMAIL_BACKEND"):
            kwargs["email_backend"] = eb.lower()
        if ef := os.environ.get("HIVE_EMAIL_FROM"):
            kwargs["email_from"] = ef
        if sh := os.environ.get("HIVE_SMTP_HOST"):
            kwargs["smtp_host"] = sh
        if sp := os.environ.get("HIVE_SMTP_PORT"):
            kwargs["smtp_port"] = int(sp)
        if su := os.environ.get("HIVE_SMTP_USER"):
            kwargs["smtp_user"] = su
        if spw := os.environ.get("HIVE_SMTP_PASSWORD"):
            kwargs["smtp_password"] = spw
        if vb := os.environ.get("HIVE_VOICE_BACKEND"):
            kwargs["voice_backend"] = vb.lower()
        if wm := os.environ.get("HIVE_WHISPER_MODEL"):
            kwargs["whisper_model"] = wm
        if kv := os.environ.get("HIVE_KOKORO_VOICE"):
            kwargs["kokoro_voice"] = kv
        if kl := os.environ.get("HIVE_KOKORO_LANG"):
            kwargs["kokoro_lang"] = kl
        if vmd := os.environ.get("HIVE_VOICE_MODEL_DIR"):
            kwargs["voice_model_override"] = Path(vmd)
        if bv := os.environ.get("HIVE_BRIEF_VOICE", "").strip().lower():
            if bv not in ("off", "none", "0", "false"):
                if not re.fullmatch(r"[a-z][fm]_[a-z]+", bv):
                    raise ValueError(f"HIVE_BRIEF_VOICE must be a Kokoro voice like bf_emma or "
                                     f"bm_george, not {bv!r}")
                kwargs["brief_voice"] = bv
        return cls(**kwargs)
