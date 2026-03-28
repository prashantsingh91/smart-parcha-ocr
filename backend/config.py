"""Load tunable config from environment."""
import os
from pathlib import Path

from pydantic_settings import BaseSettings


def _env_path() -> Path:
    return Path(__file__).resolve().parent / ".env"


class Settings(BaseSettings):
    gemini_api_key: str = ""
    dhash_threshold: int = 4
    stability_frames: int = 1
    gemini_model: str = "gemini-2.0-flash"
    use_merge_state: bool = False  # True = Phase 2 (merge); False = Phase 1 (replace)
    live_structured_interval_seconds: int = 120  # periodic structured extraction during live session

    class Config:
        env_file = _env_path()
        env_file_encoding = "utf-8"
        extra = "ignore"


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
        if not _settings.gemini_api_key:
            raise ValueError(
                "GEMINI_API_KEY is required. Set it in backend/.env (see .env.example)."
            )
    return _settings
