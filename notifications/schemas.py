import re
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    preferred_job_roles: list[str] = Field(default_factory=list, max_length=30)
    preferred_locations: list[str] = Field(default_factory=list, max_length=30)
    preferred_skills: list[str] = Field(default_factory=list, max_length=50)
    minimum_salary: float | None = Field(default=None, ge=0)
    salary_currency: str = "INR"
    experience_level: str = Field(default="", max_length=100)
    employment_type: str = Field(default="", max_length=100)
    remote_preference: Literal["any", "remote", "onsite", "hybrid"] = "any"
    notification_time: str = "08:00"
    timezone: str = "Asia/Kolkata"

    @field_validator("notification_time")
    @classmethod
    def time_valid(cls, value):
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("Use HH:MM in 24-hour time.")
        return value

    @field_validator("timezone")
    @classmethod
    def zone_valid(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Use an IANA timezone such as Asia/Kolkata.") from exc
        return value

    @field_validator("preferred_job_roles", "preferred_locations", "preferred_skills")
    @classmethod
    def clean_list(cls, values):
        if any(not v.strip() or len(v) > 100 for v in values):
            raise ValueError("Preference entries must contain 1–100 characters.")
        return list(dict.fromkeys(v.strip().lower() for v in values))


class Subscription(Preferences):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    consent: Literal[True]

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value):
        return str(value).lower()
