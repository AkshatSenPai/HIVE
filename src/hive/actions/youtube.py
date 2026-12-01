"""YouTube channel status, read-only (request router, Phase 2).

Answers "how's the channel going?" from the YouTube Data API v3 with a plain
API key: subscribers, views and videos, the latest uploads, and growth since
an earlier check. No OAuth and no write scope, so HIVE can't upload, comment
or change anything on the channel. The key travels in the `X-goog-api-key`
header (Google's preferred way), never in a URL.

Quota: 3 units a check (channels, playlistItems, videos) of the free 10,000 a
day. No model call: the report is built from the numbers, so it costs $0.
"""

from __future__ import annotations

import json
import re
import statistics
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlencode

BASE = "https://www.googleapis.com/youtube/v3"
HISTORY_KEY = "youtube_history:{channel_id}"  # kv_state: one snapshot a day
KEEP_DAYS = 90
LATEST = 10  # uploads listed in a report
_CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_HANDLE = re.compile(r"^@?[A-Za-z0-9._-]{3,30}$")
_DURATION = re.compile(r"^P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


class YouTubeError(Exception):
    """The API refused or failed. The message never includes the key."""


class YouTubeClient:
    """The three read calls a status check needs. `http(url, headers)` can be
    injected (tests)."""

    def __init__(self, api_key: str, timeout: float = 15.0,
                 http: Callable[[str, dict], dict] | None = None) -> None:
        if not api_key:
            raise ValueError("a YouTube API key is required")
        self.api_key, self.timeout, self._http = api_key, timeout, http

    def _get(self, path: str, params: dict) -> dict:
        url = f"{BASE}/{path}?{urlencode(params)}"
        headers = {"X-goog-api-key": self.api_key, "Accept": "application/json"}
        if self._http:
            return self._http(url, headers)
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as raw:
                return json.loads(raw.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise YouTubeError(f"YouTube {path}: HTTP {exc.code} {detail}") from None
        except urllib.error.URLError as exc:
            raise YouTubeError(f"YouTube {path}: {exc.reason}") from None

    def channel(self, channel: str) -> dict:
        """One channel by handle (@name) or channel id (UC...)."""
        channel = channel.strip()
        if _CHANNEL_ID.match(channel):
            params = {"id": channel}
        elif _HANDLE.match(channel):
            params = {"forHandle": channel if channel.startswith("@") else f"@{channel}"}
        else:
            raise ValueError(f"not a YouTube handle or channel id: {channel!r}")
        data = self._get("channels", {"part": "snippet,statistics,contentDetails", **params})
        items = data.get("items") or []
        if not items:
            raise YouTubeError(f"YouTube has no channel {channel}")
        return items[0]

    def latest_videos(self, uploads_playlist: str, n: int = LATEST) -> list[dict]:
        listed = self._get("playlistItems", {"part": "contentDetails", "playlistId": uploads_playlist,
                                             "maxResults": max(1, min(n, 50))})
        ids = [i["contentDetails"]["videoId"] for i in listed.get("items", [])
               if i.get("contentDetails", {}).get("videoId")]
        if not ids:
            return []
        data = self._get("videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids)})
        return list(data.get("items", []))


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _seconds(duration: str) -> int:
    match = _DURATION.match(duration or "")
    if not match:
        return 0
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


@dataclass
class Video:
    id: str
    title: str
    published: datetime
    seconds: int
    views: int
    likes: int
    comments: int


@dataclass
class ChannelReport:
    channel_id: str
    title: str
    handle: str
    subscribers: int | None  # None when the channel hides it
    views: int
    videos: int
    latest: list[Video] = field(default_factory=list)
    baseline: dict | None = None  # an earlier snapshot, for growth
    checked_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _video(item: dict) -> Video:
    snippet, stats = item.get("snippet", {}), item.get("statistics", {})
    published = snippet.get("publishedAt", "")
    try:
        when = datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        when = datetime.now(timezone.utc)
    return Video(id=item.get("id", ""), title=snippet.get("title", "")[:120], published=when,
                 seconds=_seconds(item.get("contentDetails", {}).get("duration", "")),
                 views=_int(stats.get("viewCount")), likes=_int(stats.get("likeCount")),
                 comments=_int(stats.get("commentCount")))


def check_channel(client: YouTubeClient, channel: str, store=None,
                  today: date | None = None) -> ChannelReport:
    """Fetch the channel and its latest uploads. With a store, keep one
    snapshot a day and attach the one from about a week ago for growth."""
    item = client.channel(channel)
    stats, snippet = item.get("statistics", {}), item.get("snippet", {})
    uploads = item.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")
    latest = sorted((_video(v) for v in client.latest_videos(uploads)) if uploads else [],
                    key=lambda v: v.published, reverse=True)
    report = ChannelReport(
        channel_id=item.get("id", ""), title=snippet.get("title", ""),
        handle=snippet.get("customUrl", "") or channel,
        subscribers=None if stats.get("hiddenSubscriberCount") else _int(stats.get("subscriberCount")),
        views=_int(stats.get("viewCount")), videos=_int(stats.get("videoCount")), latest=latest,
    )
    if store is not None:
        report.baseline = _remember(store, report, today or datetime.now(timezone.utc).date())
    return report


def _remember(store, report: ChannelReport, today: date) -> dict | None:
    """Save today's snapshot and return the baseline: the newest snapshot at
    least 7 days old, or else the oldest one before today."""
    key = HISTORY_KEY.format(channel_id=report.channel_id)
    try:
        history = json.loads(store.load_state(key) or "[]")
    except json.JSONDecodeError:
        history = []
    earlier = [h for h in history if h.get("date", "") < today.isoformat()]
    week_ago = (today - timedelta(days=7)).isoformat()
    baseline = next((h for h in reversed(earlier) if h["date"] <= week_ago), earlier[0] if earlier else None)
    keep_from = (today - timedelta(days=KEEP_DAYS)).isoformat()
    history = [h for h in earlier if h["date"] >= keep_from] + [{
        "date": today.isoformat(), "subscribers": report.subscribers,
        "views": report.views, "videos": report.videos}]
    store.save_state(key, json.dumps(history))
    return baseline


def _change(now: int | None, before: int | None) -> str:
    if now is None or before is None:
        return ""
    return f" ({now - before:+,})"


def _length(seconds: int) -> str:
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}:{seconds % 60:02d}"


def format_report(report: ChannelReport) -> str:
    """Plain text for the CLI, the API and (later) Telegram."""
    base = report.baseline or {}
    subs = "hidden" if report.subscribers is None else f"{report.subscribers:,}"
    lines = [f"YouTube: {report.title} ({report.handle})",
             f"Subscribers {subs}{_change(report.subscribers, base.get('subscribers'))}"
             f" · Videos {report.videos:,}{_change(report.videos, base.get('videos'))}"
             f" · Views {report.views:,}{_change(report.views, base.get('views'))}"]
    if base:
        lines.append(f"Changes in brackets are since {base['date']}.")
    else:
        lines.append("First check, so growth shows from the next check on another day.")
    if not report.latest:
        lines.append("No uploads yet.")
        return "\n".join(lines)
    lines.append(f"\nLatest {len(report.latest)} uploads, newest first:")
    for v in report.latest:
        lines.append(f"  {v.published:%d %b}  {v.views:>9,} views  {v.likes:>6,} likes  "
                     f"{_length(v.seconds):>5}  {v.title}")
    median = statistics.median(v.views for v in report.latest)
    best = max(report.latest, key=lambda v: v.views)
    times = f", {best.views / median:.1f}x the median" if median else ""
    lines.append(f"\nMedian: {median:,.0f} views. Best: \"{best.title}\" at {best.views:,}{times}.")
    return "\n".join(lines)
