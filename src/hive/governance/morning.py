"""The morning brief (build plan, Phase 2): one Telegram message each morning
with what's waiting on the owner, what HIVE did in the last 24 hours, what
runs today and how the YouTube channel is doing. A local Kokoro voice can
read it out as a voice note (HIVE_BRIEF_VOICE).

It is the morning message: the delivery scheduler sends it at
HIVE_DIGEST_TIME, and the vault archive keeps it together with the full ops
digest. No model call, so $0. The channel numbers cost 3 YouTube quota units,
and the voice note runs on this machine.

The brief covers the adapter `hive serve` runs, so another business's jobs in
the same data folder stay out of it (they're still in the full digest).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable

from hive.governance.approvals import ApprovalStatus
from hive.governance.digest import _money_phrase, build_digest
from hive.jobs.models import JobState

if TYPE_CHECKING:
    from hive.actions.youtube import ChannelReport
    from hive.runtime import Runtime

ROUTER_JOB = "router"  # hive.router.ROUTER_JOB; not imported, to keep this module light
_ACTIVE = (JobState.QUEUED, JobState.PLANNING, JobState.EXECUTING, JobState.REVIEWING)
_SHOWN = 3  # list at most this many approvals or stuck jobs by name


@dataclass
class MorningBrief:
    text: str    # the Telegram message
    spoken: str  # what the voice note says: no ids, no symbols
    digest: str  # the full ops digest, archived with the brief


def channel_report(rt: "Runtime") -> "ChannelReport | None":
    """Today's channel numbers (also saves the day's snapshot), or None when
    channel status isn't set up. Raises when YouTube can't be reached."""
    from hive.actions.youtube import YouTubeClient, check_channel

    config = rt.config
    if not (config.youtube_api_key and config.youtube_channel):
        return None
    return check_channel(YouTubeClient(config.youtube_api_key), config.youtube_channel, store=rt.store)


def build_morning_brief(rt: "Runtime", now: datetime | None = None,
                        channel: Callable[["Runtime"], Any] | None = channel_report) -> MorningBrief:
    """`now` is the owner's local time (naive, like datetime.now()).
    `channel=None` leaves the YouTube section out (no network call)."""
    now = now or datetime.now()
    end = now.astimezone()  # naive -> the machine's local zone; job times are UTC
    start = end - timedelta(hours=24)
    adapter = rt.adapter.name

    jobs = [j for j in rt.store.list_jobs() if j.adapter == adapter]
    by_id = {j.id: j for j in jobs}
    pending = sorted((c for c in rt.store.list_cards(status=ApprovalStatus.PENDING.value) if c.job_id in by_id),
                     key=lambda c: c.created_at)
    escalated = sorted((j for j in jobs if j.state is JobState.ESCALATED), key=lambda j: j.updated_at)
    recent = [j for j in jobs if start <= j.updated_at <= end]
    work = [j for j in recent if j.workflow != ROUTER_JOB]
    finished = Counter(j.workflow for j in work if j.state is JobState.DONE)
    questions = sum(1 for j in recent if j.workflow == ROUTER_JOB and j.state is JobState.DONE)
    unrouted = sum(1 for j in recent if j.workflow == ROUTER_JOB and j.state is JobState.FAILED)
    escalated_today = sum(1 for j in work if j.state is JobState.ESCALATED)
    failed_today = [j for j in work if j.state is JobState.FAILED]
    spent_day = sum(j.spend_usd for j in recent)
    month_start = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    spent_month = sum(j.spend_usd for j in jobs if j.updated_at >= month_start)
    running = sum(1 for j in jobs if j.state in _ACTIVE and j.state is not JobState.QUEUED)
    queued = sum(1 for j in jobs if j.state is JobState.QUEUED)
    cap = _cap(rt.adapter.policies)
    today = _today(rt, now)

    text = [f"HIVE morning brief: {adapter}, {now:%a} {now.day} {now:%b}", "", "Needs you"]
    if not pending and not escalated:
        text.append("• Nothing is waiting on you.")
    if pending:
        text.append(f"• {_count(len(pending), 'approval')} waiting:")
        for card in pending[:_SHOWN]:
            text.append(f"  - {_cut(card.title, 70)} (${card.cost_so_far_usd:.2f}, "
                        f"waiting {_age(end - card.created_at)})")
        if len(pending) > _SHOWN:
            text.append(f"  - and {len(pending) - _SHOWN} more (hive approvals)")
    if escalated:
        text.append(f"• {_count(len(escalated), 'job')} escalated to you:")
        for job in escalated[:_SHOWN]:
            text.append(f"  - {job.workflow} {job.id}: {_cut(job.error or 'no reason given', 70)}")
        if len(escalated) > _SHOWN:
            text.append(f"  - and {len(escalated) - _SHOWN} more (hive status)")

    text += ["", "Last 24 hours"]
    if finished:
        kinds = ", ".join(f"{n} {name}" for name, n in finished.most_common())
        text.append(f"• Finished {_count(sum(finished.values()), 'job')}: {kinds}")
    if questions or unrouted:
        text.append(f"• Answered {_count(questions, 'question')} through the router"
                    + (f"; {unrouted} couldn't be routed (model unavailable or capped)" if unrouted else ""))
    if escalated_today or failed_today:
        text.append(f"• {escalated_today} escalated, {len(failed_today)} failed"
                    + (f" (last: {failed_today[-1].workflow}, {_cut(failed_today[-1].error, 60)})"
                       if failed_today else ""))
    if not (finished or questions or unrouted or escalated_today or failed_today):
        text.append("• Quiet: no jobs ran.")
    text.append(f"• Spent {_usd(spent_day)}" + (f" (daily cap {_usd(cap)})" if cap else "")
                + f"; {_usd(spent_month)} so far in {now:%B}")
    if running or queued:
        text.append(f"• Right now: {running} running, {queued} queued")

    if today:
        text += ["", "Today"]
        text += [f"• {when:%H:%M} {row['name']} ({row['what']})" for when, row in today]

    report, channel_line = None, ""
    if channel is not None:
        try:
            report = channel(rt)
        except Exception as exc:  # the brief goes out even when YouTube doesn't answer
            channel_line = f"• Couldn't check the channel: {_cut(str(exc), 120)}"
        if report is not None or channel_line:
            text += ["", "YouTube"]
            text += _channel_lines(report) if report is not None else [channel_line]

    spoken = _spoken(pending, escalated, finished, questions, spent_day, today, report)
    return MorningBrief(text="\n".join(text), spoken=spoken,
                        digest=build_digest(rt.store, rt.adapter.policies))


# -- sections ------------------------------------------------------------------------

def _today(rt: "Runtime", now: datetime) -> list[tuple[datetime, dict]]:
    """Schedules still to run today, in time order."""
    from hive.schedules import Scheduler

    upcoming = []
    for row in Scheduler(rt).status(now):
        when = datetime.fromisoformat(row["next_run"])
        if when.date() == now.date():
            upcoming.append((when, row))
    return sorted(upcoming, key=lambda pair: pair[0])


def _channel_lines(report: "ChannelReport") -> list[str]:
    base = report.baseline or {}
    since = f" since {_day(base['date'])}" if base else ""
    if report.subscribers is None:
        subs = "Subscribers hidden"
    else:
        subs = f"{report.subscribers:,} subscribers{_change(report.subscribers, base.get('subscribers'), since)}"
    lines = [f"• {subs}, {report.videos:,} videos, {report.views:,} views"
             f"{_change(report.views, base.get('views'), since)}"]
    if report.latest:
        newest = report.latest[0]
        lines.append(f"• Latest: \"{_cut(newest.title, 60)}\" ({newest.published.day} "
                     f"{newest.published:%b}), {newest.views:,} views")
    else:
        lines.append("• No uploads yet")
    return lines


def _spoken(pending, escalated, finished, questions, spent_day, today, report) -> str:
    parts = ["Good morning."]
    if not pending and not escalated:
        parts.append("Nothing is waiting on you.")
    if pending:
        titles = " and ".join(_say(c.title, 50) for c in pending[:2])
        more = f", and {len(pending) - 2} more" if len(pending) > 2 else ""
        verb = "is" if len(pending) == 1 else "are"
        parts.append(f"{_count(len(pending), 'approval').capitalize()} {verb} waiting for you: {titles}{more}.")
    if escalated:
        verb = "is" if len(escalated) == 1 else "are"
        parts.append(f"{_count(len(escalated), 'job').capitalize()} {verb} stuck and need{'s' if len(escalated) == 1 else ''} you.")
    done = []
    if finished:
        done.append(f"finished {_count(sum(finished.values()), 'job')}")
    if questions:
        done.append(f"answered {_count(questions, 'question')}")
    if done:
        parts.append(f"In the last day HIVE {' and '.join(done)}, and spent {_money_phrase(spent_day)}.")
    else:
        parts.append(f"No jobs ran in the last day. HIVE spent {_money_phrase(spent_day)}.")
    if report is not None and report.subscribers is not None:
        base = (report.baseline or {}).get("subscribers")
        line = f"The channel has {report.subscribers} subscribers"
        if base is not None and report.subscribers != base:
            diff = report.subscribers - base
            line += f", {'up' if diff > 0 else 'down'} {abs(diff)} this week"
        parts.append(line + ".")
    if today:
        runs = ", ".join(f"{_say(row['name'], 40)} at {_clock(when)}" for when, row in today[:3])
        parts.append(f"Today: {runs}.")
    return " ".join(parts)


# -- small formatters ----------------------------------------------------------------

def _cap(policies: dict) -> float | None:
    raw = ((policies or {}).get("budgets") or {}).get("global_daily", {}).get("max_usd")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _usd(amount: float) -> str:
    return "<$0.01" if 0 < amount < 0.005 else f"${amount:.2f}"


def _cut(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _say(text: str, limit: int) -> str:
    """A title as words: no underscores or job ids, cut short."""
    text = " ".join(str(text).replace("_", " ").replace("—", ",").replace(" - ", ", ").split())
    text = text.replace(" ,", ",")
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0]  # end on a whole word
    return text.rstrip(".,;:!? ")  # the sentence adds its own full stop


def _age(delta: timedelta) -> str:
    minutes = max(1, int(delta.total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 48 * 60:
        return f"{minutes // 60} h"
    return f"{minutes // (24 * 60)} days"


def _clock(when: datetime) -> str:
    hour = when.hour % 12 or 12
    suffix = "am" if when.hour < 12 else "pm"
    return f"{hour} {suffix}" if when.minute == 0 else f"{hour}:{when.minute:02d} {suffix}"


def _day(iso: str) -> str:
    when = datetime.fromisoformat(iso)
    return f"{when.day} {when:%b}"


def _change(now: int | None, before: int | None, since: str) -> str:
    if now is None or before is None:
        return ""
    return f" ({now - before:+,}{since})"

