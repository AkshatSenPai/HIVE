"""Agent body (PRD §4, the Zenith chat_core pattern): role prompt +
least-privilege toolset + per-agent budget, wrapped in loop guards.

Every model call goes through the same chokepoint: kill switch check, step
charge, token charge, trace record. Specialists subclass and implement
`perform`, returning a typed Artifact — never free prose.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hive.actions.registry import ToolNotPermitted
from hive.artifacts import Artifact, Escalation, EscalationReason
from hive.agents.model import ModelClient, ModelRefusal, ModelResponse, ModelUnavailable
from hive.fencing import fence
from hive.observability.trace import TraceWriter
from hive.policy.budgets import Budget, KillSwitch


def request_section(context: dict) -> str:
    """The job's original request: the subject (owner-typed or sanitized),
    then any trigger body, always fenced. The Maker writes from it and the
    reviewer checks facts against it, not only against a summary of it."""
    parts = []
    if subject := str(context.get("subject", "")).strip():
        parts.append(subject)
    if raw := str(context.get("raw_context", "")).strip():
        parts.append(fence(raw, source=str(context.get("source", "trigger"))))
    return "\n\n".join(parts)


def rework_section(task: dict) -> str:
    """What a specialist sees on a rework: its previous attempt plus the
    reviewer's feedback. Without the previous attempt it rewrites from scratch
    and can drift, or leave notes to the reviewer inside the deliverable
    (Statura dry run, 2026-11-28). Internal and trusted, so not fenced."""
    feedback = task.get("feedback")
    if not feedback:
        return ""
    text = ""
    if previous := task.get("previous_attempt"):
        text += ("\n\nYour previous attempt. Revise this one: keep what the reviewer accepted, "
                 "change what they flagged, and output only the revised deliverable, with no "
                 f"notes to the reviewer:\n{previous}")
    return text + f"\n\nReviewer feedback on your previous attempt — address all of it:\n{feedback}"


@dataclass
class AgentContext:
    """Everything an agent is allowed to touch for one job."""

    job_id: str
    model: ModelClient
    budget: Budget
    kill_switch: KillSwitch
    trace: TraceWriter
    tools: list[str] = field(default_factory=list)  # least-privilege names
    profile: str = ""  # adapter profile.md — the business voice/context


class Agent:
    name: str = "agent"
    tier: str = "specialist"  # model routing tier
    role_prompt: str = "You are a specialist agent."

    def ask_model(
        self, ctx: AgentContext, prompt: str, tools: list[str] | None = None,
        tier: str | None = None, max_searches: int | None = None,
    ) -> ModelResponse:
        """The single chokepoint for model access — kill switch, budget,
        least-privilege tool check, trace. In that order. `tier` overrides the
        agent's own tier for this call (the coordinator's reviews, when the
        adapter's policies pick a review tier). `max_searches` limits web
        searches in this call (a step grant's limit; hard on the API)."""
        ctx.kill_switch.check()
        ctx.budget.charge_step()
        tier = tier or self.tier
        requested = tools or []
        denied = [t for t in requested if t not in ctx.tools]
        if denied:
            raise ToolNotPermitted(self.name, denied)  # PRD §11.3, hard stop
        system = f"{self.role_prompt}\n\nBusiness profile:\n{ctx.profile}"
        limit = max_searches if max_searches and "web_search" in requested else None
        extra = {"max_searches": limit} if limit else {}  # only then: older clients don't take it
        try:
            response = ctx.model.complete(tier, system, prompt, tools=requested, **extra)
        except ModelRefusal as refusal:
            # A declined call still consumed tokens — attribute them, then let
            # the coordinator escalate (no retry on another model, no guessing).
            self._account(ctx, refusal.response, requested, prompt, event="model_refusal",
                          extra={"category": refusal.category,
                                 "explanation": refusal.explanation}, tier=tier)
            raise
        except ModelUnavailable as exc:
            # Nothing came back (CLI missing, plan limit, timeout): no tokens to
            # charge, but the attempt is traced before the coordinator escalates.
            ctx.trace.record(ctx.job_id, "model_unavailable", agent=self.name,
                             payload={"tier": tier, "error": str(exc)[:300]})
            raise
        self._account(ctx, response, requested, prompt, event="model_call", tier=tier, extra=extra)
        return response

    def _account(self, ctx: AgentContext, response: ModelResponse, tools: list[str],
                 prompt: str, event: str, extra: dict | None = None,
                 tier: str | None = None) -> None:
        """Trace a model call, then charge its tokens/$ to the job budget.

        Trace first: the charge raises BudgetExceeded when this call crosses a
        cap, and the call that crossed it must still be on the record (it is
        usually the most expensive one)."""
        payload = {
            "tier": tier or self.tier, "model": response.model,
            "tools": tools, "prompt": prompt[:200], **(extra or {}),
        }
        if tools:
            payload["web_searches"] = response.web_searches
        ctx.trace.record(
            ctx.job_id, event, agent=self.name, payload=payload,
            tokens=response.total_tokens, usd=response.usd,
        )
        ctx.budget.charge_tokens(response.total_tokens, response.usd)

    def escalate(self, ctx: AgentContext, reason: EscalationReason, question: str, context: str = "") -> Escalation:
        escalation = Escalation(
            reason=reason, question=question, context=context,
            produced_by=self.name, job_id=ctx.job_id,
        )
        ctx.trace.record(ctx.job_id, "escalation", agent=self.name,
                         payload={"reason": reason.value, "question": question})
        return escalation

    def perform(self, ctx: AgentContext, task: dict) -> Artifact:
        raise NotImplementedError
