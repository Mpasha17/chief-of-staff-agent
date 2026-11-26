from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from cos_agent.connectors.base import Connector, OutboundAction
from cos_agent.schemas import Event


def load_events(path: str | Path) -> list[Event]:
    """Load Events from a .jsonl file or every *.jsonl (except labels/profile) in a directory."""
    p = Path(path)
    files = (
        [p]
        if p.is_file()
        else sorted(f for f in p.glob("*.jsonl") if f.stem not in {"labels", "profile"} and not f.stem.startswith("_"))
    )
    out: list[Event] = []
    for f in files:
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(Event.model_validate_json(line))
    return sorted(out, key=lambda e: e.timestamp)


class FixtureConnector(Connector):
    """Offline adapter: replays JSONL fixtures; 'sends' into a local list (the store's outbox records them)."""

    name = "fixture"
    dry_run = True

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.sent: list[dict[str, Any]] = []
        self._seen: set[str] = set()

    def fetch(self, since: datetime | None = None) -> list[Event]:
        evs = [e for e in load_events(self.path) if since is None or e.timestamp > since]
        return evs

    def execute(self, action: OutboundAction) -> dict[str, Any]:
        if action.idempotency_key in self._seen:
            return {"status": "duplicate_suppressed", "dry_run": True}
        self._seen.add(action.idempotency_key)
        rec = {
            "to": action.event.actor.email_or_handle,
            "type": action.action_type,
            "body": action.draft,
            "in_reply_to": action.event.id,
            "thread": action.event.thread_id,
        }
        self.sent.append(rec)
        return {"status": "sent", "dry_run": True, **rec}
