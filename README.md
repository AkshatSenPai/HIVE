# HIVE

An operating system for running a business with AI agents: a coordinator
plans, specialist agents execute, the owner governs through approvals,
digests, and escalations. The business itself plugs in as an **adapter** —
HIVE core stays business-agnostic.

This repo is the **P0 base**: the orchestration spine (event bus → coordinator
→ job FSM), the three-agent pilot roster (Coordinator, Research, Maker),
budgets + kill switch, the approval/escalation/digest surfaces, external-content
fencing, JSONL traces, and one example adapter. See
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how it maps to the PRD and
what comes next.

## Quick start

```powershell
# from the repo root
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

pytest                 # prove the spine works
hive eval              # run the adapter's golden eval cases (free, offline)
hive demo              # inbound-event workflow: lead email -> proposal -> approval card
hive approvals         # see the approval card the demo produced
hive approve <card_id> # finish the job
hive morning           # the morning brief: what's waiting, the last 24 hours, today
hive digest            # the full ops digest
hive trace <job_id>    # full replayable trace

# owner-initiated workflow (second adapter, zero core changes):
hive -a adapters/venture-studio ask "Search the market for viable apps we can make"
hive -a adapters/venture-studio approve <card_id>   # = "build this one"

# Statura, the real business (Phase 1 pilot): gym notes -> reel script, caption, hashtags
hive -a adapters/statura ask "Push day. Bench 70kg x 5 x 3, a PR. Day 34 of the arc."
hive -a adapters/statura approve <card_id>   # filed to the vault's outputs/post_pack; you film and post

# questions get answered, not turned into jobs (see "Asking HIVE" below)
hive -a adapters/statura ask "How's the channel going?"
```

### Asking HIVE (the request router)

`hive ask` (and `POST /ask`, and messages to the Telegram bot) takes anything
you'd say to HIVE and uses the cheapest path that can handle it:

1. **Rules, no model, $0.** A question about HIVE ("status", "what's
   pending?") gets the brief. A question about the YouTube channel ("how's the
   channel going?", "how many subs this week?") gets the channel report. A
   question about the app's money ("how's revenue?", "what's the MRR?") gets
   the RevenueCat report. If the business has only one workflow, a plain
   statement goes straight to it.
2. **One Haiku call, about $0.0003.** It answers a simple question from the
   business profile ("is the founding price ₹1,499?"), picks the workflow (gym
   notes → `post_pack`, "find 10 creators" → `creator_outreach`, "a user
   asked ..." → `support`), or asks you one short question when it can't tell.
3. **A full job.** The workflow runs as before and stops at its approval card.

The router never sends or publishes anything. Its Haiku call is filed as a
small `router` job, so it's traced and counts toward the daily cap. To skip
routing, name the workflow: `hive ask -w post_pack "<notes>"`, or
`/post_pack <notes>` on Telegram.

### Schedules and the job queue

**The queue.** `hive serve` runs one background worker. From then on, a
job started from the dashboard, `POST /ask`, the webhook, the inbox or a
schedule is saved as `queued` and the request returns at once. The worker runs
queued jobs one at a time, oldest first, so a three-minute post pack no longer
holds up whatever started it. The queue lives in the jobs database, so queued
jobs survive a restart. While the kill switch is on, they wait. The CLI still
runs jobs straight away; `hive queue` lists queued jobs and `hive queue --run`
runs them without the server.

**Schedules.** An adapter can list work to start on a timer in
`schedules.yaml`, either a workflow with a fixed request or a built-in task:

```yaml
schedules:
  - name: reel_library
    every: monday          # day | weekdays | monday ... sunday | month
    at: "07:00"            # local time
    task: reels            # tasks: reels (reel library), channel (YouTube snapshot)
  - name: monthly_scan
    every: month
    at: "09:00"
    workflow: market_scan
    subject: "Scan the market for apps we could build"
```

- Each schedule runs once per period (day, week or month), at the first check
  after its time. One missed while HIVE was off runs once when HIVE is back.
- A schedule HIVE hasn't seen before waits for its next time instead of
  running at once.
- The kill switch holds every schedule until it's released.
- Workflow runs are ordinary jobs, with their caps and approval cards.
- A mistake in the file stops HIVE when it loads, instead of a schedule
  silently never running.

Statura's schedules: the reel library every Monday at 07:00, and a YouTube
snapshot every night at 23:30, so channel growth is measured even on days
nobody asks. Both skip themselves until their keys are set.

`hive schedules` lists them, with the next and last runs. `hive schedules --run
NAME` runs one now, and its regular run still happens. `GET /schedules` returns
the same list.

### YouTube channel status

`hive channel` (or asking about the channel) reports subscribers, views and
videos, the latest 10 uploads with their views, the median and the best one,
and growth since a check about a week earlier (HIVE keeps one snapshot a day).
It's read-only: a plain API key, no sign-in, so HIVE can't upload, comment or
change anything. No model runs, so it's $0. A check uses 3 of the free 10,000
daily quota units.

1. In [Google Cloud Console](https://console.cloud.google.com), create a
   project, enable **YouTube Data API v3**, and create an **API key**
   (Credentials → Create credentials → API key). Restrict it to YouTube Data
   API v3.
2. Add to `.env`:
   ```
   HIVE_YOUTUBE_API_KEY=<key>
   HIVE_YOUTUBE_CHANNEL=@yourhandle    # or the channel id, UC...
   ```
3. `hive channel`. HIVE sends the key in a header, never in a URL.

### RevenueCat (subscriptions and revenue)

`hive revenue` (or `/revenue` on Telegram, or asking "how's revenue?", "what's
the MRR?", "how many trials?") reports the numbers on RevenueCat's Overview:
- active subscriptions and trials;
- MRR and the last 28 days' revenue;
- new and active customers.

It also shows the change since the last day checked, and for Statura how many
of the 500 founding places are taken. The morning brief has a Revenue section,
and once 80% of the founding places are taken it says so under "Needs you".

It's one read-only call to RevenueCat's API v2 (`metrics/overview`). No model
runs, so it's $0. A nightly schedule (`revenue_snapshot`, 23:40) saves the
day's numbers, so the morning shows yesterday's change.

The founding count is a floor: everyone subscribed now took a place, and
anyone who cancelled took one too, so the real number is at least this.

1. In RevenueCat, open the project's **API keys** and create a **secret API
   key** for **API v2**. Give it only **Charts & metrics → overview: read**,
   and no access to anything else, so HIVE can read these numbers and nothing
   more.
2. Add to `.env`:
   ```
   HIVE_REVENUECAT_API_KEY=<the v2 secret key>
   HIVE_REVENUECAT_PROJECT_ID=proj_...   # from the dashboard URL
   HIVE_REVENUECAT_CURRENCY=USD          # optional; RevenueCat converts (e.g. INR)
   ```
3. `hive revenue`. HIVE sends the key in a header, never in a URL, and never
   shows it in an error. An error says what to fix: the key (401), its
   permission (403), the project id (404) or a rate limit (429).

### Voice (local, optional — owner channel)

Owner-channel voice defaults to a **stub** (canned transcript + a tone), so
everything above runs with no models. For **real** local voice — `faster-whisper`
(STT) + `kokoro` (TTS), the same stack as Zenith, $0 and offline — use a
**Python 3.11** venv (kokoro/spacy/blis ship no 3.14 wheels):

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[voice,api]"     # CPU torch; ~1 GB of deps
$env:HIVE_VOICE_BACKEND = "local" # flip on the real backend
pytest -k roundtrip               # text -> Kokoro -> WAV -> Whisper -> text
hive -a adapters/venture-studio serve
```

Models **auto-download from HuggingFace on first use** (Kokoro-82M ~330 MB; the
Whisper weights per `HIVE_WHISPER_MODEL`) — no manual weight fetch. Knobs:
`HIVE_WHISPER_MODEL` (`small` — `base` is too weak for real mic speech),
`HIVE_KOKORO_VOICE` (`af_heart`), `HIVE_KOKORO_LANG` (`a`=American),
`HIVE_VOICE_MODEL_DIR` (optional; defaults to the shared HF cache).
Any of these can go in a **repo-root `.env`** (loaded at CLI startup) instead of
the shell — copy `.env.example` and uncomment what you need.

### HTTP API (for the frontend)

The dashboard talks to HIVE over JSON, not the CLI:

```powershell
pip install -e ".[api]"
hive -a adapters/venture-studio serve      # http://127.0.0.1:8000
# UI at /   ·   interactive API docs at /docs
```

**Frontend goes in `web/`** — a multi-page set of self-contained HTML files
(`index.html`, `tasks.html`, `approvals.html`, …) served same-origin by the
API. Drop exported pages in and they're live; their JS calls the API with
**relative paths** (`fetch('/jobs')`), so there's no CORS, no build step, and
nothing else to run. API routes always take precedence over the static mount,
so the UI can never shadow an endpoint.

**Building the frontend?** [docs/DESIGN_PROMPT.md](docs/DESIGN_PROMPT.md) has
per-page prompts for the Claude Design app (Part A shared conventions + Part B
page briefs). [docs/FRONTEND.md](docs/FRONTEND.md) holds the stack rationale
and full API contract.

| Method & path | Does |
|---|---|
| `GET /health` | liveness + kill-switch state |
| `GET /adapter` | mounted business: workflows, triggers, metrics |
| `POST /ask` | an owner request, routed: `{"text": "..."}` (optional `"workflow"`) → the answer, or the job it started |
| `GET /channel` | the YouTube channel report (read-only, $0) |
| `GET /schedules` | the adapter's schedules (next and last runs), and the queued jobs |
| `POST /jobs` | open a job (`{"subject": "..."}` = owner request; or `{"type":"lead.new",...}`) |
| `GET /jobs` · `GET /jobs/{id}` | list jobs / one job **with its produced artifacts** |
| `GET /jobs/{id}/trace` | full replayable trace |
| `GET /approvals` | pending approval cards |
| `POST /approvals/{id}/decision` | `{"decision":"approve"\|"reject"\|"edit","note":""}` |
| `GET /morning` | the morning brief: `text` (the Telegram message) and `spoken` (the voice note's script); `?channel=false` skips YouTube |
| `POST /digest/send` | send the morning brief now (counts as today's) |
| `GET /digest` | the full ops digest |
| `GET`·`POST /killswitch` | read / toggle the global pause |

CORS is open in dev so a separately-served frontend can call in; lock it down before production.

### Event sources (how work arrives)

Besides the CLI and the UI, two hands-off sources run with `hive serve`:

- **File inbox** — drop a file into `<data_dir>/inbox/` and HIVE opens a job.
  `.json` (`{"type","subject","raw_context","source"}`) or plain `.txt`/`.md`
  (first line = subject, body = untrusted context, fenced). Processed files
  are archived to `inbox/processed/`, malformed ones quarantined to
  `inbox/failed/` with an error note. Standalone: `hive watch`.
- **Webhook** — `POST /events` with header `X-Hive-Token`. Disabled unless
  `HIVE_WEBHOOK_TOKEN` is set; unmatched event types return
  `{"matched": false}` rather than an error.

Anything that can write a file or make an HTTP call can feed HIVE — an email
bridge, Zapier, a cron script, another agent.

### The send path (what "approve" actually does)

Approving a `send` card makes HIVE email the deliverable to the job's
`reply_to`. Default backend is the **outbox** (`<data_dir>/outbox/*.eml` —
real email files, no credentials, send them yourself); set
`HIVE_EMAIL_BACKEND=smtp` + `HIVE_SMTP_HOST/PORT/USER/PASSWORD` +
`HIVE_EMAIL_FROM` for real delivery. **Edit** completes the job without HIVE
sending (you take it manual); **Reject** cancels. A send step that has earned
L2 autonomy sends automatically, fully audited in the trace. The send always
executes at the approval gate — no agent ever holds a send tool.

### The morning brief (and the daily digest)

Once a day (`HIVE_DIGEST_TIME`, default 09:00 local) `hive serve` sends the
**morning brief**, one short message:

- **Needs you:** approvals waiting (with cost and how long they've waited) and
  jobs escalated to you.
- **Last 24 hours:** jobs finished by workflow, questions the router answered,
  anything escalated or failed, the spend against the daily cap, and the month
  so far.
- **Today:** the schedules still to run today.
- **YouTube:** subscribers, views and growth since about a week ago, and the
  latest upload (only when channel status is set up).

It goes to **Telegram** if you set `HIVE_TELEGRAM_BOT_TOKEN` +
`HIVE_TELEGRAM_CHAT_ID` (bots are free; message @BotFather to create one), and
it's archived with the full ops digest at `digests/YYYY-MM-DD.md` in the vault
(visible in Obsidian and on the Memory page). It covers the adapter being
served; another business's jobs stay in the full digest. No model call, so $0.

**Voice note (optional):** set `HIVE_BRIEF_VOICE` to a Kokoro voice and a
voice note of the brief follows the text, read on this machine (British:
`bf_emma`, `bf_isabella`, `bm_george`, `bm_lewis`; American: `af_heart`...).
It needs the `[voice]` extra (see Voice). A brief of about 50 words is about
18 seconds of audio and takes 20-30 seconds to make on CPU, on a background
thread. If the voice note fails, the text has already gone.

`hive morning` prints today's brief (`--spoken` adds the voice note's script,
`--no-channel` skips YouTube); `hive morning --send` sends it now and counts
as today's. `hive digest` prints the full ops digest, which also surfaces
**improvement proposals**: workflow steps that earned an autonomy upgrade
through consecutive approvals, which you ratify with `hive ratify <step_key>`
(or `POST /autonomy/ratify`).

### Telegram: approval cards, and asking HIVE

With the same two settings, every new approval card is sent to your Telegram
with **Approve** and **Reject** buttons, and HIVE answers what you send the
bot. `hive serve` handles this, or run `hive telegram` on its own (`--once`
does one pass).

**Asking HIVE from your phone:** a message to the bot goes through the same
router as `hive ask`. A question gets its answer in the chat. A gym note
starts a post pack, and its approval card follows in the same chat. Each
reply ends with how it was routed and what that cost.
- **Voice notes:** with local voice (`HIVE_VOICE_BACKEND=local`), Whisper
  hears the note on this machine and the reply starts with what it heard. Up
  to 5 minutes.
- **Commands:** `/morning` (the morning brief), `/status`, `/channel`,
  `/help`, and `/<workflow> <request>` to skip routing, such as
  `/post_pack Push day. Bench 70kg x 5 x 3. Day 34.`
- `hive serve` queues the job and the worker runs it. With `hive telegram` on
  its own, the job runs right away and taps wait until it's done.
- Messages sent while HIVE was off are answered when it's back (Telegram
  keeps them for 24 hours).

On approval cards:
- **No public server needed:** HIVE checks Telegram for your taps every few
  seconds.
- **Two taps for consequential cards:** a card that would send, spend or
  publish asks "Yes, send it?" before anything happens.
- **Only you can decide:** taps from anyone else are refused, and messages
  from anyone else, or from a group, get no reply at all.
- **The usual rules apply:** the kill switch and "a card is decided once" work
  on the phone exactly as on the dashboard.

Setup takes about 2 minutes:
1. In Telegram, message **@BotFather**, send `/newbot`, and copy the token.
2. Send your new bot any message, such as "hi". (HIVE answers it once it's
   running.)
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and copy
   the number under `"chat":{"id": ...}`. That is your chat id.
4. Add both to `.env`, then restart `hive serve`:
   ```
   HIVE_TELEGRAM_BOT_TOKEN=<token>
   HIVE_TELEGRAM_CHAT_ID=<chat id>
   ```

Use a private chat with the bot; group chats are refused.

### "Comment STATURA" waitlist (Instagram)

When someone comments the keyword on one of your latest posts, HIVE sends them
one private reply with your waitlist link. The text and settings live in
`adapters/statura/waitlist.yaml`.
- **You approve the exact text once.** It arrives as an approval card on the
  dashboard, the CLI or Telegram. Nothing is sent before that, and changing
  the text needs a new approval.
- **Instagram's rules are followed:** one reply per person, within 7 days of
  the comment.
- **The kill switch pauses it.**
- **Free to run:** there's no model call, and HIVE checks every 5 minutes, so
  no public server is needed.

Setup:
1. Make @statura a **Business or Creator** account.
2. At developers.facebook.com, create an app, add the **Instagram** product
   ("API setup with Instagram login"), and connect your account.
3. Grant `instagram_business_basic` and `instagram_business_manage_comments`.
   Generate an access token and note your account's Instagram user ID.
4. **App review:** until Meta approves the app for those permissions, replies
   only reach people who have a role on your app. Test with a second account
   added as a tester, and submit for review early.
5. Add both values to `.env`:
   ```
   HIVE_INSTAGRAM_TOKEN=<token>
   HIVE_INSTAGRAM_USER_ID=<id>
   ```
6. Check `link` and `reply` in `waitlist.yaml`, then run
   `hive -a adapters/statura waitlist --once` and approve the card.
   `hive serve` then keeps it running.

Long-lived tokens expire (usually after about 60 days), so renew the token in
Meta's dashboard before then. A dead token shows up as an error, and nothing
is sent.

### Reel library (Instagram Business Discovery)

`hive -a adapters/statura reels` studies what's working in fitness and physique
reels, so the post pack's research step has real hooks and formats to learn
from. It only reads, so nothing needs approval.
- **Scout** reads the latest posts of the creators listed in
  `adapters/statura/reels.yaml`, and keeps each creator's top reels by views.
- **Breaker** looks at each new reel: 8 frames (two from the hook), a Whisper
  transcript, the caption and the numbers. One Haiku call tags the hook, hook
  type, format and length. That's about $0.0012 (₹0.11) per reel, measured on
  the Claude plan.
- **Librarian** files one note per reel under `raw/reels/<creator>/` and
  rewrites `wiki/reels/top-reels.md`, ranked by reach (views ÷ followers).
  That note is what the post pack reads.

Each run is a HIVE job: it's capped at `max_usd` in `reels.yaml` (default
$0.25), counts toward the day's cap, and shows on the dashboard. The kill
switch stops it between reels, and a reel is never broken down twice.

When a reel uses licensed music or the creator turned downloads off,
Instagram gives no video link. Breaker then uses the cover image, the caption
and the numbers.

Setup:
1. Business Discovery is only offered with **Facebook Login**, not the
   Instagram Login used by the waitlist. Link @statura to a Facebook Page, and
   in your Meta app add "API setup with Facebook login".
2. Get a Facebook User access token with `instagram_basic`,
   `instagram_manage_insights` and `pages_read_engagement` (plus `ads_read` if
   your Page role comes through Business Manager).
3. Add to `.env`:
   ```
   HIVE_INSTAGRAM_DISCOVERY_TOKEN=<token>
   HIVE_INSTAGRAM_DISCOVERY_USER_ID=<id>   # optional; defaults to HIVE_INSTAGRAM_USER_ID
   ```
   The id is @statura's Instagram account id as Facebook Login reports it
   (`<page-id>?fields=instagram_business_account`).
4. List 10–20 creators under `creators:` in `reels.yaml`. They must be
   business or creator accounts.
5. Check the list for free with `hive -a adapters/statura reels --scout-only`,
   then run `hive -a adapters/statura reels`.

Two workflow patterns ship with the base: **inbound-event** (a lead arrives →
proposal package, `adapters/example`) and **owner-initiated** (you ask HIVE for
something → researched shortlist → you pick at a checkpoint,
`adapters/venture-studio`). Both are plain SOPs — no special-case code.

`adapters/statura` is the first real business: the owner's fitness app.
- **`post_pack`:** turns the notes from a gym session into one reel pack,
  meaning a hook, shot list, on-screen text, caption and hashtags. It reads
  the reel library (`wiki/reels/top-reels.md`, refreshed by `hive reels`) and
  past packs from the vault.
- **`creator_outreach`:** finds small fitness creators and drafts a referral
  offer for each (Phase 2).
- **`support`:** drafts a reply to an app user's question or problem; you send
  it (Phase 2). Paste their message with `/support <message>` on Telegram or
  `hive ask -w support "<message>"`, or say "a user asked ..." and the router
  picks it. An email bridge can drop `{"type": "support.question",
  "raw_context": "<their message>", "reply_to": "<their address>",
  "metadata": {"channel": "email"}}` in the inbox, and the card starts with
  "Reply to: ...". Replies answer only from the profile, your notes in
  `wiki/support/` and past approved replies (`outputs/support/`); anything
  else is left as `[OWNER: ...]`. Refunds, account and data requests stay your
  call. About $0.05 a reply on Sonnet, capped at $0.15.

HIVE never posts or sends for Statura: every workflow ends on the owner's
approval, and approved work is filed to `outputs/<workflow>/`.

The demo uses a deterministic **stub model** so everything runs with zero API
cost. Two ways to run on real Claude models — same model routing, effort and
cost tracking, so you can start on one and switch later with one setting:

- **Your Claude plan (testing):** `HIVE_MODEL_BACKEND=claude_code`. Each model
  call runs through the `claude` CLI (Claude Code, signed in to your plan) in
  headless safe mode: no CLAUDE.md, plugins, hooks or MCP servers, only the
  tools the agent is granted, in an empty temp folder, and with any API key
  removed so usage always counts against the plan, not API credits. Spend in
  HIVE is the API-equivalent cost Claude Code reports, so the caps mean the same.
- **The paid API (later):** `pip install -e ".[llm]"`, set `ANTHROPIC_API_KEY`,
  and `HIVE_MODEL_BACKEND=anthropic`.

## Layout

```
adapters/example/       # the business mount point (profile, SOPs, tools, policies, metrics)
src/hive/
  events/               # event bus (triggers open jobs)
  agents/               # coordinator + research + maker, model routing layer
  jobs/                 # job model, FSM, SQLite store
  policy/               # budgets, kill switch, autonomy dial, action gates
  governance/           # approval cards, escalations, digest
  memory/               # semantic vault, episodic queries, procedural SOPs
  observability/        # per-job JSONL traces
  api/                  # FastAPI HTTP layer the frontend calls (+ serves web/)
  fencing.py            # external-content fencing (prompt-injection defense)
  cli.py                # P0 owner surface (CLI)
web/                    # frontend — drop your Claude Design export as index.html
tests/                  # FSM, budgets, gates, fencing, adapter, pipeline, API
```

## Environment variables

| Variable          | Meaning                                   | Default            |
|-------------------|-------------------------------------------|--------------------|
| `HIVE_ADAPTER_DIR`| which business adapter to mount           | `adapters/example` |
| `HIVE_DATA_DIR`   | where jobs DB / traces / vault live       | `.hive/`           |
| `HIVE_VAULT_DIR`  | HIVE's folder inside your Obsidian vault (e.g. `C:\Users\you\ZenithVault\HIVE`); HIVE lays out `raw/` `wiki/` `outputs/` + a `CLAUDE.md` map there and never reads or writes outside it | `.hive/vault` |
| `HIVE_WEB_DIR`    | where the frontend pages live             | `web/`             |
| `HIVE_MODEL_BACKEND` | `stub` (canned, $0) · `ollama` (local models, $0) · `claude_code` (real Claude models on your Claude plan) · `anthropic` (live API, paid) | `stub` |
| `HIVE_OLLAMA_MODEL` | local model when backend is `ollama`    | `mistral:7b-instruct-q4_K_M` |
| `HIVE_OLLAMA_URL` | Ollama server                             | `http://localhost:11434` |
| `ANTHROPIC_API_KEY` | only needed when backend is `anthropic` (removed from the `claude` CLI's environment under `claude_code`) | — |
| `HIVE_CLAUDE_BIN` | the Claude Code CLI, for `claude_code`      | `claude` (on PATH) |
| `HIVE_CLAUDE_TIMEOUT` | seconds per `claude_code` call        | `600` |
| `HIVE_YOUTUBE_API_KEY` | YouTube Data API key for channel status (read-only) | — |
| `HIVE_YOUTUBE_CHANNEL` | the channel to report on: `@handle` or `UC...` id | — |
| `HIVE_REVENUECAT_API_KEY` | RevenueCat v2 secret key with only `charts_metrics:overview:read` | — |
| `HIVE_REVENUECAT_PROJECT_ID` | the RevenueCat project: `proj_...` from the dashboard URL | — |
| `HIVE_REVENUECAT_CURRENCY` | the currency money is reported in (RevenueCat converts) | `USD` |
| `HIVE_DIGEST_TIME` | when the morning brief goes out, local `HH:MM` | `09:00` |
| `HIVE_BRIEF_VOICE` | a Kokoro voice for the brief's voice note (`bf_emma`, `bm_george`...); unset = text only | — |

**Free real AI:** with [Ollama](https://ollama.com) installed,
`HIVE_MODEL_BACKEND=ollama hive -a adapters/venture-studio ask "..."` runs the
whole pipeline on a local model at $0 — real generated briefs and shortlists
(at local-model quality), full spend/trace accounting showing $0.0000. The
`stub` backend stays the default for tests and instant plumbing checks.

## Safety constitution (enforced in code, not vibes)

- Consequential actions (send/spend/publish/contract/live-settings) gate on an
  approval card; **spend never fully opens** even at max autonomy.
- Least privilege: an agent can only use the tools its adapter's `tools.yaml`
  grants it. A step can have its own grant, which replaces the agent's for
  that one step:
  ```yaml
  steps:
    creator_outreach.find:          # workflow.step
      tools: [vault_read, web_search]
      max_searches: 6               # optional
  ```
  Statura's creator outreach searches the web this way while post packs never
  do. `max_searches` keeps a search step affordable: on the API it's a hard
  limit per call (`max_uses`); on the Claude plan the model is told the limit
  and the job's cap is the hard stop. Step grants are checked when the adapter
  loads: the step must exist and not be the coordinator's, the tools must be
  `vault_read` or `web_search`, a step that lists `reads:` must keep
  `vault_read`, and `max_searches` (1 to 20) needs `web_search`.
- All external content is fenced before it reaches a prompt.
- Per-job budgets hard-stop and escalate; one global kill switch.
- Every model call is traced with tokens and dollars attributed.
- Stop-and-ask on ambiguity — guessing is a defect.
