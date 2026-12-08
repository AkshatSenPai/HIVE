"""HIVE CLI — the P0 owner surface (dashboard and Telegram come later).

  hive [--adapter DIR] <command>

  hive ask "<request>" [-w WF]   ask anything: rules answer for $0, else Haiku answers or
                                 picks the workflow, else a full job (-w names the workflow)
  hive channel                   the YouTube channel's numbers (read-only, $0)
  hive revenue                   the app's subscriptions and revenue from RevenueCat (read-only, $0)
  hive schedules [--run NAME]    the adapter's schedules (schedules.yaml), or run one now
  hive queue [--run]             jobs queued for the background worker, or run them now
  hive demo                      run the pilot workflow end-to-end (offline stub model)
  hive status                    list jobs and their states
  hive approvals                 show pending approval cards
  hive approve <card_id> [note]  approve a card
  hive reject  <card_id> [note]  reject a card
  hive morning [--send]          print the morning brief (--send: deliver it now, as today's)
  hive digest [--send]           print the full ops digest (--send: deliver the morning brief now)
  hive ratify <step_key>         ratify a proposed autonomy upgrade
  hive trace <job_id>            dump a job's trace
  hive serve [--host --port]     run the HTTP API + UI + inbox watcher (+ Telegram cards, if set up)
  hive watch [--interval N]      watch <data_dir>/inbox for dropped files
  hive telegram [--once]         Telegram: push approval cards, take taps, answer your messages
  hive waitlist [--once]         reply to "Comment STATURA" with the waitlist link (after you approve the text once)
  hive reels [--scout-only]      refresh the reel library: top reels from reels.yaml's creators, tagged and filed
  hive eval [--workflow N] [--backend stub|ollama|claude_code|anthropic]
                                 run the adapter's golden eval cases
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from hive.config import HiveConfig
from hive.events.bus import Event
from hive.governance.approvals import ApprovalStatus
from hive.governance.digest import build_digest
from hive.runtime import Runtime


def _load_dotenv() -> None:
    """Load the repo-root `.env` into os.environ before any `from_env()` runs, so
    a pasted `.env` configures HIVE (voice backend, keys, …). Shell vars win
    (override=False). No-op if python-dotenv or the file is absent — nothing here
    is required, and unit tests (which never call main()) are untouched."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)


def _runtime(args: argparse.Namespace) -> Runtime:
    config = HiveConfig.from_env()
    if getattr(args, "adapter", None):
        config = config.model_copy(update={"adapter_dir": Path(args.adapter)})
    return Runtime(config)


def _print_job_result(rt: Runtime, job) -> None:
    print(f"\njob {job.id} -> {job.state.value}")
    print(f"spend: {job.spend_tokens} tokens / ${job.spend_usd:.4f} / {job.owner_touches} owner touches")
    for card in rt.store.list_cards(status=ApprovalStatus.PENDING.value):
        if card.job_id == job.id:
            print("\n" + card.render())
            print(f"\nnext: hive approve {card.id}")


def cmd_ask(args: argparse.Namespace) -> int:
    """Routed: rules first ($0), then one Haiku call, then a full job."""
    rt = _runtime(args)
    routed = rt.ask(args.request, source="owner:cli", workflow=args.workflow)
    if routed.job is not None:
        print(f"[{routed.how()}] -> {routed.workflow}")
        _print_job_result(rt, routed.job)
        return 0
    print(routed.text)
    print(f"\n[{routed.how()}]")
    return 1 if routed.route == "unclear" else 0


def cmd_schedules(args: argparse.Namespace) -> int:
    """List the adapter's schedules, or run one now."""
    from hive.schedules import Scheduler, describe

    scheduler = Scheduler(_runtime(args))
    if args.run:
        try:
            print(scheduler.run_now(args.run))
        except KeyError:
            names = ", ".join(s.name for s in scheduler.schedules) or "none"
            print(f"No schedule called '{args.run}' (schedules: {names}).")
            return 1
        return 0
    print(describe(scheduler.status()))
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    """List queued jobs, or run them now (when `hive serve` isn't running)."""
    rt = _runtime(args)
    if args.run:
        ran = rt.run_queued()
        for job in ran:
            print(f"{job.id}  {job.workflow}  -> {job.state.value}  ${job.spend_usd:.4f}")
        print(f"ran {len(ran)} queued job(s)" + ("; the kill switch is on" if rt.kill_switch.engaged else ""))
        return 0
    queued = rt.queued_jobs()
    for job in queued:
        print(f"{job.id}  {job.workflow}  queued {job.created_at:%Y-%m-%d %H:%M}  "
              f"{str(job.context.get('subject', ''))[:60]}")
    print(f"{len(queued)} queued job(s)" + (" (run them: hive queue --run)" if queued else ""))
    return 0


def cmd_channel(args: argparse.Namespace) -> int:
    """The YouTube channel report: read-only, no model, $0."""
    from hive.router import Router

    print(Router(_runtime(args)).channel_status())
    return 0


def cmd_revenue(args: argparse.Namespace) -> int:
    """The RevenueCat report: read-only, no model, $0."""
    from hive.router import Router

    print(Router(_runtime(args)).revenue_status())
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    rt = _runtime(args)
    sop = next(iter(rt.adapter.workflows.values()), None)
    if sop is None:
        print("adapter has no workflows — add one under adapters/<name>/workflows/")
        return 1
    print(f"adapter:  {rt.adapter.name}")
    print(f"workflow: {sop.name} v{sop.version} (trigger: {sop.trigger})")
    event = Event(
        type=sop.trigger,
        source="manual",
        metadata={
            "subject": "Acme Interiors — 2,400 sq yd office fit-out enquiry",
            "raw_context": (
                "Hi, we saw your work on the Meridian project. We have a 2,400 sq yd "
                "office fit-out in Gurgaon, budget flexible, timeline 3 months. "
                "Can you send a proposal? — Priya, Acme Interiors"
            ),
            "source": "email:demo",
            "reply_to": "priya@acme.example",  # approve => proposal emailed here
        },
    )
    job = rt.trigger(event)
    if job is None:
        print("no workflow matched the event")
        return 1
    _print_job_result(rt, job)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    rt = _runtime(args)
    jobs = rt.store.list_jobs()
    if not jobs:
        print("no jobs yet — try: hive demo")
        return 0
    for job in sorted(jobs, key=lambda j: j.created_at):
        print(f"{job.id}  [{job.state.value:>18}]  {job.workflow}  "
              f"${job.spend_usd:.4f}  touches={job.owner_touches}")
    return 0


def cmd_approvals(args: argparse.Namespace) -> int:
    rt = _runtime(args)
    cards = rt.store.list_cards(status=ApprovalStatus.PENDING.value)
    if not cards:
        print("no pending approvals")
        return 0
    for card in cards:
        print(card.render())
        print()
    return 0


def _decide(args: argparse.Namespace, status: ApprovalStatus) -> int:
    rt = _runtime(args)
    job = rt.coordinator.resolve_approval(args.card_id, status, note=args.note or "")
    print(f"{args.card_id} {status.value} -> job {job.id} is now {job.state.value}")
    return 0


def _deliver_morning(rt: Runtime) -> None:
    from hive.governance.delivery import DigestScheduler

    print("delivering the morning brief:")
    for result in DigestScheduler(rt).deliver():
        mark = "ok" if result["ok"] else "FAILED"
        print(f"  [{mark}] {result['sink']}: {result['detail']}")


def cmd_digest(args: argparse.Namespace) -> int:
    rt = _runtime(args)
    print(build_digest(rt.store, rt.adapter.policies))
    if args.send:
        print()
        _deliver_morning(rt)
    return 0


def cmd_morning(args: argparse.Namespace) -> int:
    """The morning brief: what's waiting, the last 24 hours, today, revenue, the channel."""
    from hive.governance.morning import build_morning_brief, channel_report, revenue_report

    rt = _runtime(args)
    if args.send:  # deliver() builds the same brief, so it isn't printed twice
        _deliver_morning(rt)
        return 0
    offline = args.no_channel  # no network calls: skip YouTube and RevenueCat
    brief = build_morning_brief(rt, channel=None if offline else channel_report,
                                revenue=None if offline else revenue_report)
    print(brief.text)
    if args.spoken:
        print("\nvoice note script:\n" + brief.spoken)
    return 0


def cmd_ratify(args: argparse.Namespace) -> int:
    rt = _runtime(args)
    if args.step_key not in rt.coordinator.gate.dial.steps:
        print(f"no autonomy record for step '{args.step_key}'")
        return 1
    level = rt.coordinator.ratify_autonomy(args.step_key)
    print(f"{args.step_key} -> {level.name}")
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    rt = _runtime(args)
    entries = rt.trace.read(args.job_id)
    if not entries:
        print(f"no trace for {args.job_id}")
        return 1
    for entry in entries:
        print(json.dumps(entry, ensure_ascii=False))
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    from hive.evals.harness import load_cases, run_suite

    config = HiveConfig.from_env()
    if args.adapter:
        config = config.model_copy(update={"adapter_dir": Path(args.adapter)})
    backend = args.backend or config.model_backend
    cases = load_cases(config.adapter_dir, workflow=args.workflow)
    if not cases:
        print(f"no eval cases under {config.adapter_dir / 'evals'}")
        return 1

    print(f"EVAL SUITE — adapter: {config.adapter_dir.name} · backend: {backend} · {len(cases)} case(s)")
    suite = run_suite(
        cases, adapter_dir=config.adapter_dir, backend=backend,
        history_dir=config.data_dir / "evals", ollama_model=config.ollama_model,
    )
    for case in suite.cases:
        mark = "PASS" if case.passed else "FAIL"
        print(f"  [{mark}] {case.workflow}/{case.name}  {case.summary}  "
              f"${case.spend_usd:.4f} / {case.spend_tokens} tok")
        for outcome in case.outcomes:
            if not outcome.ok:
                print(f"         x {outcome.check}" + (f"  ({outcome.detail})" if outcome.detail else ""))
    print(f"score: {suite.passed}/{len(suite.cases)}  ·  history: {config.data_dir / 'evals' / 'history.jsonl'}")
    return 0 if suite.passed == len(suite.cases) else 1


def cmd_watch(args: argparse.Namespace) -> int:
    from hive.events.sources import FileInboxSource

    rt = _runtime(args)
    source = FileInboxSource(rt)
    print(f"watching {source.inbox}  (adapter: {rt.adapter.name}, "
          f"default event type for .txt/.md: {source.default_type})")
    print("drop .json / .txt / .md files there; Ctrl+C to stop")
    try:
        source.watch(
            interval=args.interval,
            on_job=lambda job: print(f"  -> job {job.id} [{job.state.value}] from inbox"),
        )
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        print("the API server needs the 'api' extra: pip install -e \".[api]\"")
        return 1
    import threading

    from hive.api import create_app
    from hive.events.sources import FileInboxSource

    from hive.governance.delivery import DigestScheduler

    rt = _runtime(args)  # one long-lived runtime backs every request
    base = f"http://{args.host}:{args.port}"
    has_ui = (rt.config.web_dir / "index.html").exists()
    from hive.worker import Worker

    worker = Worker(rt)
    worker.start()  # queue jobs from here on; the worker runs them one at a time
    threading.Thread(target=worker.watch, name="hive-worker", daemon=True).start()
    source = FileInboxSource(rt)
    threading.Thread(  # inbox watcher rides along with the server
        target=source.watch, name="hive-inbox-watcher", daemon=True
    ).start()
    scheduler = DigestScheduler(rt)
    threading.Thread(  # the morning brief rides along too
        target=scheduler.watch, name="hive-digest-scheduler", daemon=True
    ).start()
    from hive.governance.telegram import make_telegram_approvals

    phone = make_telegram_approvals(rt)
    if phone is not None:
        threading.Thread(  # approval cards on the owner's phone
            target=phone.watch, name="hive-telegram-approvals", daemon=True
        ).start()
    from hive.actions.waitlist import make_waitlist

    waitlist = make_waitlist(rt)
    if waitlist is not None:
        threading.Thread(  # "Comment STATURA" -> waitlist link, once the text is approved
            target=waitlist.watch, name="hive-waitlist", daemon=True
        ).start()
    print(f"HIVE on {base}  (adapter: {rt.adapter.name})")
    print(f"  UI:   {base}/" + ("" if has_ui else "   (no web/index.html yet — drop your export there)"))
    print(f"  API docs: {base}/docs")
    print("  queue:    jobs are queued and run one at a time in the background")
    rows = worker.scheduler.status()
    print("  schedules: " + ("; ".join(f"{r['name']} next {r['next_run'].replace('T', ' ')}" for r in rows)
                             if rows else "none (add a schedules.yaml to the adapter)"))
    print(f"  inbox:    {source.inbox}  (drop .json/.txt/.md files to open jobs)")
    print(f"  webhook:  POST {base}/events  "
          + ("(enabled)" if rt.config.webhook_token else "(disabled — set HIVE_WEBHOOK_TOKEN)"))
    sinks = ", ".join(s.name for s in scheduler.sinks)
    voice = f", voice note in {rt.config.brief_voice}" if rt.config.brief_voice else ""
    print(f"  morning:  brief daily at {rt.config.digest_time} -> {sinks}{voice}"
          + ("" if rt.config.telegram_bot_token else "   (telegram dormant — set HIVE_TELEGRAM_BOT_TOKEN + HIVE_TELEGRAM_CHAT_ID)"))
    print("  phone:    " + (f"approval cards and your messages on Telegram, checked every {phone.poll_seconds:.0f}s"
                             if phone else "off (set HIVE_TELEGRAM_BOT_TOKEN + HIVE_TELEGRAM_CHAT_ID)"))
    print("  waitlist: " + (f"'Comment {waitlist.config['keyword']}' replies, checked every "
                            f"{float(waitlist.config['poll_seconds']):.0f}s (sends only once the text is approved)"
                            if waitlist else "off (needs HIVE_INSTAGRAM_TOKEN + HIVE_INSTAGRAM_USER_ID "
                                             "and a waitlist.yaml in the adapter)"))
    uvicorn.run(create_app(rt), host=args.host, port=args.port)
    return 0


def cmd_waitlist(args: argparse.Namespace) -> int:
    """'Comment STATURA' -> one private reply with the waitlist link."""
    from hive.actions.waitlist import make_waitlist

    rt = _runtime(args)
    waitlist = make_waitlist(rt)
    if waitlist is None:
        print("The waitlist reply is off. It needs HIVE_INSTAGRAM_TOKEN and HIVE_INSTAGRAM_USER_ID "
              "in .env, and a waitlist.yaml in the adapter (try: -a adapters/statura).")
        return 1
    if args.once:
        result = waitlist.run_once()
        state = {"pending": "waiting for you to approve the reply text (see `hive approvals`)",
                 "rejected": "off: you rejected the reply text; edit waitlist.yaml to try new wording",
                 "paused": "paused by the kill switch",
                 "invalid": "off: fix waitlist.yaml",
                 "active": "on"}.get(result["approval"], result["approval"])
        print(f"waitlist reply: {state}")
        print(f"sent {len(result['sent'])}, failed {len(result['failed'])}"
              + (f"; error: {result['error']}" if result["error"] else ""))
        return 1 if result["error"] else 0
    print(f"Watching your {waitlist.config['recent_media']} latest posts for "
          f"'{waitlist.config['keyword']}' every {float(waitlist.config['poll_seconds']):.0f}s. Ctrl+C to stop.")
    try:
        waitlist.watch()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_reels(args: argparse.Namespace) -> int:
    """Refresh the reel library: Scout -> Breaker -> Librarian."""
    from hive.actions.reel_library import make_reel_library, reach

    rt = _runtime(args)
    library = make_reel_library(rt)
    if library is None:
        print("The reel library is off. It needs HIVE_INSTAGRAM_DISCOVERY_TOKEN (a Facebook Login "
              "token; see the README) and an Instagram account id in .env, and a reels.yaml in "
              "the adapter (try: -a adapters/statura).")
        return 1
    result = library.run(scout_only=args.scout_only)
    for error in result["errors"]:
        print(f"! {error}")
    if result["stopped"] and not result["job"]:
        print(f"Nothing broken down: {result['stopped']}.")
    if args.scout_only:
        print(f"Scout found {len(result['found'])} top reels from {result['creators']} creators "
              "(no model calls, $0):")
        for reel in result["found"]:
            multiple = reach(reel)
            numbers = f"{reel['views']:,} views" if reel.get("views") is not None else "views hidden"
            print(f"  @{reel['creator']:<20} {numbers:<16} "
                  + (f"{multiple:5.1f}x reach  " if multiple is not None else "")
                  + ("video" if reel.get("media_url") else "no video link")
                  + f"  {reel.get('permalink', '')}")
        return 1 if result["errors"] and not result["found"] else 0
    print(f"Scout: {len(result['found'])} top reels from {result['creators']} creators "
          f"({result['already']} already in the library).")
    print(f"Breaker: {len(result['broken'])} new reels tagged, {len(result['failed'])} failed, "
          f"${result['usd']:.4f}" + (f" (job {result['job']})" if result["job"] else "") + ".")
    if result["stopped"] and result["job"]:
        print(f"Stopped early: {result['stopped']}; {result['left']} reels wait for the next run.")
    if result["digest"]:
        print(f"Librarian: {result['digest']} rewritten; one note per reel under raw/reels/.")
    return 1 if result["errors"] and not result["found"] else 0


def cmd_telegram(args: argparse.Namespace) -> int:
    """Approval cards on the owner's phone, without the web server."""
    from hive.governance.telegram import make_telegram_approvals

    rt = _runtime(args)
    phone = make_telegram_approvals(rt)
    if phone is None:
        print("Telegram isn't set up: create a bot with @BotFather, then set "
              "HIVE_TELEGRAM_BOT_TOKEN and HIVE_TELEGRAM_CHAT_ID (your own chat id) in .env")
        return 1
    if args.once:
        result = phone.run_once()
        print(f"pushed {len(result['pushed'])} card(s), handled {len(result['handled'])} tap(s) and message(s)"
              + (f"; error: {result['error']}" if result["error"] else ""))
        return 1 if result["error"] else 0
    print(f"Sending approval cards to Telegram chat {phone.chat_id}; checking for taps and "
          f"your messages every {phone.poll_seconds:.0f}s. Jobs you start from the phone run "
          "right away here (hive serve queues them instead). Ctrl+C to stop.")
    try:
        phone.watch()
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    # Windows consoles often default to cp1252; artifacts are UTF-8 text.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    _load_dotenv()  # let a repo-root .env configure HIVE (voice backend, keys, …)
    parser = argparse.ArgumentParser(prog="hive", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--adapter", "-a", default=None,
                        help="adapter directory to mount (overrides HIVE_ADAPTER_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ask = sub.add_parser("ask")
    p_ask.add_argument("request")
    p_ask.add_argument("--workflow", "-w", default=None,
                       help="skip routing and start this workflow")
    p_ask.set_defaults(func=cmd_ask)

    sub.add_parser("channel").set_defaults(func=cmd_channel)
    sub.add_parser("revenue").set_defaults(func=cmd_revenue)

    p_schedules = sub.add_parser("schedules")
    p_schedules.add_argument("--run", metavar="NAME", default=None, help="run this schedule now")
    p_schedules.set_defaults(func=cmd_schedules)

    p_queue = sub.add_parser("queue")
    p_queue.add_argument("--run", action="store_true", help="run the queued jobs now")
    p_queue.set_defaults(func=cmd_queue)

    sub.add_parser("demo").set_defaults(func=cmd_demo)
    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("approvals").set_defaults(func=cmd_approvals)

    p_morning = sub.add_parser("morning")
    p_morning.add_argument("--send", action="store_true", help="deliver it now (counts as today's)")
    p_morning.add_argument("--no-channel", action="store_true", help="skip the YouTube and RevenueCat numbers (no network calls)")
    p_morning.add_argument("--spoken", action="store_true", help="also print the voice note's script")
    p_morning.set_defaults(func=cmd_morning)

    p_digest = sub.add_parser("digest")
    p_digest.add_argument("--send", action="store_true")
    p_digest.set_defaults(func=cmd_digest)

    p_ratify = sub.add_parser("ratify")
    p_ratify.add_argument("step_key")
    p_ratify.set_defaults(func=cmd_ratify)

    p_approve = sub.add_parser("approve")
    p_approve.add_argument("card_id")
    p_approve.add_argument("note", nargs="?", default="")
    p_approve.set_defaults(func=lambda a: _decide(a, ApprovalStatus.APPROVED))

    p_reject = sub.add_parser("reject")
    p_reject.add_argument("card_id")
    p_reject.add_argument("note", nargs="?", default="")
    p_reject.set_defaults(func=lambda a: _decide(a, ApprovalStatus.REJECTED))

    p_trace = sub.add_parser("trace")
    p_trace.add_argument("job_id")
    p_trace.set_defaults(func=cmd_trace)

    p_serve = sub.add_parser("serve")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.set_defaults(func=cmd_serve)

    p_eval = sub.add_parser("eval")
    p_eval.add_argument("--workflow", default=None)
    p_eval.add_argument("--backend", choices=["stub", "ollama", "claude_code", "anthropic"], default=None)
    p_eval.set_defaults(func=cmd_eval)

    p_waitlist = sub.add_parser("waitlist")
    p_waitlist.add_argument("--once", action="store_true", help="one check, then exit")
    p_waitlist.set_defaults(func=cmd_waitlist)

    p_reels = sub.add_parser("reels")
    p_reels.add_argument("--scout-only", action="store_true",
                         help="list what Scout finds; no model calls, no notes, $0")
    p_reels.set_defaults(func=cmd_reels)

    p_telegram = sub.add_parser("telegram")
    p_telegram.add_argument("--once", action="store_true", help="one push-and-check pass, then exit")
    p_telegram.set_defaults(func=cmd_telegram)

    p_watch = sub.add_parser("watch")
    p_watch.add_argument("--interval", type=float, default=None)
    p_watch.set_defaults(func=cmd_watch)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
