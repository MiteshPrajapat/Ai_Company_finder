import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


class NotificationConfig(BaseModel):
    database_path: str = str(ROOT / "data" / "job_finder.db")
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = ""
    smtp_password: str = Field(default="", repr=False, exclude=True)
    smtp_from: EmailStr = "alerts@example.com"
    smtp_ssl: bool = False
    signing_secret: str = Field(default="", repr=False, exclude=True)
    admin_token: str = Field(default="", repr=False, exclude=True)
    public_url: str = "http://127.0.0.1:8765"
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    default_time: str = "08:00"
    default_timezone: str = "Asia/Kolkata"
    initial_lookback_hours: int = Field(default=24, ge=1, le=8760)
    freshness_days: int = Field(default=30, ge=1, le=365)
    batch_size: int = Field(default=30, ge=1, le=100)
    emails_per_minute: int = Field(default=20, ge=1, le=600)

    @field_validator("database_path")
    @classmethod
    def absolute_database(cls, value):
        return str((ROOT / value).resolve())

    @model_validator(mode="after")
    def schedule_valid(self):
        from .schemas import Preferences

        Preferences(notification_time=self.default_time, timezone=self.default_timezone)
        return self

    @classmethod
    def from_env(cls):
        aliases = {
            "database_path": "DATABASE_PATH",
            "smtp_host": "SMTP_HOST",
            "smtp_port": "SMTP_PORT",
            "smtp_username": "SMTP_USERNAME",
            "smtp_password": "SMTP_PASSWORD",
            "smtp_from": "SMTP_FROM",
            "smtp_ssl": "SMTP_SSL",
        }
        return cls(
            **{
                field: os.environ[aliases.get(field, "NOTIFY_" + field.upper())]
                for field in cls.model_fields
                if aliases.get(field, "NOTIFY_" + field.upper()) in os.environ
            }
        )

    def validate_service(self):
        if len(self.signing_secret) < 32 or len(self.admin_token) < 32:
            raise ValueError(
                "Set NOTIFY_SIGNING_SECRET and NOTIFY_ADMIN_TOKEN to independent random values of at least 32 characters."
            )
        if self.signing_secret == self.admin_token:
            raise ValueError("Signing secret and admin token must differ.")
        if not self.smtp_host:
            raise ValueError("Configure SMTP_HOST before starting delivery.")
        if self.smtp_username and not self.smtp_password:
            raise ValueError("Configure SMTP_PASSWORD before starting delivery. Gmail requires an App Password for this SMTP transport.")
        if self.host not in (
            "127.0.0.1",
            "localhost",
            "::1",
        ) and not self.public_url.startswith("https://"):
            raise ValueError("A public deployment requires an HTTPS NOTIFY_PUBLIC_URL.")
