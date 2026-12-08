"""Statura adapter (HIVE build plan, Phase 1 item 5): the daily post pack,
plus the Phase 2 creator-outreach workflow. Everything runs on the stub model."""

from datetime import datetime

import pytest

from hive.adapter import load_adapter
from hive.agents.model import StubModelClient
from hive.config import HiveConfig
from hive.events.bus import Event
from hive.governance.approvals import ApprovalStatus
from hive.jobs.models import JobState
from hive.runtime import Runtime
from tests.conftest import REPO_ROOT

STATURA = REPO_ROOT / "adapters" / "statura"
NOTES = ("Push day. Bench 70kg x 5 x 3, a 2.5kg PR. Incline DB 24s x 10. "
         "Bodyweight 72.4kg. Day 34 of the arc. Felt strong.")


class NoSender:
    """Fails the test if anything tries to send."""

    def send(self, **kwargs):
        raise AssertionError(f"HIVE tried to send: {kwargs}")


def statura_runtime(tmp_path) -> Runtime:
    rt = Runtime(HiveConfig(adapter_dir=STATURA, data_dir=tmp_path / ".hive"),
                 model=StubModelClient())
    rt.coordinator.email_sender = NoSender()
    return rt


def gym_notes() -> Event:
    return Event(type="owner.request", source="owner",
                 metadata={"subject": NOTES, "source": "owner:cli"})


# -- the adapter itself ----------------------------------------------------------

def test_adapter_shape():
    adapter = load_adapter(STATURA)
    assert set(adapter.workflows) == {"post_pack", "creator_outreach", "support"}
    assert adapter.workflow_for_trigger("owner.request").name == "post_pack"
    assert adapter.workflow_for_trigger("outreach.batch").name == "creator_outreach"
    assert adapter.workflow_for_trigger("support.question").name == "support"
    assert "No official anime art" in adapter.profile
    assert "₹1,499" in adapter.profile and "$39.99" in adapter.profile


def test_hive_can_never_post_or_send_for_statura():
    """L0 by construction: no publish/send tools, and every workflow ends on an
    owner checkpoint whose action HIVE doesn't execute."""
    adapter = load_adapter(STATURA)
    granted = {t for a in adapter.tools["agents"].values() for t in a["tools"]}
    assert not granted & {"send", "publish", "email_send", "instagram_publish", "web_search"}
    for sop in adapter.workflows.values():
        assert all(step.action_kind == "internal" for step in sop.steps), sop.name
        assert sop.steps[-1].checkpoint, sop.name


def test_post_pack_budget_is_about_30_rupees(tmp_path):
    adapter = load_adapter(STATURA)
    assert adapter.policies["budgets"]["per_job"]["max_usd"] == 0.45  # the ceiling (2026-12-04)
    assert adapter.policies["budgets"]["global_daily"]["max_usd"] == 1.0
    coordinator = statura_runtime(tmp_path).coordinator
    caps = {name: coordinator._job_budget(sop).max_usd for name, sop in adapter.workflows.items()}
    assert caps == {"post_pack": 0.32, "creator_outreach": 0.45,  # outreach fits one draft rework
                    "support": 0.15}


def test_every_statura_workflow_sets_its_own_cap():
    """The policy's $0.45 is a ceiling for outreach's rework; a new workflow
    must choose its own cap rather than inherit it."""
    for sop in load_adapter(STATURA).workflows.values():
        assert sop.budget.get("max_usd"), sop.name


def test_a_post_pack_makes_no_opus_calls(tmp_path):
    """Opus reviews were about 44% of a pack's cost (dry runs, 2026-11-28), so
    Sonnet reviews; the Opus fit check (about $0.03-0.04) is off too."""
    from hive.agents.model import REVIEW_PROMPT_PREFIX

    rt = statura_runtime(tmp_path)
    job = rt.trigger(gym_notes())
    assert job.state is JobState.AWAITING_APPROVAL
    reviews = {tier for tier, prompt in rt.model.calls if prompt.startswith(REVIEW_PROMPT_PREFIX)}
    assert reviews == {"specialist"}
    assert "planner" not in {tier for tier, _ in rt.model.calls}


# -- the post pack, end to end on the stub ------------------------------------

def test_gym_notes_become_a_pack_awaiting_approval(tmp_path):
    rt = statura_runtime(tmp_path)
    rt.vault.write("wiki/reels/hooks.md", "HOOK-LIBRARY: start on the bar, not your face")
    rt.vault.write("outputs/post_pack/old.md", "PAST-PACK: day 30 check-in")
    job = rt.trigger(gym_notes())

    assert job.state is JobState.AWAITING_APPROVAL
    assert rt.model.tool_requests == []  # no web search: the pack stays inside its budget
    research = next(p for _, p in rt.model.calls if p.startswith("Prepare a research brief"))
    assert "Bench 70kg" in research and "Do the 'research' step." in research
    assert "HOOK-LIBRARY" in research and "PAST-PACK" in research
    reads = [e for e in rt.trace.read(job.id) if e["type"] == "vault_read"]
    assert reads and reads[0]["payload"]["step"] == "research"
    cards = [c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.job_id == job.id]
    assert len(cards) == 1


def test_approved_pack_is_filed_and_nothing_is_posted(tmp_path):
    rt = statura_runtime(tmp_path)
    job = rt.trigger(gym_notes())
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.job_id == job.id)
    done = rt.coordinator.resolve_approval(card.id, ApprovalStatus.APPROVED)  # NoSender would raise
    assert done.state is JobState.DONE
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    note = rt.vault.read(f"outputs/post_pack/{today}-{job.id}.md")
    assert "workflow: post_pack" in note
    types = [e["type"] for e in rt.trace.read(job.id)]
    assert "send_executed" not in types and "output_filed" in types


# -- creator outreach (Phase 2) ------------------------------------------------

def test_outreach_batch_ends_with_the_owner_sending(tmp_path):
    rt = statura_runtime(tmp_path)
    job = rt.trigger(Event(type="outreach.batch", source="owner",
                           metadata={"subject": "10 creators for January"}))
    assert job.workflow == "creator_outreach"
    assert job.state is JobState.AWAITING_APPROVAL
    card = next(c for c in rt.store.list_cards(ApprovalStatus.PENDING.value) if c.job_id == job.id)
    assert rt.coordinator.resolve_approval(card.id, ApprovalStatus.APPROVED).state is JobState.DONE


def test_outreach_stops_at_find_when_its_review_escalates(tmp_path):
    """Live run, 2026-12-07: 0 of 10 creators qualified, the reviewer passed
    the brief while asking to escalate, and drafting for nobody cost about
    $0.17. An escalate verdict now ends the job at find."""
    from hive.agents.model import REVIEW_PROMPT_PREFIX

    class EscalatingReview(StubModelClient):
        def complete(self, tier, system, prompt, tools=None, **kwargs):
            response = super().complete(tier, system, prompt, tools, **kwargs)
            if prompt.startswith(REVIEW_PROMPT_PREFIX):
                return response.model_copy(update={
                    "text": "VERDICT: escalate — 0 of 10 creators qualify; none has a sourced handle."})
            return response

    rt = Runtime(HiveConfig(adapter_dir=STATURA, data_dir=tmp_path / ".hive"), model=EscalatingReview())
    job = rt.trigger(Event(type="outreach.batch", metadata={"subject": "10 creators for January"}))
    assert job.state is JobState.ESCALATED
    assert job.error == ("review stopped the job at step 'find': "
                         "0 of 10 creators qualify; none has a sourced handle")
    assert [a["artifact_type"] for a in rt.store.list_artifacts(job.id)] == ["Plan", "Brief"]
    assert not any(e.get("agent") == "maker" for e in rt.trace.read(job.id))
    assert not rt.store.list_cards()


# -- maker and reviewer see the original notes (dry run, 2026-11-28) ------------

def test_maker_and_reviewer_see_the_original_notes(tmp_path):
    """The first live dry run reworked because neither saw the notes: the
    reviewer couldn't verify the numbers and asked for a source table."""
    from hive.agents.model import REVIEW_PROMPT_PREFIX

    rt = statura_runtime(tmp_path)
    rt.trigger(gym_notes())
    maker = next(p for _, p in rt.model.calls if p.startswith("Produce a post_pack"))
    reviews = [p for _, p in rt.model.calls if p.startswith(REVIEW_PROMPT_PREFIX)]
    assert "The job's original request:\nPush day. Bench 70kg" in maker
    assert reviews and all("check facts against this" in p and "Bench 70kg" in p for p in reviews)


def test_trigger_body_reaches_maker_fenced(tmp_path):
    rt = statura_runtime(tmp_path)
    rt.trigger(Event(type="owner.request", source="inbox",
                     metadata={"subject": "gym notes", "raw_context": "Squat 100kg x 5",
                               "source": "inbox:notes.md"}))
    maker = next(p for _, p in rt.model.calls if p.startswith("Produce a post_pack"))
    assert '<external-content> source="inbox:notes.md"' in maker and "Squat 100kg x 5" in maker
