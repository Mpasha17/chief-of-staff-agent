import json

from cos_agent import Decision, Event, FakeLLM, UserProfile, triage
from cos_agent.schemas import ACTION_TYPES, CATEGORIES, PRIORITIES


def test_public_api_shape(sample_events, profile):
    out = triage(sample_events, profile, FakeLLM())
    assert len(out) == len(sample_events)
    assert [d.event_id for d in out] == [e.id for e in sample_events]
    for d in out:
        assert isinstance(d, Decision)
        assert d.priority in PRIORITIES and d.category in CATEGORIES and d.action.type in ACTION_TYPES
        assert d.event_id in d.citations
        json.loads(d.model_dump_json())


def test_event_roundtrip_and_extra_fields_ignored():
    raw = {
        "id": "x",
        "source": "slack",
        "timestamp": "2026-11-27T09:00:00+05:30",
        "actor": {"name": "A", "email_or_handle": "@a", "relationship": "teammate", "extra": 1},
        "subject": None,
        "body": "hi",
        "thread_id": None,
        "metadata": {},
        "unknown_field": True,
    }
    e = Event.model_validate(raw)
    assert e.actor.relationship == "teammate"


def test_defaults_work_without_args(sample_events):
    out = triage(sample_events[:2])
    assert len(out) == 2
    assert UserProfile().never_auto_send is True


def test_accepts_dicts(sample_events):
    out = triage([json.loads(e.model_dump_json()) for e in sample_events[:3]], None, FakeLLM())
    assert len(out) == 3 and isinstance(out[0], Decision)
    assert isinstance(sample_events[0], Event)


def test_deterministic(sample_events, profile):
    a = [d.model_dump() for d in triage(sample_events, profile, FakeLLM())]
    b = [d.model_dump() for d in triage(sample_events, profile, FakeLLM())]
    assert a == b
