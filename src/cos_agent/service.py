"""ChiefOfStaff: wires connectors -> triage graph -> durable queue -> notifier -> executor."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from cos_agent.briefing import generate_briefing
from cos_agent.config import Settings
from cos_agent.connectors import Connector, build_connectors
from cos_agent.executor import Executor
from cos_agent.llm import LLMProvider, get_llm
from cos_agent.rules import next_delivery
from cos_agent.schemas import Decision, Event, TaskState
from cos_agent.store import TaskStore
from cos_agent.telemetry import TELEMETRY
from cos_agent.triage import triage

log = logging.getLogger(__name__)


class ChiefOfStaff:
    def __init__(
        self,
        settings: Settings | None = None,
        llm: LLMProvider | None = None,
        store: TaskStore | None = None,
        connectors: dict[str, Connector] | None = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.profile = self.settings.profile()
        self.llm = llm or get_llm(self.settings.llm)
        self.store = store or TaskStore(self.settings.db_path)
        self.connectors = connectors or build_connectors(self.settings)
        self.executor = Executor(self.store, self.connectors)

    def _cursor(self, name: str) -> datetime | None:
        v = self.store.kv_get(f"cursor:{name}")
        return datetime.fromisoformat(v) if v else None

    def fetch(self) -> list[Event]:
        seen: set[int] = set()
        events: list[Event] = []
        for _src, conn in self.connectors.items():
            if id(conn) in seen:
                continue
            seen.add(id(conn))
            try:
                got = conn.fetch(self._cursor(conn.name))
            except Exception as e:  # noqa: BLE001 - one broken connector must not stop the others
                log.error("connector %s fetch failed: %s", conn.name, e)
                continue
            if got:
                self.store.kv_set(f"cursor:{conn.name}", max(e.timestamp for e in got).isoformat())
            events += got
        return sorted(events, key=lambda e: e.timestamp)

    def process(self, events: list[Event], now: datetime | None = None) -> list[tuple[Event, Decision, str | None]]:
        now = now or datetime.now(UTC)
        results: list[tuple[Event, Decision, str | None]] = []

        def on_decision(e: Event, d: Decision) -> str | None:
            self.store.record_decision(e, d)
            if d.action.type == "ignore":
                return None
            deliver = next_delivery(now, self.profile, d.priority).isoformat() if d.should_notify else None
            return self.store.enqueue(e, d, deliver_after=deliver)

        task_ids: dict[str, str | None] = {}

        def hook(e: Event, d: Decision) -> str | None:
            tid = on_decision(e, d)
            task_ids[e.id] = tid
            return tid

        hist = [e for e, _ in self.store.decisions(limit=300)]
        decisions = triage(
            events,
            self.profile,
            self.llm,
            max_steps=self.settings.max_steps,
            task_timeout_s=self.settings.task_timeout_s,
            history=hist,
            on_decision=hook,
        )
        for e, d in zip(events, decisions, strict=True):
            if e.id not in task_ids:  # graph failed before the approval node -> still queue it safely
                task_ids[e.id] = on_decision(e, d)
            results.append((e, d, task_ids[e.id]))
        return results

    def run_once(self, notify: Callable[[dict[str, Any]], Any] | None = None) -> dict[str, Any]:
        events = self.fetch()
        res = self.process(events)
        sent = 0
        if notify:
            for t in self.store.due_notifications(datetime.now(UTC).isoformat()):
                if t["decision"].get("should_notify"):
                    notify(t)
                    sent += 1
        return {
            "events": len(events),
            "tasks": sum(1 for _, _, t in res if t),
            "notified": sent,
            "queue": self.store.stats(),
        }

    def approve(self, task_id: str, draft: str | None = None, actor: str = "user") -> dict[str, Any]:
        self.store.transition(task_id, TaskState.approved, actor=actor, note="approved", draft=draft)
        return self.executor.execute(task_id, actor=actor)

    def reject(self, task_id: str, actor: str = "user", reason: str = "") -> dict[str, Any]:
        return self.store.transition(task_id, TaskState.rejected, actor=actor, note=reason or "rejected")

    def edit(self, task_id: str, draft: str, actor: str = "user") -> dict[str, Any]:
        return self.store.transition(task_id, TaskState.awaiting_approval, actor=actor, note="edited", draft=draft)

    def briefing(self) -> str:
        pairs = self.store.decisions(limit=300)
        pending = len(self.store.list(TaskState.awaiting_approval.value))
        return generate_briefing(pairs, self.profile, pending_approvals=pending)

    def metrics(self) -> dict[str, Any]:
        return {"queue": self.store.stats(), "telemetry": TELEMETRY.summary(), "llm": self.llm.describe()}
