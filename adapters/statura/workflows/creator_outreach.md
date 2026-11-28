---
name: creator_outreach
version: 1
trigger: outreach.batch
description: "PHASE 2 (after the Jan 12 launch): find 10 small fitness creators, draft a personal referral offer for each; the owner sends them."
sla_hours: 48
budget:
  max_steps: 20
  max_tokens: 300000
  max_usd: 0.32
steps:
  - id: find
    agent: research
    action: find_creators
    action_kind: internal
    inputs: []
    reads: [wiki/creators, outputs/creator_outreach]   # who's been contacted already
    output: brief
    done_when: "Brief lists up to 10 fitness or physique creators with 5k-50k followers, each with handle, follower count, engagement evidence and why they fit; none contacted before; anything unchecked is marked unverified."
  - id: draft
    agent: maker
    action: draft_outreach
    action_kind: internal
    inputs: [brief]
    output: outreach_batch
    done_when: "One short personal message per creator that references their own content, offers a cut of the subscriptions their referral code brings plus free premium, asks for no upfront commitment, and uses no anime character or series names."
  - id: review
    agent: coordinator
    action: owner_sends
    action_kind: internal
    inputs: [outreach_batch]
    output: decision
    checkpoint: true
    done_when: "Owner approved the batch and sends each message personally. HIVE never sends outreach DMs or emails."
---

# SOP: Creator outreach (Phase 2)

**Not for use before launch.** This is the build plan's Phase 2 workflow,
starting after 2027-01-12.
- Finding creators needs Instagram reads (Business Discovery), which aren't
  built yet. Until they are, the `find` step works only from creator notes the
  owner puts in `wiki/creators/`.
- Trigger it with an `outreach.batch` event (a JSON inbox drop or `POST
  /events`), not `hive ask`, which starts a post pack.

## find (Research)
Find up to 10 fitness or physique creators with 5k–50k followers, in any
country.
- **Engagement:** check it with likes and comments relative to followers.
- **Fit:** they post training progress, physique goals or gym content.
- **Skip:** anyone already contacted (see `outputs/creator_outreach`).

For each creator, record the handle, follower count, an engagement note, and
one line on why they fit. Mark anything you couldn't check as unverified.

## draft (Maker)
Write one DM or email per creator. Each should be 4–6 sentences, personal,
and name one of their actual posts. The offer:
- a cut of the subscriptions their referral code brings in;
- free premium;
- no upfront fee and no contract to start.

Keep the tone friendly and direct. Never mass-message wording, and no anime
character or series names.

## review (Coordinator: CHECKPOINT)
One approval card per batch. The owner sends every message personally,
because automated DMs can get the account restricted. Approving files the
batch to `outputs/creator_outreach/`, so later batches skip these creators.
Replies and deals are tracked in the vault.
