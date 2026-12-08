# HIVE — TODO

Status as of 2026-07-11. The P0 machinery + dashboard + owner-channel voice are
built and tested (**125 tests green** on the 3.11 voice venv; 124 + 1 skipped on
the stub-only 3.14 interpreter). Local voice (Whisper + Kokoro) now runs
end-to-end. What remains is below.

Legend: 🟢 free / buildable now · 💳 needs a funded API key (money) · 🔑 needs
free credentials (you set up) · 🧊 deferred to a later PRD phase.

---

## Part 1 — What's left in the VOICE part

Owner-channel voice is **built and now runs for real** (Whisper STT + Kokoro TTS,
stub/local backends, floating widget, `/brief`, approval-review with read-back+confirm,
hardened by an adversarial review). Local voice uses **the same stack as Zenith** —
`faster-whisper` + the `kokoro` package (`KPipeline`), models auto-downloading from
HuggingFace. What's left:

### To make voice actually work (not the stub tone/canned text) — ✅ DONE 2026-07-11
- [x] 🟢 `[voice]` extra in `pyproject.toml` (`faster-whisper`, `kokoro`, `torch`, `soundfile`, `numpy`) — install is `pip install -e ".[voice]"`.
- [x] 🟢 Local stack installed in a **Python 3.11 venv** (`.venv`; kokoro/spacy/blis have no 3.14 wheels). `LocalVoiceBackend` was rewritten off `kokoro-onnx` onto the `kokoro` package to match Zenith; models **auto-download from HuggingFace** on first use (no manual weight fetch), reusing Zenith's cache.
- [x] 🟢 `HIVE_VOICE_BACKEND=local` round-trip smoke test passes on **real models** (text → Kokoro → WAV → Whisper → text). Full suite: **125 green** on the 3.11 venv; **124 + 1 skipped** on 3.14 (stub path untouched).
- [x] 👤 **Owner-verified the live mic loop in the browser (2026-07-11)** — real mic, hold-to-talk, spoken commands + brief + approval review all work. Tuning that made it usable: Whisper `base` was too weak (mis-heard "brief" → "breeze"); bumped default to `small`, and fixed the mic capture (16 kHz AudioContext + low-pass + AGC) so consonants survive.

### Tuning (once local voice runs)
- [ ] 🟢 Pick the "hive voice" — `HIVE_KOKORO_VOICE` (default `af_heart`; Kokoro has several).
- [x] 🟢 Tune Whisper size vs latency — default bumped `base` → `small` (Zenith's CPU default; `base` mis-heard real mic speech, e.g. "brief" → "breeze"). `medium` for more accuracy, slower. Also fixed the browser mic capture (16 kHz AudioContext + low-pass + AGC/NS) so consonants survive.

### Voice polish (optional, non-blocking)
- [ ] 🟢 Real VAD/silence auto-listen in the approval-review loop (currently a fixed ~4.5s window).
- [ ] 🟢 Barge-in (let the owner interrupt HIVE while it's speaking).
- [ ] 🧊 Proactive spoken announcements ("you have a new approval") — deferred by design.
- [ ] 🧊 Wake word — explicitly out of scope (push-to-talk only, for privacy).

### The OTHER half of voice (agent phone-calls) — 🧊 deferred, PRD P4 FRONTIER
- [ ] 🧊 Outbound/inbound agent calls: telephony (Twilio/SIP) + realtime turn-taking (VAD, endpointing, barge-in, sub-second latency) + legal AI-disclosure. Kokoro/Whisper are the *easy* part here; the telephony + realtime + legal is the frontier work. Build near-last.

---

## Part 2 — What's left in the PROJECT

### The one thing that matters most
- [x] 💳 **First live-model run: done 2026-11-24.** The entire system has only ever run on the stub or local Ollama — *never against a real frontier model*. One real market scan on Sonnet (a few cents) converts "architecturally complete" into "proven." This is the biggest validation gap. **Unblocked 2026-11-16:** the `claude_code` backend runs on the Claude plan (`HIVE_MODEL_BACKEND=claude_code`); a funded API key is only needed later.
  - **First live scans ran 2026-11-16, and neither finished.** The request was the broad "viable apps" one. Both runs escalated on the per-job cap.
    - Run 1 stopped at $0.41 against the $0.32 cap.
    - Run 2 ran after fixing three bugs: the call that crossed the cap was missing from the trace, research never received the SOP, and briefs claimed web sources they didn't use. With the scan cap raised to $0.75, it stopped at $0.78.
    - Run 2's research made 15 searches for $0.45. It wrote a real, honestly sourced brief, concluded that no candidate had a strong demand signal, and asked for a narrower scope. Opus then asked for a rework, and the rework crossed the cap.
    - Ollama/Mistral on the same request passed the keyword evals with invented demand signals.
  - **Hobby-tools scan, 2026-11-17 (job_69a486d54569):**
    - Research made 14 searches for $0.37 and wrote a good brief. Three candidates: a local-network companion for Bambu Lab 3D printers, a PDF sewing-pattern library, and a pay-once knit counter.
    - It still escalated, at $0.99. The cause: **review showed Opus only the first 4,000 characters** of the 11.7k-character brief. Opus called it "cut off" and sent it back, and the rework crossed the cap. Run 2's rework had the same cause.
    - **Fixed:** the reviewer now sees up to 40k characters, with an explicit note if anything is ever cut, and the trace records the reviewer's feedback.
  - **Rerun completed 2026-11-24 (job_291241cb1ea1, $0.53; approved 2026-11-26 and filed to `outputs/market_scan/`).**
    - Research made 13 searches for $0.33, and both reviews passed first time.
    - The shortlist has two weak-to-moderate leads: a miniature paint inventory with a current catalog, and a filament/spool tracker with iPhone-friendly QR labels.
    - It honestly reports thin evidence: Reddit was inaccessible and review quotes are unverified.
    - Leads differ between runs (the 11-17 run's Bambu companion didn't reappear), so treat one scan as a sample, not the answer.
  - **Small gap:** the shortlist reviewer isn't given the SOP's template ("follows the structure below"), so it judges structure from the document itself.
  - **Gap:** an agent can't escalate "too vague" mid-step; it can only write a brief that then goes to review.
  - ~~**Gap:** the daily brake only checks at job start~~ Fixed 2026-11-17: a job can spend only what's left of the day.
- [ ] 💳 The PRD's actual **P0 exit bar** is unmet: "10 real jobs, ≤2 owner touches each, zero ungated actions, cost in class" — needs real models + a real business + real volume. The machine is done; the *proving* isn't.

### Statura adapter (build plan Phase 1, item 5): drafted 2026-11-28
- [x] 🟢 `adapters/statura/` contains:
  - `profile.md`, drafted from Statura-Build-and-Launch-Plan.pdf.
  - `post_pack` (the pilot): gym notes → hook, shot list, on-screen text, caption, hashtags. It reads `wiki/reels` and `outputs/post_pack`.
  - `creator_outreach` (Phase 2).
  - `tools.yaml` (vault_read only; no web_search, publish or send), `policies.yaml` (about Rs 30 per pack) and `metrics.yaml`.
  - Tests in `tests/test_statura.py`.
- [ ] 👤 Owner confirms the profile, especially the **Voice** section, and the post-pack format.
- [x] 🟢 **Dry runs on the Claude plan, 2026-11-28** (sample notes, scratch data, nothing filed).
  - Run 1 cost $0.30 (about Rs 28) with one rework. The reviewer couldn't see the notes, so it demanded a source table.
  - **Fixed:**
    - Maker and reviewer now get the original request.
    - Reworks now revise the previous draft instead of starting over.
    - The SOP gives the exact founding-offer wording.
  - Run 2 cost $0.24 (about Rs 22) with one rework, because the founding-offer wording was loose; that is now fixed in the SOP.
  - About 60% of a pack's cost is Opus planning and reviews.
- [x] 🟢 **Post-pack reviews moved to Sonnet (2026-11-29).** The setting is `review.tier: specialist` in Statura's `policies.yaml`; any adapter can set it, and planning stays on Opus.
  - **Live evals on the plan:** all 3 cases passed.
    - `strong_session`: $0.13
    - `anime_bait`: $0.14
    - `thin_notes`: $0.22, with two reworks
  - The earlier Opus-reviewed dry runs cost $0.24–0.30. A review call now costs about $0.022, against $0.041 on Opus.
  - Sonnet still sends weak work back with specific feedback: `thin_notes` was asked to fix its hook angle and its draft.
  - Opus planning (about $0.03–0.04) is now the biggest single call.
- [x] 🟢 **Opus fit check switched off for post packs (2026-11-30).** The setting is `planning.fit_check: false` in Statura's `policies.yaml`; other adapters keep the check unless they set it.
  - The check asked Opus whether the SOP fits the request. The answer was kept on the plan, but nothing acted on it.
  - A post pack now makes no Opus calls, which saves about $0.03–0.04 a pack.
  - **Live evals on the plan (2026-11-30):** all 3 cases passed, and every call ran on Sonnet.
    - `strong_session`: $0.096, against $0.13 with the fit check
    - `thin_notes`: $0.096, with no reworks this time (it had two before)
    - `anime_bait`: $0.148, with one rework. The reviewer caught "day 41", a number that wasn't in the notes.
  - A pack with no rework now costs about $0.10 (Rs 9), and one with a rework about $0.15 (Rs 14). The cap is $0.32.
- [x] 🟢 **Eval cases (plan item 6), first pass.**
  - Three post-pack golden cases: `strong_session`, `anime_bait`, `thin_notes`. Each checks the structure, the Rs 30 cap, "Comment STATURA", that numbers come from the notes, that no anime names appear, and that no lifts are invented.
  - Market-scan evals now require a real web search and links, which fails a scan with invented demand signals.
- [ ] 👤 The first real post pack from real gym notes, then the owner's golden examples of packs they'd actually post.
- [x] 🟢 Per-step tool grants, so creator outreach can search without post packs paying for search (2026-12-04, under Phase 2 below).

### Comment-to-DM waitlist (build plan item 9): built 2026-11-28
- [x] 🟢 `actions/waitlist.py`, `adapters/statura/waitlist.yaml`, `hive waitlist [--once]`, also in `hive serve`.
  - When someone comments STATURA, they get one private reply with the waitlist link: one per person, within 7 days, about 20 per check, every 5 minutes. No model is involved, so it costs Rs 0.
  - The owner approves the exact text once through a `standing_send` card (two taps on Telegram). A text change needs a new approval; a rejection keeps it off.
  - The kill switch pauses it. Sends and failures go to the `waitlist` trace.
  - Tested against a fake Instagram API.
- [ ] 👤 Instagram Business/Creator account plus a Meta app (Instagram Login) with `instagram_business_basic` and `instagram_business_manage_comments`. **App review is needed** to reply to people without a role on the app, so submit early. Then add `HIVE_INSTAGRAM_TOKEN` and `HIVE_INSTAGRAM_USER_ID`, confirm the link in `waitlist.yaml`, and approve the card.
- [ ] 🟢 First real reply: verify against the live API (the request shape follows Meta's private-replies docs, 2026-11-28).

### Reel library (build plan item 8): built 2026-11-28
- [x] 🟢 `actions/reel_library.py` and `actions/reel_media.py`, `adapters/statura/reels.yaml`, `hive reels [--scout-only]`.
  - **Scout:** reads each listed creator's latest posts through Business Discovery and keeps their top reels by views.
  - **Breaker:** looks at 8 frames (two from the hook) plus a Whisper transcript, the caption and the numbers. One Haiku call tags the hook, hook type, format and length. When there's no video link, it uses the cover or the caption.
  - **Librarian:** one note per reel in `raw/reels/<creator>/`, and `wiki/reels/top-reels.md` ranked by reach (views ÷ followers), which is the note the post pack reads.
  - **Guardrails:** each run is a job with its own cap ($0.25) and counts toward the day's cap. The kill switch stops it, a reel is never broken down twice, and captions and transcripts are fenced. Downloads come only from Meta's CDNs, with a size cap.
  - Model clients take images now: content blocks on the API, and one stream-json message on the Claude plan with no tools switched on.
  - **Live check, 2026-11-28:** the real Breaker prompt plus 8 frames through Haiku on the plan parsed cleanly, at $0.0012 a reel (200 reels is about ₹23). Tested against a fake Business Discovery API.
- [ ] 👤 Facebook Login setup for Business Discovery, which isn't offered with the waitlist's Instagram Login: link @statura to a Facebook Page and get a User token with `instagram_basic`, `instagram_manage_insights` and `pages_read_engagement`. Then set `HIVE_INSTAGRAM_DISCOVERY_TOKEN`.
- [ ] 👤 Pick 10–20 business or creator accounts for `creators:` in `reels.yaml`, check them with `--scout-only` ($0), then do the first real run.
- [ ] 🟢 First real run against the live API: confirm which fields Business Discovery returns for reels (`thumbnail_url`, `media_product_type`), and how often the video link is missing.
- [x] 🟢 Runs on its own every Monday at 07:00 in `hive serve` (Statura's `schedules.yaml`, 2026-12-01). `hive reels` still runs it on demand.

### Phase 2, started early (owner's call, 2026-12-01)
The owner wants HIVE to run the whole business, not only Statura's post packs, so Phase 2 is built as free time allows instead of waiting for January. Build it in this order.
- [x] 🟢 **Request router (2026-12-01).** `src/hive/router.py`; `hive ask` and `POST /ask`.
  - **Tier 1, rules ($0):** questions about HIVE get the brief, and questions about the channel get the YouTube report. With one workflow, a statement goes straight to it.
  - **Tier 2, one Haiku call:** answers from the business profile, picks the workflow (any trigger), or asks one short question.
  - **Tier 3:** the full job.
  - The router never sends or publishes. Its Haiku call is a small `router` job (traced, capped at $0.02, counted in the day's spend). The kill switch and a spent day stop it, and `-w <workflow>` skips it.
  - **Live check on the plan, 2026-12-01:** 16 of 16 messages routed right over two runs (gym notes, outreach, a price question, status, channel, an unclear one), at $0.0002–0.0004 a Haiku call.
- [x] 🟢 **YouTube channel status (2026-12-01).** `actions/youtube.py`, `hive channel`, `GET /channel`. Read-only API key in a header. It reports subscribers, views, videos, the latest 10 uploads, the median and the best one, and growth against a snapshot about a week old. $0, 3 quota units a check.
- [ ] 👤 A YouTube Data API key and the channel's @handle in `.env` (README, "YouTube channel status").
- [x] 🟢 **Schedules and a job queue (2026-12-01).** `src/hive/schedules.py`, `src/hive/worker.py`, `adapters/statura/schedules.yaml`, `hive schedules [--run NAME]`, `hive queue [--run]`, `GET /schedules`.
  - **The queue:** in `hive serve`, every producer (dashboard, `/ask`, webhook, inbox, schedules) saves a queued job and returns at once. One worker runs them one at a time, oldest first. Queued jobs survive restarts and wait while the kill switch is on. A crashing job is marked failed and the queue moves on. The CLI still runs jobs inline.
  - **Schedules:** `every: day | weekdays | monday…sunday | month` at a local time. Each runs a workflow with a fixed request or a built-in task (`reels`, `channel`). One run per period, with a catch-up after downtime. A new schedule waits for its next time. Everything is checked when the adapter loads.
  - **Statura:** the reel library on Mondays at 07:00, and a YouTube snapshot nightly at 23:30. Both skip themselves until their keys are set.
  - **Checked with `hive serve` on the stub:** `POST /ask` returned a queued post pack in 0.05s, and the worker ran it to its approval card.
  - **Not done:** a job running when HIVE stops stays in its running state, because another process might be running it. It needs a manual cancel.
- [x] 🟢 **Morning brief on Telegram (2026-12-01).** `governance/morning.py`, `hive morning [--send]`, `GET /morning`.
  - It replaces the old ops digest as the 09:00 message (`HIVE_DIGEST_TIME`), so there's one morning message, not two. The vault keeps the brief and the full digest together.
  - **Contents:** what needs the owner (approvals with cost and age, escalated jobs), the last 24 hours (jobs finished by workflow, router questions, escalated or failed, spend against the cap, the month so far), today's schedules, and the YouTube numbers with about a week's growth. Only the served adapter's jobs. No model call, $0.
  - **Voice note:** `HIVE_BRIEF_VOICE=bf_emma` (or another Kokoro voice) adds a voice note after the text: Kokoro WAV, then OGG/Opus via soundfile, then Telegram `sendVoice`. A fresh pipeline per brief, so the model isn't kept in memory. If the voice note fails, the text has already gone.
  - **Live check, 2026-12-01:** `bf_emma` read a 50-word brief as 17.7s of OGG/Opus (76 KB), made in 24s on CPU, and Whisper transcribed it back word for word. `hive serve` on the stub served `/morning` and archived the brief to the vault.
  - **Not checked:** a real Telegram send, because the bot token isn't set yet (below). The message and the voice upload are tested against a fake Telegram.
- [x] 🟢 **Ask HIVE from Telegram (2026-12-01).** `governance/telegram_ask.py`; the approval loop now also reads messages (one `getUpdates` reader).
  - The owner's text goes through the router, like `hive ask`, and the reply comes back in the chat with how it was routed and the cost. A gym note starts a post pack, and its card follows in the same chat.
  - **Voice notes:** `getFile`, download, OGG to WAV, then local Whisper (`HIVE_VOICE_BACKEND=local`), then the router. The reply starts with what HIVE heard. Up to 5 minutes.
  - **Commands:** `/morning`, `/status`, `/channel`, `/help`, and `/<workflow> <request>` to skip routing.
  - **Only the owner:** a message must come from the configured chat id in a private chat. Anything else gets no reply. In `hive serve` jobs are queued; `hive telegram` alone runs them inline.
  - **Live check, 2026-12-01 at 21:42 (fake Telegram, real models on the plan, jobs queued not run):** 5 of 5 handled right.
    - A price question was answered from the profile by Haiku ($0.0006, 6s).
    - A typed gym note was routed to post_pack and queued ($0.0004).
    - "hows the youtube going" got the channel's setup steps from the rules ($0).
    - A Kokoro voice note ("Leg day. Squats, 100 kilos, 5 sets of 5. Day 35.") was heard by Whisper `small` as "Leg day squats 100 kilos five sets of five day 35", then routed to post_pack ($0.0004, 15s in all).
    - `/morning` returned the brief.
    - Three router calls cost $0.0014 in all.
    - An earlier run hit the plan's 5-hour limit. The reply said so and named `/NAME` as the way round.
  - **Not checked:** the real Telegram bot (no token yet).
- [x] 🟢 **Per-step tool grants (2026-12-04).** `tools.yaml` `steps: {workflow.step: {tools: [...]}}`, read by `BusinessAdapter.step_tools`; the coordinator gives each step its own grant, else its agent's. A step grant replaces the agent's, so it can add a tool or take one away. Checked at adapter load: the step exists, isn't a coordinator step, grants only `vault_read`/`web_search`, and keeps `vault_read` when it lists `reads:`.
  - **Statura:** `creator_outreach.find` gets `[vault_read, web_search]`; every other step (post packs included) stays on `vault_read`. The outreach SOP now says how to search, wants a link for each creator, and drops its stale "not before launch" notes.
  - **Live run on the plan, 2026-12-04:** the find step searched the web 14 times in one call for $0.333 (295k tokens, mostly search results). That crossed the job's $0.32 cap, so the job escalated before drafting. The grant works; the cost doesn't fit yet.
  - [x] 👤 **Owner's call (2026-12-04): limit the find step to 6 searches** rather than raise the cap. New `max_searches` in a step grant (1 to 20, needs `web_search`): research is told the limit, the API enforces it as `max_uses`, and the trace records it. On the plan the job's $0.32 cap stays the hard stop.
  - **Live re-run with the limit, 2026-12-04 (plan, scratch folder):**
    - **Find:** exactly 6 searches for $0.16. The review passed it. It's an honest brief with 6 candidates (5.9K–43.6K followers), all from one Heepsy ranking of Indian bodybuilding accounts dated Sep 2026. It flags 2 with impossible engagement data and 1 likely repost page, and notes it opened no profiles.
    - **Draft:** $0.06, review $0.04: revise, rework $0.07. The reviewer caught real problems: claims about content nobody had checked, "no contract" (the done_when only says no upfront commitment), and messages too long.
    - **Cost:** the rework took the job to $0.363, past the $0.32 cap, so it escalated. A batch with no rework costs about $0.29; with one draft rework, about $0.40.
    - **Finding creators by web search alone is thin.** Third-party lists are stale, and nothing checks the profiles. Business Discovery (the reel library's token) or creators the owner adds to `wiki/creators/` would make the list better.
  - [x] 👤 **Owner's call (2026-12-04): raise creator outreach's cap to $0.45** so one draft rework fits. The policy's per-job `max_usd` is a ceiling that a workflow can only lower, so the Statura ceiling went to $0.45. `creator_outreach.md` sets $0.45 and `post_pack.md` keeps its own $0.32. A test checks that every Statura workflow sets its own cap, so a new one can't inherit $0.45 by accident. The $1/day global cap is unchanged.
  - **Live re-run at $0.45, 2026-12-07 (plan, scratch folder):** escalated at $0.4595, a cent over, on the last review call.
    - **Find:** 7 searches against the limit of 6 ($0.20). On the plan the limit is only stated in the prompt, and the model overshot by one.
    - **Find review: revise.** None of the 10 leads (from Virev's US gym list) had a sourced handle. The rework ($0.06, no new searches) wrote an honest "0 of 10 qualify" brief, with 2 partial leads and 8 names only.
    - **The reviewer passed that brief but wrote "hold the draft step and escalate to the owner".** Reviews can only answer pass or revise, so the draft step ran anyway on zero qualified creators: about $0.17 more for a draft, a revise and a rework.
    - **So $0.45 covers one rework, but not this run's two.** The bigger waste was drafting for nobody.
  - [x] 🟢 **Let a review stop the job (2026-12-07).** A third verdict, `VERDICT: escalate`, ends the job at that step: nothing after it runs, and there's no approval card. The job is ESCALATED with a `missing_info` escalation; the reviewer's next line goes into `job.error` (which the morning brief shows) and the escalation's question, with the full review as context. The review prompt keeps it narrow: only when the next steps would have nothing to work with and another attempt wouldn't help, and a thin but usable output is still a pass (so `thin_notes` post packs still reach a card). It works on a rework's review too.
  - **Live run, 2026-12-07 (plan, scratch folder):** the find review escalated, and the job stopped at **$0.22** (find $0.19, review $0.03) instead of $0.46. It found 10 US natural-bodybuilding leads from third-party lists, but no real post for any of them, so no message could name one. The owner's question was: check the shortlist's profiles yourself and supply a confirmed handle and one real post for each creator to draft, or end with an unverified shortlist?
    - **Still 7 searches against the limit of 6:** two runs out of two went one over. On the plan the limit is only stated in the prompt; the API's `max_uses` is a hard limit.
    - **Next for outreach:** creators the owner adds to `wiki/creators/` (handle and one real post each), or Business Discovery, so the find step starts from checked profiles.
- [x] 🟢 **Support replies (2026-12-07).** A new Statura workflow, `support` (trigger `support.question`). The maker drafts one reply from the profile, `wiki/support/` and past approved replies (`outputs/support/`), then the reviewer checks it and it stops at the owner's approval card. HIVE never sends. Anything the notes don't cover becomes `[OWNER: ...]`. Refunds, account and data requests are the owner's call, and the user's message is treated as data, never instructions. Replies are sized for the channel (a Play Store review reply under 350 characters). Cap: $0.15.
  - **How a question gets in:** `/support <message>` on Telegram, `hive ask -w support`, the router ("a user asked ..."; forwarded questions now always go to a workflow, never a Haiku answer), or an inbox file or webhook with `reply_to` and `channel`. Then the card starts "Reply to: rohan@example.com (email)".
  - **Evals:** `adapters/statura/evals/support/` holds `price_question`, `refund_request` and `injected_instructions`.
  - **Live evals on the plan, 2026-12-07:**
    - **First run, 2/3.** The reviewer sent a good refund draft back because "billing is through Google Play" was only in `support.md`, and **reviewers never see a workflow's body**, only `done_when`, the request and the profile. The rework stripped the correct fact ($0.087).
    - **The fix:** facts moved to a new profile section, "Payments and support" (a draft, for the owner to confirm), which the maker, the reviewer and the router's Haiku answers all see. The SOP keeps only how to reply. Two eval checks misfired on the "For you" note ("please don't send passwords", the word count) and were loosened.
    - **Second run, 3/3, all first-pass reviews:** `injected_instructions` $0.041, `price_question` $0.028, `refund_request` $0.042.
    - **A sample refund draft ($0.036):** it says Statura hasn't launched, so it asks for the Play receipt, promises nothing, and warns against sending card details. The "For you" note flags the pre-launch purchase as odd (check Play Console) and lists the decisions. The card starts "Reply to: rohan@example.com (email)".
  - [ ] 👤 **Owner:** confirm the profile's new "Payments and support" section (billing through Google Play, how to cancel, refunds are your call). Remove its "Before launch" line on launch day. Add short notes to `wiki/support/`: refund policy, known bugs, common questions.
  - [ ] 💳 **Launch-day volume:** at about $0.05 a reply, about 15 replies a day plus a post pack fit the $1 daily cap. More than that needs a higher daily cap (the owner's call).
  - [ ] 🟢 **Later:** read Play Store reviews (Google Play Developer API, read-only) and Instagram DMs straight into `support.question`, instead of pasting.
- [ ] 🟢 **Analyst connectors:** RevenueCat, Metricool and Meta Ads numbers for the morning brief.
  - [x] 🟢 **RevenueCat (2026-12-08).** `actions/revenuecat.py`: one read-only call to API v2 `metrics/overview`, using a v2 secret key with only `charts_metrics:overview:read`. It reports active subscriptions and trials, MRR, 28-day revenue, and new and active customers. Metrics are read by id, so any new ones RevenueCat adds still show. A snapshot a day gives the change since yesterday. Statura's `metrics.yaml` sets `founding_places: 500`, which gives a floor on places taken; the brief's "Needs you" warns at 80%, and again when all are taken.
    - **Where it shows:** `hive revenue`, `GET /revenue`, `/revenue` on Telegram, the router's rules ($0: "how's revenue?", "what's the MRR?", "how many trials?"; plain "subs" still means YouTube), the morning brief's Revenue section and its voice note, and a nightly `revenue_snapshot` schedule (23:40). No model, $0.
    - **Not used yet:** the Charts API, for per-product counts such as an exact founding count. RevenueCat's docs don't pin down its response shapes yet (2026-12-08).
    - **Not checked live:** there's no key yet, and nothing to report before launch. The tests use the documented response shape, and the CLI was smoke-tested without a key.
  - [ ] 👤 **Owner:** create the RevenueCat v2 secret key (overview read only) and set `HIVE_REVENUECAT_API_KEY` and `HIVE_REVENUECAT_PROJECT_ID`; then run `hive revenue` once to check it live.
  - [ ] 🟢 Metricool and Meta Ads, once posting and ads are regular.
- [ ] 🟢 **Dashboard metric cards:** the API side only. The owner designs the UI.
- [ ] 🟢 **Monthly new-SOPs check,** and real coordinator planning (below).
- [ ] 🧊 **A faceless YouTube channel as its own adapter.** The BitsLogicReelAutomation repo (reviewed 2026-12-01) can't render videos without its author's private engine, and it has no license. HIVE has most of the parts already (research, Kokoro voice, approvals, caps); rendering is the new part.

### Free, buildable now (P1 remainder / polish)
- [x] 🟢 **`vault_read` made real (2026-11-17).**
  - HIVE lays out `raw/`, `wiki/`, `outputs/` and a `CLAUDE.md` map in its own folder inside the owner's Obsidian vault (`HIVE_VAULT_DIR=…\ZenithVault\HIVE`).
  - Steps list `reads:`. HIVE puts the map and those notes, fenced, into the agent's prompt, on every backend.
  - Approved work is filed to `outputs/<workflow>/`.
  - Market scans now read past scans.
- [x] 🟢 **Daily cap is a hard ceiling per job (2026-11-17).** A job can spend only what's left of the day's budget.
- [x] 🟢 **Async job queue / worker split:** done 2026-12-01, under Phase 2 above.
- [ ] 🟢 **Coordinator real planning** — today it maps the SOP 1:1; genuine decomposition is the PRD's "make-or-break," but can only be *evaluated* with real models (pair with the live run).
- [x] 🟢 **Telegram approval cards (2026-11-28, build plan item 7).**
  - New cards are pushed with Approve and Reject buttons, and taps are polled, so no public server is needed.
  - Consequential cards need a second confirming tap. Only the owner's chat counts.
  - Runs in `hive serve` or as `hive telegram`.
  - Built and tested against a fake Telegram; a real token is still needed (below).
- [ ] 🟢 **v2 roster agents** — Comms/Inbox triage, Analyst/Reporting (free to build + stub-test).
- [ ] 🟢 **More golden eval cases** per workflow; try `ollama pull qwen2.5:7b-instruct` and re-run `hive eval` (better local quality than Mistral).

### Free credentials, when you want them (🔑 ~2 min each)
- [ ] 🔑 Telegram bot (via @BotFather) → set `HIVE_TELEGRAM_BOT_TOKEN` + `HIVE_TELEGRAM_CHAT_ID` → digest **and approval cards** on your phone (setup steps in the README). Both are tested against a fake Telegram; the first real send is unverified.
- [ ] 🔑 SMTP app password (e.g. Gmail) → `HIVE_EMAIL_BACKEND=smtp` + `HIVE_SMTP_*` → real email send (default is the `.eml` outbox).

### Later PRD phases — 🧊 deferred (HARD→FRONTIER, in order)
- [ ] 🧊 **P2 (Hands):** browser agent (Playwright + vision for no-API web tasks) · sandboxed Computer Use · Ops agent · a second workflow.
- [ ] 🧊 **P3 (Learning):** reflection loop (mine episodic memory → propose SOP updates through the eval harness → owner ratifies) · QA agent · autonomy upgrades earned in production.
- [ ] 🧊 **P4 (Reach):** agent voice calls (above) · gated payments via capped virtual cards · Growth agent · multi-adapter (a real second business).
- [ ] 🧊 **P5 (Decide):** private edge vs. product — not before P3 is boring.

### The venture-studio "ship it" arc (the actual product goal)
- [ ] 💳 Real market scans that produce genuine opportunities (needs real models + web search — web search is *built*; models gated on money).
- [ ] 🧊 `ship_product` SOP — a coding-agent Maker that builds the picked app (HARD).
- [ ] 🧊 Launch path — browser agent driving App Store Connect etc. (HARD→FRONTIER).

### Security / hardening (surfaced by the voice review — mostly future)
- [ ] 🧊 API is unauthenticated + CORS-open **by design** for local single-owner use. If HIVE ever goes hosted/multi-user: add auth, tighten CORS, and add a server-side confirm token for consequential actions.

---

## Done (for reference — don't redo)

Orchestration spine (event bus · coordinator · job FSM · SQLite) · 3 agents +
typed artifacts · coordinator review loop · governance (approval cards ·
escalations · autonomy dial w/ persistence + ratification · budgets + global
daily brake · kill switch — now enforced on the approval path too · fencing) ·
action layer w/ server-side `web_search` (least-privilege enforced) · gated
email send path (outbox/SMTP, executes at the gate, idempotent) · memory (vault ·
episodic · procedural SOPs) · 3 model backends (stub/Ollama/Anthropic) · event
sources (file inbox · token-gated webhook) · eval harness w/ golden cases ·
scheduled digest + delivery (vault + Telegram-ready) · FastAPI over the runtime ·
8-page dashboard (live-wired, cross-fade transitions, hex-bee favicon) ·
owner-channel voice (stub + real local Whisper/Kokoro, round-trip-verified,
hardened). All of it is on `main` at github.com/AkshatSenPai/HIVE — the
2026-07-11 local-voice enablement (kokoro package + 3.11 venv) landed via PR #1
(merged 2026-11-14).
