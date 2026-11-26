from datetime import UTC, datetime

from cos_agent import FakeLLM, triage
from cos_agent.briefing import generate_briefing
from cos_agent.rules import in_quiet_hours, next_delivery


def test_quiet_hours_wraps_midnight(profile):
    assert in_quiet_hours(datetime(2026, 11, 27, 17, 30, tzinfo=UTC), profile)  # 23:00 IST
    assert not in_quiet_hours(datetime(2026, 11, 27, 6, 30, tzinfo=UTC), profile)  # 12:00 IST


def test_p0_breaks_quiet_hours_others_wait(profile):
    late = datetime(2026, 11, 27, 17, 30, tzinfo=UTC)  # 23:00 IST
    assert next_delivery(late, profile, "P0") == late
    d = next_delivery(late, profile, "P1")
    assert d.hour == 7 and d.minute == 0 and d > late


def test_blocked_domain(profile):
    from tests.conftest import ev

    p = profile.model_copy(update={"blocked_domains": ["spammy.io"]})
    d = triage([ev(body="Can you review?", email="x@spammy.io")], p, FakeLLM())[0]
    assert d.category == "spam" and d.action.type == "ignore" and not d.should_notify


def test_briefing(sample_events, profile):
    ds = triage(sample_events, profile, FakeLLM())
    md = generate_briefing(list(zip(sample_events, ds, strict=True)), profile, pending_approvals=3)
    assert "Needs you today" in md and "Blocked / suspicious" in md and "3 drafts waiting" in md
    assert "Production is down" in md
