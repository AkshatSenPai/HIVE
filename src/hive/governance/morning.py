"""The morning brief (build plan, Phase 2): one Telegram message each morning
with what's waiting on the owner, what HIVE did in the last 24 hours, what
runs today, the app's subscriptions and revenue (RevenueCat) and how the
YouTube channel is doing. A local Kokoro voice can read it out as a voice
note (HIVE_BRIEF_VOICE).

It is the morning message: the delivery scheduler sends it at
HIVE_DIGEST_TIME, and the vault archive keeps it together with the full ops
digest. No model call, so $0. The channel numbers cost 3 YouTube quota units,
the revenue numbers one read-only RevenueCat call, and the voice note runs on
this machine.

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
    from hive.actions.revenuecat import RevenueReport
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


def revenue_report(rt: "Runtime") -> "RevenueReport | None":
    """Today's RevenueCat numbers (also saves the day's snapshot), or None when
    RevenueCat isn't set up. Raises when it can't be reached."""
    from hive.actions.revenuecat import report_for

    return report_for(rt)


_FOUNDING_WARN = 0.8  # "Needs you" once this share of founding places is taken


def build_morning_brief(rt: "Runtime", now: datetime | None = None,
                        channel: Callable[["Runtime"], Any] | None = channel_report,
                        revenue: Callable[["Runtime"], Any] | None = revenue_report) -> MorningBrief:
    """`now` is the owner's local time (naive, like datetime.now()).
    `channel=None` leaves the YouTube section out and `revenue=None` the
    RevenueCat one (no network call)."""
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

    money, money_line = None, ""
    if revenue is not None:
        try:
            money = revenue(rt)
        except Exception as exc:  # the brief goes out even when RevenueCat doesn't answer
            money_line = f"• Couldn't check RevenueCat: {_cut(str(exc), 120)}"
    founding = _founding_alert(money)

    text = [f"HIVE morning brief: {adapter}, {now:%a} {now.day} {now:%b}", "", "Needs you"]
    if not pending and not escalated and not founding:
        text.append("• Nothing is waiting on you.")
    if founding:
        text.append(founding)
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

    if money is not None or money_line:
        since = f" (changes since {_day(money.baseline['date'])})" if money is not None and money.baseline else ""
        text += ["", f"Revenue{since}"]
        text += _revenue_lines(money) if money is not None else [money_line]

    report, channel_line = None, ""
    if channel is not None:
        try:
            report = channel(rt)
        except Exception as exc:  # the brief goes out even when YouTube doesn't answer
            channel_line = f"• Couldn't check the channel: {_cut(str(exc), 120)}"
        if report is not None or channel_line:
            text += ["", "YouTube"]
            text += _channel_lines(report) if report is not None else [channel_line]

    spoken = _spoken(pending, escalated, finished, questions, spent_day, today, report, money)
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


def _founding_alert(money: "RevenueReport | None") -> str:
    """A "Needs you" line once most founding places are taken, else ""."""
    taken = money.founding_taken() if money is not None else None
    if taken is None:
        return ""
    places = money.founding_places
    if taken >= places:
        return f"• Founding price: all {places} places are taken. Switch new subscribers to the regular price."
    if taken >= _FOUNDING_WARN * places:
        return (f"• Founding price: at least {taken} of {places} places taken. "
                "Plan the switch to the regular price.")
    return ""


def _revenue_lines(money: "RevenueReport") -> list[str]:
    from hive.actions.revenuecat import amount, change

    if not money.metrics:
        return ["• RevenueCat returned no metrics yet"]
    lines = [f"• {m.label}: {amount(m, money.currency)}{change(m, money.baseline, money.currency)}"
             for m in money.metrics]
    taken = money.founding_taken()
    if taken is not None and taken < money.founding_places:
        lines.append(f"• Founding places: at least {taken} of {money.founding_places} taken")
    return lines


_CURRENCY_WORDS = {"USD": "dollars", "INR": "rupees", "EUR": "euros", "GBP": "pounds"}


def _spoken_revenue(money: "RevenueReport") -> str:
    subs, mrr = money.get("active_subscriptions"), money.get("mrr")
    if subs is None and mrr is None:
        return ""
    words = []
    if subs is not None:
        line = f"The app has {subs.value:,.0f} active subscription{'' if subs.value == 1 else 's'}"
        before = ((money.baseline or {}).get("metrics") or {}).get("active_subscriptions")
        if isinstance(before, (int, float)) and before != subs.value:
            diff = subs.value - before
            line += f", {'up' if diff > 0 else 'down'} {abs(diff):,.0f} since {_day(money.baseline['date'])}"
        words.append(line)
    if mrr is not None:
        unit = _CURRENCY_WORDS.get(money.currency, money.currency)
        words.append(f"monthly recurring revenue is {mrr.value:,.0f} {unit}")
    sentence = ", and ".join(words) + "."
    return sentence[0].upper() + sentence[1:]


def _spoken(pending, escalated, finished, questions, spent_day, today, report, money=None) -> str:
    parts = ["Good morning."]
    founding = _founding_alert(money)
    if not pending and not escalated and not founding:
        parts.append("Nothing is waiting on you.")
    if founding:
        parts.append(founding.removeprefix("• "))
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
    if money is not None and (said := _spoken_revenue(money)):
        parts.append(said)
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

