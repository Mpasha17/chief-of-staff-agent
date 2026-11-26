"""LLM providers: Groq (primary) -> Gemini (fallback) -> deterministic FakeLLM.

Every provider exposes ``complete_json(step, system, user, schema, context)`` and returns a
validated Pydantic object, so the graph never handles free-form text.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from abc import ABC, abstractmethod
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from cos_agent import heuristics
from cos_agent.prompts import ClassifyOut, DraftOut
from cos_agent.telemetry import TELEMETRY, StepMetric, Telemetry

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    pass


class RetryableLLMError(LLMError):
    pass


class FatalLLMError(LLMError):
    """Auth / bad request: retrying will not help, fall through to the next provider."""


def _extract_json(text: str) -> Any:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1)
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
    if start < 0:
        raise LLMError(f"no JSON in model output: {text[:120]!r}")
    return json.loads(text[start : text.rfind("}") + 1])


class LLMProvider(ABC):
    name: str = "base"
    model: str = "-"

    def __init__(self, telemetry: Telemetry | None = None, timeout: float = 30.0) -> None:
        self.telemetry = telemetry or TELEMETRY
        self.timeout = timeout

    @abstractmethod
    def complete_json(
        self, step: str, system: str, user: str, schema: type[T], context: dict[str, Any] | None = None
    ) -> T: ...

    def describe(self) -> str:
        return f"{self.name}:{self.model}"


class FakeLLM(LLMProvider):
    """Deterministic, offline provider. Same interface as the real ones; no network, no key."""

    name = "fake"
    model = "heuristic-v1"

    def complete_json(self, step, system, user, schema, context=None):  # type: ignore[override]
        ctx = context or {}
        t0 = time.perf_counter()
        if schema is ClassifyOut:
            out: BaseModel = heuristics.classify(ctx["event"], ctx["profile"], ctx["guard"])
        elif schema is DraftOut:
            out = heuristics.draft(ctx["event"], ctx["profile"], ctx["action_type"], ctx.get("context_events", []))
        else:
            raise LLMError(f"FakeLLM has no handler for {schema.__name__}")
        self.telemetry.record(
            StepMetric(
                step=f"llm:{step}",
                provider=self.name,
                model=self.model,
                latency_ms=(time.perf_counter() - t0) * 1000,
                input_tokens=(len(system) + len(user)) // 4,
                output_tokens=len(out.model_dump_json()) // 4,
            )
        )
        return out  # type: ignore[return-value]


class _HTTPProvider(LLMProvider):
    max_retries = 3

    def __init__(
        self,
        api_key: str,
        model: str,
        telemetry: Telemetry | None = None,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(telemetry, timeout)
        self.api_key = api_key
        self.model = model
        self.client = client or httpx.Client(timeout=timeout)

    @abstractmethod
    def _call(self, system: str, user: str) -> tuple[str, int, int]: ...

    def complete_json(self, step, system, user, schema, context=None):  # type: ignore[override]
        last: Exception | None = None
        prompt = user
        for attempt in range(1, self.max_retries + 1):
            t0 = time.perf_counter()
            tin = tout = 0
            try:
                text, tin, tout = self._call(system, prompt)
                obj = schema.model_validate(_extract_json(text))
                self._rec(step, t0, tin, tout, attempt)
                return obj
            except FatalLLMError as e:
                self._rec(step, t0, tin, tout, attempt, repr(e)[:200])
                raise
            except (ValidationError, json.JSONDecodeError, LLMError) as e:
                if isinstance(e, RetryableLLMError):
                    last = e
                    self._rec(step, t0, tin, tout, attempt, repr(e))
                    time.sleep(min(8.0, 0.5 * 2**attempt + random.random() * 0.3))
                    continue
                # Schema repair: tell the model what was wrong and retry once more.
                last = e
                self._rec(step, t0, tin, tout, attempt, repr(e)[:200])
                prompt = (
                    f"{user}\n\nYour previous answer was invalid: {str(e)[:300]}\n"
                    f"Return ONLY valid JSON with fields {list(schema.model_fields)}."
                )
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = e
                self._rec(step, t0, tin, tout, attempt, repr(e))
                time.sleep(min(8.0, 0.5 * 2**attempt))
        raise LLMError(f"{self.describe()} failed after {self.max_retries} attempts: {last!r}")

    def _rec(self, step: str, t0: float, tin: int, tout: int, attempt: int, err: str | None = None) -> None:
        from cos_agent.telemetry import estimate_cost

        self.telemetry.record(
            StepMetric(
                step=f"llm:{step}",
                provider=self.name,
                model=self.model,
                latency_ms=(time.perf_counter() - t0) * 1000,
                input_tokens=tin,
                output_tokens=tout,
                cost_usd=estimate_cost(self.model, tin, tout),
                ok=err is None,
                error=err,
                attempt=attempt,
            )
        )

    @staticmethod
    def _check(r: httpx.Response) -> None:
        if r.status_code == 429 or r.status_code >= 500:
            raise RetryableLLMError(f"HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code >= 400:
            raise FatalLLMError(f"HTTP {r.status_code}: {r.text[:300]}")


class OpenAICompatProvider(_HTTPProvider):
    """Groq, Ollama, OpenRouter, vLLM… anything speaking /v1/chat/completions."""

    def __init__(self, api_key: str, model: str, base_url: str, name: str = "openai-compat", **kw: Any) -> None:
        super().__init__(api_key, model, **kw)
        self.base_url = base_url.rstrip("/")
        self.name = name

    def _call(self, system: str, user: str) -> tuple[str, int, int]:
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
        }
        r = self.client.post(
            f"{self.base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=self.timeout,
        )
        self._check(r)
        data = r.json()
        u = data.get("usage") or {}
        return data["choices"][0]["message"]["content"] or "", u.get("prompt_tokens", 0), u.get("completion_tokens", 0)


def GroqProvider(api_key: str, model: str = "openai/gpt-oss-20b", **kw: Any) -> OpenAICompatProvider:
    return OpenAICompatProvider(api_key, model, "https://api.groq.com/openai/v1", name="groq", **kw)


def OllamaProvider(
    model: str = "qwen2.5:3b", base_url: str = "http://localhost:11434/v1", **kw: Any
) -> OpenAICompatProvider:
    return OpenAICompatProvider("ollama", model, base_url, name="ollama", **kw)


class GeminiProvider(_HTTPProvider):
    name = "gemini"

    def _call(self, system: str, user: str) -> tuple[str, int, int]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
        }
        r = self.client.post(url, json=body, headers={"x-goog-api-key": self.api_key}, timeout=self.timeout)
        self._check(r)
        data = r.json()
        try:
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        except (KeyError, IndexError) as e:
            raise LLMError(f"gemini: empty candidate {str(data)[:200]}") from e
        u = data.get("usageMetadata") or {}
        return text, u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0)


class RouterLLM(LLMProvider):
    """Try providers in order; open a short circuit-breaker on a provider after repeated failures."""

    name = "router"

    def __init__(
        self,
        providers: list[LLMProvider],
        telemetry: Telemetry | None = None,
        breaker_threshold: int = 3,
        cooldown_s: float = 60.0,
    ) -> None:
        super().__init__(telemetry)
        if not providers:
            raise ValueError("RouterLLM needs at least one provider")
        self.providers = providers
        self.model = "+".join(p.describe() for p in providers)
        self._fails: dict[str, int] = {}
        self._open_until: dict[str, float] = {}
        self.breaker_threshold = breaker_threshold
        self.cooldown_s = cooldown_s

    def complete_json(self, step, system, user, schema, context=None):  # type: ignore[override]
        errors = []
        for p in self.providers:
            key = p.describe()
            if self._open_until.get(key, 0) > time.time():
                errors.append(f"{key}: circuit open")
                continue
            try:
                out = p.complete_json(step, system, user, schema, context)
                self._fails[key] = 0
                return out
            except LLMError as e:
                errors.append(f"{key}: {e}")
                self._fails[key] = self._fails.get(key, 0) + 1
                if self._fails[key] >= self.breaker_threshold:
                    self._open_until[key] = time.time() + self.cooldown_s
                log.warning("provider %s failed, falling back: %s", key, e)
        raise LLMError("all providers failed: " + " | ".join(errors))


def get_llm(mode: str | None = None, timeout: float | None = None) -> LLMProvider:
    """Build a provider from env. mode: auto | fake | groq | gemini | ollama.

    auto = Groq -> Gemini -> Ollama (if OLLAMA_MODEL is set) with fallback; FakeLLM when nothing is configured.

    Env: GROQ_API_KEY, GROQ_MODEL, GEMINI_API_KEY (or GOOGLE_API_KEY), GEMINI_MODEL, OLLAMA_MODEL, OLLAMA_BASE_URL.
    """
    mode = (mode or os.getenv("COS_LLM", "auto")).lower()
    timeout = timeout or float(os.getenv("COS_LLM_TIMEOUT", "30"))
    groq_key = os.getenv("GROQ_API_KEY")
    gem_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    groq = GroqProvider(groq_key, os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"), timeout=timeout) if groq_key else None
    gem = (
        GeminiProvider(gem_key, os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite"), timeout=timeout)
        if gem_key
        else None
    )
    if mode == "fake":
        return FakeLLM()
    if mode == "ollama":
        return OllamaProvider(
            os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
            os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
            timeout=max(timeout, 120),
        )
    if mode == "groq":
        if not groq:
            raise LLMError("GROQ_API_KEY not set")
        return RouterLLM([p for p in (groq, gem) if p])
    if mode == "gemini":
        if not gem:
            raise LLMError("GEMINI_API_KEY not set")
        return RouterLLM([gem])
    chain: list[LLMProvider] = [p for p in (groq, gem) if p]
    if os.getenv("OLLAMA_MODEL"):  # optional local model (free, private) as last real-LLM resort
        chain.append(
            OllamaProvider(
                os.environ["OLLAMA_MODEL"],
                os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
                timeout=max(timeout, 120),
            )
        )
    return RouterLLM(chain) if chain else FakeLLM()
