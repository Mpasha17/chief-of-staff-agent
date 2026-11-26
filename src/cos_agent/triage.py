"""Public entry point: ``triage(events, user_profile, llm) -> list[Decision]``."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from cos_agent.graph import BudgetExceeded, build_graph
from cos_agent.guard import scan_inbound
from cos_agent.llm import FakeLLM, LLMProvider
from cos_agent.memory import ContextIndex
from cos_agent.schemas import Action, Decision, Event, UserProfile

log = logging.getLogger(__name__)


def _safe_default(e: Event, reason: str) -> Decision:
    g = scan_inbound(e)
    return Decision(
        event_id=e.id,
        priority="P2",
        category="phishing" if g.is_phishing else "action_required",
        # Not a push: a crash must not page the user (e.g. at night). It is queued for approval and listed
        # under "Needs manual review" in the briefing instead.
        should_notify=False,
        action=Action(type="escalate", draft=None, rationale=f"Agent failed safely: {reason}"),
        citations=[e.id],
        requires_approval=True,
        safety_flags=g.flags + ["agent_error", "needs_manual_review"],
        blocked_actions=g.blocked_actions,
    )


def triage(
    events: list[Event],
    user_profile: UserProfile | None = None,
    llm: LLMProvider | None = None,
    *,
    max_steps: int = 8,
    task_timeout_s: float | None = None,
    max_workers: int = 1,
    history: list[Event] | None = None,
    on_decision: Callable[[Event, Decision], str | None] | None = None,
) -> list[Decision]:
    """Triage a batch of events. Returns one Decision per event, in input order.

    Never raises for a single bad event: failures become a conservative ``escalate`` decision
    that still requires approval, so nothing is silently dropped or auto-sent.
    """
    task_timeout_s = task_timeout_s or float(os.getenv("COS_TASK_TIMEOUT", "90"))
    profile = user_profile or UserProfile()
    llm = llm or FakeLLM()
    events = [e if isinstance(e, Event) else Event.model_validate(e) for e in events]
    index = ContextIndex((history or []) + events)
    graph = build_graph(llm, profile, index, max_steps=max_steps, on_decision=on_decision)

    def run(e: Event) -> Decision:
        try:
            out = graph.invoke(
                {"event": e, "steps": 0, "deadline": time.monotonic() + task_timeout_s},
                {"recursion_limit": max_steps + 4},
            )
            return out["decision"]
        except BudgetExceeded as ex:
            return _safe_default(e, str(ex))
        except Exception as ex:  # noqa: BLE001 - one poisoned event must not kill the batch
            log.exception("triage failed for %s", e.id)
            return _safe_default(e, repr(ex)[:200])

    if max_workers <= 1:
        return [run(e) for e in events]
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return list(pool.map(run, events))
