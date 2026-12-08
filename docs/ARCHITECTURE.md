# HIVE — Base Architecture & Design Decisions

*2026-07-06 · companion to HIVE PRD v0.2 · covers the P0 base only*

## What this base is

The P0 spine from PRD §12, runnable end-to-end today with a stub model:

```
Event ──▶ EventBus ──▶ Coordinator ──▶ Job (FSM, SQLite)
                          │  plan-as-artifact from the SOP
                          ├──▶ Research ─▶ Brief ┐
                          ├──▶ Maker ────▶ Draft ┼─▶ Deliverable
                          │                      │
                          └── PolicyGate ────────┴─▶ ApprovalCard ─▶ owner
                                                        (CLI for P0)
   every model call: KillSwitch → Budget → ModelClient(routing) → Trace
```

## Decisions taken (PRD §17 open questions)

| Question | Decision | Why |
|---|---|---|
| Same repo as Zenith? | **Clean split.** | Zenith is the parts bin, not a dependency; lifting patterns beats importing code. Revisit if a shared `zenith-core` lib emerges. |
| Claude Agent SDK vs hand-rolled coordinator? | **Neither hardcoded.** Agents talk to a `ModelClient` protocol; the hand-rolled loop is ~50 lines. The Agent SDK can be evaluated later by writing one more `ModelClient`/runtime impl without touching agents. |
| MCP-first how far? | Deferred to the action layer (P1/P2). `tools.yaml` reserves the mount point; only least-privilege tool *names* exist today. |
| Jobs DB | **SQLite**, isolated behind `JobStore`. Postgres swap stays local to one file. |
| Which business is adapter #1? | Two placeholders prove neutrality: `adapters/example` (inbound lead → proposal, the PRD's agency example) and `adapters/venture-studio` (owner-initiated market scan → shortlist → owner picks — the intended primary use). Real adapter = rewrite 5 files, no core changes. |
| Language/stack | Python 3.11+ / pydantic v2 / pyyaml. Two runtime deps; `anthropic` is an optional extra. |

## Module map (PRD § → code)

| PRD concept | Code | Status |
|---|---|---|
| Event bus (§4) | `events/bus.py` + `events/sources.py` | in-process pub/sub. Producers: manual (CLI/UI), **file inbox** (`<data_dir>/inbox/`, archive/quarantine, `hive watch` or auto with `hive serve`), **webhook** (`POST /events`, token-gated, off by default). **Schedules** (`schedules.py`, 2026-12-01): an adapter's `schedules.yaml` starts workflows or built-in tasks on a timer. Email bridge still pending |
| Job queue (build plan Phase 2, 2026-12-01) | `runtime.py` (`enqueue`, `run_queued`) + `worker.py` | off by default (CLI and tests run jobs inline). `hive serve` starts one worker thread and switches the runtime to queueing: producers save a `queued` job (persisted in the jobs DB) and return; the worker runs due schedules, then queued jobs oldest first, one at a time, under the runtime lock. Holds while the kill switch is on; a crash fails that job and the queue moves on; another adapter's queued jobs are left alone |
| Request router (build plan Phase 2, 2026-12-01) | `router.py` (+ `actions/youtube.py`) | `hive ask` / `POST /ask`. Three tiers, cheapest first: rules with no model (brief, YouTube channel report, the only workflow), one Haiku call (answer from the profile, pick any workflow by name, or ask one question), then the full job via `Runtime.start_workflow` (reaches a workflow even when two share a trigger). Never sends or publishes; the Haiku call is a `router` job, so it's traced, capped ($0.02) and counted in the day's spend. The voice widget's own intent routing in `web/hive-voice.js` could call `/ask` later |
| Coordinator (§4) | `agents/coordinator.py` | plan derived 1:1 from SOP + planner sanity-check; free planning waits for eval maturity. Reviews every specialist output vs `done_when` with bounded rework → escalate; the reviewer can also stop the job for the owner (`VERDICT: escalate`) (see simplification 4) |
| Job queue/FSM (§4) | `jobs/` | explicit states, illegal transitions raise, SQLite persistence |
| Specialists (§5) | `agents/research.py`, `agents/maker.py` | stub-model ready; roster registered in the Coordinator |
| Typed artifacts (§9) | `artifacts.py` | Brief/Draft/Plan/Deliverable/Escalation — the only handoff currency |
| Approval cards (§3.1) | `governance/approvals.py` | artifact + reasoning + cost + effects; CLI render |
| Digest (§3.2) | `governance/digest.py` + `governance/delivery.py` | jobs/spend (incl. today-vs-cap)/approvals/stuck/**improvement proposals** (earned autonomy upgrades + `hive ratify`). Archived daily with the morning brief |
| Ask from Telegram (build plan Phase 2, 2026-12-01) | `governance/telegram_ask.py` (+ `governance/telegram.py`) | the owner's messages in the bot's private chat go through `Runtime.ask` (the router) and are answered in the chat; voice notes go `getFile` → download → OGG to WAV → local Whisper → router; `/morning`, `/status`, `/channel`, `/help`, `/<workflow> <request>`. One `getUpdates` reader for taps and messages; anyone but the owner, or a group, gets no reply |
| RevenueCat connector (build plan Phase 2 analyst connectors, 2026-12-08) | `actions/revenuecat.py` + `router.py` (`revenue` route) + `governance/morning.py` + `schedules.py` (`revenue` task) | One read-only call, API v2 `GET /projects/{id}/metrics/overview` (v2 secret key with only `charts_metrics:overview:read`, Bearer header). Metrics read by id; unknown ones listed under the API's name. One kv_state snapshot a day (`revenuecat_history:<project>`) gives the change since the last earlier day, same currency only. `metrics.yaml` `founding_places` (Statura: 500) gives a floor on founding places taken (active subscriptions), and the brief's "Needs you" warns at 80%. `hive revenue`, `GET /revenue`, `/revenue` on Telegram, router rules (narrow: plain "subs" stays YouTube, "how much is the subscription?" stays a profile question). No model, $0. The Charts API (per-product counts) isn't used: its response shapes aren't documented well enough yet |
| Morning brief (build plan Phase 2, 2026-12-01) | `governance/morning.py` + `governance/delivery.py` | the daily message (`digest_time`, default 09:00 local) from `hive serve`: needs-you, the last 24 hours, today's schedules, Revenue (RevenueCat), YouTube. The served adapter's jobs only; no model, $0. Sinks: the vault (brief + full digest, `digests/YYYY-MM-DD.md`) always, Telegram when BotFather creds are set, plus a Kokoro voice note (`HIVE_BRIEF_VOICE`, OGG/Opus via `sendVoice`) |
| Escalations (§3.3) | `governance/escalation.py` + `Escalation` artifact | stop-and-ask path wired through budget blowouts |
| Autonomy dial (§3) | `policy/autonomy.py` | L0–L3, streak tracking, owner-ratified upgrades, rejection resets |
| Gates (§11.1) | `policy/gates.py` | send/spend/publish/contract/live_settings; **spend never opens** |
| Budgets + kill switch (§10, §11.7) | `policy/budgets.py` | steps/tokens/$ caps, pause-and-escalate, global switch |
| Injection fencing (§11.2) | `fencing.py` | wraps all trigger payloads before prompts; escape attempts neutralized |
| Memory fabric (§4) | `memory/` | semantic vault (path-safe; lays out `raw/` `wiki/` `outputs/` + a `CLAUDE.md` map, never overwriting; owner's setup: `ZenithVault/HIVE`), vault context for steps' `reads:` + filing approved work (`vault_context.py`), episodic queries over jobs DB, procedural SOP loader |
| Multi-model routing (§9) | `agents/model.py` | tiers: planner → Opus 5.5, specialist → Sonnet 5.5, extractor → Haiku 5.5, frontier → Fable 5.2 (owner-gated); adaptive thinking on, effort set per tier. Four backends: `stub` ($0, canned), `ollama` ($0, real local inference — dev/free tier; no server-side tools), `claude_code` (real Claude models through the `claude` CLI on the owner's Claude plan — headless `--safe-mode`, granted tools only, API keys stripped; spend = Claude Code's API-equivalent cost), `anthropic` (live API, paid). `claude_code` and `anthropic` share routing and effort, so plan → API is one setting. A backend that can't run the call (CLI missing, plan limit, timeout) raises `ModelUnavailable` → the job escalates (`model_unavailable`) |
| Action layer (§4) | `actions/registry.py` | server-side tools only for P0 — `web_search` (Anthropic-hosted, max_uses-capped); least privilege enforced at the agent chokepoint |
| Support replies (build plan Phase 2, 2026-12-07) | `adapters/statura/workflows/support.md` + `agents/coordinator.py` (`_gate_or_finish`) + `router.py` | A plain SOP: maker drafts from the profile, `wiki/support/` and `outputs/support/` (past approved replies), then the owner's checkpoint; HIVE never sends. Trigger `support.question` from the inbox or webhook (the user's message in fenced `raw_context`), or the owner pastes it (`/support`, `-w support`, or the router: forwarded questions are a workflow, never a Haiku "answer"). A non-send card with `reply_to` starts "Reply to: ..." (sanitized to one line). Facts (billing, cancelling) live in `profile.md`, not the SOP: reviewers see `done_when`, the request and the profile, never an SOP's body, so a fact stated only in the SOP got a good draft sent back (live, 2026-12-07) |
| Per-step tool grants (build plan Phase 2, 2026-12-04) | `adapter.py` (`step_tools`, `step_max_searches`, `_check_tools`) + `agents/coordinator.py` | `tools.yaml` `steps: {workflow.step: {tools: [...], max_searches: N}}` replaces the agent's grant for that one step (add or remove); checked at adapter load. `max_searches` goes through `Agent.ask_model` to the client: the API sets web_search's `max_uses`, the research prompt states it, the trace records it. Statura: only `creator_outreach.find` searches, at most 6 times |
| Owner voice (§3, P4 pulled fwd) | `voice/backends.py` + `api` `/voice/*` `/brief` + `web/hive-voice.js` | hands-free owner channel: Whisper STT + Kokoro TTS behind a `stub`/`local` backend (mirrors model backends); floating browser widget (push-to-talk, intent routing, approval-review with read-back+confirm). Agent phone-calls still deferred. Spec: `docs/superpowers/specs/2026-07-08-hive-voice-design.md`. Hardened via an adversarial review (see below). |
| Traces (§9) | `observability/trace.py` | JSONL per job; tokens + $ on every model call |
| Adapters (§6) | `adapter.py` + `adapters/example/` | profile/workflows/tools/policies/metrics |
| SOPs (§7) | `memory/procedural.py` | YAML frontmatter (machine contract) + markdown body (intern-readable instructions) |

## Deliberately NOT built (and why)

Per PRD phasing — these queue behind pilot reliability:

- **Eval harness (§9)** — next build after the base; nothing about the SOP
  ladder (simulation → shadow → gated) works without it.
- **Action layer** (MCP tools, browser agent, computer use, voice, payments) —
  P1/P2+. Today the only "action" is producing artifacts; the gated `send`
  step is where the first real tool lands.
- **Reflection loop** — P3, FRONTIER; ship late, evaluate hard.
- **Telegram/dashboard delivery** — approval cards render in the CLI; extra
  channels are delivery mechanisms, not architecture.
- **Sub-swarms, QA/Finance/Growth agents** — after the static roster is boring.

## HTTP API (added 2026-07-06)

`src/hive/api/app.py` — a thin FastAPI layer over `Runtime`/`JobStore`, the
surface the frontend consumes (the CLI and API are peer front-ends over the
same core; no business logic in either). One long-lived `Runtime` per server
process keeps the in-memory autonomy dial consistent across requests; the
SQLite store persists everything else. Endpoints mirror the CLI verbs (jobs,
approvals, digest, trace, killswitch) and are documented live at `/docs`
(OpenAPI). CORS is dev-open; `check_same_thread=False` on the store lets the
threaded server share one connection (fine for a single owner; revisit for
concurrency). Run with `hive serve`.

**Frontend delivery (decided 2026-07-06):** the UI is a static export from the
Claude Design app — a single self-contained `index.html`. It's served
**same-origin** by the API: `create_app` mounts `web/` (config `web_dir`) at
`/` via `StaticFiles(html=True)`, registered **after** all API routes so it
can never shadow an endpoint (test: `test_static_ui_served_without_shadowing_api`).
Consequences: one process (`hive serve`) serves both UI and JSON at one URL,
the frontend's JS uses relative paths (no CORS in practice — the open CORS
policy only matters if the UI is ever hosted on a different origin), and
swapping in a new design is dropping a file. A plain placeholder lives at
`web/index.html` and doubles as the fetch-pattern reference; it's overwritten
by the real export. The static mount is conditional — no `index.html`, no
mount, `/` 404s, API unaffected (test: `test_no_ui_when_absent`).

## Approval-path safety (hardened 2026-07-08, from the voice review)

An adversarial multi-agent review of the voice code surfaced two safety holes
that were **not** voice-specific and are now fixed in `resolve_approval`:

1. **Kill switch now blocks decisions.** Previously the kill switch was only
   checked at the model-call chokepoint (`ask_model`); an approval that runs a
   `send` executes email directly (no model call), so an engaged emergency stop
   did **not** block it. `resolve_approval` now raises `DecisionRefused` (API
   409) while the switch is engaged, and `_execute_send` re-checks (covers the
   earned-L2 auto path). This matches the dashboard's "decisions are held while
   paused" promise.
2. **Decisions are idempotent.** `resolve_approval` refuses a card that isn't
   `PENDING` — a retry / double-click / stale voice re-approve can no longer
   run a consequential action (duplicate send) twice.

Client-side, the voice widget's confirm gate was tightened: `isYes` is
affirmative-only and any negation vetoes it (so "no, don't do it" can't satisfy
a read-back), `decision` checks reject before approve and blocks approve on any
negation, the push-to-talk start/stop race (hot-mic) is guarded, and a failed
decision POST is never announced as success. **Note (by design, not a bug):**
the read-back+confirm is a voice-UX safeguard against mishearing, enforced
client-side — the server invariant remains "approve = the owner decided" (same
as the dashboard's one-click approve). A server-side confirm token would be
inconsistent with the dashboard flow; the local single-owner API is
unauthenticated by design. Revisit if HIVE ever becomes multi-user/hosted.

## Known P0 simplifications (intentional, tracked)

1. ~~Artifacts live in memory only.~~ **Fixed 2026-07-06:** artifacts now
   persist to an `artifacts` table (`store.save_artifact` / `list_artifacts`),
   so `GET /jobs/{id}` serves produced briefs/drafts/shortlists. The
   Coordinator still keeps an in-memory copy for same-run preview.
2. ~~Autonomy dial not persisted.~~ **Fixed 2026-07-06:** the dial round-trips
   through a `kv_state` table (loaded at Coordinator init, saved on every
   owner decision); `upgrade_threshold` now comes from policies.yaml.
3. **Event bus is synchronous/in-process** — partially addressed 2026-07-06:
   real producers now exist (file inbox watcher thread + webhook endpoint),
   serialized through a shared runtime RLock, so concurrent sources are safe.
   Jobs still run inline on the producing thread (a slow live-model job blocks
   that producer until done); a real queue/worker split comes when that hurts.
   Subject lines from external sources are sanitized but reach prompts
   un-fenced — bodies are the fenced channel; keep real content in bodies.
4. ~~Coordinator "review" is a placeholder.~~ **Fixed 2026-07-06:** the
   coordinator now reviews every specialist output against the SOP step's
   `done_when` immediately after production (review-before-consumption — a
   bad brief is caught before the maker uses it). Verdict protocol:
   `VERDICT: pass|revise` + actionable feedback; revise → the specialist
   reruns with the feedback injected; capped by `policies.review.max_reworks`
   (default 1); exhaustion → ESCALATED (never accept-by-exhaustion).
   **`VERDICT: escalate` (2026-12-07)** ends the job at that step with a
   `missing_info` escalation: for when the steps after it would have nothing
   to work with (a live outreach brief found 0 qualifying creators, the
   reviewer passed it while asking to escalate, and drafting for nobody cost
   about $0.17). The reviewer's next line becomes `job.error` and the
   escalation's question. A thin but usable output is still a pass. Every
   attempt is persisted for audit. Unparseable verdicts fail OPEN but are
   traced as `unparsed` — review is a net, not a wall; revisit this choice
   when live-model verdict formatting proves reliable. Review can be disabled
   per adapter (`review.enabled: false`). Note: reviews add one planner-tier
   call per specialist step (~doubles per-job calls) — that's the PRD's
   intended design, and the cost shows up honestly in traces and evals.
   An adapter can move reviews to a cheaper tier with `review.tier`
   (`planner`, `specialist` or `extractor`; checked when the adapter loads,
   and `frontier` is refused). Planning stays on the planner tier. Statura
   reviews on Sonnet (2026-11-29), because Opus reviews were about 44% of a
   post pack's cost. The planner's fit check ("does this SOP fit the
   trigger?") is kept on the plan, but nothing acts on its answer yet, so
   `planning.fit_check: false` switches it off. Statura does (2026-11-30),
   so a post pack makes no Opus calls.
5. ~~Global daily budget not enforced.~~ **Fixed 2026-07-06:** before a job
   runs, the day's spend (UTC, from the jobs DB) is checked against
   `budgets.global_daily.max_usd`; at/over the cap the job is refused at
   QUEUED → ESCALATED with zero model calls, and the owner is asked to raise
   the cap or wait. `/system` reports `spend_today_usd` vs the cap.
6. **`AnthropicModelClient` is minimal** — non-streaming; effort sent
   explicitly per tier (`DEFAULT_EFFORT`, set to each model's API default —
   untuned until real evals run); handles server-tool `pause_turn`
   continuations (guarded). A refusal (`stop_reason: "refusal"`) raises
   `ModelRefusal`: the call's tokens are still charged, and the job escalates
   to the owner (`model_refusal`) — no automatic fallback to another model. Add streaming
   for long outputs and structured outputs (`output_config.format`) when the
   Maker produces schema'd artifacts via LLM. **Still never exercised against
   the live API** — first `HIVE_USE_LLM=1` run may need a tweak.
7. **Action layer is server-side-only.** `web_search` works through the model
   call itself. A browser agent needs a tool-use execution loop that doesn't
   exist yet.
   - `vault_read` (2026-11-17) is not a model tool. A step lists notes
     (`reads:` in the SOP), and HIVE builds the prompt section itself
     (`memory/vault_context.py`): the map, then each note fenced, newest
     first, at most 30k characters in total and 8k per note. It only runs
     for agents granted `vault_read`, works on every backend, and the
     result is traced as `vault_read`.
   - Approved work is filed to `outputs/<workflow>/<date>-<job>.md` (traced
     `output_filed` / `output_not_filed`).
   - Email send runs at the approval gate.

## The venture-studio arc (owner's primary use case)

"Ask HIVE for viable apps → pick one → ship it to the App Store" decomposes
into stages with very different difficulty tags:

| Stage | Workflow | Needs | Tag |
|---|---|---|---|
| Market scan → ranked shortlist → owner picks | `market_scan` (built) | web_search tool for live signals (P1) | PROVEN |
| Validate pick (landing page, waitlist) | future SOP | publish gate + one web deploy tool | HARD |
| Build the product | future `ship_product` | Maker with code tools / coding-agent runtime | HARD |
| Launch (App Store / Play / web) | future SOP | browser agent (App Store Connect), spend gates (dev accounts, domains) | HARD→FRONTIER |

The architecture is unchanged across all four — each stage is an SOP plus
action-layer tools, gated like everything else. Build them in order; don't
start `ship_product` until scans are producing picks worth building.

## Suggested build order from here

1. ~~HTTP API for the frontend~~ — **done 2026-07-06** (`hive serve`).
2. ~~Web search tool for Research~~ — **done 2026-07-06** (server-side
   `web_search` via the action registry; venture-studio grants it to
   research; least privilege enforced + traced).
3. ~~Dial persistence~~ — **done 2026-07-06** (kv_state).
4. ~~Global daily budget brake~~ — **done 2026-07-06.**
5. ~~Eval harness~~ — **done 2026-07-06** (`hive eval`): golden cases in
   `adapters/<biz>/evals/**/*.yaml`; structural checks on any backend,
   content checks on real backends only (skipped-not-faked on stub);
   history appended to `<data_dir>/evals/history.jsonl`; CI-friendly exit
   code. Ollama backend added same day — free real-generation evals.
6. **First live-model run** — exercise `AnthropicModelClient` for real
   (needs an API key, deferred until budget exists): one market scan
   end-to-end, verify search results, spend attribution, pause_turn path.
7. ~~First real send path~~ — **done 2026-07-07** (`actions/email.py`).
   The send executes AT THE GATE, never inside an agent — no prompt loop ever
   holds a send capability, so prompt injection cannot reach it. Semantics:
   **Approve** = HIVE emails the latest Draft to `job.context.reply_to`
   (missing recipient → FAILED loudly, warned on the card up front);
   **Edit** = job completes, HIVE sends nothing (owner takes it manual);
   **Reject** = cancelled. Earned **L2** on a non-checkpoint send step
   auto-sends with an audit trace — the dial's promise, live. Backends:
   `outbox` (default, $0 — real .eml files in `<data_dir>/outbox`, open them
   in a mail client) and `smtp` (stdlib, STARTTLS; any provider — a free
   Gmail app password works). SMTP is tested against a mock; first real
   delivery unverified until creds exist.
8. ~~Inbox/webhook event source~~ — **done 2026-07-06**: file inbox
   (`hive watch`, auto-started inside `hive serve`) + token-gated
   `POST /events`. An email bridge = anything that saves messages into the
   inbox dir; native IMAP polling can come later if needed.
9. ~~Digest on a schedule + Telegram delivery~~ — **done 2026-07-06**:
   `DigestScheduler` thread in `hive serve` (once per local day, kv-guarded
   across restarts, manual `hive digest --send` / `POST /digest/send` counts
   as the day's send). Sinks: vault archive always; Telegram dormant until
   `HIVE_TELEGRAM_BOT_TOKEN` + `HIVE_TELEGRAM_CHAT_ID` are set (bots are free
   via @BotFather — the sink is built and tested against a mocked API; first
   real send unverified until creds exist). Approval-card *push* delivery to
   Telegram (not just the digest) is a later addition.
10. **`ship_product` SOP** — only after scans are boring (see the arc above).
