from __future__ import annotations

from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field, model_validator

WhatsAppMockMode = Literal["ok", "fail_temporary", "fail_permanent", "timeout_after_send"]


class Settings(BaseModel):
    database_url: str = Field(..., min_length=1)

    smtp_host: str = "127.0.0.1"
    smtp_port: int = Field(default=54325, gt=0, le=65535)
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = False
    email_from: str = "notifications@dronex-training.example.com"
    mailpit_api_url: str = "http://127.0.0.1:54324"

    whatsapp_mock_mode: WhatsAppMockMode = "ok"
    whatsapp_mock_outbox: Path = Path("mock_whatsapp_outbox.jsonl")

    worker_id: str = "worker-1"
    poll_interval_seconds: float = Field(default=10.0, gt=0)
    db_reconnect_delay_seconds: float = Field(default=5.0, gt=0)
    max_retries: int = Field(default=6, ge=0)
    backoff_base_seconds: float = Field(default=30.0, gt=0)
    sender_timeout_seconds: float = Field(default=10.0, gt=0)
    lease_seconds: float = Field(default=60.0, gt=0)
    reminder_window_hours: int = Field(default=4, gt=0)

    @model_validator(mode="after")
    def validate_timeout_shorter_than_lease(self) -> "Settings":
        if self.sender_timeout_seconds >= self.lease_seconds:
            raise ValueError(
                f"SENDER_TIMEOUT_SECONDS ({self.sender_timeout_seconds}) must be "
                f"strictly shorter than LEASE_SECONDS ({self.lease_seconds})"
            )
        return self


def load_settings(env_file: str | Path | None = None) -> Settings:
    """Load settings from environment variables (and optional .env file)."""
    import os

    if env_file is not None:
        load_dotenv(env_file, override=False)
    else:
        load_dotenv(override=False)

    raw = {
        "database_url": os.environ.get("DATABASE_URL", ""),
        "smtp_host": os.environ.get("SMTP_HOST", "127.0.0.1"),
        "smtp_port": int(os.environ.get("SMTP_PORT", "54325")),
        "smtp_username": os.environ.get("SMTP_USERNAME", ""),
        "smtp_password": os.environ.get("SMTP_PASSWORD", ""),
        "smtp_use_tls": os.environ.get("SMTP_USE_TLS", "false").lower() in {"1", "true", "yes"},
        "email_from": os.environ.get("EMAIL_FROM", "notifications@dronex-training.example.com"),
        "mailpit_api_url": os.environ.get("MAILPIT_API_URL", "http://127.0.0.1:54324"),
        "whatsapp_mock_mode": os.environ.get("WHATSAPP_MOCK_MODE", "ok"),
        "whatsapp_mock_outbox": Path(os.environ.get("WHATSAPP_MOCK_OUTBOX", "mock_whatsapp_outbox.jsonl")),
        "worker_id": os.environ.get("WORKER_ID", "worker-1"),
        "poll_interval_seconds": float(os.environ.get("POLL_INTERVAL_SECONDS", "10")),
        "db_reconnect_delay_seconds": float(os.environ.get("DB_RECONNECT_DELAY_SECONDS", "5")),
        "max_retries": int(os.environ.get("MAX_RETRIES", "6")),
        "backoff_base_seconds": float(os.environ.get("BACKOFF_BASE_SECONDS", "30")),
        "sender_timeout_seconds": float(os.environ.get("SENDER_TIMEOUT_SECONDS", "10")),
        "lease_seconds": float(os.environ.get("LEASE_SECONDS", "60")),
        "reminder_window_hours": int(os.environ.get("REMINDER_WINDOW_HOURS", "4")),
    }
    return Settings(**raw)
