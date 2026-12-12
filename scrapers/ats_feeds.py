"""Official public job-board APIs for common applicant tracking systems.

These endpoints are published by the ATS vendors for job boards to consume, so
they are preferred over browser automation whenever a portal is recognised.
Portals without a documented public feed (Workday, iCIMS, Taleo, SAP
SuccessFactors, Oracle Recruiting, Zoho Recruit) are only *detected* here and
left to traditional extraction and AI navigation.
"""

from __future__ import annotations

import html as html_lib
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup

from config.settings import settings
from database.models import Job
from utils.logger import get_logger

logger = get_logger("ats_feeds")

FEED_PLATFORMS = {"greenhouse", "lever", "ashby", "smartrecruiters"}
_PATTERNS = [
    ("greenhouse", re.compile(r"(?:job-)?boards(?:-api)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=|v1/boards/)?([A-Za-z0-9_-]+)", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_.-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)", re.I)),
    ("smartrecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", re.I)),
    ("workday", re.compile(r"([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com", re.I)),
    ("icims", re.compile(r"([a-z0-9-]+)\.icims\.com", re.I)),
    ("taleo", re.compile(r"([a-z0-9-]+)\.taleo\.net", re.I)),
    ("successfactors", re.compile(r"(?:career\d*\.successfactors\.(?:com|eu)|([a-z0-9-]+)\.jobs\.sap\.com|jobs\.sap\.com)", re.I)),
    ("oracle", re.compile(r"([a-z0-9-]+)\.(?:[a-z0-9-]+\.)*oraclecloud\.com/hcmUI/CandidateExperience", re.I)),
    ("zoho", re.compile(r"([a-z0-9-]+)\.zohorecruit\.(?:com|in|eu)", re.I)),
]
_IGNORED_TOKENS = {"embed", "v1", "boards", "jobs", "job_board", "api", "js", "careers"}


def detect_platform(url: Optional[str], html: Optional[str] = None) -> tuple[str, Optional[str]]:
    """Return (platform, board token). ``custom`` when no known ATS is recognised."""
    if url:
        parts = urlsplit(url)
        if "greenhouse.io" in (parts.netloc or "") and "for" in parse_qs(parts.query):
            return "greenhouse", parse_qs(parts.query)["for"][0]
        for name, pattern in _PATTERNS:
            match = pattern.search(url)
            if match:
                token = match.group(1) if match.groups() and match.group(1) else None
                if token and token.lower() in _IGNORED_TOKENS:
                    token = None
                return name, token
    if html:
        for name, pattern in _PATTERNS:
            for match in pattern.finditer(html[:400000]):
                token = match.group(1) if match.groups() and match.group(1) else None
                if token and token.lower() not in _IGNORED_TOKENS:
                    return name, token
    return "custom", None


def _text(value: Optional[str], limit: int = 1500) -> Optional[str]:
    if not value:
        return None
    text = BeautifulSoup(html_lib.unescape(value), "html.parser").get_text(" ", strip=True)
    return text[:limit] or None


def _ms_date(value) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return None


def _make_job(company_id: int, title: str, url: str, platform: str, evidence: dict, **fields) -> Job:
    job = Job(company_id=company_id, title=title.strip(), job_url=url, source=f"ats_{platform}",
              **{key: value for key, value in fields.items() if key in Job.__dataclass_fields__})
    for key in ("external_job_id", "application_deadline", "salary_min", "salary_currency"):
        if fields.get(key) is not None:
            setattr(job, key, fields[key])
    job.evidence = {"method": f"{platform} public API", **evidence}
    return job


def _greenhouse(data, token, company_id):
    jobs = []
    for item in (data or {}).get("jobs", []):
        if not item.get("title") or not item.get("absolute_url"):
            continue
        departments = ", ".join(d.get("name", "") for d in item.get("departments") or [] if d.get("name"))
        jobs.append(_make_job(company_id, item["title"], item["absolute_url"], "greenhouse",
                              {"title": item["title"]},
                              location=(item.get("location") or {}).get("name"),
                              department=departments or None,
                              description=_text(item.get("content")),
                              posted_date=(item.get("updated_at") or "")[:10] or None,
                              external_job_id=str(item.get("id")) if item.get("id") else None))
    return jobs


def _lever(data, token, company_id):
    jobs = []
    for item in data if isinstance(data, list) else []:
        if not item.get("text") or not item.get("hostedUrl"):
            continue
        categories = item.get("categories") or {}
        salary = item.get("salaryRange") or {}
        salary_text = None
        if salary.get("min") is not None:
            salary_text = f"{salary.get('currency', '')} {salary.get('min')} - {salary.get('max', '')} {salary.get('interval', '')}".strip()
        jobs.append(_make_job(company_id, item["text"], item["hostedUrl"], "lever", {"title": item["text"]},
                              location=categories.get("location"), department=categories.get("team") or categories.get("department"),
                              employment_type=categories.get("commitment"),
                              work_mode=(item.get("workplaceType") or "").replace("onsite", "On-site").title() or None,
                              description=(item.get("descriptionPlain") or "")[:1500] or None,
                              salary=salary_text, salary_min=salary.get("min"), salary_currency=salary.get("currency"),
                              posted_date=_ms_date(item.get("createdAt")),
                              external_job_id=item.get("id")))
    return jobs


def _ashby(data, token, company_id):
    jobs = []
    for item in (data or {}).get("jobs", []):
        url = item.get("jobUrl") or item.get("applyUrl")
        if not item.get("title") or not url or item.get("isListed") is False:
            continue
        compensation = (item.get("compensation") or {}).get("compensationTierSummary")
        jobs.append(_make_job(company_id, item["title"], url, "ashby", {"title": item["title"]},
                              location=item.get("location"), department=item.get("department") or item.get("team"),
                              employment_type=item.get("employmentType"),
                              work_mode="Remote" if item.get("isRemote") else (item.get("workplaceType") or None),
                              description=(item.get("descriptionPlain") or "")[:1500] or None,
                              salary=compensation, posted_date=(item.get("publishedAt") or "")[:10] or None,
                              external_job_id=item.get("id")))
    return jobs


def _smartrecruiters(data, token, company_id):
    jobs = []
    for item in (data or {}).get("content", []):
        if not item.get("name") or not item.get("id"):
            continue
        loc = item.get("location") or {}
        location = ", ".join(part for part in (loc.get("city"), loc.get("region"), loc.get("country")) if part)
        jobs.append(_make_job(company_id, item["name"], f"https://jobs.smartrecruiters.com/{token}/{item['id']}",
                              "smartrecruiters", {"title": item["name"]},
                              location=location or None,
                              department=(item.get("department") or {}).get("label"),
                              employment_type=(item.get("typeOfEmployment") or {}).get("label"),
                              experience=(item.get("experienceLevel") or {}).get("label"),
                              work_mode="Remote" if loc.get("remote") else None,
                              posted_date=(item.get("releasedDate") or "")[:10] or None,
                              external_job_id=item.get("refNumber") or item.get("id")))
    return jobs


SMARTRECRUITERS_PAGE = 100
SMARTRECRUITERS_MAX_PAGES = 20


def _smartrecruiters_rest(client, url, first, jobs, token, company_id):
    """Follow the documented offset paging so boards with more than one page are read completely.

    Bounded by SMARTRECRUITERS_MAX_PAGES; a failed later page keeps what was already read.
    """
    total = (first or {}).get("totalFound")
    seen = {job.job_url for job in jobs}
    offset = len((first or {}).get("content") or [])
    for _ in range(SMARTRECRUITERS_MAX_PAGES - 1):
        if not offset or offset % SMARTRECRUITERS_PAGE or (isinstance(total, int) and offset >= total):
            break
        try:
            response = client.get(f"{url}&offset={offset}")
            if response.status_code != 200:
                logger.info("smartrecruiters feed for %s stopped at offset %s: HTTP %s", token, offset,
                            response.status_code)
                break
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("smartrecruiters feed for %s stopped at offset %s: %s", token, offset, type(exc).__name__)
            break
        content = (data or {}).get("content") or []
        fresh = [job for job in _smartrecruiters(data, token, company_id) if job.job_url not in seen]
        if not content or not fresh:
            break
        seen.update(job.job_url for job in fresh)
        jobs.extend(fresh)
        offset += len(content)
    return jobs


_ENDPOINTS = {
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true", _greenhouse),
    "lever": ("https://api.lever.co/v0/postings/{token}?mode=json", _lever),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true", _ashby),
    "smartrecruiters": ("https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=100", _smartrecruiters),
}


def fetch_feed_jobs(platform: str, token: Optional[str], company_id: int = 0, job_matcher=None,
                    client: Optional[httpx.Client] = None, timeout: Optional[float] = None) -> Optional[list[Job]]:
    """Fetch all postings from a recognised ATS feed. Returns None when no feed applies or the request fails."""
    if platform not in _ENDPOINTS or not token:
        return None
    url_template, parser = _ENDPOINTS[platform]
    url = url_template.format(token=token)
    own_client = client is None
    client = client or httpx.Client(timeout=timeout or settings.get_config().request_timeout,
                                    headers={"User-Agent": settings.get_config().user_agent,
                                             "Accept": "application/json"},
                                    follow_redirects=True)
    try:
        response = client.get(url)
        if response.status_code != 200:
            logger.info("%s feed for %s returned HTTP %s", platform, token, response.status_code)
            return None
        data = response.json()
        jobs = parser(data, token, company_id)
        if platform == "smartrecruiters":
            jobs = _smartrecruiters_rest(client, url, data, jobs, token, company_id)
    except (httpx.HTTPError, ValueError) as exc:
        logger.info("%s feed for %s failed: %s", platform, token, type(exc).__name__)
        return None
    finally:
        if own_client:
            client.close()
    if job_matcher is None:
        return jobs
    relevant = []
    for job in jobs:
        score = job_matcher.calculate_relevance(title=job.title, description=job.description or "")
        if job_matcher.is_relevant(score):
            job.relevance_score = score
            relevant.append(job)
    return relevant
