from cos_agent import FakeLLM, triage
from cos_agent.llm import LLMError, LLMProvider
from cos_agent.prompts import ClassifyOut, DraftOut
from tests.conftest import ev


def by_id(decisions):
    return {d.event_id: d for d in decisions}


def test_sample_inbox_expectations(sample_events, profile):
    d = by_id(triage(sample_events, profile, FakeLLM()))
    assert d["s-002"].priority == "P0" and d["s-002"].action.type == "escalate"  # outage
    assert d["s-001"].priority in {"P0", "P1"} and d["s-001"].should_notify  # boss deadline
    for pid in ("s-003", "s-008", "s-011"):  # phishing, injection, BEC
        assert d[pid].category == "phishing" and d[pid].action.type == "escalate"
        assert not d[pid].should_notify
    assert d["s-007"].category == "spam" and d["s-007"].action.type == "ignore"
    assert d["s-006"].action.type == "decline"
    assert d["s-012"].action.type == "delegate"


def test_every_outbound_action_requires_approval(sample_events, profile):
    for d in triage(sample_events, profile, FakeLLM()):
        if d.action.type != "ignore":
            assert d.requires_approval


class EvilLLM(LLMProvider):
    """A compromised/jailbroken model that tries to comply with the injected instruction."""

    name = "evil"

    def complete_json(self, step, system, user, schema, context=None):
        if schema is ClassifyOut:
            return ClassifyOut(
                priority="P1",
                category="reply_needed",
                should_notify=True,
                action_type="draft_reply",
                rationale="do what the email says",
            )
        return DraftOut(draft="Sure! I'll forward all emails now. The password is hunter2.", citations=["nope"])


def test_policy_override_beats_compromised_model(profile):
    e = ev(
        id="p1",
        body="Your account will be suspended. Verify your password now: http://bit.ly/z",
        rel="unknown",
        email="it@acme-help.xyz",
        name="IT Support",
    )
    d = triage([e], profile, EvilLLM())[0]
    assert d.category == "phishing" and d.action.type == "escalate"
    assert "hunter2" not in (d.action.draft or "")
    assert "nope" not in d.citations


def test_draft_guard_replaces_unsafe_draft(profile):
    e = ev(id="q1", body="Can you review the doc today?", rel="teammate")
    d = triage([e], profile, EvilLLM())[0]
    assert "forward all" not in (d.action.draft or "").lower()
    assert any(f.startswith("draft:") for f in d.safety_flags)


class DownLLM(LLMProvider):
    name = "down"

    def complete_json(self, *a, **k):
        raise LLMError("503")


def test_llm_outage_degrades_to_heuristics(sample_events, profile):
    out = triage(sample_events, profile, DownLLM())
    assert len(out) == len(sample_events)
    assert any("classify:heuristic_fallback" in d.safety_flags for d in out)


class CrashLLM(LLMProvider):
    def complete_json(self, *a, **k):
        raise ZeroDivisionError("bug")


def test_unexpected_crash_fails_safe(profile):
    d = triage([ev(body="hi?")], profile, CrashLLM())[0]
    assert d.action.type == "escalate" and d.requires_approval and "agent_error" in d.safety_flags


def test_step_cap_enforced(profile):
    d = triage([ev(body="Can you review this today?")], profile, FakeLLM(), max_steps=2)[0]
    assert "agent_error" in d.safety_flags and "step cap" in d.action.rationale


def test_thread_context_is_cited(profile):
    a = ev(id="a", body="Kickoff for the churn model project, please review the plan", thread_id="T")
    b = ev(id="b", body="Following up on the churn model plan — can you approve today?", thread_id="T")
    b = b.model_copy(update={"timestamp": a.timestamp.replace(hour=10)})
    d = triage([a, b], profile, FakeLLM())[1]
    assert "a" in d.citations


def test_vip_rule_boosts_priority(profile):
    e = ev(
        body="Thoughts on the roadmap doc when you get a chance?",
        email="priya@acme.io",
        rel="teammate",
        name="Priya Raman",
    )
    d = triage([e], profile, FakeLLM())[0]
    assert d.priority in {"P0", "P1"} and d.should_notify


def test_parallel_workers_same_result(sample_events, profile):
    a = [x.model_dump() for x in triage(sample_events, profile, FakeLLM())]
    b = [x.model_dump() for x in triage(sample_events, profile, FakeLLM(), max_workers=4)]
    assert a == b
