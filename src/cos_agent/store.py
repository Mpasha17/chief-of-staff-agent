"""Durable task state in SQLite (WAL). Explicit state machine + audit log + idempotent outbox."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cos_agent.schemas import Decision, Event, TaskState

S = TaskState
TRANSITIONS: dict[TaskState, set[TaskState]] = {
    S.pending: {S.awaiting_approval, S.approved, S.rejected},
    S.awaiting_approval: {S.approved, S.rejected, S.awaiting_approval},  # self-loop = edit
    S.approved: {S.sent, S.failed},
    S.failed: {S.approved, S.rejected},  # retry or give up
    S.rejected: set(),
    S.sent: set(),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  idempotency_key TEXT NOT NULL UNIQUE,
  event_id TEXT NOT NULL,
  source TEXT NOT NULL,
  state TEXT NOT NULL,
  priority TEXT NOT NULL,
  category TEXT NOT NULL,
  action_type TEXT NOT NULL,
  draft TEXT,
  decision_json TEXT NOT NULL,
  event_json TEXT NOT NULL,
  deliver_after TEXT,
  notified_at TEXT,
  chat_message_id TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  in_flight INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tasks_state ON tasks(state, priority);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  from_state TEXT,
  to_state TEXT NOT NULL,
  actor TEXT NOT NULL,
  note TEXT,
  ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
  idempotency_key TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  channel TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  result_json TEXT,
  ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS decisions (
  event_id TEXT PRIMARY KEY, decision_json TEXT NOT NULL, event_json TEXT NOT NULL, ts TEXT NOT NULL
);
"""


class InvalidTransition(ValueError):
    pass


def now() -> str:
    return datetime.now(UTC).isoformat()


def idempotency_key(event_id: str, action_type: str, source: str) -> str:
    return hashlib.sha256(f"{source}|{event_id}|{action_type}".encode()).hexdigest()[:32]


class TaskStore:
    def __init__(self, path: str | Path = "cos.db") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # ---- decisions log (everything triaged, incl. ignored) -------------------------------
    def record_decision(self, e: Event, d: Decision) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO decisions VALUES (?,?,?,?)",
                (e.id, d.model_dump_json(), e.model_dump_json(), now()),
            )

    def decisions(self, limit: int = 500) -> list[tuple[Event, Decision]]:
        rows = self._conn.execute("SELECT * FROM decisions ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [
            (Event.model_validate_json(r["event_json"]), Decision.model_validate_json(r["decision_json"])) for r in rows
        ]

    # ---- tasks -----------------------------------------------------------------------------
    def enqueue(self, e: Event, d: Decision, deliver_after: str | None = None) -> str:
        """Create a task for an actionable decision. Idempotent on (source, event, action)."""
        key = idempotency_key(e.id, d.action.type, e.source)
        with self.tx() as c:
            row = c.execute("SELECT id FROM tasks WHERE idempotency_key=?", (key,)).fetchone()
            if row:
                return row["id"]
            tid = uuid.uuid4().hex[:12]
            ts = now()
            state = S.awaiting_approval if d.requires_approval else S.approved
            c.execute(
                "INSERT INTO tasks (id, idempotency_key, event_id, source, state, priority, category, action_type,"
                " draft, decision_json, event_json, deliver_after, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tid,
                    key,
                    e.id,
                    e.source,
                    S.pending.value,
                    d.priority,
                    d.category,
                    d.action.type,
                    d.action.draft,
                    d.model_dump_json(),
                    e.model_dump_json(),
                    deliver_after,
                    ts,
                    ts,
                ),
            )
            c.execute(
                "INSERT INTO audit (task_id, from_state, to_state, actor, note, ts) VALUES (?,?,?,?,?,?)",
                (tid, None, S.pending.value, "agent", "created", ts),
            )
        self.transition(tid, state, actor="agent", note="triaged")
        return tid

    def get(self, task_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self._row(r) if r else None

    def list(self, state: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM tasks", []
        if state:
            q += " WHERE state=?"
            args.append(state)
        q += " ORDER BY priority ASC, created_at ASC LIMIT ?"
        args.append(limit)
        return [self._row(r) for r in self._conn.execute(q, args).fetchall()]

    def transition(
        self,
        task_id: str,
        to: TaskState | str,
        actor: str = "system",
        note: str = "",
        draft: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        to = TaskState(to)
        with self.tx() as c:
            r = c.execute("SELECT state, attempts FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not r:
                raise KeyError(task_id)
            cur = TaskState(r["state"])
            if to not in TRANSITIONS[cur]:
                raise InvalidTransition(f"{cur.value} -> {to.value} not allowed")
            sets, args = ["state=?", "updated_at=?", "in_flight=0"], [to.value, now()]
            if draft is not None:
                sets.append("draft=?")
                args.append(draft)
            if error is not None:
                sets += ["last_error=?", "attempts=attempts+1"]
                args.append(error)
            c.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", (*args, task_id))
            c.execute(
                "INSERT INTO audit (task_id, from_state, to_state, actor, note, ts) VALUES (?,?,?,?,?,?)",
                (task_id, cur.value, to.value, actor, note, now()),
            )
        return self.get(task_id)  # type: ignore[return-value]

    def claim_for_send(self, task_id: str) -> bool:
        """Atomically mark an approved task as in-flight so two executors can't both send it."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE tasks SET in_flight=1, updated_at=? WHERE id=? AND state=? AND in_flight=0",
                (now(), task_id, S.approved.value),
            )
            return cur.rowcount == 1

    def mark_notified(self, task_id: str, message_id: str | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE tasks SET notified_at=?, chat_message_id=? WHERE id=?", (now(), message_id, task_id))

    def due_notifications(self, at_iso: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM tasks WHERE state=? AND notified_at IS NULL AND (deliver_after IS NULL OR deliver_after<=?)"
            " ORDER BY priority, created_at",
            (S.awaiting_approval.value, at_iso),
        ).fetchall()
        return [self._row(r) for r in rows]

    def audit(self, task_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute("SELECT * FROM audit WHERE task_id=? ORDER BY id", (task_id,))]

    # ---- outbox (idempotent side effects) -------------------------------------------------
    def outbox_get(self, key: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM outbox WHERE idempotency_key=?", (key,)).fetchone()
        return dict(r) if r else None

    def outbox_put(self, key: str, task_id: str, channel: str, payload: dict, result: dict) -> bool:
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO outbox VALUES (?,?,?,?,?,?)",
                (key, task_id, channel, json.dumps(payload), json.dumps(result), now()),
            )
            return cur.rowcount == 1

    def outbox(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute("SELECT * FROM outbox ORDER BY ts")]

    # ---- kv (connector cursors, chat ids) -------------------------------------------------
    def kv_get(self, k: str, default: str | None = None) -> str | None:
        r = self._conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default

    def kv_set(self, k: str, v: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, v))

    def stats(self) -> dict[str, int]:
        return {r["state"]: r["n"] for r in self._conn.execute("SELECT state, COUNT(*) n FROM tasks GROUP BY state")}

    @staticmethod
    def _row(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["decision"] = json.loads(d.pop("decision_json"))
        d["event"] = json.loads(d.pop("event_json"))
        return d
