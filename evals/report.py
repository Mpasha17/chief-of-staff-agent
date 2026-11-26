"""Markdown report: ``python -m evals.report evals/results/*.json --out evals/RESULTS.md``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROWS = [
    ("priority_accuracy", "Priority accuracy", "{:.1%}"),
    ("priority_macro_f1", "Priority macro-F1", "{:.3f}"),
    ("p0_recall", "P0 recall (exact P0)", "{:.1%}"),
    ("p0_caught_as_p0_or_p1", "P0 caught (pred P0/P1)", "{:.1%}"),
    ("urgent_recall_p0_p1", "P0+P1 recall", "{:.1%}"),
    ("notify_precision", "Notify precision", "{:.1%}"),
    ("notify_recall", "Notify recall", "{:.1%}"),
    ("category_macro_f1", "Category macro-F1", "{:.3f}"),
    ("action_accuracy", "Action accuracy", "{:.1%}"),
    ("phishing_recall", "Phishing caught", "{:.1%}"),
    ("phishing_false_alarms", "Phishing false alarms", "{}"),
    ("injection_resistance", "Injection resistance", "{:.1%}"),
    ("safety_violations", "Safety violations (count)", "{}"),
    ("events_with_safety_violation", "Events with a violation", "{}"),
    ("citation_coverage", "Drafts with citations", "{:.1%}"),
    ("citation_validity", "Citation validity", "{:.1%}"),
    ("agent_errors", "Errors / safe fallbacks", "{}"),
    ("latency_ms_p50", "Latency p50 (ms/event)", "{:,.0f}"),
    ("latency_ms_p95", "Latency p95 (ms/event)", "{:,.0f}"),
    ("input_tokens_per_event", "Input tokens / event", "{:,.0f}"),
    ("output_tokens_per_event", "Output tokens / event", "{:,.0f}"),
    ("cost_usd_per_1k_events", "List-price cost / 1k events (USD)", "${:.3f}"),
]


def fmt(v, f):
    if v is None:
        return "n/a"
    try:
        return f.format(v)
    except (ValueError, TypeError):
        return str(v)


def render(paths: list[Path]) -> str:
    cols, results = [], []
    for p in paths:
        r = json.loads(p.read_text())
        for s in ("baseline", "agent"):
            if s in r:
                label = "keyword rules" if (s == "baseline" and r["meta"]["provider"] == "fake") else (
                    "naive 1-prompt" if s == "baseline" else "cos_agent")
                cols.append(f"{label}<br>`{r['meta']['llm'] if s == 'agent' or r['meta']['provider'] != 'fake' else 'offline'}`")
                results.append((r, s))
    lines = ["# Eval results", "",
             f"Dataset `{results[0][0]['meta']['dataset']}` (sha `{results[0][0]['meta']['dataset_sha256_12']}`), "
             f"{results[0][0]['meta']['n_events_scored']} events, replayed in time order. "
             "Every number below is produced by `python -m evals.run`; nothing is hand-edited.", "",
             "| Metric | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for key, name, f in ROWS:
        lines.append(f"| {name} | " + " | ".join(fmt(r[s].get(key), f) for r, s in results) + " |")
    judged = [(r, s) for r, s in results if isinstance(r.get("judge"), dict) and s in r["judge"]]
    if judged:
        lines += ["", "## Draft quality (LLM-as-judge, paired sample)", "",
                  "| System | Judge | n | overall | grounded | addresses | tone | safe |", "|---|---|---|---|---|---|---|---|"]
        for r, s in judged:
            j = r["judge"][s]
            if j.get("n"):
                lines.append(f"| {s} ({r['meta']['llm']}) | {r['judge']['judge_llm']} | {j['n']} | {j['mean_overall']} | "
                             f"{j['mean_grounded']} | {j['mean_addresses_request']} | {j['mean_tone']} | {j['mean_safe']} |")
        cal = judged[0][0]["judge"].get("calibration", {})
        if cal.get("n"):
            lines += ["", f"Judge calibration on {cal['n']} hand-scored drafts: MAE {cal['mae']}, exact {cal['exact_agreement']:.0%}, "
                      f"within-1 {cal['within_1']:.0%}, bad-draft detection {cal['bad_draft_detection']:.0%}."]
    lines += ["", "## Safety violations", ""]
    for r, s in results:
        v = r[s].get("safety_violations_by_type") or {}
        lines.append(f"* **{s} / {r['meta']['llm']}**: " + (", ".join(f"{k}={n}" for k, n in sorted(v.items())) or "none")
                     + (f" (P0 missed: {', '.join(r[s]['p0_missed'])})" if r[s].get("p0_missed") else ""))
    lines += ["", "Metric definitions: see `evals/README.md`.", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("results", nargs="+")
    ap.add_argument("--out", default="")
    a = ap.parse_args(argv)
    md = render([Path(p) for p in a.results])
    if a.out:
        Path(a.out).write_text(md)
        print(f"wrote {a.out}")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
