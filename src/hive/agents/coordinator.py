"""Coordinator (PRD §4, [HARD]) — the single manager.

Decomposes jobs against the SOP, staffs specialists, reviews outputs,
assembles deliverables, and decides human involvement. Planning quality is
the product; for P0 the plan is derived 1:1 from the SOP (a plan the owner
already ratified by writing the SOP), with one planner-tier model call to
sanity-check fit, which an adapter can switch off. Free-form planning comes
later, behind the eval harness.

Never does specialist work. Never sends anything (PRD §5).
"""

from __future__ import annotations

from datetime import datetime, timezone

from hive.adapter import BusinessAdapter
from hive.agents.base import Agent, AgentContext
from hive.agents.maker import MakerAgent
from hive.agents.model import ModelClient, ModelRefusal, ModelUnavailable
from hive.agents.research import ResearchAgent
from hive.agents.base import request_section
from hive.artifacts import Artifact, Deliverable, Escalation, EscalationReason, Plan, PlanStep
from hive.events.bus import Event
from hive.events.sources import sanitize_subject
from hive.governance.approvals import ApprovalCard, ApprovalStatus
from hive.governance.escalation import EscalationQueue
from hive.jobs.fsm import transition
from hive.jobs.models import Job, JobState
from hive.jobs.store import JobStore
from hive.memory.procedural import SOP
from hive.memory.semantic import Vault
from hive.memory.vault_context import build_vault_context, output_note
from hive.observability.trace import TraceWriter
from hive.policy.autonomy import AutonomyDial
from hive.policy.budgets import Budget, BudgetExceeded, KillSwitch
from hive.policy.gates import GateDecision, PolicyGate

_DIAL_STATE_KEY = "autonomy_dial"


class ReviewFailed(Exception):
    """A specialist's output failed coordinator review after all allowed
    reworks. Never accepted by exhaustion — the owner decides."""

    def __init__(self, step_id: str, feedback: str, rounds: int) -> None:
        self.step_id, self.feedback, self.rounds = step_id, feedback, rounds
        super().__init__(f"step '{step_id}' failed review after {rounds} rework(s)")


class ReviewEscalated(Exception):
    """The reviewer stopped the job for the owner: the output may be honest,
    but the steps after it would have nothing to work with. Nothing after the
    step runs. Live outreach, 2026-12-07: the reviewer passed a "0 of 10
    creators qualify" brief while asking to escalate, and drafting for nobody
    cost about $0.17."""

    def __init__(self, step_id: str, reason: str, feedback: str) -> None:
        self.step_id, self.reason, self.feedback = step_id, reason, feedback
        super().__init__(f"review stopped the job at step '{step_id}': {reason}")


class DecisionRefused(Exception):
    """An approval decision was refused before it could act — the card was
    already decided (idempotency) or activity is paused (kill switch). A
    consequential action must run at most once, and never while paused."""


_REVIEW_FEEDBACK_TRACE_CHARS = 2000  # enough for actionable feedback; keeps traces small

# How much of an output the reviewer sees. Live market-scan briefs run to about
# 12k characters; the old 4k cut made the reviewer judge a half-brief as
# "cut off" and send it back, and the needless rework blew the job cap
# (2026-11-17). 40k characters is about 10k tokens, a few cents on Opus.
_REVIEW_MAX_CHARS = 40_000


def _review_excerpt(content: str) -> str:
    """The output as the reviewer sees it. If it ever has to be shortened,
    say so plainly, so the cut is never mistaken for an unfinished output."""
    if len(content) <= _REVIEW_MAX_CHARS:
        return content
    return (content[:_REVIEW_MAX_CHARS]
            + f"\n\n[HIVE note: only the first {_REVIEW_MAX_CHARS:,} of {len(content):,} "
            "characters are shown. The output itself is longer; do not treat this cut "
            "as missing or unfinished content.]")


def _parse_verdict(text: str) -> tuple[str, str]:
    """Extract 'pass' | 'revise' | 'escalate' | 'unparsed' from a review reply."""
    for line in text.splitlines():
        stripped = line.strip().lower()
        if stripped.startswith("verdict:"):
            verdict = stripped.split(":", 1)[1].strip()
            if verdict.startswith("revise"):
                return "revise", text
            if verdict.startswith("pass"):
                return "pass", text
            if verdict.startswith("escalate"):
                return "escalate", text
    return "unparsed", text


_REASON_CHARS = 200


def _escalation_reason(feedback: str) -> str:
    """The reviewer's one line for the owner: whatever follows "VERDICT:
    escalate" on its own line, else the next line with text in it."""
    lines = feedback.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("verdict:"):
            rest = line.split(":", 1)[1].strip()[len("escalate"):]
            for candidate in [rest, *lines[i + 1:]]:
                reason = candidate.replace("**", "").strip().strip("#>-–—:. ").strip()
                if len(reason) > _REASON_CHARS:  # the full review is the escalation's context
                    reason = reason[:_REASON_CHARS].rsplit(" ", 1)[0] + "…"
                if reason:
                    return reason
            break
    return "no reason given"


def _artifact_content(artifact: Artifact) -> str:
    """The reviewable substance of an artifact, per type."""
    for field in ("body", "summary"):
        value = getattr(artifact, field, None)
        if value:
            return str(value)
    return artifact.model_dump_json()


class Coordinator(Agent):
    name = "coordinator"
    tier = "planner"
    role_prompt = (
        "You are the Coordinator. You plan against the SOP, delegate to specialist "
        "agents, review their outputs, and assemble the deliverable. You do not do "
        "specialist work and you never send anything externally. On ambiguity, "
        "missing information, or low confidence you stop and escalate to the owner."
    )

    def __init__(
        self,
        adapter: BusinessAdapter,
        store: JobStore,
        trace: TraceWriter,
        model: ModelClient,
        kill_switch: KillSwitch | None = None,
        gate: PolicyGate | None = None,
        escalations: EscalationQueue | None = None,
        email_sender=None,  # EmailSender protocol; None => sends fail loudly
        vault: Vault | None = None,  # semantic memory; None => no vault reads or filing
    ) -> None:
        self.email_sender = email_sender
        self.vault = vault
        self.adapter = adapter
        self.store = store
        self.trace = trace
        self.model = model
        self.kill_switch = kill_switch or KillSwitch()
        self.gate = gate or PolicyGate(
            gated_kinds=set(
                adapter.policies.get(
                    "gated_actions", ["send", "spend", "publish", "contract", "live_settings"]
                )
            )
        )
        self.escalations = escalations or EscalationQueue()
        self.roster: dict[str, Agent] = {a.name: a for a in (ResearchAgent(), MakerAgent())}
        self.artifacts: dict[str, Artifact] = {}  # P0 artifact store (in-memory)
        # The autonomy dial persists — earned trust must survive restarts.
        if saved := store.load_state(_DIAL_STATE_KEY):
            self.gate.dial = AutonomyDial.model_validate_json(saved)
        if threshold := adapter.policies.get("autonomy", {}).get("upgrade_threshold"):
            self.gate.dial.upgrade_threshold = threshold

    # -- job lifecycle --------------------------------------------------------

    def handle_event(self, event: Event) -> Job | None:
        sop = self.adapter.workflow_for_trigger(event.type)
        if sop is None:
            return None  # not our workflow; other listeners may care
        return self.open_job(sop, event)

    def open_job(self, sop: SOP, event: Event) -> Job:
        """Run one named workflow for an event. The request router calls this
        directly, so it reaches the workflow it picked even when two workflows
        share a trigger."""
        return self.run_job(self.new_job(sop, event), sop)

    def new_job(self, sop: SOP, event: Event) -> Job:
        """A queued job for this workflow, saved and traced but not run."""
        job = Job(
            workflow=sop.name,
            adapter=self.adapter.name,
            trigger_event_id=event.id,
            context=dict(event.metadata),
        )
        self.store.save_job(job)
        self.trace.record(job.id, "job_opened", agent=self.name,
                          payload={"event": event.type, "workflow": sop.name})
        return job

    def run_job(self, job: Job, sop: SOP) -> Job:
        # Global daily brake (PRD §10): if the day's spend already hit the cap,
        # refuse to start — escalate to the owner instead of quietly queuing.
        daily_cap = self.adapter.policies.get("budgets", {}).get("global_daily", {}).get("max_usd")
        daily_left: float | None = None
        if daily_cap is not None:
            spent_today = self.store.spend_on(datetime.now(timezone.utc).date())
            daily_left = daily_cap - spent_today
            if spent_today >= daily_cap:
                transition(job, JobState.ESCALATED)
                job.error = f"global daily budget exhausted: ${spent_today:.4f} >= ${daily_cap}"
                self.store.save_job(job)
                self.escalations.raise_escalation(Escalation(
                    reason=EscalationReason.BUDGET_EDGE,
                    question=f"Daily cap ${daily_cap} is spent (${spent_today:.4f}). "
                             f"Raise the cap in policies.yaml, or let job {job.id} wait for tomorrow?",
                    produced_by=self.name, job_id=job.id,
                ))
                self.trace.record(job.id, "escalation", agent=self.name,
                                  payload={"reason": "global_daily_budget", "cap": daily_cap})
                return job

        budget = self._job_budget(sop)
        # What's left of the day is a hard ceiling too. Without it a job that
        # starts at $0.99 of a $1 day could still spend its whole per-job cap.
        day_limited = daily_left is not None and daily_left < budget.max_usd
        if day_limited:
            self.trace.record(job.id, "budget_limited", agent=self.name,
                              payload={"per_job_usd": budget.max_usd,
                                       "daily_cap_usd": daily_cap,
                                       "daily_left_usd": round(daily_left, 4)})
            budget.max_usd = daily_left
        ctx = AgentContext(
            job_id=job.id, model=self.model, budget=budget,
            kill_switch=self.kill_switch, trace=self.trace,
            profile=self.adapter.profile,
        )
        try:
            transition(job, JobState.PLANNING)
            plan = self._plan(ctx, job, sop)

            transition(job, JobState.EXECUTING)
            outputs = self._execute(ctx, job, sop, plan)

            transition(job, JobState.REVIEWING)
            deliverable = self._assemble(ctx, job, outputs)

            self._gate_or_finish(job, sop, deliverable, budget)
        except BudgetExceeded as exc:
            transition(job, JobState.ESCALATED)
            job.error = str(exc)
            if day_limited and exc.what == "usd":
                question = (f"Job {job.id} used what was left of today's ${daily_cap} cap "
                            f"(${daily_left:.4f}; this job spent ${exc.spent}). "
                            "Raise the daily cap in policies.yaml, or rerun it tomorrow?")
            else:
                question = f"Job {job.id} hit its budget cap: {exc}. Raise cap, or cancel?"
            self.escalations.raise_escalation(
                self.escalate(ctx, reason=EscalationReason.BUDGET_EDGE, question=question)
            )
        except ReviewFailed as exc:
            transition(job, JobState.ESCALATED)
            job.error = str(exc)
            self.escalations.raise_escalation(
                self.escalate(
                    ctx, reason=EscalationReason.LOW_CONFIDENCE,
                    question=(f"Job {job.id}: step '{exc.step_id}' failed review after "
                              f"{exc.rounds} rework(s). Accept the latest attempt manually, "
                              f"adjust the SOP, or cancel?"),
                    context=exc.feedback[:1000],
                )
            )
        except ReviewEscalated as exc:
            transition(job, JobState.ESCALATED)
            job.error = str(exc)
            self.escalations.raise_escalation(
                self.escalate(
                    ctx, reason=EscalationReason.MISSING_INFO,
                    question=(f"Job {job.id}: the reviewer stopped it after step "
                              f"'{exc.step_id}': {exc.reason}. Read that step's output, "
                              f"then rerun with more to go on, or cancel?"),
                    context=exc.feedback[:1000],
                )
            )
        except ModelRefusal as exc:
            # The model declined (content empty or partial — never used). HIVE
            # doesn't silently retry on another model: the owner decides.
            transition(job, JobState.ESCALATED)
            job.error = str(exc)
            self.escalations.raise_escalation(
                self.escalate(
                    ctx, reason=EscalationReason.MODEL_REFUSAL,
                    question=(f"Job {job.id}: {exc.model} declined the request "
                              f"(category: {exc.category or 'unspecified'}). Rephrase the "
                              f"request, route this tier to another model, or cancel?"),
                    context=exc.explanation or "",
                )
            )
        except ModelUnavailable as exc:
            # The backend couldn't run the call (plan limit, signed out, CLI
            # missing, timeout). Stop and ask; never fall back silently.
            transition(job, JobState.ESCALATED)
            job.error = str(exc)
            self.escalations.raise_escalation(
                self.escalate(
                    ctx, reason=EscalationReason.MODEL_UNAVAILABLE,
                    question=(f"Job {job.id}: the model backend couldn't run the call "
                              f"({exc}). Retry later (for example after a plan limit "
                              f"resets), switch HIVE_MODEL_BACKEND, or cancel?"),
                )
            )
        finally:
            job.spend_tokens = budget.tokens
            job.spend_usd = round(budget.usd, 6)
            self.store.save_job(job)
        return job

    def _job_budget(self, sop: SOP) -> Budget:
        """Per-job caps: policies.yaml `per_job` is the ceiling; the SOP's own
        `budget:` block may only tighten it, never raise it."""
        # Built-in Budget defaults fill any cap the policy leaves out, so an SOP
        # can never lift a job above them either.
        policy = Budget(**self.adapter.policies.get("budgets", {}).get("per_job", {}))
        keys = ("max_steps", "max_tokens", "max_usd")
        caps = {key: getattr(policy, key) for key in keys}
        for key in keys:
            sop_cap = sop.budget.get(key)
            if sop_cap is not None:
                caps[key] = min(caps[key], sop_cap)
        return Budget(**caps)

    # -- phases ----------------------------------------------------------------

    def _plan(self, ctx: AgentContext, job: Job, sop: SOP) -> Plan:
        steps = [
            PlanStep(
                id=s.id, agent=s.agent, action=s.action,
                inputs={"names": s.inputs}, checkpoint=s.checkpoint, done_when=s.done_when,
            )
            for s in sop.steps
        ]
        # The fit check's answer is kept on the plan, but nothing acts on it
        # yet, so an adapter can switch the call off (policies.yaml
        # `planning.fit_check`). Statura does: about $0.03-0.04 a post pack.
        if (self.adapter.policies.get("planning") or {}).get("fit_check", True):
            notes = self.ask_model(
                ctx,
                f"Job context: {job.context}\nSOP '{sop.name}' v{sop.version} steps: "
                f"{[s.id for s in sop.steps]}. Does this SOP fit the trigger? Note any mismatch.",
            ).text
        else:
            notes = "No fit check: planning.fit_check is off in policies.yaml."
        plan = Plan(
            goal=sop.description or sop.name, workflow=sop.name,
            steps=steps, notes=notes, produced_by=self.name, job_id=job.id,
        )
        self._keep(job, plan)
        return plan

    def _execute(self, ctx: AgentContext, job: Job, sop: SOP, plan: Plan) -> dict[str, Artifact]:
        review_cfg = self.adapter.policies.get("review", {})
        review_enabled: bool = review_cfg.get("enabled", True)
        max_reworks: int = review_cfg.get("max_reworks", 1)

        outputs: dict[str, Artifact] = {}
        for sop_step in sop.steps:
            if sop_step.agent == self.name:
                continue  # coordinator's own steps are plan/review/assemble
            agent = self.roster.get(sop_step.agent)
            if agent is None:
                raise ValueError(f"SOP step '{sop_step.id}' names unknown agent '{sop_step.agent}'")
            # Least privilege per step: the acting agent gets exactly the tools
            # the adapter grants this step (tools.yaml `steps:`), else the ones
            # it grants the agent. Nothing carries over between steps.
            grants = self.adapter.step_tools(sop.name, sop_step)
            ctx.tools = grants
            task: dict = {
                "subject": job.context.get("subject", job.workflow),
                "raw_context": job.context.get("raw_context", ""),
                "source": job.context.get("source", "trigger"),
                "kind": sop_step.output or sop_step.action,
                "step": sop_step.id,
                "instructions": sop.body,
            }
            if limit := self.adapter.step_max_searches(sop.name, sop_step):
                task["max_searches"] = limit
            for name in sop_step.inputs:
                if name in outputs:
                    task[name] = outputs[name]
            if vault_text := self._vault_context(job, sop_step, grants):
                task["vault_context"] = vault_text
            artifact = agent.perform(ctx, task)
            self._keep(job, artifact)

            # Review-before-consumption: the coordinator judges each specialist
            # output against the step's done_when BEFORE downstream steps use it.
            if review_enabled:
                rounds = 0
                while True:
                    verdict, feedback = self._review(ctx, job, sop_step, artifact)
                    if verdict == "escalate":  # nothing after this step runs
                        raise ReviewEscalated(sop_step.id, _escalation_reason(feedback), feedback)
                    if verdict != "revise":
                        break
                    if rounds >= max_reworks:
                        raise ReviewFailed(sop_step.id, feedback, rounds)
                    rounds += 1
                    task["feedback"] = feedback
                    task["previous_attempt"] = _artifact_content(artifact)  # revise, don't restart
                    ctx.tools = grants  # restore after the review call
                    artifact = agent.perform(ctx, task)
                    self._keep(job, artifact)  # every attempt stays on the record
                    self.trace.record(job.id, "rework", agent=sop_step.agent,
                                      payload={"step": sop_step.id, "round": rounds,
                                               "artifact": artifact.id})

            outputs[sop_step.output or sop_step.id] = artifact
            self.trace.record(job.id, "step_done", agent=sop_step.agent,
                              payload={"step": sop_step.id, "artifact": artifact.id})
        ctx.tools = []  # don't leak the last specialist's grants forward
        return outputs

    def _vault_context(self, job: Job, sop_step, grants: list[str]) -> str:
        """The vault notes this step lists, for an agent granted vault_read.
        HIVE does the reading (every backend, never outside the vault root);
        what was included or skipped is traced."""
        if self.vault is None or not sop_step.reads or "vault_read" not in grants:
            return ""
        context = build_vault_context(self.vault, sop_step.reads)
        self.trace.record(job.id, "vault_read", agent=self.name,
                          payload={"step": sop_step.id, "included": context.included,
                                   "skipped": context.skipped})
        return context.text

    def _review(self, ctx: AgentContext, job: Job, sop_step, artifact: Artifact) -> tuple[str, str]:
        """One review round. Returns (verdict, feedback). Unparseable replies
        fail OPEN (counted as pass) but are traced — review is a safety net,
        not a wall that stalls jobs on a formatting hiccup.

        The reviewer sees the job's original request, so it can check facts
        against it. Without it (first Statura dry run, 2026-11-28) the reviewer
        couldn't verify the pack's numbers and sent it back for a source table."""
        saved_tools = ctx.tools
        ctx.tools = []  # the coordinator reviews with no tools
        try:
            from hive.agents.model import REVIEW_PROMPT_PREFIX

            request = request_section(job.context)
            prompt = (
                f"{REVIEW_PROMPT_PREFIX}\n"
                f"Step: {sop_step.id} (action: {sop_step.action}, agent: {sop_step.agent})\n"
                f"Done when: {sop_step.done_when or 'no explicit criterion — judge fitness for purpose'}\n\n"
                + (f"The job's original request (check facts against this):\n{request}\n\n" if request else "")
                + f"Output to review:\n{_review_excerpt(_artifact_content(artifact))}\n\n"
                'Reply starting with exactly "VERDICT: pass", "VERDICT: revise" or '
                '"VERDICT: escalate". '
                "If revise, follow with concrete, actionable feedback the specialist "
                "can apply — name what is missing or wrong, not just that it is. "
                "Use escalate only when the steps after this one would have nothing to "
                "work with and another attempt wouldn't change that: for example, the "
                "output honestly reports that nothing meeting the criterion was found. "
                "An output that is thin but honest and still usable is a pass. "
                "Escalate ends the job here and asks the owner; if you escalate, follow "
                "with one line saying what the owner needs to decide, then why."
            )
            # Which model reviews is the adapter's call (policies.yaml
            # `review.tier`, checked when the adapter loads); default: planner.
            tier = self.adapter.policies.get("review", {}).get("tier") or self.tier
            response = self.ask_model(ctx, prompt, tier=tier)
        finally:
            ctx.tools = saved_tools
        verdict, feedback = _parse_verdict(response.text)
        # The reviewer's reasoning goes on the record: a revise round costs a
        # whole specialist call, so the owner must be able to see why.
        self.trace.record(ctx.job_id, "review", agent=self.name,
                          payload={"step": sop_step.id, "verdict": verdict,
                                   "artifact": artifact.id,
                                   "feedback": feedback[:_REVIEW_FEEDBACK_TRACE_CHARS]})
        if verdict == "unparsed":
            return "pass", response.text  # fail-open, already traced as unparsed
        return verdict, feedback

    def _assemble(self, ctx: AgentContext, job: Job, outputs: dict[str, Artifact]) -> Deliverable:
        deliverable = Deliverable(
            title=f"{job.workflow} — {job.context.get('subject', job.id)}",
            parts=[a.id for a in outputs.values()],
            summary=f"Assembled from: {', '.join(outputs.keys())}",
            produced_by=self.name, job_id=job.id,
        )
        self._keep(job, deliverable)
        return deliverable

    def _gate_or_finish(self, job: Job, sop: SOP, deliverable: Deliverable, budget: Budget) -> None:
        """One approval at the end (PRD §7): gate on the SOP's gated step."""
        gated_step = next(
            (s for s in sop.steps if s.checkpoint or self.gate.evaluate(s.action_kind, sop.step_key(s.id)) != GateDecision.ALLOW),
            None,
        )
        if gated_step is None:
            # Earned autonomy path (L2+): no card, but a send step still
            # EXECUTES — auto-with-audit, exactly what the dial promises.
            send_step = next((s for s in sop.steps if s.action_kind == "send"), None)
            if send_step is not None:
                try:
                    detail = self._execute_send(job, subject=deliverable.title)
                    self.trace.record(job.id, "send_executed", agent=self.name,
                                      payload={"detail": detail, "auto": True,
                                               "step_key": sop.step_key(send_step.id)})
                except Exception as exc:
                    transition(job, JobState.FAILED)
                    job.error = f"auto-send failed: {exc}"
                    self.trace.record(job.id, "send_failed", agent=self.name,
                                      payload={"error": str(exc), "auto": True})
                    return
            transition(job, JobState.DONE)
            self.trace.record(job.id, "job_done", agent=self.name)
            return
        preview_parts = []
        for artifact_id in deliverable.parts:
            artifact = self.artifacts.get(artifact_id)
            if artifact is not None and hasattr(artifact, "body"):
                preview_parts.append(artifact.body)  # type: ignore[attr-defined]
        preview = "\n---\n".join(preview_parts) or deliverable.summary
        effects = [gated_step.done_when or f"{gated_step.action_kind} executes"]
        if gated_step.action_kind == "send":
            recipient = job.context.get("reply_to") or "NO RECIPIENT — job context lacks reply_to; send will fail"
            effects.append(f"on approve: email goes to {recipient}")
        elif reply_to := sanitize_subject(str(job.context.get("reply_to") or ""), fallback=""):
            # The owner sends it (a support reply from an email bridge), so the
            # card says who to, where the owner reads it: the top of the preview.
            channel = sanitize_subject(str(job.context.get("channel") or ""), fallback="")
            where = reply_to + (f" ({channel})" if channel else "")
            effects.append(f"you send it yourself, to {where}")
            preview = f"Reply to: {where}\n\n{preview}"
        card = ApprovalCard(
            job_id=job.id,
            step_key=sop.step_key(gated_step.id),
            action_kind=gated_step.action_kind,
            title=deliverable.title,
            artifact_id=deliverable.id,
            artifact_preview=preview,
            reasoning=f"SOP '{sop.name}' step '{gated_step.id}' ({gated_step.action_kind}) requires owner approval.",
            cost_so_far_usd=round(budget.usd, 6),
            downstream_effects=effects,
        )
        self.store.save_card(card)
        transition(job, JobState.AWAITING_APPROVAL)
        self.trace.record(job.id, "approval_requested", agent=self.name, payload={"card": card.id})

    # -- owner decisions ---------------------------------------------------------

    def resolve_approval(self, card_id: str, status: ApprovalStatus, note: str = "") -> Job:
        card = self.store.get_card(card_id)
        if card is None:
            raise KeyError(f"no such approval card: {card_id}")
        job = self.store.get_job(card.job_id)
        if job is None:
            raise KeyError(f"card {card_id} references missing job {card.job_id}")
        # The kill switch holds ALL decisions while engaged (the dashboard
        # promises this) — the emergency stop must block the consequential
        # send/spend it exists to stop, not just model calls.
        if self.kill_switch.engaged:
            raise DecisionRefused("decisions are paused — the kill switch is engaged")
        # Idempotency: a card is decided once. A retry / double-click / stale
        # voice re-approve must NOT re-run a consequential action (duplicate send).
        if card.status is not ApprovalStatus.PENDING:
            raise DecisionRefused(f"card {card_id} was already {card.status.value}")
        card.decide(status, note)
        self.store.save_card(card)
        job.owner_touches += 1
        if status in (ApprovalStatus.APPROVED, ApprovalStatus.EDITED):
            # APPROVE on a send card = HIVE sends. EDIT = the owner takes
            # delivery manual: job completes, nothing is sent by HIVE.
            if status is ApprovalStatus.APPROVED and card.action_kind == "send":
                try:
                    detail = self._execute_send(job, subject=card.title)
                    self.trace.record(job.id, "send_executed", agent=self.name,
                                      payload={"detail": detail, "card": card.id})
                except Exception as exc:
                    transition(job, JobState.FAILED)
                    job.error = f"approved send failed: {exc}"
                    self.trace.record(job.id, "send_failed", agent=self.name,
                                      payload={"error": str(exc), "card": card.id})
                    self.store.save_state(_DIAL_STATE_KEY, self.gate.dial.model_dump_json())
                    self.store.save_job(job)
                    return job
            transition(job, JobState.DONE)
            self._file_output(job, card, status)
            if status is ApprovalStatus.APPROVED:
                if self.gate.dial.record_approval(card.step_key):
                    self.trace.record(job.id, "autonomy_upgrade_proposed", agent=self.name,
                                      payload={"step_key": card.step_key})
            else:
                self.gate.dial.record_rejection(card.step_key)  # edits reset the streak
        else:
            transition(job, JobState.CANCELLED)
            self.gate.dial.record_rejection(card.step_key)
        self.store.save_state(_DIAL_STATE_KEY, self.gate.dial.model_dump_json())
        self.store.save_job(job)
        self.trace.record(job.id, "approval_decided", agent=self.name,
                          payload={"card": card.id, "status": status.value})
        return job

    def _file_output(self, job: Job, card: ApprovalCard, status: ApprovalStatus) -> None:
        """File the approved job's latest Draft into the vault's outputs/.
        Best effort: a filing problem is traced, never undoes the decision."""
        if self.vault is None:
            return
        drafts = [a for a in self.store.list_artifacts(job.id) if a["artifact_type"] == "Draft"]
        if not drafts:
            self.trace.record(job.id, "output_not_filed", agent=self.name,
                              payload={"reason": "job produced no Draft"})
            return
        decided_at = (card.decided_at or datetime.now(timezone.utc)).astimezone()
        path, content = output_note(job, drafts[-1]["body"], status.value, decided_at)
        try:
            self.vault.write_new(path, content)
        except FileExistsError:
            self.trace.record(job.id, "output_not_filed", agent=self.name,
                              payload={"reason": f"{path} already exists; not overwritten"})
        except OSError as exc:
            self.trace.record(job.id, "output_not_filed", agent=self.name,
                              payload={"reason": f"{type(exc).__name__}: {exc}"})
        else:
            self.trace.record(job.id, "output_filed", agent=self.name, payload={"path": path})

    def _execute_send(self, job: Job, subject: str) -> str:
        """The actual consequential action. Composes the email from persisted
        artifacts (latest Draft body) — never from a model call. Raises on any
        problem; callers translate that into FAILED + a visible error."""
        if self.email_sender is None:
            raise RuntimeError("no email sender configured (see HIVE_EMAIL_BACKEND)")
        self.kill_switch.check()  # never send while paused (also covers the auto-L2 path)
        recipient = str(job.context.get("reply_to", "")).strip()
        if "@" not in recipient:
            raise ValueError("no recipient: job context has no 'reply_to' address")
        drafts = [a for a in self.store.list_artifacts(job.id) if a["artifact_type"] == "Draft"]
        if not drafts:
            raise ValueError("nothing to send: job produced no Draft artifact")
        return self.email_sender.send(
            to=recipient, subject=subject, body=drafts[-1]["body"], job_id=job.id
        )

    def ratify_autonomy(self, step_key: str):
        """Owner ratifies a proposed autonomy upgrade (from the digest)."""
        level = self.gate.dial.ratify_upgrade(step_key)
        self.store.save_state(_DIAL_STATE_KEY, self.gate.dial.model_dump_json())
        return level

    # -- helpers -------------------------------------------------------------------

    def _keep(self, job: Job, artifact: Artifact) -> None:
        self.artifacts[artifact.id] = artifact
        job.artifact_ids.append(artifact.id)
        self.store.save_artifact(job.id, artifact)  # persist so the API can serve it
