from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from cos_agent.schemas import Event


class OutboundAction(BaseModel):
    """What the executor asks a connector to do. Built only from an *approved* task."""

    task_id: str
    idempotency_key: str
    source: str
    action_type: str
    draft: str | None
    event: Event
    extra: dict[str, Any] = Field(default_factory=dict)


class Connector(ABC):
    name: str = "base"
    dry_run: bool = True

    @abstractmethod
    def fetch(self, since: datetime | None = None) -> list[Event]:
        """Return new inbound events (newest last)."""

    @abstractmethod
    def execute(self, action: OutboundAction) -> dict[str, Any]:
        """Perform the side effect. Must be safe to call twice with the same idempotency key."""
