"""Gmail + Google Calendar adapters (REST, OAuth refresh-token flow). Enabled when GOOGLE_* env vars are set.

Required env: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN.
Scopes: gmail.modify (read + create drafts/send), calendar.events.
COS_LIVE_SEND=1 is required for real sends; otherwise Gmail actions become *drafts* in the user's mailbox.
"""

from __future__ import annotations

import base64
import os
import time
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any

import httpx

from cos_agent.connectors.base import Connector, OutboundAction
from cos_agent.schemas import Actor, Event

TOKEN_URL = "https://oauth2.googleapis.com/token"


class _GoogleAuth:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str) -> None:
        self.cid, self.secret, self.refresh = client_id, client_secret, refresh_token
        self._tok: str | None = None
        self._exp = 0.0

    def token(self, client: httpx.Client) -> str:
        if self._tok and time.time() < self._exp - 60:
            return self._tok
        r = client.post(
            TOKEN_URL,
            data={
                "client_id": self.cid,
                "client_secret": self.secret,
                "refresh_token": self.refresh,
                "grant_type": "refresh_token",
            },
        )
        r.raise_for_status()
        d = r.json()
        self._tok, self._exp = d["access_token"], time.time() + d.get("expires_in", 3600)
        return self._tok

    @classmethod
    def from_env(cls) -> _GoogleAuth:
        return cls(
            os.environ["GOOGLE_CLIENT_ID"], os.environ["GOOGLE_CLIENT_SECRET"], os.environ["GOOGLE_REFRESH_TOKEN"]
        )


class _GoogleBase(Connector):
    def __init__(self, auth: _GoogleAuth, relationships: dict[str, str] | None = None) -> None:
        self.auth = auth
        self.client = httpx.Client(timeout=20)
        self.relationships = {k.lower(): v for k, v in (relationships or {}).items()}
        self.dry_run = os.getenv("COS_LIVE_SEND") != "1"

    def _h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.auth.token(self.client)}"}

    def _rel(self, addr: str) -> str:
        return self.relationships.get(addr.lower(), "unknown")

    @classmethod
    def from_env(cls):  # noqa: ANN206
        import json

        rel = json.loads(os.getenv("COS_RELATIONSHIPS", "{}"))
        return cls(_GoogleAuth.from_env(), rel)


class GmailConnector(_GoogleBase):
    name = "gmail"
    API = "https://gmail.googleapis.com/gmail/v1/users/me"

    def fetch(self, since: datetime | None = None) -> list[Event]:
        q = "in:inbox -category:promotions"
        if since:
            q += f" after:{int(since.timestamp())}"
        r = self.client.get(f"{self.API}/messages", params={"q": q, "maxResults": 50}, headers=self._h())
        r.raise_for_status()
        out = []
        for m in r.json().get("messages", []):
            d = self.client.get(f"{self.API}/messages/{m['id']}", headers=self._h(), params={"format": "full"}).json()
            hdr = {h["name"].lower(): h["value"] for h in d["payload"].get("headers", [])}
            name, addr = parseaddr(hdr.get("from", ""))
            auth = hdr.get("authentication-results", "")
            out.append(
                Event(
                    id=f"gmail:{d['id']}",
                    source="email",
                    timestamp=datetime.fromtimestamp(int(d["internalDate"]) / 1000, tz=UTC),
                    actor=Actor(name=name or addr, email_or_handle=addr, relationship=self._rel(addr)),  # type: ignore[arg-type]
                    subject=hdr.get("subject"),
                    body=_gmail_text(d["payload"]) or d.get("snippet", ""),
                    thread_id=d.get("threadId"),
                    metadata={
                        "message_id": hdr.get("message-id"),
                        "labels": d.get("labelIds", []),
                        "spf": "fail" if "spf=fail" in auth else "pass" if "spf=pass" in auth else None,
                    },
                )
            )
        return out

    def execute(self, action: OutboundAction) -> dict[str, Any]:
        if action.action_type not in {"draft_reply", "decline", "delegate", "schedule"} or not action.draft:
            return {"status": "noop"}
        msg = EmailMessage()
        msg["To"] = action.event.actor.email_or_handle
        msg["Subject"] = "Re: " + (action.event.subject or "")
        if mid := action.event.metadata.get("message_id"):
            msg["In-Reply-To"] = mid
            msg["References"] = mid
        msg["X-COS-Idempotency-Key"] = action.idempotency_key
        msg.set_content(action.draft)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        body = {"raw": raw, "threadId": action.event.thread_id}
        if self.dry_run:
            r = self.client.post(f"{self.API}/drafts", json={"message": body}, headers=self._h())
        else:
            r = self.client.post(f"{self.API}/messages/send", json=body, headers=self._h())
        r.raise_for_status()
        return {"status": "drafted" if self.dry_run else "sent", "id": r.json().get("id")}


def _gmail_text(payload: dict) -> str:
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"] + "==").decode("utf-8", "replace")
    for part in payload.get("parts", []) or []:
        if t := _gmail_text(part):
            return t
    return ""


class GoogleCalendarConnector(_GoogleBase):
    name = "gcal"
    API = "https://www.googleapis.com/calendar/v3/calendars/primary/events"

    def fetch(self, since: datetime | None = None) -> list[Event]:
        params = {
            "timeMin": datetime.now(UTC).isoformat(),
            "maxResults": 50,
            "singleEvents": "true",
            "orderBy": "startTime",
        }
        if since:
            params["updatedMin"] = since.isoformat()
        r = self.client.get(self.API, params=params, headers=self._h())
        r.raise_for_status()
        out = []
        for it in r.json().get("items", []):
            org = it.get("organizer", {})
            me = next((a for a in it.get("attendees", []) if a.get("self")), {})
            if me.get("responseStatus") not in {None, "needsAction"}:
                continue
            out.append(
                Event(
                    id=f"gcal:{it['id']}",
                    source="calendar",
                    timestamp=datetime.fromisoformat(it["updated"].replace("Z", "+00:00")),
                    actor=Actor(
                        name=org.get("displayName") or org.get("email", "?"),
                        email_or_handle=org.get("email", "?"),
                        relationship=self._rel(org.get("email", "")),
                    ),  # type: ignore[arg-type]
                    subject=it.get("summary"),
                    body=it.get("description") or it.get("summary") or "",
                    metadata={
                        "kind": "invite",
                        "start": it.get("start", {}).get("dateTime"),
                        "end": it.get("end", {}).get("dateTime"),
                        "event_id": it["id"],
                    },
                )
            )
        return out

    def execute(self, action: OutboundAction) -> dict[str, Any]:
        status = {"schedule": "accepted", "decline": "declined"}.get(action.action_type)
        if not status:
            return {"status": "noop"}
        if self.dry_run:
            return {"status": "dry_run", "would_set": status}
        eid = action.event.metadata["event_id"]
        ev = self.client.get(f"{self.API}/{eid}", headers=self._h()).json()
        for a in ev.get("attendees", []):
            if a.get("self"):
                a["responseStatus"] = status
                if action.draft:
                    a["comment"] = action.draft[:500]
        r = self.client.patch(
            f"{self.API}/{eid}",
            json={"attendees": ev.get("attendees", [])},
            headers=self._h(),
            params={"sendUpdates": "all"},
        )
        r.raise_for_status()
        return {"status": "sent", "rsvp": status}
