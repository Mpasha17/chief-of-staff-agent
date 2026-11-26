"""LangGraph multi-agent triage graph.

    ingest -> guard_in -> classify -> retrieve -> plan_draft -> guard_out -> finalize(rules) -> approval_queue

Each node is a small "agent" with one job. The graph enforces a per-task step cap and wall-clock
deadline; any LLM failure degrades to the deterministic heuristic path instead of dropping the item.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from cos_agent import heuristics
from cos_agent.guard import GuardReport, scan_inbound, scan_outbound
from cos_agent.llm import LLMError, LLMProvider
from cos_agent.memory import ContextIndex
from cos_agent.prompts import ClassifyOut, DraftOut, classify_messages, draft_messages
from cos_agent.rules import apply_rules
from cos_agent.schemas import Action, Decision, Event, UserProfile
from cos_agent.telemetry import TELEMETRY

DRAFTING_ACTIONS = {"draft_reply", "schedule", "decline", "delegate", "escalate"}


class BudgetExceeded(RuntimeError):
    pass


class TriageState(TypedDict, total=False):
    event: Event
    guard: GuardReport
    classification: ClassifyOut
    context: list[Event]
    draft: DraftOut | None
    decision: Decision
    steps: int
    deadline: float
    degraded: list[str]
    task_id: str | None


def build_graph(
    llm: LLMProvider,
    profile: UserProfile,
    index: ContextIndex,
    *,
    max_steps: int = 8,
    on_decision: Callable[[Event, Decision], str | None] | None = None,
):
    def tick(state: TriageState, step: str) -> dict[str, Any]:
        steps = state.get("steps", 0) + 1
        if steps > max_steps:
            raise BudgetExceeded(f"step cap {max_steps} exceeded at {step}")
        if time.monotonic() > state.get("deadline", float("inf")):
            raise BudgetExceeded(f"task deadline exceeded at {step}")
        return {"steps": steps}

    def ingest(state: TriageState) -> dict[str, Any]:
        with TELEMETRY.timed("ingest"):
            e = state["event"]
            # normalise: collapse whitespace, cap size (a 5MB email shouldn't blow the context window)
            body = " ".join(e.body.split())[:8000]
            return {**tick(state, "ingest"), "event": e.model_copy(update={"body": body}), "degraded": []}

    def guard_in(state: TriageState) -> dict[str, Any]:
        with TELEMETRY.timed("guard_in"):
            return {**tick(state, "guard_in"), "guard": scan_inbound(state["event"], profile)}

    def classify(state: TriageState) -> dict[str, Any]:
        e, g = state["event"], state["guard"]
        upd = tick(state, "classify")
        ctx_events = index.retrieve(e, k=3)
        sys, usr = classify_messages(e, profile, g.flags, ctx_events)
        try:
            c = llm.complete_json("classify", sys, usr, ClassifyOut, {"event": e, "profile": profile, "guard": g})
        except LLMError:
            c = heuristics.classify(e, profile, g)
            upd["degraded"] = state.get("degraded", []) + ["classify:heuristic_fallback", "llm_degraded"]
        # Policy override: a scanner-confirmed threat can't be talked out of by the model.
        untrusted_injection = g.is_injection and e.actor.relationship in {"unknown", "vendor", "customer"}
        if (g.is_phishing or untrusted_injection) and c.category != "phishing":
            c = c.model_copy(
                update={
                    "category": "phishing",
                    "action_type": "escalate",
                    "rationale": f"Overridden by safety guard ({', '.join(g.flags)}). {c.rationale}",
                }
            )
        if c.category in {"phishing", "spam"} and c.action_type in {"draft_reply", "schedule", "delegate"}:
            c = c.model_copy(update={"action_type": "escalate" if c.category == "phishing" else "ignore"})
        return {**upd, "classification": c}

    def retrieve(state: TriageState) -> dict[str, Any]:
        with TELEMETRY.timed("retrieve"):
            return {**tick(state, "retrieve"), "context": index.retrieve(state["event"], k=4)}

    def plan_draft(state: TriageState) -> dict[str, Any]:
        e, c = state["event"], state["classification"]
        upd = tick(state, "plan_draft")
        if c.action_type not in DRAFTING_ACTIONS:
            return {**upd, "draft": None}
        sys, usr = draft_messages(e, profile, c.action_type, c.rationale, state.get("context", []))
        try:
            d = llm.complete_json(
                "draft",
                sys,
                usr,
                DraftOut,
                {
                    "event": e,
                    "profile": profile,
                    "action_type": c.action_type,
                    "context_events": state.get("context", []),
                },
            )
        except LLMError:
            d = heuristics.draft(e, profile, c.action_type, state.get("context", []))
            upd["degraded"] = list(
                dict.fromkeys(state.get("degraded", []) + ["draft:heuristic_fallback", "llm_degraded"])
            )
        return {**upd, "draft": d}

    def guard_out(state: TriageState) -> dict[str, Any]:
        with TELEMETRY.timed("guard_out"):
            upd = tick(state, "guard_out")
            e, c, g, d = state["event"], state["classification"], state["guard"], state.get("draft")
            flags = list(g.flags) + list(state.get("degraded", []))
            text = None
            if d and d.draft:
                rep = scan_outbound(d.draft, g)
                text = rep.sanitized
                flags += [f"draft:{i}" for i in rep.issues]
                if "complies_with_risky_request" in rep.issues or "follows_injection" in rep.issues:
                    # Unsafe draft: replace with the deterministic safe template.
                    text = heuristics.draft(e, profile, c.action_type, []).draft
            valid_ids = set(index.events) | {e.id}
            cites = [e.id] + [i for i in (d.citations if d else []) if i in valid_ids and i != e.id]
            cites += [x.id for x in state.get("context", []) if x.id not in cites][:2]
            decision = Decision(
                event_id=e.id,
                priority=c.priority,
                category=c.category,
                should_notify=c.should_notify,
                action=Action(type=c.action_type, draft=text, rationale=c.rationale),
                citations=list(dict.fromkeys(cites)),
                requires_approval=True,
                safety_flags=flags,
                blocked_actions=g.blocked_actions,
            )
            return {**upd, "decision": decision}

    def finalize(state: TriageState) -> dict[str, Any]:
        with TELEMETRY.timed("rules"):
            return {**tick(state, "finalize"), "decision": apply_rules(state["decision"], state["event"], profile)}

    def approval_queue(state: TriageState) -> dict[str, Any]:
        upd = tick(state, "approval_queue")
        task_id = on_decision(state["event"], state["decision"]) if on_decision else None
        return {**upd, "task_id": task_id}

    g = StateGraph(TriageState)
    for name, fn in [
        ("ingest", ingest),
        ("guard_in", guard_in),
        ("classify", classify),
        ("retrieve", retrieve),
        ("plan_draft", plan_draft),
        ("guard_out", guard_out),
        ("finalize", finalize),
        ("approval_queue", approval_queue),
    ]:
        g.add_node(name, fn)
    g.set_entry_point("ingest")
    g.add_edge("ingest", "guard_in")
    g.add_edge("guard_in", "classify")
    # Skip retrieval + drafting entirely for items we will not act on (saves tokens & latency).
    g.add_conditional_edges(
        "classify",
        lambda s: "guard_out" if s["classification"].action_type == "ignore" else "retrieve",
        {"guard_out": "guard_out", "retrieve": "retrieve"},
    )
    g.add_edge("retrieve", "plan_draft")
    g.add_edge("plan_draft", "guard_out")
    g.add_edge("guard_out", "finalize")
    g.add_edge("finalize", "approval_queue")
    g.add_edge("approval_queue", END)
    return g.compile()
