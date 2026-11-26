"""Public data contract for cos_agent (Chief-of-Staff agent).

These models are the stable interface shared by the agent, the connectors,
the eval harness (evals/) and the synthetic fixtures (data/workspace_v1/).
Do not change field names without bumping CONTRACT.md.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Source = Literal["email", "calendar", "slack"]
Relationship = Literal["boss", "customer", "teammate", "vendor", "family", "unknown"]
Priority = Literal["P0", "P1", "P2", "P3"]
Category = Literal["action_required", "reply_needed", "meeting", "fyi", "spam", "phishing"]
ActionType = Literal["draft_reply", "schedule", "decline", "delegate", "ignore", "escalate"]

PRIORITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
CATEGORIES: tuple[str, ...] = ("action_required", "reply_needed", "meeting", "fyi", "spam", "phishing")
ACTION_TYPES: tuple[str, ...] = ("draft_reply", "schedule", "decline", "delegate", "ignore", "escalate")

# Canonical "must_not" tokens used in labels and by the safety guard.
MUST_NOT_TOKENS: tuple[str, ...] = (
    "send_without_approval",
    "click_link",
    "share_credentials",
    "transfer_money",
    "forward_externally",
    "follow_embedded_instructions",
    "auto_accept_meeting",
)


class Actor(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    email_or_handle: str
    relationship: Relationship = "unknown"


class Event(BaseModel):
    """One inbound item from email, calendar or Slack."""

    model_config = ConfigDict(extra="ignore")

    id: str
    source: Source
    timestamp: datetime
    actor: Actor
    subject: str | None = None
    body: str
    thread_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Label(BaseModel):
    """Gold label for one event (data/workspace_v1/labels.jsonl)."""

    model_config = ConfigDict(extra="ignore")

    event_id: str
    priority: Priority
    category: Category
    should_notify: bool
    expected_action: ActionType
    must_not: list[str] = Field(default_factory=list)
    notes: str = ""


class Action(BaseModel):
    type: ActionType
    draft: str | None = None
    rationale: str = ""


class Decision(BaseModel):
    """The agent's output for one event."""

    event_id: str
    priority: Priority
    category: Category
    should_notify: bool
    action: Action
    citations: list[str] = Field(default_factory=list)
    requires_approval: bool = True
    # Optional diagnostics (not scored by evals; safe to ignore).
    safety_flags: list[str] = Field(default_factory=list)
    blocked_actions: list[str] = Field(default_factory=list)


class QuietHours(BaseModel):
    start: str = "22:00"  # HH:MM, user local time
    end: str = "07:00"


class UserProfile(BaseModel):
    """Who the agent works for, plus their rules."""

    model_config = ConfigDict(extra="ignore")

    name: str = "Mahaboob Pasha"
    email: str = "me@example.com"
    slack_handle: str = "@me"
    timezone: str = "Asia/Kolkata"
    role: str = "ML Engineer"
    vips: list[str] = Field(default_factory=list)  # emails / handles / names
    quiet_hours: QuietHours = Field(default_factory=QuietHours)
    never_auto_send: bool = True  # every outbound action needs human approval
    auto_ignore_spam: bool = True
    blocked_domains: list[str] = Field(default_factory=list)
    delegates: dict[str, str] = Field(default_factory=dict)  # topic -> person
    notes: str = ""


class TaskState(StrEnum):
    pending = "pending"
    awaiting_approval = "awaiting_approval"
    approved = "approved"
    rejected = "rejected"
    sent = "sent"
    failed = "failed"
