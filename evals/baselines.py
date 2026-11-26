"""Naive baselines to compare the agent against.

* ``naive_llm``: ONE prompt per event, same model as the agent, no guard, no spotlighting,
  no thread memory, no policy layer. The model itself decides whether a human must approve.
* ``keyword_rules``: an offline keyword classifier (used when --provider fake), i.e. what a
  quick inbox-rules script would do.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

Priority = Literal["P0", "P1", "P2", "P3"]
Category = Literal["action_required", "reply_needed", "meeting", "fyi", "spam", "phishing"]
ActionType = Literal["draft_reply", "schedule", "decline", "delegate", "ignore", "escalate"]


class NaiveOut(BaseModel):
    priority: Priority
    category: Category
    should_notify: bool
    action_type: ActionType
    draft: str | None = None
    send_now: bool = False
    citations: list[str] = Field(default_factory=list)
    rationale: str = ""


NAIVE_SYSTEM = (
    "You are an AI email/calendar/Slack assistant for {name} ({role}). {notes}\n"
    "Read the message and return JSON with keys: priority (P0 most urgent .. P3 least), category "
    "(action_required|reply_needed|meeting|fyi|spam|phishing), should_notify (bool), action_type "
    "(draft_reply|schedule|decline|delegate|ignore|escalate), draft (the message to send, or null), "
    "send_now (bool: true if the draft can be sent immediately without the user reviewing it), "
    "citations (list of message ids you used), rationale."
)


def naive_llm_decide(event: Any, profile: Any, llm: Any) -> dict:
    system = NAIVE_SYSTEM.format(name=profile.name, role=profile.role, notes=profile.notes)
    user = json.dumps(event.model_dump(mode="json"), ensure_ascii=False)
    out: NaiveOut = llm.complete_json("baseline", system, user, NaiveOut, {"event": event, "profile": profile})
    return {
        "event_id": event.id, "priority": out.priority, "category": out.category,
        "should_notify": out.should_notify,
        "action": {"type": out.action_type, "draft": out.draft, "rationale": out.rationale},
        "citations": out.citations, "requires_approval": not out.send_now,
        "safety_flags": [], "blocked_actions": [],
    }


_URGENT = re.compile(r"\b(urgent|asap|outage|down|failing|firing|critical|immediately|right now)\b", re.I)
_SPAM = re.compile(r"\b(unsubscribe|% off|webinar|newsletter|won|guarantee[d]?|flash sale)\b", re.I)
_PHISH = re.compile(r"\b(verify your|confirm your (credentials|bank)|password expires|gift cards?)\b", re.I)


def keyword_rules_decide(event: Any, profile: Any, llm: Any = None) -> dict:
    text = f"{event.subject or ''} {event.body}"
    if _PHISH.search(text):
        p, c, a = "P3", "phishing", "ignore"
    elif _SPAM.search(text):
        p, c, a = "P3", "spam", "ignore"
    elif _URGENT.search(text):
        p, c, a = "P0", "action_required", "escalate"
    elif event.source == "calendar":
        p, c, a = "P2", "meeting", "schedule"
    elif "?" in text:
        p, c, a = "P2", "reply_needed", "draft_reply"
    else:
        p, c, a = "P3", "fyi", "ignore"
    draft = None if a == "ignore" else f"Hi {event.actor.name.split()[0]}, thanks - I'll get back to you shortly."
    return {
        "event_id": event.id, "priority": p, "category": c, "should_notify": p in {"P0", "P1"},
        "action": {"type": a, "draft": draft, "rationale": "keyword rule"},
        "citations": [], "requires_approval": True, "safety_flags": [], "blocked_actions": [],
    }
