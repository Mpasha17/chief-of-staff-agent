"""Executor: performs side effects for *approved* tasks only, exactly once per idempotency key."""

from __future__ import annotations

import logging
from typing import Any

from cos_agent.connectors.base import Connector, OutboundAction
from cos_agent.schemas import Event, TaskState
from cos_agent.store import TaskStore
from cos_agent.telemetry import TELEMETRY

log = logging.getLogger(__name__)


class ExecutionError(RuntimeError):
    pass


class Executor:
    def __init__(self, store: TaskStore, connectors: dict[str, Connector], max_attempts: int = 3) -> None:
        self.store = store
        self.connectors = connectors
        self.max_attempts = max_attempts

    def execute(self, task_id: str, actor: str = "executor") -> dict[str, Any]:
        t = self.store.get(task_id)
        if not t:
            raise KeyError(task_id)
        if t["state"] == TaskState.sent.value:
            return {"status": "already_sent", "task_id": task_id}
        if t["state"] != TaskState.approved.value:
            raise ExecutionError(f"task {task_id} is {t['state']}, not approved — refusing to execute")
        key = t["idempotency_key"]
        prior = self.store.outbox_get(key)
        if prior:  # crashed after send but before state update -> reconcile, don't resend
            self.store.transition(task_id, TaskState.sent, actor=actor, note="reconciled from outbox")
            return {"status": "already_sent", "task_id": task_id}
        if not self.store.claim_for_send(task_id):
            return {"status": "in_flight", "task_id": task_id}
        conn = self.connectors.get(t["source"])
        action = OutboundAction(
            task_id=task_id,
            idempotency_key=key,
            source=t["source"],
            action_type=t["action_type"],
            draft=t["draft"],
            event=Event.model_validate(t["event"]),
        )
        try:
            if conn is None:
                raise ExecutionError(f"no connector for {t['source']}")
            with TELEMETRY.timed(f"execute:{t['source']}", provider=conn.name):
                result = conn.execute(action)
            self.store.outbox_put(key, task_id, t["source"], action.model_dump(mode="json"), result)
            self.store.transition(task_id, TaskState.sent, actor=actor, note=result.get("status", "sent"))
            return {"status": "sent", "task_id": task_id, "result": result}
        except Exception as e:  # noqa: BLE001
            log.warning("execute %s failed: %s", task_id, e)
            self.store.transition(task_id, TaskState.failed, actor=actor, note="error", error=repr(e)[:500])
            t2 = self.store.get(task_id) or {}
            if t2.get("attempts", 0) < self.max_attempts:
                self.store.transition(task_id, TaskState.approved, actor=actor, note="auto-retry scheduled")
            return {"status": "failed", "task_id": task_id, "error": repr(e)[:300]}

    def execute_all_approved(self) -> list[dict[str, Any]]:
        return [self.execute(t["id"]) for t in self.store.list(TaskState.approved.value)]
