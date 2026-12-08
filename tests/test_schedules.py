"""Schedules and the job queue (Phase 2): work on a timer, and jobs that run
one at a time on a background worker instead of blocking their producer."""

import shutil
from datetime import datetime

import pytest

from hive.adapter import load_adapter
from hive.agents.model import StubModelClient
from hive.config import HiveConfig
from hive.events.bus import Event
from hive.jobs.models import Job, JobState
from hive.runtime import Runtime
from hive.schedules import Schedule, Scheduler, describe, parse_schedules
from hive.worker import Worker
from tests.conftest import EXAMPLE_ADAPTER, REPO_ROOT

STATURA = REPO_ROOT / "adapters" / "statura"
MON, TUE, SAT = datetime(2026, 11, 30, 9, 0), datetime(2026, 12, 1, 9, 0), datetime(2026, 12, 5, 9, 0)


def lead() -> Event:
    return Event(type="lead.new", metadata={"subject": "Acme", "raw_context": "2400 sq yd"})


def adapter_with(tmp_path, schedules_yaml: str):
    root = tmp_path / "adapter"
    shutil.copytree(EXAMPLE_ADAPTER, root)
    (root / "schedules.yaml").write_text(schedules_yaml, encoding="utf-8")
    return root


def runtime(tmp_path, adapter=EXAMPLE_ADAPTER, **config) -> Runtime:
    return Runtime(HiveConfig(adapter_dir=adapter, data_dir=tmp_path / ".hive", **config),
                   model=StubModelClient())


WORKFLOW_DAILY = """
schedules:
  - name: daily_lead
    every: day
    at: "08:00"
    workflow: lead_to_proposal
    subject: "Scheduled: follow up the open leads"
"""


# -- schedules.yaml, checked at load --------------------------------------------------

def test_statura_schedules_load():
    schedules = load_adapter(STATURA).schedules
    assert [(s.name, s.every, s.at, s.task) for s in schedules] == [
        ("reel_library", "monday", "07:00", "reels"), ("channel_snapshot", "day", "23:30", "channel"),
        ("revenue_snapshot", "day", "23:40", "revenue")]


def test_an_adapter_without_schedules_has_none():
    assert load_adapter(EXAMPLE_ADAPTER).schedules == []


def test_unquoted_times_are_read_right():
    """YAML 1.1 reads an unquoted 07:30 as the number 450 (base 60)."""
    (s,) = parse_schedules({"schedules": [{"name": "x", "every": "day", "at": 450, "task": "reels"}]}, {}, "t")
    assert s.at == "07:30"


@pytest.mark.parametrize("entry, message", [
    ({"name": "x", "every": "fortnight", "at": "07:00", "task": "reels"}, "every"),
    ({"name": "x", "every": "day", "at": "25:00", "task": "reels"}, "at"),
    ({"name": "x", "every": "day", "at": "07:00"}, "exactly one"),
    ({"name": "x", "every": "day", "at": "07:00", "task": "reels", "workflow": "lead_to_proposal",
      "subject": "s"}, "exactly one"),
    ({"name": "x", "every": "day", "at": "07:00", "task": "launch_rockets"}, "unknown task"),
    ({"name": "x", "every": "day", "at": "07:00", "workflow": "nope", "subject": "s"}, "no workflow"),
    ({"name": "x", "every": "day", "at": "07:00", "workflow": "lead_to_proposal"}, "subject"),
    ({"name": "Bad Name", "every": "day", "at": "07:00", "task": "reels"}, "name"),
    ({"name": "x", "every": "day", "at": "07:00", "task": "reels", "cron": "* * *"}, "unknown keys"),
])
def test_a_bad_schedule_stops_the_adapter_loading(tmp_path, entry, message):
    import yaml

    root = adapter_with(tmp_path, yaml.safe_dump({"schedules": [entry]}))
    with pytest.raises(ValueError, match=message):
        load_adapter(root)


def test_a_duplicate_name_is_refused():
    entry = {"name": "x", "every": "day", "at": "07:00", "task": "reels"}
    with pytest.raises(ValueError, match="twice"):
        parse_schedules({"schedules": [entry, entry]}, {}, "t")


# -- when a schedule is due ------------------------------------------------------------

def test_daily_runs_once_a_day_after_its_time():
    s = Schedule(name="x", every="day", at="08:00", task="reels")
    assert not s.due(datetime(2026, 12, 1, 7, 59), None)
    assert s.due(datetime(2026, 12, 1, 8, 0), None)
    assert not s.due(datetime(2026, 12, 1, 20, 0), "2026-12-01")
    assert s.due(datetime(2026, 12, 2, 8, 0), "2026-12-01")


def test_weekdays_skip_the_weekend():
    s = Schedule(name="x", every="weekdays", at="08:00", task="reels")
    assert s.moment(SAT) is None and not s.due(SAT, None)
    assert s.due(TUE, "2026-11-30")


def test_a_weekly_run_missed_on_monday_runs_on_tuesday_once():
    s = Schedule(name="x", every="monday", at="07:00", task="reels")
    assert s.period(MON) == s.period(TUE) == "2026-W49"
    assert s.due(TUE, "2026-W48")        # HIVE was off on Monday: catch up
    assert not s.due(TUE, "2026-W49")    # already ran this week
    assert s.next_run(TUE, "2026-W49") == datetime(2026, 12, 7, 7, 0)


def test_monthly_runs_on_the_first_or_the_first_check_after():
    s = Schedule(name="x", every="month", at="09:00", task="reels")
    assert s.moment(datetime(2026, 12, 15, 10, 0)) == datetime(2026, 12, 1, 9, 0)
    assert s.due(datetime(2026, 12, 2, 10, 0), "2026-11")
    assert s.next_run(datetime(2026, 12, 2, 10, 0), "2026-12") == datetime(2027, 1, 1, 9, 0)
    assert "on the 1st of each month at 09:00" == s.when()


# -- the scheduler -------------------------------------------------------------------------

def test_a_new_schedule_waits_for_its_next_time(tmp_path):
    rt = runtime(tmp_path, adapter=adapter_with(tmp_path, WORKFLOW_DAILY))
    scheduler = Scheduler(rt)
    assert scheduler.run_due(datetime(2026, 12, 1, 9, 0)) == []        # first sight, time passed: wait
    assert rt.store.list_jobs() == []
    assert scheduler.run_due(datetime(2026, 12, 1, 23, 0)) == []       # same day: still done
    fired = scheduler.run_due(datetime(2026, 12, 2, 8, 0))             # next day at its time
    assert [name for name, _ in fired] == ["daily_lead"]
    (job,) = rt.store.list_jobs()
    assert job.state is JobState.AWAITING_APPROVAL
    assert job.context["subject"] == "Scheduled: follow up the open leads"
    assert job.context["source"] == "schedule:daily_lead"
    assert "scheduled" in [e["type"] for e in rt.trace.read(job.id)]
    assert scheduler.run_due(datetime(2026, 12, 2, 9, 0)) == []        # once per day


def test_a_schedule_seen_before_its_time_runs_that_same_day(tmp_path):
    rt = runtime(tmp_path, adapter=adapter_with(tmp_path, WORKFLOW_DAILY))
    scheduler = Scheduler(rt)
    scheduler.run_due(datetime(2026, 12, 1, 6, 0))
    assert [n for n, _ in scheduler.run_due(datetime(2026, 12, 1, 8, 1))] == ["daily_lead"]


def test_the_kill_switch_holds_schedules_until_released(tmp_path):
    rt = runtime(tmp_path, adapter=adapter_with(tmp_path, WORKFLOW_DAILY))
    scheduler = Scheduler(rt)
    scheduler.run_due(datetime(2026, 12, 1, 6, 0))
    rt.kill_switch.engage()
    assert scheduler.run_due(datetime(2026, 12, 1, 8, 30)) == []
    rt.kill_switch.release()
    assert [n for n, _ in scheduler.run_due(datetime(2026, 12, 1, 10, 0))] == ["daily_lead"]


def test_a_failing_task_is_recorded_and_the_others_still_run(tmp_path, monkeypatch):
    from hive import schedules

    root = adapter_with(tmp_path, WORKFLOW_DAILY + """
  - name: broken
    every: day
    at: "08:00"
    task: reels
""")
    monkeypatch.setitem(schedules.TASKS, "reels", lambda rt: 1 / 0)
    rt = runtime(tmp_path, adapter=root)
    scheduler = Scheduler(rt)
    scheduler.run_due(datetime(2026, 12, 1, 6, 0))
    fired = dict(scheduler.run_due(datetime(2026, 12, 1, 8, 5)))
    assert fired["broken"].startswith("failed: ZeroDivisionError")
    assert "lead_to_proposal job" in fired["daily_lead"]
    row = next(r for r in scheduler.status(datetime(2026, 12, 1, 9, 0)) if r["name"] == "broken")
    assert row["last_result"].startswith("failed") and row["next_run"] == "2026-12-02T08:00"


def test_running_by_hand_keeps_the_regular_run(tmp_path):
    rt = runtime(tmp_path, adapter=adapter_with(tmp_path, WORKFLOW_DAILY))
    scheduler = Scheduler(rt)
    scheduler.run_due(datetime(2026, 12, 1, 6, 0))
    assert "awaiting_approval" in scheduler.run_now("daily_lead", datetime(2026, 12, 1, 7, 0))
    assert [n for n, _ in scheduler.run_due(datetime(2026, 12, 1, 8, 1))] == ["daily_lead"]
    assert len(rt.store.list_jobs()) == 2
    assert "run by hand" in describe(scheduler.status(datetime(2026, 12, 1, 9, 0)))
    with pytest.raises(KeyError):
        scheduler.run_now("nope")


def test_running_a_new_schedule_by_hand_doesnt_make_it_fire_at_once(tmp_path):
    """Found live: a hand run before the first check left period=None, so the
    next check ran it again straight away."""
    rt = runtime(tmp_path, adapter=adapter_with(tmp_path, WORKFLOW_DAILY))
    scheduler = Scheduler(rt)
    scheduler.run_now("daily_lead", datetime(2026, 12, 1, 9, 0))
    assert scheduler.run_due(datetime(2026, 12, 1, 9, 1)) == []
    assert scheduler.status(datetime(2026, 12, 1, 9, 2))[0]["next_run"] == "2026-12-02T08:00"


def test_a_new_schedule_lists_its_real_next_run(tmp_path):
    rt = runtime(tmp_path, adapter=adapter_with(tmp_path, WORKFLOW_DAILY))
    (row,) = Scheduler(rt).status(datetime(2026, 12, 1, 9, 0))
    assert row["next_run"] == "2026-12-02T08:00" and row["last_run"] is None


def test_the_tasks_skip_themselves_until_set_up(tmp_path):
    from hive.schedules import TASKS

    rt = runtime(tmp_path, adapter=STATURA)
    assert TASKS["reels"](rt).startswith("skipped: the reel library isn't set up")
    assert TASKS["channel"](rt).startswith("skipped: channel status isn't set up")


def test_the_channel_task_saves_a_snapshot(tmp_path, monkeypatch):
    from hive.actions import youtube
    from hive.actions.youtube import YouTubeClient
    from hive.schedules import TASKS
    from tests.test_router import CHANNEL_ID, FakeYouTube

    fake = FakeYouTube()
    monkeypatch.setattr(YouTubeClient, "_get", lambda self, path, params: fake(
        f"{youtube.BASE}/{path}?{youtube.urlencode(params)}", {}))
    rt = runtime(tmp_path, adapter=STATURA, youtube_api_key="k", youtube_channel="@bitsexplained")
    assert TASKS["channel"](rt) == "snapshot saved: 1,230 subscribers, 120,456 views, 46 videos"
    assert rt.store.load_state(youtube.HISTORY_KEY.format(channel_id=CHANNEL_ID))


# -- the job queue ----------------------------------------------------------------------------

def test_with_the_queue_on_a_trigger_only_queues(tmp_path):
    rt = runtime(tmp_path)
    rt.queue_jobs = True
    job = rt.trigger(lead())
    assert job.state is JobState.QUEUED and rt.model.calls == []
    assert rt.work_ready.is_set()
    assert [e["type"] for e in rt.trace.read(job.id)] == ["job_opened", "queued"]
    (done,) = rt.run_queued()
    assert done.id == job.id and done.state is JobState.AWAITING_APPROVAL


def test_the_router_queues_too(tmp_path):
    rt = runtime(tmp_path)
    rt.queue_jobs = True
    routed = rt.ask("Acme wants a proposal")
    assert routed.workflow == "lead_to_proposal" and routed.job.state is JobState.QUEUED


def test_queued_jobs_run_oldest_first_and_only_this_adapters(tmp_path):
    rt = runtime(tmp_path)
    rt.queue_jobs = True
    first, second = rt.trigger(lead()), rt.trigger(lead())
    other = Job(workflow="post_pack", adapter="statura")
    rt.store.save_job(other)
    assert [j.id for j in rt.queued_jobs()] == [first.id, second.id]
    assert [j.id for j in rt.run_queued()] == [first.id, second.id]
    assert rt.store.get_job(other.id).state is JobState.QUEUED


def test_the_kill_switch_leaves_jobs_queued(tmp_path):
    rt = runtime(tmp_path)
    rt.queue_jobs = True
    job = rt.trigger(lead())
    rt.kill_switch.engage()
    assert rt.run_queued() == [] and rt.store.get_job(job.id).state is JobState.QUEUED


def test_a_crashing_job_fails_and_the_queue_moves_on(tmp_path, monkeypatch):
    rt = runtime(tmp_path)
    rt.queue_jobs = True
    first, second = rt.trigger(lead()), rt.trigger(lead())
    real = rt.coordinator.run_job

    def crash_first(job, sop):
        if job.id == first.id:
            raise RuntimeError("kill switch engaged mid-run")
        return real(job, sop)

    monkeypatch.setattr(rt.coordinator, "run_job", crash_first)
    states = {j.id: j.state for j in rt.run_queued()}
    assert states == {first.id: JobState.FAILED, second.id: JobState.AWAITING_APPROVAL}
    assert "kill switch engaged mid-run" in rt.store.get_job(first.id).error
    assert "job_crashed" in [e["type"] for e in rt.trace.read(first.id)]


def test_a_queued_job_whose_workflow_is_gone_fails(tmp_path):
    rt = runtime(tmp_path)
    job = Job(workflow="retired_workflow", adapter="example")
    rt.store.save_job(job)
    (done,) = rt.run_queued()
    assert done.state is JobState.FAILED and "retired_workflow" in done.error


def test_the_worker_runs_due_schedules_then_the_queue(tmp_path):
    rt = runtime(tmp_path, adapter=adapter_with(tmp_path, WORKFLOW_DAILY))
    worker = Worker(rt)
    worker.start()
    worker.run_once(datetime(2026, 12, 1, 6, 0))      # sees the schedule; nothing due yet
    result = worker.run_once(datetime(2026, 12, 1, 8, 1))
    assert [n for n, _ in result["scheduled"]] == ["daily_lead"]
    assert "queued" in result["scheduled"][0][1]       # the schedule only queued it...
    assert [state for _, state in result["jobs"]] == ["awaiting_approval"]  # ...the worker ran it


def test_queued_jobs_count_as_in_progress_in_the_brief(tmp_path):
    rt = runtime(tmp_path)
    rt.queue_jobs = True
    rt.trigger(lead())
    assert "1 job in progress" in rt.ask("status").text


def test_the_api_queues_jobs_and_lists_schedules(tmp_path):
    from fastapi.testclient import TestClient

    from hive.api import create_app

    rt = runtime(tmp_path, adapter=adapter_with(tmp_path, WORKFLOW_DAILY))
    rt.queue_jobs = True
    client = TestClient(create_app(rt))
    body = client.post("/jobs", json={"type": "lead.new", "subject": "Acme"}).json()
    assert body["job"]["state"] == "queued" and body["pending_cards"] == []
    listing = client.get("/schedules").json()
    assert listing["queue_on"] and listing["queued"] == [body["job"]["id"]]
    assert listing["schedules"][0]["name"] == "daily_lead"
