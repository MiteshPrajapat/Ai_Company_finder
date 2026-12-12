"""
Data models for Job Finder AI.
Supports multi-source aggregation, job deduplication, company aliasing, and source tracking.
"""

from dataclasses import dataclass, field, asdict
from typing import Optional, List, Dict, Any
from datetime import datetime


@dataclass
class SearchSession:
    id: Optional[int] = None
    city: str = ""
    state: str = ""
    country: str = ""
    profession: str = ""
    custom_profession: Optional[str] = None
    company_type: str = ""
    custom_company_type: Optional[str] = None
    result_limit: int = 10
    enrich_enabled: bool = True
    enrich_career_portals: bool = True
    enrich_linkedin_website: bool = True
    auto_browser: bool = True
    status: str = "PENDING"  # PENDING, RUNNING, COMPLETED, STOPPED, FAILED
    created_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    # Runtime-only options (not stored in the searches table).
    search_mode: str = "smart"  # fast, smart, deep
    natural_query: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CompanyAlias:
    id: Optional[int] = None
    company_id: int = 0
    alias: str = ""
    created_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Company:
    id: Optional[int] = None
    company_key: str = ""
    search_id: Optional[int] = None
    name: str = ""
    normalized_name: str = ""
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    official_domain: Optional[str] = None
    website: Optional[str] = None
    company_type: Optional[str] = None
    company_type_source: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    maps_url: Optional[str] = None
    rating: Optional[float] = None
    review_count: Optional[int] = None
    category: Optional[str] = None
    website_url: Optional[str] = None
    website_domain: Optional[str] = None
    website_status: str = "UNKNOWN"  # LIVE, OFFLINE, TIMEOUT, BLOCKED, UNKNOWN
    website_checked_at: Optional[str] = None
    career_url: Optional[str] = None
    career_url_source: Optional[str] = None
    career_status: str = "PENDING"  # PENDING, FOUND, NOT_FOUND, BLOCKED
    linkedin_url: Optional[str] = None
    facebook_url: Optional[str] = None
    instagram_url: Optional[str] = None
    twitter_url: Optional[str] = None
    youtube_url: Optional[str] = None
    github_url: Optional[str] = None
    other_social_urls: Optional[str] = None
    enrichment_status: str = "PENDING"  # PENDING, ENRICHING, COMPLETED, FAILED, STOPPED, OFFLINE
    # Job discovery result, separate from the execution status above (a COMPLETED run can find nothing).
    discovery_outcome: Optional[str] = None  # SUCCESS, NO_MATCHING_JOBS, NO_VACANCIES, EXTRACTION_FAILED, ...
    jobs_discovered: Optional[int] = None    # every vacancy found before profession/eligibility filters
    created_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))

    # Joined / in-memory collections
    aliases: List[str] = field(default_factory=list)
    job_count: int = 0
    email_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def discovery_note(self) -> str:
        """Plain-language result of the last career search; empty when it has not run."""
        notes = {
            "NO_MATCHING_JOBS": "vacancies were found on the career portal, but none matched this search",
            "NO_VACANCIES": "the career portal states that there are no current openings",
            "EXTRACTION_FAILED": "vacancies could not be read from this portal; zero is not confirmed",
            "PORTAL_NOT_FOUND": "no career portal was found for this company",
            "PORTAL_UNSUPPORTED": "the career portal could not be read automatically",
            "ACCESS_RESTRICTED": "the career portal restricted automated access",
            "AUTHENTICATION_REQUIRED": "the career portal requires a login",
            "HUMAN_INTERVENTION_REQUIRED": "the career portal requires a human check (CAPTCHA)",
            "BUDGET_EXHAUSTED": "the search budget ran out before the portal was fully explored",
            "PARTIAL_SUCCESS": "the portal may hold more vacancies than were read",
            "CANCELLED": "the search was cancelled",
        }
        if not self.discovery_outcome:
            return ""
        discovered = self.jobs_discovered or 0
        counts = f"{self.job_count} matching of {discovered} vacancies discovered" if discovered else \
            f"{self.job_count} matching jobs"
        detail = notes.get(self.discovery_outcome)
        return f"{counts} ({self.discovery_outcome})" + (f": {detail}" if detail else "")


@dataclass
class JobSource:
    id: Optional[int] = None
    job_id: int = 0
    source: str = "career_portal"  # career_portal, indeed, unstop, linkedin, glassdoor
    source_job_id: Optional[str] = None
    source_url: str = ""
    is_primary: bool = False
    first_seen: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    last_seen: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    is_active: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JobSkill:
    id: Optional[int] = None
    job_id: int = 0
    skill: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Job:
    id: Optional[int] = None
    company_id: int = 0
    title: str = ""
    normalized_title: Optional[str] = None
    job_url: Optional[str] = None
    location: Optional[str] = None
    employment_type: Optional[str] = None  # Full Time, Part Time, Contract, Internship
    department: Optional[str] = None
    experience: Optional[str] = None
    remote_type: Optional[str] = None  # Remote, Hybrid, On-site
    posted_date: Optional[str] = None
    description: Optional[str] = None
    requirements: Optional[str] = None
    salary: Optional[str] = None
    work_mode: Optional[str] = None  # Remote, Hybrid, On-site
    source: Optional[str] = None  # Primary source or initial source
    relevance_score: int = 0  # 0 - 100
    is_active: bool = True
    created_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))

    # Auxiliary display fields & relational collections
    company_name: Optional[str] = None
    sources: List[JobSource] = field(default_factory=list)
    skills: List[str] = field(default_factory=list)
    external_job_id: Optional[str] = None
    job_fingerprint: Optional[str] = None
    posted_at: Optional[str] = None
    first_seen_at: Optional[str] = None
    application_deadline: Optional[str] = None
    salary_min: Optional[float] = None
    salary_currency: Optional[str] = None
    # Runtime-only: job_url is a page or application link shared with other vacancies,
    # so it cannot identify this job on its own (identity = company + title + location).
    url_shared: bool = False

    def dedupe_key(self) -> str:
        """In-memory identity: the URL alone only when it belongs to this vacancy."""
        title = " ".join((self.title or "").split()).casefold()
        if self.url_shared or not self.job_url:
            return f"{self.job_url or ''}|{title}|{(self.location or '').strip().casefold()}"
        return self.job_url

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["sources"] = [s.to_dict() if isinstance(s, JobSource) else s for s in self.sources]
        return d


def merge_job(jobs: Dict[str, "Job"], job: "Job") -> bool:
    """Add ``job`` to ``jobs`` (keyed by ``dedupe_key``); True when it is a new vacancy.

    A vacancy that shares its page with others is the same vacancy when the title matches
    and one of the two records has no location yet (header read first, details later):
    the record with more detail is kept instead of storing both.
    """
    def detail(item: "Job") -> int:
        return sum(1 for name in ("location", "description", "requirements", "salary", "employment_type",
                                  "experience") if getattr(item, name, None))

    key = job.dedupe_key()
    if key in jobs:
        if detail(job) > detail(jobs[key]):
            jobs[key] = job
        return False
    if job.url_shared or not job.job_url:
        title = " ".join((job.title or "").split()).casefold()
        for other_key, other in list(jobs.items()):
            if (other.url_shared or not other.job_url) and (other.job_url or "") == (job.job_url or "") and \
                    " ".join((other.title or "").split()).casefold() == title and \
                    (not (other.location or "").strip() or not (job.location or "").strip()):
                if detail(job) >= detail(other):
                    # keep the position of the first sighting, replace its content
                    rebuilt = {(key if k == other_key else k): (job if k == other_key else v) for k, v in jobs.items()}
                    jobs.clear()
                    jobs.update(rebuilt)
                return False
    jobs[key] = job
    return True


@dataclass
class NormalizedJob:
    """
    Standard intermediate representation output by every source adapter before deduplication.
    """
    company_name: str
    job_title: str
    source: str  # career_portal, indeed, unstop, linkedin, glassdoor
    source_url: str
    source_job_id: Optional[str] = None
    company_domain: Optional[str] = None
    company_website: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    location: Optional[str] = None
    remote_type: Optional[str] = None  # Remote, Hybrid, On-site
    employment_type: Optional[str] = None  # Full Time, Part Time, Contract, Internship
    experience: Optional[str] = None
    salary: Optional[str] = None
    description: Optional[str] = None
    requirements: Optional[str] = None
    skills: List[str] = field(default_factory=list)
    posted_date: Optional[str] = None
    department: Optional[str] = None
    raw_data: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Contact:
    id: Optional[int] = None
    company_id: int = 0
    email: str = ""
    email_type: str = "General"  # Careers, HR, Jobs, General, Sales, Support
    source_url: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Resume:
    id: Optional[int] = None
    name: str = ""
    file_path: str = ""
    extracted_text: str = ""
    is_default: bool = False
    created_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JobApplication:
    id: Optional[int] = None
    job_id: int = 0
    company_id: int = 0
    resume_id: Optional[int] = None
    hr_email: str = ""
    subject: str = ""
    email_body: str = ""
    match_score: int = 0
    status: str = "DRAFT"  # DRAFT, READY_TO_SEND, BROWSER_OPENED, SENT, REJECTED, INTERVIEW
    activity_log: str = ""  # Multi-line timestamped log
    applied_at: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))

    # Auxiliary display fields
    job_title: Optional[str] = None
    company_name: Optional[str] = None
    resume_name: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AIAnalysisResult:
    match_score: int = 0
    required_skills: List[str] = field(default_factory=list)
    preferred_skills: List[str] = field(default_factory=list)
    matched_skills: List[str] = field(default_factory=list)
    missing_skills: List[str] = field(default_factory=list)
    experience_level: str = ""
    summary: str = ""
    generated_subject: str = ""
    generated_body: str = ""
    raw_response: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
