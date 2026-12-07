---
name: creator_outreach
version: 1
trigger: outreach.batch
description: "Find 10 small fitness creators and draft a personal referral offer for each; the owner sends them."
sla_hours: 48
budget:
  max_steps: 20
  max_tokens: 300000
  # A batch is about $0.29, or $0.40 when the reviewer sends the drafts back
  # once (live runs, 2026-12-04). $0.45 fits that one rework (owner's call).
  max_usd: 0.45
steps:
  - id: find
    agent: research
    action: find_creators
    action_kind: internal
    inputs: []
    reads: [wiki/creators, outputs/creator_outreach]   # who's been contacted already
    output: brief
    done_when: "Brief lists up to 10 fitness or physique creators with 5k-50k followers, each with handle, a link to where they were found, follower count, engagement evidence and why they fit; none contacted before; anything unchecked is marked unverified."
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

Phase 2 work, started early on the owner's call (2026-12-01).
- The `find` step searches the web (granted to that step alone in
  `tools.yaml`), and also reads creator notes the owner keeps in
  `wiki/creators/`.
- Start it with `hive ask "find 10 creators for outreach"`, `/creator_outreach`
  on Telegram, or an `outreach.batch` event.

## find (Research)
Find up to 10 fitness or physique creators with 5k–50k followers, in any
country.
- **Engagement:** check it with likes and comments relative to followers.
- **Fit:** they post training progress, physique goals or gym content.
- **Skip:** anyone already contacted (see `outputs/creator_outreach`).

Search the web for them: Instagram and YouTube profiles, and articles or
lists that name fitness creators. Follower counts on the web are often old,
so give each number with where it came from, and mark it unverified unless the
page shows it as current. The owner checks every profile before sending.

For each creator, record the handle, a link to where you found them, the
follower count, an engagement note, and one line on why they fit. Mark
anything you couldn't check as unverified.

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
