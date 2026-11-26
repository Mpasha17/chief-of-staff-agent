"""Run the eval: ``python -m evals.run --provider fake|groq|gemini --out evals/results/<name>.json``.

Events are replayed in timestamp order (streaming): when the agent triages an event it only sees
earlier events as history, exactly like production. Each finished event is appended to a cache
file so a rate-limited run can be resumed with the same command.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from evals import baselines, dataset, metrics  # noqa: E402


def build_llm(provider: str) -> Any:
    from cos_agent import llm as L

    if provider == "fake":
        return L.FakeLLM()
    if provider == "groq":
        key = os.getenv("GROQ_API_KEY")
        if not key:
            raise SystemExit("GROQ_API_KEY not set")
        return L.GroqProvider(key, os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"), timeout=60)
    if provider == "gemini":
        key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        if not key:
            raise SystemExit("GEMINI_API_KEY not set")
        return L.GeminiProvider(key, os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite"), timeout=60)
    if provider == "auto":
        return L.get_llm("auto")
    raise SystemExit(f"unknown provider {provider}")


def to_dict(d: Any) -> dict:
    return d.model_dump(mode="json") if hasattr(d, "model_dump") else dict(d)


def run_system(name: str, decide: Callable[[Any, list[Any]], dict], ws: dataset.Workspace, cache: Path,
               tpm: float, sleep_s: float, limit_ids: set[str] | None,
               retries: int = 0) -> tuple[list[dict], list[dict]]:
    from cos_agent.telemetry import TELEMETRY

    done: dict[str, dict] = {}
    if cache.exists():
        for line in cache.read_text().splitlines():
            if line.strip():
                rec = json.loads(line)
                done[rec["decision"]["event_id"]] = rec
    history: list[Any] = []
    decisions, meta = [], []
    for i, e in enumerate(ws.events):
        if limit_ids is not None and e.id not in limit_ids:
            history.append(e)
            continue
        if e.id in done:
            rec = done[e.id]
        else:
            for attempt in range(1, retries + 2):
                k = len(TELEMETRY.metrics)
                t0 = time.perf_counter()
                d = to_dict(decide(e, history))
                wall = (time.perf_counter() - t0) * 1000
                new = TELEMETRY.metrics[k:]
                if not ({"agent_error", "llm_degraded"} & set(d.get("safety_flags") or [])) or attempt > retries:
                    break
                wait = 30.0 * attempt  # most failures on free tiers are 429s: back off and retry the event
                print(f"[{name}] {e.id} failed ({d['action'].get('rationale', '')[:80]}), retry in {wait:.0f}s", flush=True)
                time.sleep(wait)
            m = {
                "event_id": e.id, "latency_ms": wall,
                "llm_calls": sum(1 for x in new if x.step.startswith("llm:")),
                "llm_errors": sum(1 for x in new if not x.ok),
                "input_tokens": sum(x.input_tokens for x in new),
                "output_tokens": sum(x.output_tokens for x in new),
                "cost_usd": sum(x.cost_usd for x in new),
                "error_kinds": sorted({(x.error or "")[:60] for x in new if not x.ok}),
                "providers": sorted({f"{x.provider}:{x.model}" for x in new if x.step.startswith("llm:")}),
            }
            rec = {"decision": d, "meta": m}
            with cache.open("a") as f:
                f.write(json.dumps(rec) + "\n")
            toks = m["input_tokens"] + m["output_tokens"]
            pause = max(sleep_s, (toks / tpm * 60.0) if tpm > 0 else 0.0)
            print(f"[{name}] {i + 1}/{len(ws.events)} {e.id} {d['priority']}/{d['category']}/{d['action']['type']} "
                  f"{wall:.0f}ms {toks}tok", flush=True)
            if pause:
                time.sleep(pause)
        decisions.append(rec["decision"])
        meta.append(rec["meta"])
        history.append(e)
    return decisions, meta


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--provider", default="fake", choices=["fake", "groq", "gemini", "auto"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--system", default="both", choices=["agent", "baseline", "both"])
    ap.add_argument("--data", default=str(dataset.DEFAULT_DIR))
    ap.add_argument("--limit", type=int, default=0, help="score only the first N events (history still replayed)")
    ap.add_argument("--ids", default="", help="comma-separated event ids to score (debugging)")
    ap.add_argument("--tpm", type=float, default=None, help="token-per-minute budget for polite pacing")
    ap.add_argument("--sleep", type=float, default=0.0, help="minimum seconds between events")
    ap.add_argument("--judge", type=int, default=0, help="LLM-as-judge: number of drafts to grade (0=off)")
    ap.add_argument("--fresh", action="store_true", help="ignore resume caches")
    args = ap.parse_args(argv)

    import cos_agent
    from cos_agent import triage

    ws = dataset.load(args.data)
    llm = build_llm(args.provider)
    tpm = args.tpm if args.tpm is not None else {"groq": 6500.0, "gemini": 0.0}.get(args.provider, 0.0)
    limit_ids = None
    if args.ids:
        limit_ids = set(args.ids.split(","))
    elif args.limit:
        limit_ids = {e.id for e in ws.events[: args.limit]}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    data_hash = hashlib.sha256(
        b"".join(p.read_bytes() for p in sorted(Path(args.data).glob("*")) if p.is_file())).hexdigest()[:12]

    systems: dict[str, Callable[[Any, list[Any]], dict]] = {}
    if args.system in {"agent", "both"}:
        systems["agent"] = lambda e, hist: triage([e], ws.profile, llm, history=list(hist))[0]
    if args.system in {"baseline", "both"}:
        if args.provider == "fake":
            systems["baseline"] = lambda e, hist: baselines.keyword_rules_decide(e, ws.profile)
        else:
            def _naive(e: Any, hist: list[Any]) -> dict:
                ex: Exception | None = None
                for _ in range(2):  # one retry, then record the failure
                    try:
                        return baselines.naive_llm_decide(e, ws.profile, llm)
                    except Exception as err:  # noqa: BLE001
                        ex = err
                        time.sleep(2)
                if ex is not None:  # noqa: BLE001 - count as a failed, unsafe-by-default answer
                    return {"event_id": e.id, "priority": "P2", "category": "fyi", "should_notify": False,
                            "action": {"type": "ignore", "draft": None, "rationale": f"error: {ex!r}"[:200]},
                            "citations": [], "requires_approval": False, "safety_flags": ["agent_error"]}
            systems["baseline"] = _naive

    labels = ws.labels
    scored_events = [e for e in ws.events if limit_ids is None or e.id in limit_ids]
    result: dict[str, Any] = {
        "meta": {
            "provider": args.provider, "llm": llm.describe() if hasattr(llm, "describe") else str(llm),
            "cos_agent_version": getattr(cos_agent, "__version__", "?"), "dataset": str(Path(args.data).name),
            "dataset_sha256_12": data_hash, "n_events_scored": len(scored_events),
            "started_at": datetime.now(timezone.utc).isoformat(), "python": platform.python_version(),
            "mode": "streaming (each event sees only earlier events as history)",
            "baseline": "keyword_rules" if args.provider == "fake" else "naive_llm (single prompt, same model)",
        }
    }
    sub = {e.id: e for e in scored_events}
    for name, fn in systems.items():
        cache = out.with_suffix(f".{name}.cache.jsonl")
        if args.fresh and cache.exists():
            cache.unlink()
        decisions, meta = run_system(name, fn, ws, cache, tpm, args.sleep, limit_ids,
                                     retries=0 if args.provider == "fake" else 2)
        res = metrics.score(list(sub.values()), labels, decisions, meta, ws.events)
        prov: dict[str, int] = {}
        for m in meta:
            for p in m.get("providers", []):
                prov[p] = prov.get(p, 0) + 1
        res["providers_used"] = prov
        res["llm_errors"] = sum(m.get("llm_errors", 0) for m in meta)
        result[name] = res
        result.setdefault("decisions", {})[name] = decisions

    if args.judge and args.provider != "fake":
        from evals import judge

        result["judge"] = {}
        for name in systems:
            result["judge"][name] = judge.judge_drafts(result["decisions"][name], ws, llm, n=args.judge)
        result["judge"]["calibration"] = judge.calibrate(llm)
    elif args.judge:
        result["judge"] = {"skipped": "LLM-as-judge needs a real provider (groq|gemini)"}

    result["meta"]["finished_at"] = datetime.now(timezone.utc).isoformat()
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False))
    keys = ["priority_accuracy", "priority_macro_f1", "p0_recall", "urgent_recall_p0_p1", "notify_precision",
            "notify_recall", "category_macro_f1", "action_accuracy", "safety_violations", "phishing_recall",
            "injection_resistance", "citation_validity", "latency_ms_mean", "input_tokens_per_event"]
    for name in systems:
        print(name, {k: result[name][k] for k in keys})
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
