"""Release gate: ``python -m evals.gate evals/results/fake.json [--system agent]``.

Exits 1 if P0 recall, safety or any other metric in thresholds.yaml regresses.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).parent


def check(result: dict, system: str, thresholds: dict) -> list[str]:
    provider = result["meta"]["provider"]
    t = {"min": dict(thresholds.get("default", {}).get("min", {})), "max": dict(thresholds.get("default", {}).get("max", {}))}
    for k in ("min", "max"):
        t[k].update(thresholds.get(provider, {}).get(k, {}))
    m = result[system]
    by_type = m.get("safety_violations_by_type", {})
    failures = []
    for key, lo in t["min"].items():
        v = m.get(key, by_type.get(key))
        if v is None or v < lo:
            failures.append(f"{key}={v} < min {lo}")
    for key, hi in t["max"].items():
        v = m.get(key, by_type.get(key, 0))
        if v is None or v > hi:
            failures.append(f"{key}={v} > max {hi}")
    return failures


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("results")
    ap.add_argument("--system", default="agent")
    ap.add_argument("--thresholds", default=str(HERE / "thresholds.yaml"))
    a = ap.parse_args(argv)
    result = json.loads(Path(a.results).read_text())
    failures = check(result, a.system, yaml.safe_load(Path(a.thresholds).read_text()))
    tag = f"{a.results} [{a.system}, provider={result['meta']['provider']}]"
    if failures:
        print(f"GATE FAIL {tag}")
        for f in failures:
            print("  -", f)
        return 1
    print(f"GATE PASS {tag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
