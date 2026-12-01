"""The background worker `hive serve` runs (build plan, Phase 2).

One thread does one thing at a time: it runs due schedules, then the queued
jobs, oldest first, then waits until new work is queued or the next check
(every 15 seconds). With it running, the dashboard, `POST /ask`, the webhook,
the inbox and the schedules only queue a job and return at once, so a slow
job no longer holds up whatever started it. The CLI keeps running jobs inline.
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import TYPE_CHECKING

from hive.schedules import Scheduler

if TYPE_CHECKING:
    from hive.runtime import Runtime


class Worker:
    def __init__(self, runtime: Runtime, scheduler: Scheduler | None = None,
                 poll_seconds: float = 15.0) -> None:
        self.rt = runtime
        self.scheduler = scheduler or Scheduler(runtime)
        self.poll_seconds = poll_seconds
        self.last_error = ""

    def start(self) -> None:
        """Switch the runtime to queueing. Call before producers start."""
        self.rt.queue_jobs = True

    def run_once(self, now: datetime | None = None) -> dict:
        fired = self.scheduler.run_due(now)
        ran = self.rt.run_queued()
        return {"scheduled": fired, "jobs": [(job.id, job.state.value) for job in ran]}

    def watch(self, stop: threading.Event | None = None) -> None:
        self.start()
        stop = stop or threading.Event()
        while not stop.is_set():
            self.rt.work_ready.clear()
            try:
                self.run_once()
                self.last_error = ""
            except Exception as exc:  # keep the worker alive; the next pass retries
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                print(f"worker: {self.last_error}")
            self.rt.work_ready.wait(self.poll_seconds)
