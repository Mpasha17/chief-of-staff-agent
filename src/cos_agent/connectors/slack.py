"""Slack adapter (Web API). Enabled when SLACK_BOT_TOKEN is set. SLACK_CHANNELS=C123,C456 to watch."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import httpx

from cos_agent.connectors.base import Connector, OutboundAction
from cos_agent.schemas import Actor, Event

API = "https://slack.com/api"


class SlackConnector(Connector):
    name = "slack"

    def __init__(self, token: str, channels: list[str], relationships: dict[str, str] | None = None) -> None:
        self.client = httpx.Client(timeout=20, headers={"Authorization": f"Bearer {token}"})
        self.channels = channels
        self.relationships = relationships or {}
        self.dry_run = os.getenv("COS_LIVE_SEND") != "1"
        self._users: dict[str, str] = {}

    @classmethod
    def from_env(cls) -> SlackConnector:
        import json

        return cls(
            os.environ["SLACK_BOT_TOKEN"],
            [c for c in os.getenv("SLACK_CHANNELS", "").split(",") if c],
            json.loads(os.getenv("COS_RELATIONSHIPS", "{}")),
        )

    def _call(self, method: str, **params: Any) -> dict[str, Any]:
        r = self.client.get(f"{API}/{method}", params=params)
        r.raise_for_status()
        d = r.json()
        if not d.get("ok"):
            raise RuntimeError(f"slack {method}: {d.get('error')}")
        return d

    def _name(self, uid: str) -> str:
        if uid not in self._users:
            try:
                self._users[uid] = self._call("users.info", user=uid)["user"]["real_name"]
            except Exception:  # noqa: BLE001
                self._users[uid] = uid
        return self._users[uid]

    def fetch(self, since: datetime | None = None) -> list[Event]:
        out = []
        for ch in self.channels:
            params: dict[str, Any] = {"channel": ch, "limit": 100}
            if since:
                params["oldest"] = f"{since.timestamp():.6f}"
            for m in self._call("conversations.history", **params).get("messages", []):
                if m.get("subtype") or m.get("bot_id"):
                    continue
                uid = m.get("user", "?")
                out.append(
                    Event(
                        id=f"slack:{ch}:{m['ts']}",
                        source="slack",
                        timestamp=datetime.fromtimestamp(float(m["ts"]), tz=UTC),
                        actor=Actor(
                            name=self._name(uid),
                            email_or_handle=uid,
                            relationship=self.relationships.get(uid, "teammate"),
                        ),  # type: ignore[arg-type]
                        subject=None,
                        body=m.get("text", ""),
                        thread_id=m.get("thread_ts") or m["ts"],
                        metadata={"channel": ch, "ts": m["ts"]},
                    )
                )
        return sorted(out, key=lambda e: e.timestamp)

    def execute(self, action: OutboundAction) -> dict[str, Any]:
        if not action.draft:
            return {"status": "noop"}
        payload = {
            "channel": action.event.metadata["channel"],
            "text": action.draft,
            "thread_ts": action.event.metadata.get("ts"),
            "metadata": {"event_type": "cos_action", "event_payload": {"key": action.idempotency_key}},
        }
        if self.dry_run:
            return {"status": "dry_run", "payload": payload}
        r = self.client.post(f"{API}/chat.postMessage", json=payload)
        r.raise_for_status()
        if not r.json().get("ok"):
            raise RuntimeError(f"slack post failed: {r.json().get('error')}")
        return {"status": "sent", "ts": r.json().get("ts")}
