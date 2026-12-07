"""Business adapters — the anti-bias mechanism (PRD §6).

Everything company-specific lives in adapters/<business>/. HIVE core never
hardcodes a business. Starting a new venture = writing a new adapter.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from hive.memory.procedural import SOP, load_sops
from hive.schedules import Schedule, parse_schedules


class BusinessAdapter(BaseModel):
    name: str
    root: Path
    profile: str  # profile.md contents: offer, ICP, positioning, voice
    workflows: dict[str, SOP] = Field(default_factory=dict)
    tools: dict[str, Any] = Field(default_factory=dict)      # tools.yaml
    policies: dict[str, Any] = Field(default_factory=dict)   # policies.yaml
    metrics: dict[str, Any] = Field(default_factory=dict)    # metrics.yaml
    schedules: list[Schedule] = Field(default_factory=list)  # schedules.yaml (optional)

    model_config = {"arbitrary_types_allowed": True}

    def workflow_for_trigger(self, event_type: str) -> SOP | None:
        for sop in self.workflows.values():
            if sop.trigger == event_type:
                return sop
        return None

    def agent_tools(self, agent_name: str) -> list[str]:
        """Least-privilege toolset for an agent (PRD §11.3)."""
        return list(self.tools.get("agents", {}).get(agent_name, {}).get("tools", []))

    def step_tools(self, workflow: str, step: Any) -> list[str]:
        """The tools one step's agent gets: the step's own grant in tools.yaml
        (`steps: {workflow.step: {tools: [...]}}`) if there is one, else its
        agent's. A step grant replaces the agent's, so one step can search
        without every step of that agent searching."""
        grant = (self.tools.get("steps") or {}).get(f"{workflow}.{step.id}")
        if grant is not None:
            return list(grant.get("tools") or [])
        return self.agent_tools(step.agent)

    def step_max_searches(self, workflow: str, step: Any) -> int | None:
        """The step grant's `max_searches`, if it sets one: research is told
        to stay within it, and on the API it is a hard per-call limit."""
        grant = (self.tools.get("steps") or {}).get(f"{workflow}.{step.id}") or {}
        return grant.get("max_searches")


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _check_policies(policies: dict[str, Any], root: Path) -> dict[str, Any]:
    """Refuse settings that would otherwise be quietly ignored or rerouted."""
    from hive.agents.model import REVIEW_TIERS

    review = policies.get("review") or {}
    if "tier" in review and review["tier"] not in REVIEW_TIERS:
        raise ValueError(
            f"{root.name}/policies.yaml: review.tier must be one of "
            f"{', '.join(REVIEW_TIERS)}, not {review['tier']!r}")
    planning = policies.get("planning") or {}
    if not isinstance(planning, dict):
        raise ValueError(f"{root.name}/policies.yaml: planning must be a mapping")
    if "fit_check" in planning and not isinstance(planning["fit_check"], bool):
        raise ValueError(
            f"{root.name}/policies.yaml: planning.fit_check must be true or false, "
            f"not {planning['fit_check']!r}")
    return policies


# Tools a step can be granted: the ones an agent's model call can use. The
# coordinator's own tools (plan, delegate...) are granted per agent only.
STEP_TOOLS = ("vault_read", "web_search")
MAX_SEARCHES = 20  # the most a step grant may allow in one call


def _check_tools(tools: dict[str, Any], workflows: dict[str, SOP], root: Path) -> dict[str, Any]:
    """tools.yaml's step grants, checked at load: a typo must not leave a
    step quietly without its tools, or with more than it should have."""
    where = f"{root.name}/tools.yaml"
    steps = tools.get("steps")
    if steps is None:
        return tools
    if not isinstance(steps, dict):
        raise ValueError(f"{where}: steps must be a mapping of workflow.step to a grant")
    for key, grant in steps.items():
        workflow, _, step_id = str(key).partition(".")
        sop = workflows.get(workflow)
        step = next((s for s in sop.steps if s.id == step_id), None) if sop else None
        if step is None:
            raise ValueError(f"{where}: steps.{key} names no step (use workflow.step, like post_pack.research)")
        if step.agent == "coordinator":
            raise ValueError(f"{where}: steps.{key} is a coordinator step; its tools are granted per agent")
        if (not isinstance(grant, dict) or set(grant) - {"tools", "max_searches"}
                or not isinstance(grant.get("tools"), list)):
            raise ValueError(f"{where}: steps.{key} must be a mapping with a `tools` list "
                             "(and optionally `max_searches`)")
        unknown = [t for t in grant["tools"] if t not in STEP_TOOLS]
        if unknown:
            raise ValueError(f"{where}: steps.{key} grants unknown tools {unknown} "
                             f"(a step can have {', '.join(STEP_TOOLS)})")
        if "max_searches" in grant:
            limit = grant["max_searches"]
            if "web_search" not in grant["tools"]:
                raise ValueError(f"{where}: steps.{key} sets max_searches without granting web_search")
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_SEARCHES:
                raise ValueError(f"{where}: steps.{key} max_searches must be a whole number from 1 "
                                 f"to {MAX_SEARCHES}, not {limit!r}")
        if step.reads and "vault_read" not in grant["tools"]:
            raise ValueError(f"{where}: steps.{key} reads {step.reads} but isn't granted vault_read, "
                             "so it would get none of them")
    return tools


def load_adapter(adapter_dir: str | Path) -> BusinessAdapter:
    root = Path(adapter_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"adapter directory not found: {root}")
    profile_path = root / "profile.md"
    if not profile_path.exists():
        raise FileNotFoundError(f"adapter is missing profile.md: {root}")
    workflows = load_sops(root / "workflows") if (root / "workflows").is_dir() else {}
    return BusinessAdapter(
        name=root.name,
        root=root,
        profile=profile_path.read_text(encoding="utf-8"),
        workflows=workflows,
        tools=_check_tools(_load_yaml(root / "tools.yaml"), workflows, root),
        policies=_check_policies(_load_yaml(root / "policies.yaml"), root),
        metrics=_load_yaml(root / "metrics.yaml"),
        schedules=parse_schedules(_load_yaml(root / "schedules.yaml"), workflows,
                                  f"{root.name}/schedules.yaml"),
    )
