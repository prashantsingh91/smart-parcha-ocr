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
    gemini_model: str = "gemini-3.1-flash-lite-preview"
    use_merge_state: bool = False  # True = Phase 2 (merge); False = Phase 1 (replace)
    live_structured_interval_seconds: int = 5  # fallback interval for live sessions
    # C settle-gate: max seconds a continuously-writing page may go without an
    # OCR before one is forced for liveness. Only the per-frame WS path uses it.
    ocr_max_wait_seconds: float = 8.0
    # Request DB-logging workflow (spec 2026-05-20). Off-path debug store; never affects requests.
    request_log_enabled: bool = True
    request_log_db_path: str = "logs/requests.db"
    request_frame_dir: str = "logs/request_frames"
    request_log_retention_days: int = 14
    request_frame_retention_days: int = 7
    request_log_queue_max: int = 10000
    # When True, batch-match visitpad medicine + test names with Gemini (falls back to CSV fuzzy on failure).
    gemini_catalog_match_enabled: bool = False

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
