"""Coordinator review loop: pass, rework-then-pass, exhaustion escalates, the
reviewer can stop the job for the owner, unparsed fails open, and review can
be disabled per adapter."""

import pytest

from hive.agents.model import REVIEW_PROMPT_PREFIX, StubModelClient
from hive.config import HiveConfig
from hive.events.bus import Event
from hive.jobs.models import JobState
from hive.runtime import Runtime
from tests.conftest import EXAMPLE_ADAPTER


class ScriptedReviewClient(StubModelClient):
    """Stub that answers review prompts from a script (then falls back to pass)."""

    def __init__(self, review_replies: list[str]) -> None:
        super().__init__()
        self.review_replies = list(review_replies)

    def complete(self, tier, system, prompt, tools=None):
        response = super().complete(tier, system, prompt, tools)
        # Key on the review prompt's prefix — NOT on "VERDICT:" appearing in the
        # prompt, because rework prompts embed the reviewer's feedback text.
        if prompt.startswith(REVIEW_PROMPT_PREFIX) and self.review_replies:
            return response.model_copy(update={"text": self.review_replies.pop(0)})
        return response


def lead() -> Event:
    return Event(type="lead.new", metadata={"subject": "Acme", "raw_context": "2400 sq yd"})


def make_runtime(tmp_path, model) -> Runtime:
    config = HiveConfig(adapter_dir=EXAMPLE_ADAPTER, data_dir=tmp_path / ".hive")
    return Runtime(config, model=model)


def trace_types(rt, job) -> list[str]:
    return [e["type"] for e in rt.trace.read(job.id)]


def test_happy_path_reviews_every_specialist_step(runtime):
    job = runtime.trigger(lead())
    assert job.state is JobState.AWAITING_APPROVAL
    entries = runtime.trace.read(job.id)
    reviews = [e for e in entries if e["type"] == "review"]
    assert [r["payload"]["step"] for r in reviews] == ["enrich", "draft"]
    assert all(r["payload"]["verdict"] == "pass" for r in reviews)
    assert len(job.artifact_ids) == 4  # no reworks: plan, brief, draft, deliverable


def test_revise_triggers_rework_then_passes(tmp_path):
    model = ScriptedReviewClient([
        "VERDICT: pass — brief fine.",                       # enrich review
        "VERDICT: revise — missing per-sq-yd pricing.",      # draft review #1
        "VERDICT: pass — pricing added.",                    # draft review #2 (rework)
    ])
    rt = make_runtime(tmp_path, model)
    job = rt.trigger(lead())
    assert job.state is JobState.AWAITING_APPROVAL
    assert "rework" in trace_types(rt, job)
    # the rework produced an extra Draft: plan, brief, draft v1, draft v2, deliverable
    assert len(job.artifact_ids) == 5
    # the specialist actually saw the feedback
    rework_prompts = [p for _, p in model.calls if "Reviewer feedback" in p]
    assert any("per-sq-yd pricing" in p for p in rework_prompts)
    # ...and revises its previous draft rather than starting over
    assert any("Your previous attempt. Revise this one" in p and "[stub:specialist]" in p
               for p in rework_prompts)
    # ...and the owner can see why the rework happened (it costs a full call)
    revise = [e for e in rt.trace.read(job.id)
              if e["type"] == "review" and e["payload"]["verdict"] == "revise"]
    assert "per-sq-yd pricing" in revise[0]["payload"]["feedback"]


def test_reviewer_sees_a_whole_live_size_brief(tmp_path):
    """2026-11-17: an ~11.7k-character scan brief was cut to 4k for review, the
    reviewer called it unfinished, and the needless rework blew the job cap."""
    from hive.agents.coordinator import _review_excerpt

    brief = "candidate details. " * 600 + "THE END OF THE BRIEF"  # about 11.4k characters
    assert _review_excerpt(brief) == brief


def test_overlong_output_is_marked_as_cut_for_the_reviewer():
    from hive.agents.coordinator import _REVIEW_MAX_CHARS, _review_excerpt

    shown = _review_excerpt("x" * (_REVIEW_MAX_CHARS + 500))
    assert shown.startswith("x" * _REVIEW_MAX_CHARS)
    assert "do not treat this cut as missing" in shown


def test_review_prompt_carries_the_full_output(tmp_path):
    model = ScriptedReviewClient([])
    rt = make_runtime(tmp_path, model)
    long_body = "section " * 1500 + "FINAL-SECTION-MARKER"   # about 12k characters
    original = model.complete

    def complete(tier, system, prompt, tools=None):
        response = original(tier, system, prompt, tools)
        if not prompt.startswith(REVIEW_PROMPT_PREFIX) and tier == "specialist":
            return response.model_copy(update={"text": long_body})
        return response

    model.complete = complete
    rt.trigger(lead())
    reviews = [p for _, p in model.calls if p.startswith(REVIEW_PROMPT_PREFIX)]
    assert reviews and all("FINAL-SECTION-MARKER" in p for p in reviews)


def test_exhausted_reworks_escalate_never_accept(tmp_path):
    model = ScriptedReviewClient([
        "VERDICT: revise — brief is vague.",   # enrich review #1
        "VERDICT: revise — still vague.",      # enrich review #2 (after 1 rework = cap)
    ])
    rt = make_runtime(tmp_path, model)
    job = rt.trigger(lead())
    assert job.state is JobState.ESCALATED
    assert "failed review" in job.error
    pending = rt.coordinator.escalations.pending()
    assert pending and pending[0].reason.value == "low_confidence"


def test_an_escalate_verdict_stops_the_job_before_the_next_step(tmp_path):
    """Live outreach, 2026-12-07: the reviewer passed a "0 of 10 qualify" brief
    while asking to escalate, so drafting ran for nobody."""
    model = ScriptedReviewClient([
        "VERDICT: escalate — the brief found no usable contact for Acme.\n\nNothing to draft from.",
    ])
    rt = make_runtime(tmp_path, model)
    job = rt.trigger(lead())
    assert job.state is JobState.ESCALATED
    assert job.error == ("review stopped the job at step 'enrich': "
                         "the brief found no usable contact for Acme")
    reviews = [e for e in rt.trace.read(job.id) if e["type"] == "review"]
    assert [(r["payload"]["step"], r["payload"]["verdict"]) for r in reviews] == [("enrich", "escalate")]
    assert "step_done" not in trace_types(rt, job)
    assert not any(e.get("agent") == "maker" for e in rt.trace.read(job.id))  # draft never ran
    assert not rt.store.list_cards()                                     # no approval card
    pending = rt.coordinator.escalations.pending()
    assert pending and pending[0].reason.value == "missing_info"
    assert "after step 'enrich': the brief found no usable contact" in pending[0].question
    assert "Nothing to draft from." in pending[0].context
    escalation = [e for e in rt.trace.read(job.id) if e["type"] == "escalation"]
    assert escalation and escalation[0]["payload"]["reason"] == "missing_info"


def test_a_rework_review_can_escalate_too(tmp_path):
    model = ScriptedReviewClient([
        "VERDICT: pass — brief fine.",
        "VERDICT: revise — missing pricing.",
        "VERDICT: escalate\n\n**The owner must set a price.** No price is given anywhere.",
    ])
    rt = make_runtime(tmp_path, model)
    job = rt.trigger(lead())
    assert job.state is JobState.ESCALATED
    assert job.error == ("review stopped the job at step 'draft': "
                         "The owner must set a price. No price is given anywhere")
    assert "rework" in trace_types(rt, job)
    assert not rt.store.list_cards()


@pytest.mark.parametrize("reply, reason", [
    ("VERDICT: escalate — 0 of 10 creators qualify.", "0 of 10 creators qualify"),
    ("VERDICT: escalate: nobody qualifies", "nobody qualifies"),
    ("Thoughts first.\nVERDICT: Escalate\n\n## Decide the scope\nWhy: ...", "Decide the scope"),
    ("VERDICT: escalate", "no reason given"),
    ("VERDICT: escalate — " + "x" * 300, "x" * 200 + "…"),
    ("VERDICT: escalate — " + "word " * 60, ("word " * 40).strip() + "…"),  # ends on a whole word
])
def test_the_owner_gets_the_reviewers_one_line(reply, reason):
    from hive.agents.coordinator import _escalation_reason, _parse_verdict

    assert _parse_verdict(reply)[0] == "escalate"
    assert _escalation_reason(reply) == reason


def test_the_review_prompt_offers_escalate_and_keeps_it_narrow(runtime):
    runtime.trigger(lead())
    review = next(p for _, p in runtime.model.calls if p.startswith(REVIEW_PROMPT_PREFIX))
    assert '"VERDICT: escalate"' in review
    assert "thin but honest and still usable is a pass" in review


def test_unparsed_verdict_fails_open_but_is_traced(tmp_path):
    model = ScriptedReviewClient([
        "Looks good to me!",   # no VERDICT marker at all
        "Ship it.",
    ])
    rt = make_runtime(tmp_path, model)
    job = rt.trigger(lead())
    assert job.state is JobState.AWAITING_APPROVAL  # fail-open: job proceeds
    reviews = [e for e in rt.trace.read(job.id) if e["type"] == "review"]
    assert all(r["payload"]["verdict"] == "unparsed" for r in reviews)


def test_review_can_be_disabled(tmp_path):
    rt = make_runtime(tmp_path, StubModelClient())
    rt.adapter.policies["review"] = {"enabled": False}
    job = rt.trigger(lead())
    assert job.state is JobState.AWAITING_APPROVAL
    assert "review" not in trace_types(rt, job)
    # only 3 model calls: plan check, brief, draft — no review calls
    assert len(rt.model.calls) == 3


# -- which model reviews (policies.yaml `review.tier`) ----------------------------

def _tiers(model, review: bool) -> list[str]:
    return [tier for tier, prompt in model.calls if prompt.startswith(REVIEW_PROMPT_PREFIX) == review]


def test_reviews_use_the_planner_unless_the_adapter_says_otherwise(runtime):
    runtime.trigger(lead())
    assert _tiers(runtime.model, review=True) == ["planner", "planner"]


def test_review_tier_follows_the_adapter_policy(tmp_path):
    model = StubModelClient()
    rt = make_runtime(tmp_path, model)
    rt.adapter.policies.setdefault("review", {})["tier"] = "specialist"
    job = rt.trigger(lead())
    assert _tiers(model, review=True) == ["specialist", "specialist"]
    assert "planner" in _tiers(model, review=False)   # planning stays on the planner tier
    calls = [e for e in rt.trace.read(job.id) if e["type"] == "model_call" and e["agent"] == "coordinator"]
    assert [c["payload"]["tier"] for c in calls] == ["planner", "specialist", "specialist"]


@pytest.mark.parametrize("tier", ["frontier", "sonet", ""])
def test_an_unknown_review_tier_is_refused_when_the_adapter_loads(tmp_path, tier):
    import shutil

    from hive.adapter import load_adapter

    adapter = tmp_path / "adapter"
    shutil.copytree(EXAMPLE_ADAPTER, adapter)
    policies = adapter / "policies.yaml"
    policies.write_text(policies.read_text(encoding="utf-8").replace(
        "review:", f"review:\n  tier: '{tier}'", 1), encoding="utf-8")
    with pytest.raises(ValueError, match="review.tier"):
        load_adapter(adapter)


# -- the planner's fit check (policies.yaml `planning.fit_check`) ------------------

FIT_CHECK = "Does this SOP fit the trigger?"


def _plan_notes(rt) -> str:
    from hive.artifacts import Plan

    return next(a.notes for a in rt.coordinator.artifacts.values() if isinstance(a, Plan))


def test_the_fit_check_runs_unless_the_adapter_says_otherwise(runtime):
    runtime.trigger(lead())
    assert sum(FIT_CHECK in prompt for _, prompt in runtime.model.calls) == 1


def test_the_fit_check_can_be_switched_off(tmp_path):
    model = StubModelClient()
    rt = make_runtime(tmp_path, model)
    rt.adapter.policies["planning"] = {"fit_check": False}
    job = rt.trigger(lead())
    assert job.state is JobState.AWAITING_APPROVAL
    assert not any(FIT_CHECK in prompt for _, prompt in model.calls)
    assert len(model.calls) == 4  # brief, draft and their two reviews
    assert "planning.fit_check is off" in _plan_notes(rt)


@pytest.mark.parametrize("value", ["'false'", "1", "maybe"])
def test_a_fit_check_that_isnt_true_or_false_is_refused(tmp_path, value):
    import shutil

    from hive.adapter import load_adapter

    adapter = tmp_path / "adapter"
    shutil.copytree(EXAMPLE_ADAPTER, adapter)
    policies = adapter / "policies.yaml"
    policies.write_text(policies.read_text(encoding="utf-8")
                        + f"\nplanning:\n  fit_check: {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="planning.fit_check"):
        load_adapter(adapter)
