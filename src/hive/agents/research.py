"""Research agent (PRD §5 v1 roster): enrichment and context briefs.

Never sends anything. Works from the trigger context and the SOP, plus
server-side web search when the adapter grants it (through the
least-privilege toolset, never imported here).
"""

from __future__ import annotations

from hive.agents.base import Agent, AgentContext, rework_section
from hive.artifacts import Brief
from hive.fencing import fence


class ResearchAgent(Agent):
    name = "research"
    tier = "specialist"
    role_prompt = (
        "You are the Research agent for this business. You produce short, factual "
        "briefs: who the prospect/subject is, what they need, relevant market or "
        "competitor context. Cite what you used. If information is missing or "
        "ambiguous, say so explicitly instead of guessing."
    )

    def perform(self, ctx: AgentContext, task: dict) -> Brief:
        subject = task.get("subject", "unknown subject")
        raw_context = task.get("raw_context", "")
        # Use web search when this adapter grants it; degrade gracefully when not.
        tools = [t for t in ("web_search",) if t in ctx.tools]
        prompt = f"Prepare a research brief on: {subject}"
        limit = task.get("max_searches") if tools else None
        if tools:
            prompt += (
                "\nSearch the web for current evidence; cite what you find. "
                "Mark anything you could not verify as unverified."
            )
        if limit:
            prompt += (f"\nUse at most {limit} web searches in all, then write the brief from what "
                       "you found. Prefer searches that turn up several candidates at once.")
        if instructions := task.get("instructions"):
            # The SOP is the job description (adapter file, trusted — not
            # fenced). Without it research doesn't know what the brief must hold.
            step = task.get("step")
            which = f" Do the '{step}' step." if step else ""
            prompt += f"\n\nSOP instructions.{which}\n{instructions}"
        if vault_context := task.get("vault_context"):
            # Built by the coordinator: the map plus the step's notes, each fenced.
            prompt += f"\n\nFrom the vault:\n{vault_context}"
        if raw_context:
            # Trigger payloads come from the outside world — always fenced.
            prompt += "\n\n" + fence(raw_context, source=task.get("source", "trigger"))
        prompt += rework_section(task)  # previous attempt + reviewer feedback, on a rework
        response = self.ask_model(ctx, prompt, tools=tools, max_searches=limit)
        # Only claim the web as a source when a search actually ran: a backend
        # without server-side search (stub, Ollama) works from model memory.
        searched = bool(tools) and response.web_searches > 0
        sources = [task.get("source", "trigger")] + (["web_search"] if searched else [])
        return Brief(
            subject=subject,
            summary=response.text,
            findings=[response.text],
            sources=sources,
            confidence=0.7,
            produced_by=self.name,
            job_id=ctx.job_id,
        )
