"""Request router (build plan, Phase 2): every owner request takes the
cheapest path that can handle it.

1. Rules, no model, $0. Questions about HIVE get the brief, questions about
   the YouTube channel get the channel report, questions about the app's
   subscriptions and revenue get the RevenueCat report, and a plain statement
   goes straight to the adapter's workflow when it has only one.
2. One Haiku call (extractor tier). It answers a simple question from the
   business profile, or picks the workflow, or asks the owner one short
   question.
3. A full job. The chosen workflow runs as before and stops at its own
   checkpoint.

The router never sends or publishes anything. It replies in text or starts a
job, and every job keeps its gates. Its Haiku call runs as a small "router"
job, so the call is traced, capped and counted in the day's spend like any
other.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from hive.agents.base import Agent, AgentContext
from hive.agents.model import ROUTER_PROMPT_PREFIX, ModelRefusal, ModelUnavailable
from hive.events.bus import Event
from hive.governance.digest import build_brief
from hive.jobs.models import Job, JobState
from hive.policy.budgets import Budget, BudgetExceeded

if TYPE_CHECKING:
    from hive.runtime import Runtime

ROUTES = ("answer", "status", "channel", "revenue", "workflow", "unclear")
ROUTER_JOB = "router"  # the workflow name its Haiku calls are filed under
MAX_USD = 0.02         # per routed request; a Haiku call is about $0.001
MAX_MESSAGE_CHARS = 4000
MAX_ANSWER_CHARS = 1500
NAME_IT = "hive ask -w NAME, or /NAME on Telegram"  # how the owner skips routing

# A question: ends with "?", or opens like one. Openers that also start
# statements ("did", "is", "can") are left out on purpose: gym notes can
# start "Did 5x5 squats..." and must not be read as a question.
_QUESTION = re.compile(
    r"\?\s*$|^\s*(how|how's|hows|what|what's|whats|where|which|why|who|"
    r"tell me|show me|give me|update me|any update)\b", re.IGNORECASE)
_CHANNEL = re.compile(r"\b(youtube|channel|subscribers?|subs)\b", re.IGNORECASE)
_STATUS = re.compile(r"\b(status|approvals?|pending|escalat\w*|jobs?)\b", re.IGNORECASE)
# The app's money and subscriptions (RevenueCat). Narrow on purpose: "how much
# is the subscription?" is a price question for the profile, and plain
# "subscribers"/"subs" stays with the YouTube channel.
_REVENUE = re.compile(
    r"\b(revenue|mrr|arr|sales|revenuecat|earnings|paying (users|subscribers|customers)|"
    r"(app|statura) (subscribers|users)|active (subscriptions|trials)|founding places)\b"
    r"|\bhow many (subscriptions|trials|customers|paying)\b", re.IGNORECASE)
_YOUTUBE = re.compile(r"\b(youtube|channel)\b", re.IGNORECASE)
_COMMANDS = {"status": "status", "brief": "status", "channel": "channel", "youtube": "channel",
             "revenue": "revenue", "mrr": "revenue"}


@dataclass
class Routed:
    """What happened to one request."""

    route: str               # answer | status | channel | revenue | workflow | unclear
    tier: str                # rules | haiku | owner (the owner named the workflow)
    text: str = ""           # the answer, or the question back to the owner
    workflow: str | None = None
    job: Job | None = None   # the workflow's job, when one ran
    router_job: str = ""     # the job that holds the Haiku call, if any
    usd: float = 0.0         # what routing itself cost

    def how(self) -> str:
        """How it was routed and what routing cost, for the owner."""
        if self.tier == "rules":
            return "answered by rules, $0"
        if self.tier == "owner":
            return "workflow named by you"
        return f"routed by Haiku, ${self.usd:.4f}"


class RouterAgent(Agent):
    name = "router"
    tier = "extractor"
    role_prompt = (
        "You are HIVE's request router. You decide how one message from the owner "
        "is handled. You answer only simple questions the business profile already "
        "answers; anything that needs real work goes to a workflow."
    )


def rule_route(message: str, workflows: list[str]) -> tuple[str, str | None] | None:
    """The free tier: (route, workflow) when the rules can tell, else None."""
    text = message.strip()
    if command := _COMMANDS.get(text.lower().rstrip("?.! ")):
        return command, None
    if _QUESTION.search(text):
        if _REVENUE.search(text) and not _YOUTUBE.search(text):
            return "revenue", None
        if _CHANNEL.search(text):
            return "channel", None
        if _STATUS.search(text):
            return "status", None
        return None  # some other question: Haiku decides
    if len(workflows) == 1:
        return "workflow", workflows[0]
    return None


def router_prompt(message: str, workflows: dict) -> str:
    lines = [
        ROUTER_PROMPT_PREFIX,
        "Pick the cheapest way to handle the owner's message:",
        '- "answer": a simple question the business profile answers. Answer in at most '
        "4 short sentences, using only facts from the profile. If the question assumes "
        "something the profile contradicts, start with \"No\" and give the right fact.",
        '- "status": a question about HIVE itself: its jobs, approvals, escalations, model spend.',
        '- "channel": a question about the YouTube channel or its audience: views, subscribers '
        '("subs"), uploads, growth.',
        '- "revenue": a question about the app\'s own numbers: paying subscriptions, trials, '
        "customers, MRR, revenue, founding places taken.",
        '- "workflow": work that one of these workflows does. Give its exact name.',
    ]
    # Workflows meant for owner requests come first: the usual pick.
    for sop in sorted(workflows.values(), key=lambda s: s.trigger != "owner.request"):
        lines.append(f"- workflow {sop.name}: {sop.description or sop.name}")
    lines += [
        '- "unclear": nothing above fits, or you can\'t tell. Ask the owner one short question.',
        'Anything that needs real work (writing, research, notes to turn into content) is a '
        'workflow, never "answer". If the profile doesn\'t say, don\'t guess: use "unclear".',
        "A message that forwards or quotes someone else's question or complaint (a user, a "
        'customer) for the owner to reply to goes to a workflow that drafts replies, if one '
        'is listed, never "answer": an answer is for the owner, not a reply to send.',
        'Reply with one JSON object and nothing else: {"route": "...", "workflow": "...", '
        '"answer": "...", "question": "..."}',
        "",
        "The owner's message:",
        "<<<",
        message[:MAX_MESSAGE_CHARS],
        ">>>",
    ]
    return "\n".join(lines)


def parse_route(text: str, workflows: list[str]) -> dict:
    """Haiku's reply, checked. Anything malformed becomes 'unclear'."""
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    try:
        data = json.loads(match.group(0)) if match else {}
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    route = data.get("route")
    if route == "workflow" and data.get("workflow") not in workflows:
        route = None
    if route == "answer" and not str(data.get("answer") or "").strip():
        route = None
    if route not in ROUTES:
        return {"route": "unclear", "question": ""}
    return {"route": route, "workflow": data.get("workflow"),
            "answer": str(data.get("answer") or "").strip()[:MAX_ANSWER_CHARS],
            "question": str(data.get("question") or "").strip()[:500]}


class Router:
    def __init__(self, runtime: Runtime) -> None:
        self.rt = runtime

    # -- entry point ---------------------------------------------------------

    def ask(self, message: str, source: str = "owner:cli", workflow: str | None = None) -> Routed:
        message = (message or "").strip()
        workflows = list(self.rt.adapter.workflows)
        if workflow:
            return self._run(workflow, message, source, Routed("workflow", "owner"))
        if not message:
            return Routed("unclear", "rules", text="Say what you need.")
        if ruled := rule_route(message, workflows):
            route, name = ruled
            return self._finish(route, name, message, source, Routed(route, "rules"))
        return self._haiku(message, source, workflows)

    # -- tiers ---------------------------------------------------------------

    def _finish(self, route: str, name: str | None, message: str, source: str,
                routed: Routed, question: str = "") -> Routed:
        routed.route = route
        if route == "status":
            routed.text = build_brief(self.rt.store, self.rt.adapter.policies)
        elif route == "channel":
            routed.text = self.channel_status()
        elif route == "revenue":
            routed.text = self.revenue_status()
        elif route == "workflow" and name:
            return self._run(name, message, source, routed)
        elif route == "unclear":
            routed.text = question or self._options()
        return routed

    def _run(self, name: str, message: str, source: str, routed: Routed) -> Routed:
        if name not in self.rt.adapter.workflows:
            routed.route, routed.text = "unclear", f"There's no workflow called '{name}'. " + self._options()
            return routed
        if not message:
            routed.route, routed.text = "unclear", f"What should {name} work on?"
            return routed
        event = Event(type=self.rt.adapter.workflows[name].trigger, source="owner",
                      metadata={"subject": message, "source": source})
        routed.route, routed.workflow = "workflow", name
        routed.job = self.rt.start_workflow(name, event)
        return routed

    def _haiku(self, message: str, source: str, workflows: list[str]) -> Routed:
        rt = self.rt
        routed = Routed("unclear", "haiku")
        if rt.kill_switch.engaged:
            routed.text = "HIVE is paused (the kill switch is on), so I can't route this."
            return routed
        cap = rt.adapter.policies.get("budgets", {}).get("global_daily", {}).get("max_usd")
        limit = MAX_USD
        if cap is not None:
            left = float(cap) - rt.store.spend_on(datetime.now(timezone.utc).date())
            if left <= 0:
                routed.text = (f"Today's ${cap} cap is spent, so I won't call a model to route this. "
                               "Name the workflow yourself (" + NAME_IT + "), or ask again tomorrow.")
                return routed
            limit = min(limit, left)

        job = Job(workflow=ROUTER_JOB, adapter=rt.adapter.name, state=JobState.EXECUTING,
                  context={"subject": message[:500], "source": source})
        rt.store.save_job(job)
        routed.router_job = job.id
        rt.trace.record(job.id, "job_opened", agent="router",
                        payload={"workflow": ROUTER_JOB, "cap_usd": round(limit, 4)})
        budget = Budget(max_steps=2, max_tokens=60_000, max_usd=limit)
        ctx = AgentContext(job_id=job.id, model=rt.model, budget=budget,
                           kill_switch=rt.kill_switch, trace=rt.trace, profile=rt.adapter.profile)
        try:
            response = RouterAgent().ask_model(ctx, router_prompt(message, rt.adapter.workflows))
        except (ModelUnavailable, ModelRefusal, BudgetExceeded, RuntimeError) as exc:
            job.state, job.error = JobState.FAILED, str(exc)[:300]
            self._close(job, budget, routed)
            routed.text = (f"I couldn't route this ({exc}). "
                           "Name the workflow yourself (" + NAME_IT + ") to start it anyway.")[:600]
            return routed

        decided = parse_route(response.text, workflows)
        job.state = JobState.DONE
        job.context["route"] = decided["route"]
        if decided["route"] == "workflow":
            job.context["workflow"] = decided["workflow"]
        self._close(job, budget, routed)
        rt.trace.record(job.id, "routed", agent="router",
                        payload={"route": decided["route"], "workflow": decided.get("workflow")})
        if decided["route"] == "answer":
            routed.route, routed.text = "answer", decided["answer"]
            return routed
        return self._finish(decided["route"], decided.get("workflow"), message, source,
                            routed, question=decided.get("question", ""))

    def _close(self, job: Job, budget: Budget, routed: Routed) -> None:
        job.spend_tokens, job.spend_usd = budget.tokens, round(budget.usd, 6)
        self.rt.store.save_job(job)
        routed.usd = job.spend_usd

    # -- answers -------------------------------------------------------------

    def channel_status(self) -> str:
        """The YouTube report, read-only and $0. Says what to set up if it isn't."""
        from hive.actions.youtube import YouTubeClient, YouTubeError, check_channel, format_report

        config = self.rt.config
        if not (config.youtube_api_key and config.youtube_channel):
            return ("Channel status isn't set up yet. Add HIVE_YOUTUBE_API_KEY (a YouTube Data API "
                    "key) and HIVE_YOUTUBE_CHANNEL (the channel's @handle) to .env. "
                    "The README's \"YouTube channel status\" section has the steps.")
        try:
            report = check_channel(YouTubeClient(config.youtube_api_key), config.youtube_channel,
                                   store=self.rt.store)
        except (YouTubeError, ValueError) as exc:
            return f"I couldn't read the channel: {exc}"
        return format_report(report)

    def revenue_status(self) -> str:
        """The RevenueCat report, read-only and $0. Says what to set up if it isn't."""
        from hive.actions.revenuecat import NOT_SET_UP, RevenueCatError, format_report, report_for

        try:
            report = report_for(self.rt)
        except (RevenueCatError, ValueError) as exc:
            return f"I couldn't read RevenueCat: {exc}"
        return NOT_SET_UP if report is None else format_report(report)

    def _options(self) -> str:
        names = ", ".join(self.rt.adapter.workflows) or "none"
        return ("I couldn't tell what you need. I can answer questions about the business, "
                "report HIVE's status or the YouTube channel, or start a workflow "
                f"({names}). Say which, or name one yourself ({NAME_IT}).")
