"""Maker agent (PRD §5 v1 roster): produces the business's core artifact.

What "the artifact" is (proposal, listing, activation email...) comes from
the adapter's SOP, not from this class. Never sends anything.
"""

from __future__ import annotations

from hive.agents.base import Agent, AgentContext, request_section, rework_section
from hive.artifacts import Brief, Draft


class MakerAgent(Agent):
    name = "maker"
    tier = "specialist"
    role_prompt = (
        "You are the Maker agent for this business. You turn a research brief into "
        "the business's core deliverable, in the business's voice, following the "
        "SOP instructions you are given. Output the deliverable only."
    )

    def perform(self, ctx: AgentContext, task: dict) -> Draft:
        brief: Brief | None = task.get("brief")
        kind = task.get("kind", "draft")
        instructions = task.get("instructions", "")
        prompt = f"Produce a {kind}.\n\nSOP instructions:\n{instructions}"
        if request := request_section(task):
            # The original request, not just the brief's summary of it, so
            # facts (a lead's details, a session's numbers) come from the source.
            prompt += f"\n\nThe job's original request:\n{request}"
        if brief is not None:
            prompt += f"\n\nResearch brief:\n{brief.summary}"
        if vault_context := task.get("vault_context"):
            # Built by the coordinator: the map plus the step's notes, each fenced.
            prompt += f"\n\nFrom the vault:\n{vault_context}"
        prompt += rework_section(task)  # previous attempt + reviewer feedback, on a rework
        response = self.ask_model(ctx, prompt)
        return Draft(
            kind=kind,
            title=f"{kind}: {task.get('subject', 'untitled')}",
            body=response.text,
            inputs_used=[brief.id] if brief else [],
            produced_by=self.name,
            job_id=ctx.job_id,
        )
