"""Per-step tool grants: tools.yaml `steps:` gives one step its own tools, so
creator outreach's find step can search while post packs never do."""

import shutil

import pytest
import yaml

from hive.adapter import load_adapter
from hive.agents.model import StubModelClient
from hive.config import HiveConfig
from hive.events.bus import Event
from hive.runtime import Runtime
from tests.conftest import REPO_ROOT

STATURA = REPO_ROOT / "adapters" / "statura"
VENTURE = REPO_ROOT / "adapters" / "venture-studio"


def copy_adapter(tmp_path, source=STATURA):
    root = tmp_path / source.name
    shutil.copytree(source, root)
    return root


def write_tools(root, data):
    (root / "tools.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def model_calls(rt, job_id):
    return [e for e in rt.trace.read(job_id) if e["type"] == "model_call"]


def test_statura_grants_search_to_the_find_step_only():
    adapter = load_adapter(STATURA)
    tools = {(wf.name, s.id): adapter.step_tools(wf.name, s)
             for wf in adapter.workflows.values() for s in wf.steps if s.agent != "coordinator"}
    assert tools[("creator_outreach", "find")] == ["vault_read", "web_search"]
    assert tools[("creator_outreach", "draft")] == ["vault_read"]
    assert tools[("post_pack", "research")] == ["vault_read"]
    assert tools[("post_pack", "draft")] == ["vault_read"]
    assert adapter.agent_tools("research") == ["vault_read"]  # the agent's own grant is unchanged


def test_outreach_searches_and_a_post_pack_does_not(tmp_path):
    rt = Runtime(HiveConfig(adapter_dir=STATURA, data_dir=tmp_path / ".hive"), model=StubModelClient())
    outreach = rt.trigger(Event(type="outreach.batch", metadata={"subject": "Find 10 creators"}))
    find = [c for c in model_calls(rt, outreach.id) if c["agent"] == "research"]
    assert find and all(c["payload"]["tools"] == ["web_search"] for c in find)
    draft = [c for c in model_calls(rt, outreach.id) if c["agent"] == "maker"]
    assert draft and all(c["payload"]["tools"] == [] for c in draft)

    pack = rt.trigger(Event(type="owner.request", metadata={"subject": "Push day. Bench 70kg x 5. Day 34."}))
    calls = model_calls(rt, pack.id)
    assert calls and all("web_search" not in c["payload"]["tools"] for c in calls)


def test_a_step_grant_can_also_take_a_tool_away(tmp_path):
    root = copy_adapter(tmp_path, VENTURE)
    tools = yaml.safe_load((root / "tools.yaml").read_text(encoding="utf-8"))
    sop = next(iter(load_adapter(root).workflows.values()))
    step = next(s for s in sop.steps if s.agent == "research")
    tools["steps"] = {f"{sop.name}.{step.id}": {"tools": ["vault_read"] if step.reads else []}}
    write_tools(root, tools)
    adapter = load_adapter(root)
    assert "web_search" in adapter.agent_tools("research")
    assert "web_search" not in adapter.step_tools(sop.name, step)


@pytest.mark.parametrize("steps, message", [
    ({"post_pack.nope": {"tools": []}}, "names no step"),
    ({"no_such_flow.find": {"tools": []}}, "names no step"),
    ({"creator_outreach": {"tools": []}}, "names no step"),
    ({"creator_outreach.review": {"tools": []}}, "is a coordinator step"),
    ({"creator_outreach.find": {"tools": ["vault_read", "send_email"]}}, "unknown tools ['send_email']"),
    ({"creator_outreach.find": {"tools": ["web_search"]}}, "isn't granted vault_read"),
    ({"creator_outreach.find": {"tools": "web_search"}}, "must be a mapping with a `tools` list"),
    ({"creator_outreach.find": {"tools": ["vault_read"], "budget": 1}}, "must be a mapping with a `tools` list"),
    ({"creator_outreach.find": ["web_search"]}, "must be a mapping with a `tools` list"),
    ({"creator_outreach.find": {"tools": ["vault_read"], "max_searches": 6}},
     "sets max_searches without granting web_search"),
    ({"creator_outreach.find": {"tools": ["vault_read", "web_search"], "max_searches": 0}},
     "max_searches must be a whole number from 1 to 20, not 0"),
    ({"creator_outreach.find": {"tools": ["vault_read", "web_search"], "max_searches": 50}},
     "max_searches must be a whole number from 1 to 20, not 50"),
    ({"creator_outreach.find": {"tools": ["vault_read", "web_search"], "max_searches": "6"}},
     "max_searches must be a whole number from 1 to 20, not '6'"),
    (["creator_outreach.find"], "steps must be a mapping"),
])
def test_mistakes_stop_the_adapter_loading(tmp_path, steps, message):
    root = copy_adapter(tmp_path)
    tools = yaml.safe_load((root / "tools.yaml").read_text(encoding="utf-8"))
    tools["steps"] = steps
    write_tools(root, tools)
    with pytest.raises(ValueError, match=message.replace("[", r"\[").replace("]", r"\]")):
        load_adapter(root)


def test_a_step_without_reads_can_drop_vault_read(tmp_path):
    root = copy_adapter(tmp_path)
    tools = yaml.safe_load((root / "tools.yaml").read_text(encoding="utf-8"))
    tools["steps"]["creator_outreach.draft"] = {"tools": []}  # draft reads nothing
    write_tools(root, tools)
    adapter = load_adapter(root)
    draft = next(s for s in adapter.workflows["creator_outreach"].steps if s.id == "draft")
    assert adapter.step_tools("creator_outreach", draft) == []


# -- the search limit -----------------------------------------------------------------------

def test_the_find_step_is_limited_to_6_searches(tmp_path):
    adapter = load_adapter(STATURA)
    steps = {s.id: s for s in adapter.workflows["creator_outreach"].steps}
    assert adapter.step_max_searches("creator_outreach", steps["find"]) == 6
    assert adapter.step_max_searches("creator_outreach", steps["draft"]) is None

    model = StubModelClient()
    rt = Runtime(HiveConfig(adapter_dir=STATURA, data_dir=tmp_path / ".hive"), model=model)
    job = rt.trigger(Event(type="outreach.batch", metadata={"subject": "Find 10 creators"}))
    find = [prompt for tier, prompt in model.calls if prompt.startswith("Prepare a research brief")]
    assert find and all("Use at most 6 web searches in all" in prompt for prompt in find)
    assert 6 in model.search_limits
    calls = [c for c in model_calls(rt, job.id) if c["agent"] == "research"]
    assert all(c["payload"]["max_searches"] == 6 for c in calls)
    others = [c for c in model_calls(rt, job.id) if c["agent"] != "research"]
    assert others and all("max_searches" not in c["payload"] for c in others)


def test_no_limit_means_no_limit_line(tmp_path):
    model = StubModelClient()
    rt = Runtime(HiveConfig(adapter_dir=VENTURE, data_dir=tmp_path / ".hive"), model=model)
    rt.trigger(Event(type="owner.request", metadata={"subject": "Scan the market for fitness apps"}))
    research = [prompt for tier, prompt in model.calls if prompt.startswith("Prepare a research brief")]
    assert research and not any("Use at most" in prompt for prompt in research)
    assert set(model.search_limits) == {None}


def test_the_api_enforces_the_limit():
    from hive.actions.registry import anthropic_tool_defs

    assert anthropic_tool_defs(["vault_read", "web_search"])[0]["max_uses"] == 8
    limited = anthropic_tool_defs(["vault_read", "web_search"], max_searches=6)
    assert limited == [{"type": "web_search_20260209", "name": "web_search", "max_uses": 6}]
    assert anthropic_tool_defs(["web_search"])[0]["max_uses"] == 8  # the shared spec isn't changed
