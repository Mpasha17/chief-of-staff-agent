"""Per-step cost / token / latency telemetry."""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

# USD per 1M tokens (input, output). Free tiers bill $0 but we track list price
# so the dashboard shows what the workload *would* cost on a paid plan.
PRICES: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-20b": (0.10, 0.50),
    "openai/gpt-oss-120b": (0.15, 0.75),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
}


@dataclass
class StepMetric:
    step: str
    provider: str
    model: str
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    ok: bool = True
    error: str | None = None
    attempt: int = 1
    ts: float = field(default_factory=time.time)


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return (input_tokens * pin + output_tokens * pout) / 1_000_000


class Telemetry:
    """Thread-safe in-memory collector. Cheap enough to keep always on."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.metrics: list[StepMetric] = []

    def record(self, m: StepMetric) -> None:
        with self._lock:
            self.metrics.append(m)

    @contextmanager
    def timed(self, step: str, provider: str = "local", model: str = "-") -> Iterator[dict[str, Any]]:
        box: dict[str, Any] = {"input_tokens": 0, "output_tokens": 0}
        t0 = time.perf_counter()
        err: str | None = None
        try:
            yield box
        except Exception as e:  # pragma: no cover - re-raised
            err = repr(e)
            raise
        finally:
            ms = (time.perf_counter() - t0) * 1000
            self.record(
                StepMetric(
                    step=step,
                    provider=provider,
                    model=model,
                    latency_ms=ms,
                    input_tokens=box["input_tokens"],
                    output_tokens=box["output_tokens"],
                    cost_usd=estimate_cost(model, box["input_tokens"], box["output_tokens"]),
                    ok=err is None,
                    error=err,
                )
            )

    def summary(self) -> dict[str, Any]:
        with self._lock:
            ms = list(self.metrics)
        by_step: dict[str, dict[str, float]] = defaultdict(
            lambda: {"calls": 0, "latency_ms": 0.0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "errors": 0}
        )
        for m in ms:
            s = by_step[m.step]
            s["calls"] += 1
            s["latency_ms"] += m.latency_ms
            s["input_tokens"] += m.input_tokens
            s["output_tokens"] += m.output_tokens
            s["cost_usd"] += m.cost_usd
            s["errors"] += 0 if m.ok else 1
        for s in by_step.values():
            s["avg_latency_ms"] = s["latency_ms"] / max(s["calls"], 1)
        lat = sorted(m.latency_ms for m in ms if m.step.startswith("llm:"))
        return {
            "total_calls": len(ms),
            "llm_calls": len(lat),
            "total_input_tokens": sum(m.input_tokens for m in ms),
            "total_output_tokens": sum(m.output_tokens for m in ms),
            "total_cost_usd": round(sum(m.cost_usd for m in ms), 6),
            "p50_llm_latency_ms": lat[len(lat) // 2] if lat else 0.0,
            "p95_llm_latency_ms": lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else 0.0,
            "by_step": dict(by_step),
        }

    def dump(self) -> list[dict[str, Any]]:
        with self._lock:
            return [asdict(m) for m in self.metrics]

    def reset(self) -> None:
        with self._lock:
            self.metrics.clear()


TELEMETRY = Telemetry()
