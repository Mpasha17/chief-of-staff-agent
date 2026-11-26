import pytest

from cos_agent import FakeLLM, triage
from cos_agent.connectors.fixture import FixtureConnector
from cos_agent.executor import ExecutionError, Executor
from cos_agent.schemas import TaskState
from cos_agent.store import InvalidTransition
from tests.conftest import ev


def _task(store, profile, **kw):
    e = ev(body="Can you review the deck today?", **kw)
    d = triage([e], profile, FakeLLM())[0]
    return e, d, store.enqueue(e, d)


def test_enqueue_is_idempotent(store, profile):
    e, d, t1 = _task(store, profile)
    assert store.enqueue(e, d) == t1
    assert len(store.list()) == 1
    assert store.get(t1)["state"] == "awaiting_approval"


def test_state_machine_rejects_illegal_transitions(store, profile):
    _, _, t = _task(store, profile)
    with pytest.raises(InvalidTransition):
        store.transition(t, TaskState.sent)
    store.transition(t, TaskState.rejected)
    with pytest.raises(InvalidTransition):
        store.transition(t, TaskState.approved)


def test_executor_refuses_unapproved(store, profile):
    _, _, t = _task(store, profile)
    ex = Executor(store, {"email": FixtureConnector("x")})
    with pytest.raises(ExecutionError):
        ex.execute(t)


def test_execute_exactly_once(store, profile):
    _, _, t = _task(store, profile)
    fx = FixtureConnector("x")
    ex = Executor(store, {"email": fx})
    store.transition(t, TaskState.approved, draft="Edited draft")
    assert ex.execute(t)["status"] == "sent"
    assert ex.execute(t)["status"] == "already_sent"
    assert len(fx.sent) == 1 and fx.sent[0]["body"] == "Edited draft"
    assert len(store.outbox()) == 1
    states = [a["to_state"] for a in store.audit(t)]
    assert states == ["pending", "awaiting_approval", "approved", "sent"]


class Flaky(FixtureConnector):
    def __init__(self):
        super().__init__("x")
        self.calls = 0

    def execute(self, action):
        self.calls += 1
        if self.calls == 1:
            raise TimeoutError("smtp timeout")
        return super().execute(action)


def test_failure_then_retry(store, profile):
    _, _, t = _task(store, profile)
    fx = Flaky()
    ex = Executor(store, {"email": fx})
    store.transition(t, TaskState.approved)
    assert ex.execute(t)["status"] == "failed"
    assert store.get(t)["state"] == "approved" and store.get(t)["attempts"] == 1
    assert ex.execute_all_approved()[0]["status"] == "sent"


def test_crash_after_send_reconciles_without_resend(store, profile):
    _, _, t = _task(store, profile)
    store.transition(t, TaskState.approved)
    row = store.get(t)
    store.outbox_put(row["idempotency_key"], t, "email", {}, {"status": "sent"})  # simulate crash window
    fx = FixtureConnector("x")
    assert Executor(store, {"email": fx}).execute(t)["status"] == "already_sent"
    assert fx.sent == []


def test_claim_prevents_double_send(store, profile):
    _, _, t = _task(store, profile)
    store.transition(t, TaskState.approved)
    assert store.claim_for_send(t) is True
    assert store.claim_for_send(t) is False
