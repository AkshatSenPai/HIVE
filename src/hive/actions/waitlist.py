"""'Comment STATURA' -> one private reply with the waitlist link (HIVE build
plan, Phase 1: "Comment-to-DM waitlist").

This is the one message HIVE sends without a per-message approval, so the
guardrails are explicit:
- **Approve once.** The exact reply text goes to the owner as an approval
  card (action kind `standing_send`), on the dashboard, the CLI or Telegram.
  Nothing is sent until that card is approved. Changing the text in the
  adapter's `waitlist.yaml` needs a fresh approval; a rejected text stays off.
- **Instagram's rules.** At most one private reply per comment and per
  commenter, and only within 7 days of the comment.
- **The kill switch pauses it.**
- **A burst limit per check.** Every send and failure goes to the `waitlist`
  trace.

No model call, so it costs nothing. It polls Instagram on a timer, so no
public server is needed. API: Instagram API with Instagram Login
(graph.instagram.com), with permissions `instagram_business_basic` and
`instagram_business_manage_comments`.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlencode

import yaml

from hive.governance.approvals import ApprovalCard, ApprovalStatus
from hive.jobs.models import Job, JobState

if TYPE_CHECKING:
    from hive.runtime import Runtime

REPLY_WINDOW = timedelta(days=7)      # Instagram: private replies within 7 days of the comment
MAX_ATTEMPTS = 3
MAX_MESSAGE_CHARS = 1000
TRACE_ID = "waitlist"
STEP_KEY = "waitlist.reply"
_TEXT_KEY = "waitlist_text"           # {"hash": ..., "card": ...}
_HANDLED_KEY = "waitlist_handled"     # {comment_id: {"status", "attempts", "at"}}
_USERS_KEY = "waitlist_users"         # {commenter id: when they were replied to}
_DEFAULTS = {"keyword": "STATURA", "link": "", "reply": "", "recent_media": 10,
             "poll_seconds": 300, "max_replies_per_run": 20}


class InstagramError(RuntimeError):
    pass


class InstagramClient:
    """The few Graph API calls the waitlist needs. `http(method, url, body)`
    can be injected (tests); the token travels in a header, never the URL."""

    BASE = "https://graph.instagram.com"

    def __init__(self, token: str, user_id: str, api_version: str = "v25.0",
                 timeout: float = 15.0, http: Callable[[str, str, dict | None], dict] | None = None) -> None:
        self.token, self.user_id = token, str(user_id)
        self.api_version, self.timeout, self._http = api_version, timeout, http

    def _request(self, method: str, path: str, params: dict | None = None,
                 body: dict | None = None) -> dict:
        url = path if path.startswith("https://") else f"{self.BASE}/{self.api_version}/{path}"
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params)
        if self._http:
            return self._http(method, url, body)
        request = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as raw:
                return json.loads(raw.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise InstagramError(f"Instagram {method} {path.split('?')[0]}: HTTP {exc.code} {detail}") from None

    def username(self) -> str:
        return str(self._request("GET", self.user_id, {"fields": "username"}).get("username", ""))

    def recent_media(self, limit: int) -> list[dict]:
        data = self._request("GET", f"{self.user_id}/media", {"fields": "id,timestamp", "limit": limit})
        return list(data.get("data", []))[:limit]

    def comments(self, media_id: str, since: datetime, max_pages: int = 4) -> list[dict]:
        """Top-level comments, newest first, back to `since` (or `max_pages` pages)."""
        result: list[dict] = []
        page: dict | None = self._request("GET", f"{media_id}/comments",
                                          {"fields": "id,text,timestamp,from,username", "limit": 50})
        for _ in range(max_pages):
            items = list((page or {}).get("data", []))
            result.extend(items)
            next_url = ((page or {}).get("paging") or {}).get("next")
            if not next_url or not items or _parse_time(items[-1].get("timestamp")) < since:
                break
            page = self._request("GET", next_url)
        return result

    def private_reply(self, comment_id: str, text: str) -> dict:
        return self._request("POST", f"{self.user_id}/messages",
                             body={"recipient": {"comment_id": comment_id}, "message": {"text": text}})


def _parse_time(value: Any) -> datetime:
    """Instagram timestamps look like 2026-11-28T10:00:00+0000."""
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def load_waitlist_config(adapter_root) -> dict[str, Any] | None:
    path = adapter_root / "waitlist.yaml"
    if not path.is_file():
        return None
    return {**_DEFAULTS, **(yaml.safe_load(path.read_text(encoding="utf-8")) or {})}


class WaitlistReplier:
    def __init__(self, runtime: "Runtime", client: InstagramClient,
                 config: dict[str, Any] | None = None) -> None:
        self.runtime, self.client = runtime, client
        self.config = config if config is not None else (load_waitlist_config(runtime.adapter.root) or dict(_DEFAULTS))
        self._own_username: str | None = None

    # -- the text and its approval ------------------------------------------------

    def reply_text(self) -> str:
        return str(self.config.get("reply", "")).replace("{link}", str(self.config.get("link", ""))).strip()

    def _problem(self) -> str | None:
        reply, link = str(self.config.get("reply", "")), str(self.config.get("link", "")).strip()
        if "{link}" not in reply or not link:
            return "waitlist.yaml: the reply must contain {link}, and link must be set"
        if len(self.reply_text()) > MAX_MESSAGE_CHARS:
            return f"waitlist.yaml: the reply is over Instagram's {MAX_MESSAGE_CHARS} characters"
        return None

    def approval_state(self) -> str:
        """'active', 'pending', 'rejected' or 'invalid'. Raises the approval
        card when the current text has none yet."""
        if self._problem():
            return "invalid"
        text = self.reply_text()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        store = self.runtime.store
        with self.runtime.lock:
            saved = json.loads(store.load_state(_TEXT_KEY) or "{}")
            card = store.get_card(saved["card"]) if saved.get("card") else None
            if saved.get("hash") == digest and card is not None:
                return {ApprovalStatus.APPROVED: "active",
                        ApprovalStatus.PENDING: "pending"}.get(card.status, "rejected")
            if card is not None and card.status is ApprovalStatus.PENDING:
                self._supersede(card)  # the text changed under a pending card
            new_card = self._raise_card(text, digest)
            store.save_state(_TEXT_KEY, json.dumps({"hash": digest, "card": new_card.id}))
        return "pending"

    def _raise_card(self, text: str, digest: str) -> ApprovalCard:
        keyword = self.config.get("keyword", "STATURA")
        job = Job(workflow="waitlist_reply", adapter=self.runtime.adapter.name,
                  state=JobState.AWAITING_APPROVAL,
                  context={"subject": f"Approve the 'Comment {keyword}' auto-reply", "text_hash": digest})
        self.runtime.store.save_job(job)
        card = ApprovalCard(
            job_id=job.id, step_key=STEP_KEY, action_kind="standing_send",
            title=f"Auto-reply to 'Comment {keyword}' on Instagram",
            artifact_id=f"waitlist_text_{digest}",
            artifact_preview=text,
            reasoning=("Once approved, HIVE sends this exact text as a private reply to each new "
                       f"comment containing '{keyword}' on your latest posts. It's one reply per "
                       "person, within Instagram's 7 days. Changing the text needs a new approval."),
            downstream_effects=["Private Instagram replies go out automatically, no per-message check",
                                "Paused by the kill switch; reject this card to keep it off"],
        )
        self.runtime.store.save_card(card)
        self.runtime.trace.record(TRACE_ID, "waitlist_approval_requested", agent="waitlist",
                                  payload={"card": card.id, "text_hash": digest})
        return card

    def _supersede(self, card: ApprovalCard) -> None:
        card.decide(ApprovalStatus.REJECTED, "superseded: the reply text changed")
        self.runtime.store.save_card(card)
        job = self.runtime.store.get_job(card.job_id)
        if job is not None and job.state is JobState.AWAITING_APPROVAL:
            job.state = JobState.CANCELLED
            self.runtime.store.save_job(job)

    # -- one check ----------------------------------------------------------------

    def run_once(self) -> dict[str, Any]:
        result: dict[str, Any] = {"approval": "", "sent": [], "failed": [], "error": None}
        try:
            result["approval"] = self.approval_state()
            if result["approval"] == "invalid":
                result["error"] = self._problem()
                return result
            if result["approval"] != "active":
                return result
            if self.runtime.kill_switch.engaged:
                result["approval"] = "paused"
                return result
            self._reply_to_new_comments(result)
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    def _reply_to_new_comments(self, result: dict[str, Any]) -> None:
        store, now = self.runtime.store, datetime.now(timezone.utc)
        handled: dict[str, dict] = json.loads(store.load_state(_HANDLED_KEY) or "{}")
        users: dict[str, str] = json.loads(store.load_state(_USERS_KEY) or "{}")
        if self._own_username is None:
            self._own_username = self.client.username().lower()
        pattern = re.compile(rf"\b{re.escape(str(self.config['keyword']))}\b", re.IGNORECASE)
        text, cap = self.reply_text(), int(self.config["max_replies_per_run"])
        since = now - REPLY_WINDOW

        def save() -> None:
            with self.runtime.lock:
                store.save_state(_HANDLED_KEY, json.dumps(handled))
                store.save_state(_USERS_KEY, json.dumps(users))

        for media in self.client.recent_media(int(self.config["recent_media"])):
            for item in self.client.comments(str(media["id"]), since):
                if len(result["sent"]) >= cap or self.runtime.kill_switch.engaged:
                    save()
                    return
                comment_id = str(item.get("id", ""))
                record = handled.get(comment_id, {})
                if record.get("status") in ("sent", "skipped") or record.get("attempts", 0) >= MAX_ATTEMPTS:
                    continue
                if _parse_time(item.get("timestamp")) < since or not pattern.search(str(item.get("text", ""))):
                    continue
                author = item.get("from") or {}
                author_id = str(author.get("id", ""))
                author_name = str(author.get("username") or item.get("username") or "").lower()
                if author_id == self.client.user_id or (author_name and author_name == self._own_username):
                    handled[comment_id] = {"status": "skipped", "attempts": 0, "at": now.isoformat()}
                    continue
                if author_id and author_id in users:
                    handled[comment_id] = {"status": "skipped", "attempts": 0, "at": now.isoformat()}
                    continue  # Instagram allows one private reply per commenter
                try:
                    self.client.private_reply(comment_id, text)
                except Exception as exc:
                    attempts = record.get("attempts", 0) + 1
                    handled[comment_id] = {"status": "failed", "attempts": attempts, "at": now.isoformat()}
                    result["failed"].append(comment_id)
                    self.runtime.trace.record(TRACE_ID, "waitlist_reply_failed", agent="waitlist",
                                              payload={"comment_id": comment_id, "attempt": attempts,
                                                       "error": str(exc)[:300]})
                    continue
                handled[comment_id] = {"status": "sent", "attempts": record.get("attempts", 0) + 1,
                                       "at": now.isoformat()}
                if author_id:
                    users[author_id] = now.isoformat()
                result["sent"].append(comment_id)
                self.runtime.trace.record(TRACE_ID, "waitlist_reply_sent", agent="waitlist",
                                          payload={"comment_id": comment_id, "media_id": media["id"],
                                                   "username": author_name})
                save()  # after every send: a crash never sends twice
        # Forget what Instagram no longer allows us to answer anyway.
        horizon = (now - REPLY_WINDOW - timedelta(days=1)).isoformat()
        handled = {k: v for k, v in handled.items() if v.get("at", "") >= horizon}
        save()

    def watch(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        while not stop.is_set():
            self.run_once()
            stop.wait(float(self.config.get("poll_seconds", 300)))


def make_waitlist(runtime: "Runtime") -> WaitlistReplier | None:
    """The replier, if Instagram is configured and the adapter has a waitlist.yaml."""
    config = runtime.config
    if not (config.instagram_token and config.instagram_user_id):
        return None
    settings = load_waitlist_config(runtime.adapter.root)
    if settings is None:
        return None
    client = InstagramClient(config.instagram_token, config.instagram_user_id,
                             api_version=config.instagram_api_version)
    return WaitlistReplier(runtime, client, settings)
