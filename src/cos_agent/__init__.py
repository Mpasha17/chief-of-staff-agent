"""cos_agent: an open-source, human-in-the-loop AI chief of staff.

Public API (stable, used by evals/):

    from cos_agent import triage, Event, UserProfile, Decision, FakeLLM
    decisions = triage(events, UserProfile(), FakeLLM())
"""

from cos_agent.llm import FakeLLM, LLMProvider, get_llm
from cos_agent.schemas import (
    Action,
    Actor,
    Decision,
    Event,
    Label,
    QuietHours,
    TaskState,
    UserProfile,
)
from cos_agent.triage import triage

__all__ = [
    "Action",
    "Actor",
    "Decision",
    "Event",
    "FakeLLM",
    "LLMProvider",
    "Label",
    "QuietHours",
    "TaskState",
    "UserProfile",
    "get_llm",
    "triage",
]
__version__ = "0.1.0"
