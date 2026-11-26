from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cos_agent.config import SAMPLE_DIR, Settings
from cos_agent.connectors.fixture import FixtureConnector, load_events
from cos_agent.llm import FakeLLM
from cos_agent.schemas import Actor, Event, UserProfile
from cos_agent.service import ChiefOfStaff
from cos_agent.store import TaskStore


def ev(
    id: str = "e1",
    body: str = "hello",
    source: str = "email",
    rel: str = "teammate",
    email: str = "a@acme.io",
    name: str = "Alex Doe",
    subject: str | None = "Hi",
    **meta,
) -> Event:
    return Event(
        id=id,
        source=source,
        timestamp=datetime(2026, 11, 27, 9, 0, tzinfo=UTC),
        actor=Actor(name=name, email_or_handle=email, relationship=rel),
        subject=subject,
        body=body,
        thread_id=meta.pop("thread_id", None),
        metadata=meta,
    )


@pytest.fixture
def profile() -> UserProfile:
    return UserProfile.model_validate_json((SAMPLE_DIR / "profile.json").read_text())


@pytest.fixture
def sample_events() -> list[Event]:
    return load_events(SAMPLE_DIR / "inbox.jsonl")


@pytest.fixture
def store(tmp_path) -> TaskStore:
    return TaskStore(tmp_path / "t.db")


@pytest.fixture
def cos(tmp_path) -> ChiefOfStaff:
    s = Settings(db_path=str(tmp_path / "c.db"), llm="fake")
    fx = FixtureConnector(s.data_path)
    return ChiefOfStaff(s, llm=FakeLLM(), connectors={"email": fx, "calendar": fx, "slack": fx})
