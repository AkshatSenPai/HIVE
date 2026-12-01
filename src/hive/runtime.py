"""Composition root: wires adapter, store, bus, coordinator into a runtime."""

from __future__ import annotations

import threading

from hive.adapter import BusinessAdapter, load_adapter
from hive.agents.coordinator import Coordinator
from hive.agents.model import (
    AnthropicModelClient,
    ClaudeCodeModelClient,
    ModelClient,
    OllamaModelClient,
    StubModelClient,
)
from hive.config import HiveConfig
from hive.events.bus import Event, EventBus
from hive.jobs.models import Job
from hive.jobs.store import JobStore
from hive.memory.semantic import Vault
from hive.observability.trace import TraceWriter
from hive.policy.budgets import KillSwitch


class Runtime:
    def __init__(self, config: HiveConfig | None = None, model: ModelClient | None = None) -> None:
        self.config = config or HiveConfig.from_env()
        self.adapter: BusinessAdapter = load_adapter(self.config.adapter_dir)
        self.store = JobStore(self.config.db_path)
        self.trace = TraceWriter(self.config.trace_dir)
        self.vault = Vault(self.config.vault_dir)  # semantic memory (Obsidian-compatible)
        self.vault.ensure_layout()  # raw/ wiki/ outputs/ + map; never overwrites
        self.kill_switch = KillSwitch()
        self.model: ModelClient = model or self._make_model()
        from hive.actions.email import make_email_sender
        from hive.voice import make_voice_backend

        self.email_sender = make_email_sender(self.config)
        self.voice = make_voice_backend(self.config)
        self.coordinator = Coordinator(
            adapter=self.adapter,
            store=self.store,
            trace=self.trace,
            model=self.model,
            kill_switch=self.kill_switch,
            email_sender=self.email_sender,
            vault=self.vault,
        )
        self.bus = EventBus()
        for sop in self.adapter.workflows.values():
            self.bus.subscribe(sop.trigger, self._on_event)
        self._last_job: Job | None = None
        # Multiple producers (API threads, inbox watcher) share one runtime.
        # RLock so callers that already hold it (e.g. the API around a
        # multi-step mutation) can call trigger() without deadlocking.
        self.lock = threading.RLock()
        # The job queue. Off by default, so the CLI and tests run jobs inline.
        # `hive serve` turns it on with its background worker (hive.worker):
        # producers then save a queued job and return at once, and the worker
        # runs queued jobs one at a time.
        self.queue_jobs = False
        self.work_ready = threading.Event()

    def _make_model(self) -> ModelClient:
        backend = self.config.model_backend
        if backend == "anthropic":
            return AnthropicModelClient()
        if backend == "claude_code":
            return ClaudeCodeModelClient(
                claude_bin=self.config.claude_bin,
                timeout=self.config.claude_timeout_seconds,
            )
        if backend == "ollama":
            return OllamaModelClient(
                model=self.config.ollama_model, base_url=self.config.ollama_url
            )
        return StubModelClient()

    def _on_event(self, event: Event) -> None:
        if self.queue_jobs:
            sop = self.adapter.workflow_for_trigger(event.type)
            self._last_job = self.enqueue(sop.name, event) if sop else None
        else:
            self._last_job = self.coordinator.handle_event(event)

    def trigger(self, event: Event) -> Job | None:
        """Publish an event and return the job it opened (if any).
        Thread-safe: jobs from any source run one at a time."""
        with self.lock:
            self._last_job = None
            self.bus.publish(event)
            return self._last_job

    def _sop(self, name: str):
        sop = self.adapter.workflows.get(name)
        if sop is None:
            raise KeyError(f"adapter '{self.adapter.name}' has no workflow '{name}'")
        return sop

    def start_workflow(self, name: str, event: Event) -> Job:
        """Run the named workflow for an event (the request router's and the
        schedules' path). With the queue on, the job is queued instead."""
        sop = self._sop(name)
        if self.queue_jobs:
            return self.enqueue(name, event)
        with self.lock:
            return self.coordinator.open_job(sop, event)

    # -- the job queue ------------------------------------------------------------

    def enqueue(self, name: str, event: Event) -> Job:
        """Save a queued job for the worker and return it straight away."""
        sop = self._sop(name)
        with self.lock:
            job = self.coordinator.new_job(sop, event)
            self.trace.record(job.id, "queued", agent="queue", payload={"workflow": name})
        self.work_ready.set()
        return job

    def queued_jobs(self) -> list[Job]:
        """This adapter's queued jobs, oldest first. Jobs queued under another
        adapter (the data folder is shared) wait for that adapter."""
        from hive.jobs.models import JobState

        jobs = [j for j in self.store.list_jobs(JobState.QUEUED.value) if j.adapter == self.adapter.name]
        return sorted(jobs, key=lambda j: j.created_at)

    def run_queued(self, limit: int | None = None) -> list[Job]:
        """Run queued jobs one at a time, oldest first. Stops while the kill
        switch is on; the jobs stay queued for later."""
        from hive.jobs.models import JobState

        ran: list[Job] = []
        while limit is None or len(ran) < limit:
            if self.kill_switch.engaged:
                break
            with self.lock:
                pending = self.queued_jobs()
                if not pending:
                    break
                job = pending[0]
                sop = self.adapter.workflows.get(job.workflow)
                if sop is None:
                    job.state, job.error = JobState.FAILED, f"workflow '{job.workflow}' isn't in this adapter"
                    self.store.save_job(job)
                    ran.append(job)
                    continue
                try:
                    ran.append(self.coordinator.run_job(job, sop))
                except Exception as exc:  # a crash must not kill the worker or loop on this job
                    job.state = JobState.FAILED
                    job.error = f"stopped: {type(exc).__name__}: {exc}"[:500]
                    self.store.save_job(job)
                    self.trace.record(job.id, "job_crashed", agent="queue",
                                      payload={"error": job.error})
                    ran.append(job)
        return ran

    def ask(self, message: str, source: str = "owner:cli", workflow: str | None = None):
        """An owner request, routed: an answer, or a job (hive.router)."""
        from hive.router import Router

        with self.lock:
            return Router(self).ask(message, source=source, workflow=workflow)
