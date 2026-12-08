"""Schedules (build plan, Phase 2): work HIVE starts on a timer.

An adapter lists them in an optional `schedules.yaml`. Each one runs a
workflow with a fixed request, or a built-in task:

    schedules:
      - name: reel_library
        every: monday          # day | weekdays | monday ... sunday | month
        at: "07:00"            # local time
        task: reels            # a built-in task (TASKS below)
      - name: monthly_scan
        every: month
        at: "09:00"
        workflow: market_scan  # or a workflow, with the request it gets
        subject: "Scan the market for apps we could build"

`hive serve` checks them from its background worker (hive.worker). A schedule
runs once per period (a day, a week or a month) at the first check after its
time, so one missed while HIVE was off runs once when HIVE is back. A schedule
HIVE hasn't seen before waits for its next time rather than running at once;
`hive schedules --run NAME` runs one now. While the kill switch is on, nothing
fires; a schedule that was due runs once the switch is released.

Workflow runs are ordinary jobs, so their caps, gates and approval cards all
apply. The tasks spend through jobs of their own (the reel library) or not at
all (the channel and revenue snapshots).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Callable

from pydantic import BaseModel

if TYPE_CHECKING:
    from hive.runtime import Runtime

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
EVERY = ("day", "weekdays", *WEEKDAYS, "month")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_AT = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
STATE_KEY = "schedule:{name}"


class Schedule(BaseModel):
    name: str
    every: str
    at: str  # "HH:MM", local time
    task: str | None = None
    workflow: str | None = None
    subject: str = ""

    @property
    def _time(self) -> time:
        hour, minute = (int(p) for p in self.at.split(":"))
        return time(hour, minute)

    def period(self, when: datetime) -> str:
        """The period a run belongs to; a schedule runs once per period."""
        if self.every == "month":
            return f"{when.year}-{when.month:02d}"
        if self.every in WEEKDAYS:
            year, week, _ = when.isocalendar()
            return f"{year}-W{week:02d}"
        return when.date().isoformat()

    def moment(self, when: datetime) -> datetime | None:
        """When this schedule is meant to run in `when`'s period (None: it
        doesn't run in that period at all, like `weekdays` on a Saturday)."""
        day = when.date()
        if self.every == "month":
            day = day.replace(day=1)
        elif self.every in WEEKDAYS:
            day = day - timedelta(days=day.weekday()) + timedelta(days=WEEKDAYS.index(self.every))
        elif self.every == "weekdays" and day.weekday() >= 5:
            return None
        return datetime.combine(day, self._time)

    def due(self, now: datetime, last_period: str | None) -> bool:
        moment = self.moment(now)
        return moment is not None and now >= moment and last_period != self.period(now)

    def next_run(self, now: datetime, last_period: str | None) -> datetime:
        """For display: now if it's due, else the next time it will run."""
        if self.due(now, last_period):
            return now
        for offset in range(0, 64):
            candidate = datetime.combine(now.date() + timedelta(days=offset), self._time)
            if (candidate > now and self.moment(candidate) == candidate
                    and self.period(candidate) != last_period):
                return candidate
        return now  # unreachable for a valid schedule

    def when(self) -> str:
        words = {"day": "every day", "weekdays": "on weekdays", "month": "on the 1st of each month"}
        return f"{words.get(self.every, self.every.capitalize() + 's')} at {self.at}"

    def what(self) -> str:
        return f"task {self.task}" if self.task else f"workflow {self.workflow}"


def _at(value: Any, where: str) -> str:
    # Unquoted 07:00 is a base-60 number in YAML 1.1 (420 = 7 h 0 min).
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 24 * 60:
        return f"{value // 60:02d}:{value % 60:02d}"
    match = _AT.match(str(value).strip())
    if not match:
        raise ValueError(f"{where}: `at` must be a time like \"07:00\", not {value!r}")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def parse_schedules(data: dict, workflows: dict, source: str) -> list[Schedule]:
    """schedules.yaml, checked when the adapter loads: a mistake stops HIVE
    instead of a schedule silently never running."""
    entries = (data or {}).get("schedules") or []
    if not isinstance(entries, list):
        raise ValueError(f"{source}: `schedules` must be a list")
    schedules: list[Schedule] = []
    for index, entry in enumerate(entries):
        where = f"{source}: schedule {index + 1}"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be a mapping")
        name = str(entry.get("name", ""))
        if not _NAME.match(name):
            raise ValueError(f"{where}: `name` must be lowercase letters, digits, - or _, not {name!r}")
        where = f"{source}: schedule {name!r}"
        if name in {s.name for s in schedules}:
            raise ValueError(f"{where} appears twice")
        every = str(entry.get("every", "")).strip().lower()
        if every not in EVERY:
            raise ValueError(f"{where}: `every` must be one of {', '.join(EVERY)}, not {entry.get('every')!r}")
        task, workflow = entry.get("task"), entry.get("workflow")
        if bool(task) == bool(workflow):
            raise ValueError(f"{where} needs exactly one of `task` or `workflow`")
        if task and task not in TASKS:
            raise ValueError(f"{where}: unknown task {task!r} (tasks: {', '.join(TASKS)})")
        subject = str(entry.get("subject") or "").strip()
        if workflow:
            if workflow not in workflows:
                raise ValueError(f"{where}: no workflow called {workflow!r} in this adapter")
            if not subject:
                raise ValueError(f"{where}: a workflow schedule needs a `subject` (the request it runs)")
        unknown = set(entry) - {"name", "every", "at", "task", "workflow", "subject"}
        if unknown:
            raise ValueError(f"{where}: unknown keys {', '.join(sorted(unknown))}")
        schedules.append(Schedule(name=name, every=every, at=_at(entry.get("at"), where),
                                  task=task, workflow=workflow, subject=subject))
    return schedules


# -- built-in tasks: each returns a one-line result ---------------------------------

def _task_reels(rt: Runtime) -> str:
    """Refresh the reel library (its own job, cap and kill-switch checks)."""
    from hive.actions.reel_library import make_reel_library

    library = make_reel_library(rt)
    if library is None:
        return ("skipped: the reel library isn't set up (HIVE_INSTAGRAM_DISCOVERY_TOKEN "
                "and a reels.yaml with creators)")
    result = library.run()
    parts = [f"{len(result['found'])} top reels from {result['creators']} creators",
             f"{len(result['broken'])} new ones tagged for ${result['usd']:.4f}"]
    if result["stopped"]:
        parts.append(f"stopped: {result['stopped']}")
    if result["errors"]:
        parts.append(f"{len(result['errors'])} errors, first: {result['errors'][0]}")
    return "; ".join(parts)[:400]


def _task_channel(rt: Runtime) -> str:
    """Save the day's YouTube snapshot, so growth is measured even on days
    nobody asks. Read-only, no model, $0."""
    from hive.actions.youtube import YouTubeClient, check_channel

    config = rt.config
    if not (config.youtube_api_key and config.youtube_channel):
        return "skipped: channel status isn't set up (HIVE_YOUTUBE_API_KEY, HIVE_YOUTUBE_CHANNEL)"
    with rt.lock:  # a few seconds of HTTP, then one state write
        report = check_channel(YouTubeClient(config.youtube_api_key), config.youtube_channel,
                               store=rt.store)
    subscribers = "hidden" if report.subscribers is None else f"{report.subscribers:,}"
    return f"snapshot saved: {subscribers} subscribers, {report.views:,} views, {report.videos} videos"


def _task_revenue(rt: Runtime) -> str:
    """Save the day's RevenueCat snapshot, so changes are measured even on
    days nobody asks. Read-only, no model, $0."""
    from hive.actions.revenuecat import report_for

    config = rt.config
    if not (config.revenuecat_api_key and config.revenuecat_project):
        return "skipped: RevenueCat isn't set up (HIVE_REVENUECAT_API_KEY, HIVE_REVENUECAT_PROJECT_ID)"
    with rt.lock:  # one HTTP call, then one state write
        report = report_for(rt)
    subs = report.value("active_subscriptions")
    return (f"snapshot saved: {len(report.metrics)} metrics"
            + (f", {subs:,.0f} active subscriptions" if subs is not None else ""))


TASKS: dict[str, Callable[["Runtime"], str]] = {"reels": _task_reels, "channel": _task_channel,
                                                "revenue": _task_revenue}


# -- the scheduler ---------------------------------------------------------------------

class Scheduler:
    """Fires due schedules. State per schedule lives in kv_state, so restarts
    neither repeat a run nor lose one."""

    def __init__(self, runtime: Runtime) -> None:
        self.rt = runtime

    @property
    def schedules(self) -> list[Schedule]:
        return self.rt.adapter.schedules

    def _key(self, schedule: Schedule) -> str:
        return STATE_KEY.format(name=f"{self.rt.adapter.name}:{schedule.name}")

    def state(self, schedule: Schedule) -> dict | None:
        raw = self.rt.store.load_state(self._key(schedule))
        try:
            return json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return None

    def _save(self, schedule: Schedule, state: dict) -> None:
        with self.rt.lock:
            self.rt.store.save_state(self._key(schedule), json.dumps(state))

    def run_due(self, now: datetime | None = None) -> list[tuple[str, str]]:
        """Run every schedule that's due. Returns (name, result) for each."""
        now = now or datetime.now()
        if self.rt.kill_switch.engaged:
            return []
        fired = []
        for schedule in self.schedules:
            state = self.state(schedule)
            if state is None:  # new: wait for its next time instead of running now
                self._save(schedule, self._first_seen(schedule, now))
                continue
            if not schedule.due(now, state.get("period")):
                continue
            # Mark the period first: a run that crashes HIVE isn't retried in a loop.
            state.update(period=schedule.period(now), ran_at=now.isoformat(timespec="seconds"),
                         result="running")
            self._save(schedule, state)
            state["result"] = self.run(schedule)
            self._save(schedule, state)
            fired.append((schedule.name, state["result"]))
        return fired

    def run(self, schedule: Schedule) -> str:
        from hive.events.bus import Event

        try:
            if schedule.workflow:
                sop = self.rt.adapter.workflows[schedule.workflow]
                event = Event(type=sop.trigger, source="schedule",
                              metadata={"subject": schedule.subject, "source": f"schedule:{schedule.name}"})
                job = self.rt.start_workflow(schedule.workflow, event)
                self.rt.trace.record(job.id, "scheduled", agent="scheduler",
                                     payload={"schedule": schedule.name})
                return f"{schedule.workflow} job {job.id}: {job.state.value}"
            return TASKS[schedule.task](self.rt)
        except Exception as exc:  # one broken schedule must not stop the others
            return f"failed: {type(exc).__name__}: {exc}"[:400]

    def run_now(self, name: str, now: datetime | None = None) -> str:
        """Run one schedule by hand. Its regular run still happens."""
        schedule = next((s for s in self.schedules if s.name == name), None)
        if schedule is None:
            raise KeyError(name)
        now = now or datetime.now()
        result = self.run(schedule)
        state = self.state(schedule) or self._first_seen(schedule, now)
        state["manual"] = {"at": now.isoformat(timespec="seconds"), "result": result}
        self._save(schedule, state)
        return result

    @staticmethod
    def _first_seen(schedule: Schedule, now: datetime) -> dict:
        """State for a schedule seen for the first time. If this period's time
        has already passed, the period counts as done, so the first run is
        the next scheduled time rather than right now."""
        return {"period": schedule.period(now) if schedule.due(now, None) else None,
                "seen": now.isoformat(timespec="seconds"), "result": "not run yet"}

    def status(self, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now()
        rows = []
        for schedule in self.schedules:
            state = self.state(schedule) or self._first_seen(schedule, now)
            rows.append({
                "name": schedule.name, "when": schedule.when(), "what": schedule.what(),
                "subject": schedule.subject,
                "next_run": schedule.next_run(now, state.get("period")).isoformat(timespec="minutes"),
                "last_run": state.get("ran_at"), "last_result": state.get("result"),
                "manual": state.get("manual"),
            })
        return rows


def describe(rows: list[dict]) -> str:
    if not rows:
        return "No schedules. Add a schedules.yaml to the adapter (see the README)."
    lines = []
    for row in rows:
        lines.append(f"{row['name']}: {row['what']}, {row['when']}. Next: {row['next_run'].replace('T', ' ')}")
        if row.get("last_run"):
            lines.append(f"  last run {row['last_run'].replace('T', ' ')}: {row['last_result']}")
        if row["manual"]:
            lines.append(f"  run by hand {row['manual']['at'].replace('T', ' ')}: {row['manual']['result']}")
    return "\n".join(lines)
