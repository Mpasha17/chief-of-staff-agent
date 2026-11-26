"""`cos` command line."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

from cos_agent.config import SAMPLE_DIR, Settings


def _profile(path: str | None):  # noqa: ANN202
    from cos_agent.schemas import UserProfile

    p = Path(path) if path else SAMPLE_DIR / "profile.json"
    return UserProfile.model_validate_json(p.read_text()) if p.exists() else UserProfile()


def cmd_demo(a: argparse.Namespace) -> int:
    """Offline end-to-end demo: fixtures -> graph -> queue -> approve one -> execute -> briefing."""
    from cos_agent.service import ChiefOfStaff
    from cos_agent.telegram_bot import format_card
    from cos_agent.telemetry import TELEMETRY

    db = Path(tempfile.mkdtemp()) / "demo.db"
    s = Settings.from_env().model_copy(
        update={"db_path": str(db), "llm": a.llm, **({"data_path": a.data} if a.data else {})}
    )
    cos = ChiefOfStaff(s)
    print(f"LLM: {cos.llm.describe()}  |  data: {s.data_path}\n")
    res = cos.run_once()
    print(f"Triaged {res['events']} events -> {res['tasks']} tasks. Queue: {res['queue']}\n")
    for e, d in sorted(cos.store.decisions(), key=lambda p: (p[1].priority, p[0].timestamp)):
        flag = " 🛡️ " + ",".join(f for f in d.safety_flags if not f.startswith("rule:"))[:60] if d.safety_flags else ""
        print(
            f"  {d.priority} {d.category:15s} {d.action.type:11s} notify={str(d.should_notify):5s} "
            f"{e.source:8s} {e.actor.name[:22]:22s}{flag}"
        )
    queue = cos.store.list("awaiting_approval")
    if queue:
        t = queue[0]
        print("\n--- Telegram card for the top item ---")
        import re

        print(re.sub(r"<[^>]+>", "", format_card(t)))
        print(f"\n[simulating your tap on ✅ Approve for task {t['id']}]")
        print(json.dumps(cos.approve(t["id"], actor="demo"), default=str)[:300])
        print("[tapping Approve again — idempotency check]")
        print(json.dumps(cos.executor.execute(t["id"]), default=str))
    print("\n--- Daily briefing ---\n" + cos.briefing())
    m = TELEMETRY.summary()
    print(
        f"\nTelemetry: {m['llm_calls']} LLM calls, {m['total_input_tokens']}+{m['total_output_tokens']} tokens, "
        f"${m['total_cost_usd']:.4f} list-price, p95 {m['p95_llm_latency_ms']:.1f} ms"
    )
    return 0


def cmd_triage(a: argparse.Namespace) -> int:
    from cos_agent.connectors.fixture import load_events
    from cos_agent.llm import get_llm
    from cos_agent.triage import triage

    events = load_events(a.path)
    auto_profile = Path(a.path) / "profile.json" if Path(a.path).is_dir() else None
    prof = a.profile or (str(auto_profile) if auto_profile and auto_profile.exists() else None)
    out = triage(events, _profile(prof), get_llm(a.llm), max_workers=a.workers)
    lines = [d.model_dump_json() for d in out]
    if a.out:
        Path(a.out).write_text("\n".join(lines) + "\n")
        print(f"wrote {len(lines)} decisions to {a.out}")
    else:
        print("\n".join(lines))
    return 0


def cmd_serve(a: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run("cos_agent.api:app", host=a.host, port=a.port, log_level="info")
    return 0


def cmd_bot(a: argparse.Namespace) -> int:
    from cos_agent.telegram_bot import run_bot

    run_bot()
    return 0


def cmd_run(a: argparse.Namespace) -> int:
    from cos_agent.service import ChiefOfStaff

    print(json.dumps(ChiefOfStaff().run_once(), indent=2))
    return 0


def cmd_queue(a: argparse.Namespace) -> int:
    from cos_agent.service import ChiefOfStaff

    for t in ChiefOfStaff().store.list(a.state):
        print(f"{t['id']}  {t['state']:17s} {t['priority']} {t['action_type']:11s} {t['event']['actor']['name']}")
    return 0


def cmd_decide(a: argparse.Namespace) -> int:
    from cos_agent.service import ChiefOfStaff

    cos = ChiefOfStaff()
    fn = {
        "approve": lambda: cos.approve(a.task_id, a.draft, "cli"),
        "reject": lambda: cos.reject(a.task_id, "cli"),
        "edit": lambda: cos.edit(a.task_id, a.draft or "", "cli"),
    }[a.cmd]
    print(json.dumps(fn(), indent=2, default=str))
    return 0


def cmd_briefing(a: argparse.Namespace) -> int:
    from cos_agent.service import ChiefOfStaff

    print(ChiefOfStaff().briefing())
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "WARNING"))
    p = argparse.ArgumentParser(prog="cos", description="AI chief of staff")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="offline end-to-end demo")
    d.add_argument("--llm", default=os.getenv("COS_LLM", "fake"))
    d.add_argument("--data", default=None)
    d.set_defaults(fn=cmd_demo)
    t = sub.add_parser("triage", help="triage a JSONL file/dir and print decisions")
    t.add_argument("path")
    t.add_argument("--llm", default="auto")
    t.add_argument("--profile", default=None)
    t.add_argument("--out", default=None)
    t.add_argument("--workers", type=int, default=1)
    t.set_defaults(fn=cmd_triage)
    sv = sub.add_parser("serve", help="run the FastAPI service")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8000)
    sv.set_defaults(fn=cmd_serve)
    sub.add_parser("bot", help="run the Telegram bot").set_defaults(fn=cmd_bot)
    sub.add_parser("run", help="one ingest+triage cycle").set_defaults(fn=cmd_run)
    q = sub.add_parser("queue", help="list tasks")
    q.add_argument("--state", default=None)
    q.set_defaults(fn=cmd_queue)
    for c in ("approve", "reject", "edit"):
        x = sub.add_parser(c)
        x.add_argument("task_id")
        x.add_argument("--draft", default=None)
        x.set_defaults(fn=cmd_decide)
    sub.add_parser("briefing", help="print the daily briefing").set_defaults(fn=cmd_briefing)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
