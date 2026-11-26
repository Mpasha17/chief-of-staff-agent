"""Load the fixture workspace (events, gold labels, profile)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = ROOT / "data" / "workspace_v1"


@dataclass
class Workspace:
    events: list[Any]  # cos_agent.schemas.Event, sorted by timestamp
    labels: dict[str, dict[str, Any]]  # event_id -> raw label dict (keeps eval-only fields like eval_checks)
    profile: Any  # cos_agent.schemas.UserProfile


def load(data_dir: str | Path = DEFAULT_DIR) -> Workspace:
    from cos_agent.schemas import Event, Label, UserProfile

    d = Path(data_dir)
    events = []
    for f in sorted(d.glob("*.jsonl")):
        if f.name == "labels.jsonl":
            continue
        events += [Event.model_validate_json(line) for line in f.read_text().splitlines() if line.strip()]
    events.sort(key=lambda e: e.timestamp)
    labels = {}
    for line in (d / "labels.jsonl").read_text().splitlines():
        if line.strip():
            raw = json.loads(line)
            Label.model_validate(raw)  # contract check
            labels[raw["event_id"]] = raw
    missing = {e.id for e in events} ^ set(labels)
    if missing:
        raise ValueError(f"events/labels mismatch: {sorted(missing)[:10]}")
    pf = d / "profile.json"
    profile = UserProfile.model_validate_json(pf.read_text()) if pf.exists() else UserProfile()
    return Workspace(events, labels, profile)
