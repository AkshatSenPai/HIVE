---
name: post_pack
version: 1
trigger: owner.request
description: After a gym session, the owner's notes become one reel script, caption and hashtags; the owner approves, then films and posts.
sla_hours: 12
budget:
  max_steps: 20
  max_tokens: 300000
  max_usd: 0.32   # about Rs 30 a pack (build plan); below the policy's $0.45 ceiling
steps:
  - id: research
    agent: research
    action: brief_the_session
    action_kind: internal
    inputs: []
    reads: [wiki/reels, outputs/post_pack]   # reel library + past approved packs
    output: brief
    done_when: "Brief states the session's facts from the notes only, proposes one hook angle and one format with the reason for each, and lists hooks or angles from recent packs to avoid repeating."
  - id: draft
    agent: maker
    action: write_post_pack
    action_kind: internal
    inputs: [brief]
    output: post_pack
    done_when: "Pack has all five parts in order (hook, shot list, on-screen text, caption, hashtags); shots add up to 30-60 seconds; every number comes from the notes; no official anime art, anime character or series names; caption mentions the waitlist or the founding offer and ends with Comment STATURA."
  - id: approve
    agent: coordinator
    action: owner_approves_pack
    action_kind: internal
    inputs: [post_pack]
    output: decision
    checkpoint: true
    done_when: "Owner approved (filed to outputs/post_pack), edited, or rejected the pack. HIVE never posts; the owner films and posts."
---

# SOP: Gym session -> post pack

A smart intern following only this document must be able to do the job.
The pack is for the owner's own Instagram Reels and YouTube Shorts: real
training toward a goal physique, filmed by the owner. One pack per session.

## research (Research)
Input: the owner's notes from today's session. They name the lifts, sets,
weights and reps, bodyweight, how it felt and what's next. A photo
description may be included. The notes are the only source of facts about
the session.

Write a short brief:
1. **Session facts.** What was trained, the key numbers, anything notable
   (a PR, a struggle, a milestone such as "day 30 of the arc"). Copy the
   numbers exactly. If something a reel would need is missing, such as the
   weight on the main lift, say it is missing; never estimate it.
2. **Hook angle.** One angle for the first 2 seconds, with the reason. Take
   it from the reel library notes (`wiki/reels`) when they exist, and say
   which note. If the library is empty, say so and pick from the session's
   strongest moment.
3. **Format.** One format with the reason, for example a progress check-in,
   "what I ate and lifted", a mistake I made, or a day N of the arc.
4. **Don't repeat.** Hooks and angles used in the last few approved packs
   (`outputs/post_pack`). Say "none yet" if there are none.

If the notes are too thin to make a reel (no lifts, no numbers, no moment),
say exactly what's missing at the top of the brief instead of padding.

## draft (Maker)
Write one post pack with exactly these five parts, in this order:
1. **Hook:** the spoken line and the on-screen text for the first 2 seconds.
2. **Shot list:** 5–8 shots, each with what to film and its length in
   seconds. The total must be 30–60 seconds. Write the total at the end.
3. **On-screen text:** the text for each shot, at most about 8 words per
   screen.
4. **Caption:** 2–5 short lines in the owner's voice, using the real
   numbers. It must mention the waitlist or the founding offer, and its last
   line is "Comment STATURA". State the offer exactly:
   - The first 500 **subscribers** pay ₹999/year in India or $29.99/year
     abroad, and keep that price while they stay subscribed.
   - Joining the waitlist gets them in line early; it doesn't lock the price
     by itself.

   A safe line: "The first 500 subscribers get the founding price, ₹999/year
   or $29.99/year, for as long as they stay. Waitlist's open."
5. **Hashtags:** 5–10. Mix broad fitness tags with goal-physique ones. No
   anime character or series names.

Rules from the business profile apply to every word:
- No official anime art and no anime character or series names.
- Body fat only as a range.
- No medical or guaranteed-result claims.
- No numbers that aren't in the notes.

## approve (Coordinator: CHECKPOINT)
Present the pack to the owner as an approval card.
- **Approve:** the pack is filed to `outputs/post_pack/` in the vault. The
  owner films and posts it.
- **Edit:** the owner changes it and posts their own version.
- **Reject:** discarded; the owner's note is kept for the next pack.

HIVE never posts anything, at any autonomy level.
