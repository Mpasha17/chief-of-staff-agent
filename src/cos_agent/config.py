from __future__ import annotations

import os
from importlib.resources import files
from pathlib import Path

from pydantic import BaseModel

from cos_agent.schemas import UserProfile

SAMPLE_DIR = Path(str(files("cos_agent") / "sample_data"))


class Settings(BaseModel):
    db_path: str = "cos.db"
    data_path: str = str(SAMPLE_DIR / "inbox.jsonl")
    profile_path: str = str(SAMPLE_DIR / "profile.json")
    llm: str = "auto"
    max_steps: int = 8
    task_timeout_s: float = 90.0
    poll_interval_s: int = 120
    telegram_token: str | None = None
    telegram_chat_id: str | None = None
    api_token: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        e = os.environ.get
        return cls(
            db_path=e("COS_DB_PATH", "cos.db"),
            data_path=e("COS_DATA_PATH", str(SAMPLE_DIR / "inbox.jsonl")),
            profile_path=e("COS_PROFILE_PATH", str(SAMPLE_DIR / "profile.json")),
            llm=e("COS_LLM", "auto"),
            max_steps=int(e("COS_MAX_STEPS", "8")),
            task_timeout_s=float(e("COS_TASK_TIMEOUT", "90")),
            poll_interval_s=int(e("COS_POLL_INTERVAL", "120")),
            telegram_token=e("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=e("TELEGRAM_CHAT_ID"),
            api_token=e("COS_API_TOKEN"),
        )

    def profile(self) -> UserProfile:
        p = Path(self.profile_path)
        return UserProfile.model_validate_json(p.read_text()) if p.exists() else UserProfile()
