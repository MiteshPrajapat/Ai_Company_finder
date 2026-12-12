"""Authenticated job-only ingestion for a scraper running on another machine."""

from datetime import datetime, timezone

from pydantic import BaseModel, Field, HttpUrl, TypeAdapter, field_validator

from .identity import canonical_url


class FeedJob(BaseModel):
    company_name: str = Field(min_length=1, max_length=200)
    company_website: HttpUrl | None = None
    title: str = Field(min_length=1, max_length=200)
    job_url: HttpUrl
    source: str = Field(min_length=1, max_length=50)
    external_job_id: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=50000)
    location: str = Field(default="", max_length=200)
    skills: list[str] = Field(default_factory=list, max_length=100)
    employment_type: str = ""
    experience: str = ""
    remote_type: str = ""
    salary: str = ""
    salary_min: float | None = Field(default=None, ge=0)
    salary_currency: str | None = None
    posted_at: str | None = None
    first_seen_at: str | None = None
    application_deadline: str | None = None
    is_active: bool = True

    @field_validator("posted_at", "first_seen_at", "application_deadline")
    @classmethod
    def valid_date(cls, value):
        if value is None:
            return value
        date = datetime.fromisoformat(value)
        if date.tzinfo:
            date = date.astimezone(timezone.utc).replace(tzinfo=None)
        return (
            date.strftime("%Y-%m-%d")
            if len(value) == 10
            else date.strftime("%Y-%m-%d %H:%M:%S")
        )


def import_jobs(config, payload):
    if not isinstance(payload, list) or len(payload) > 100:
        raise ValueError("Provide at most 100 jobs per request")
    jobs = TypeAdapter(list[FeedJob]).validate_python(payload)
    from core.normalizer import JobNormalizer
    from database.database import Database
    from database.models import Company, Job
    from database.repositories import CompaniesRepository, JobsRepository

    db = Database(config.database_path)
    try:
        companies, repository = CompaniesRepository(db), JobsRepository(db)
        ids = []
        for item in jobs:
            data = item.model_dump()
            name = data.pop("company_name")
            website = data.pop("company_website")
            company = companies.get_by_name(name)
            if not company:
                company = Company(
                    name=name,
                    normalized_name=JobNormalizer.normalize_company_name(name),
                    company_key=JobNormalizer.generate_company_key(name),
                    website_url=str(website) if website else None,
                )
                company.id = companies.upsert(company)
            data["job_url"] = canonical_url(str(item.job_url))
            ids.append(repository.upsert(Job(company_id=company.id, **data)))
        return {"accepted": len(ids), "job_ids": ids}
    finally:
        db.close()
