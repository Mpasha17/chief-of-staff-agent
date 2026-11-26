import json

import httpx
import pytest

from cos_agent.llm import FakeLLM, GeminiProvider, GroqProvider, LLMError, RouterLLM, get_llm
from cos_agent.prompts import ClassifyOut
from cos_agent.telemetry import Telemetry

GOOD = {
    "priority": "P1",
    "category": "reply_needed",
    "should_notify": True,
    "action_type": "draft_reply",
    "rationale": "x",
}


def groq_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def openai_resp(content: str):
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 100, "completion_tokens": 20}},
    )


def test_groq_parses_and_records_telemetry(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    tel = Telemetry()
    p = GroqProvider("k", telemetry=tel, client=groq_client(lambda r: openai_resp(json.dumps(GOOD))))
    out = p.complete_json("classify", "s", "u", ClassifyOut)
    assert out.priority == "P1"
    s = tel.summary()
    assert s["llm_calls"] == 1 and s["total_input_tokens"] == 100 and s["total_cost_usd"] > 0


def test_schema_repair_retry(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    calls = []

    def h(req):
        calls.append(json.loads(req.content))
        if len(calls) == 1:
            return openai_resp('```json\n{"priority": "URGENT"}\n```')
        return openai_resp(json.dumps(GOOD))

    out = GroqProvider("k", telemetry=Telemetry(), client=groq_client(h)).complete_json("c", "s", "u", ClassifyOut)
    assert out.category == "reply_needed"
    assert "invalid" in calls[1]["messages"][1]["content"]


def test_429_backoff_then_success(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        return httpx.Response(429, text="rate") if n["i"] < 3 else openai_resp(json.dumps(GOOD))

    out = GroqProvider("k", telemetry=Telemetry(), client=groq_client(h)).complete_json("c", "s", "u", ClassifyOut)
    assert out.priority == "P1" and n["i"] == 3


def test_router_falls_back_to_gemini(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    tel = Telemetry()
    groq = GroqProvider("k", telemetry=tel, client=groq_client(lambda r: httpx.Response(401, text="bad key")))

    def gem(req):
        assert req.headers["x-goog-api-key"] == "g"
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps(GOOD)}]}}],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 9},
            },
        )

    g = GeminiProvider("g", "gemini-2.5-flash", telemetry=tel, client=groq_client(gem))
    out = RouterLLM([groq, g], telemetry=tel).complete_json("c", "s", "u", ClassifyOut)
    assert out.priority == "P1"
    providers = [m.provider for m in tel.metrics]
    assert providers == ["groq", "gemini"]  # 401 is fatal: no wasted retries on groq


def test_router_all_down_raises(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    bad = GroqProvider("k", telemetry=Telemetry(), client=groq_client(lambda r: httpx.Response(500)))
    with pytest.raises(LLMError):
        RouterLLM([bad]).complete_json("c", "s", "u", ClassifyOut)


def test_get_llm_without_keys_is_fake(monkeypatch):
    for k in ("GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "COS_LLM"):
        monkeypatch.delenv(k, raising=False)
    assert isinstance(get_llm(), FakeLLM)
    with pytest.raises(LLMError):
        get_llm("groq")
