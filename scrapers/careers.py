"""
Career page discovery and job opening parser.
Extracts open positions, job descriptions, metadata, and structured JobPosting schema.
"""

import json
import re
from datetime import date
from typing import List, Optional, Tuple, Dict, Any
import httpx
from bs4 import BeautifulSoup
from config.settings import settings
from database.models import Job
from core.job_matcher import JobMatcher
from browser.browser_manager import BrowserManager
from browser.duckduckgo import DuckDuckGoSearcher
from browser.google import GoogleSearcher
from utils.logger import get_logger
from utils.url_utils import clean_url, make_absolute_url, extract_domain, is_same_domain
from utils.text_utils import sanitize_text
from core.retrieval.dom_parser import DomScan, plausible_title, scan_document, title_of

logger = get_logger("careers_scraper")

# Explicit statements that a portal currently has nothing open (evidence for NO_VACANCIES).
NO_OPENINGS = re.compile(
    r"no\s+(?:current\s+|open\s+)?(?:openings|positions|vacancies|jobs|opportunities)\b|"
    r"there\s+are\s+(?:currently\s+)?no\s+(?:open\s+)?(?:positions|jobs|roles|openings)|"
    r"not\s+(?:currently\s+)?hiring|"
    r"no\s+(?:matching\s+)?(?:jobs|results|positions)\s+(?:were\s+)?found|"
    r"\b0\s+(?:jobs|results|openings|positions)\s+found", re.I)

CAREER_KEYWORDS = [
    "career", "careers", "job", "jobs", "opening", "openings",
    "join us", "join-us", "work with us", "work-with-us",
    "opportunities", "vacancies", "vacancy", "we are hiring", "hiring"
]

COMMON_CAREER_PATHS = [
    "/careers", "/career", "/jobs", "/job", "/join-us", "/joinus",
    "/work-with-us", "/vacancies", "/opportunities", "/about/careers"
]


class CareersScraper:
    """Discovers career portals and extracts structured job postings."""

    def __init__(self, timeout: Optional[int] = None, browser_manager: Optional[BrowserManager] = None):
        self.timeout = timeout or settings.get_config().request_timeout
        self.browser_manager = browser_manager
        self.headers = {
            "User-Agent": settings.get_config().user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        }
        self.ddg = DuckDuckGoSearcher()
        self.google = GoogleSearcher()
        self.last_html: Optional[str] = None
        self.last_scan: Optional[DomScan] = None
        self.last_discovery: Dict[str, Any] = {}

    def discover_career_url(
        self,
        base_url: str,
        company_name: str,
        homepage_html: Optional[str] = None
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Locates the company's career page URL.
        Returns: (career_url, source_method).
        """
        domain = extract_domain(base_url)
        logger.debug(f"Discovering career page for: {company_name} ({base_url})")

        # 1. Search homepage links if HTML provided
        if homepage_html:
            try:
                soup = BeautifulSoup(homepage_html, "html.parser")
                for a in soup.find_all("a", href=True):
                    href = a["href"]
                    link_text = sanitize_text(a.get_text() or "").lower()
                    href_lower = href.lower()

                    for kw in CAREER_KEYWORDS:
                        if kw in link_text or kw in href_lower:
                            abs_url = make_absolute_url(base_url, href)
                            if abs_url and not abs_url.endswith("#"):
                                logger.info(f"Career link found on homepage for {company_name}: {abs_url}")
                                return abs_url, "homepage_link"
            except Exception as e:
                logger.debug(f"Error checking homepage links: {e}")

        # 2. Try common URL endpoints
        for path in COMMON_CAREER_PATHS:
            test_url = make_absolute_url(base_url, path)
            if not test_url:
                continue
            try:
                with httpx.Client(timeout=8, follow_redirects=True, headers=self.headers, verify=False) as client:
                    resp = client.get(test_url)
                    if resp.status_code == 200 and len(resp.text) > 500:
                        logger.info(f"Career page confirmed via path {path}: {test_url}")
                        return str(resp.url), "common_path"
            except Exception:
                continue

        # 3. Search Engine Fallback (DuckDuckGo / Google)
        pref = settings.get_config().search_engine_fallback
        found_url = None

        if pref in ["duckduckgo", "auto"]:
            found_url = self.ddg.find_career_page(company_name, domain)
            if found_url:
                logger.info(f"Career page found via DuckDuckGo: {found_url}")
                return found_url, "duckduckgo_search"

        if not found_url and pref in ["google", "auto"]:
            found_url = self.google.find_career_page(company_name, domain)
            if found_url:
                logger.info(f"Career page found via Google: {found_url}")
                return found_url, "google_search"

        return None, None

    def extract_jobs(
        self,
        career_url: str,
        company_id: int,
        job_matcher: JobMatcher,
        html_content: Optional[str] = None
    ) -> List[Job]:
        """
        Parses career page HTML to extract job listings and scores them with job_matcher.
        """
        if not html_content:
            if self.browser_manager:
                try:
                    html_content = self.browser_manager.navigate(career_url, wait_seconds=2.0)
                except Exception as e:
                    logger.debug(f"Browser navigation for career URL {career_url} returned: {e}")

            if not html_content:
                try:
                    with httpx.Client(timeout=self.timeout, follow_redirects=True, headers=self.headers, verify=False) as client:
                        resp = client.get(career_url)
                        if resp.status_code == 200:
                            html_content = resp.text
                except Exception as e:
                    logger.warning(f"Failed to fetch career page {career_url}: {e}")
                    return []

        # Every vacancy the page supports is recorded here, matching or not, so a zero-job
        # result can always be explained (discovered vs. rejected by the profession filter).
        self.last_discovery = {"discovered": [], "rejected": [], "pending": [], "tabs": [], "counts": {},
                               "by_method": {"structured": 0, "dom": 0, "hidden_dom": 0, "html": 0}}
        self.last_scan = None
        if not html_content:
            self.last_html = None
            return []
        self.last_html = html_content

        jobs: List[Job] = []
        soup = BeautifulSoup(html_content, "html.parser")

        # 1. Parse JSON-LD Schema.org JobPosting
        schema_jobs = self._extract_jsonld_jobs(soup, career_url, company_id, job_matcher)
        jobs.extend(schema_jobs)

        # 2. Complete DOM: inactive tabs, collapsed accordions, expandable cards, tables, heading runs
        scan = scan_document(soup, career_url)
        self.last_scan = scan
        section_jobs = self._section_jobs(scan, career_url, company_id, job_matcher)
        section_titles = {section.title.casefold() for section in scan.sections}

        # 3. Parse HTML cards / elements
        html_jobs = [job for job in self._extract_html_job_cards(soup, career_url, company_id, job_matcher)
                     if job.title.casefold() not in section_titles]

        # Merge & deduplicate by title + link (same title in two locations is two vacancies)
        seen_titles = {j.title.lower() for j in jobs}
        seen_keys = {(j.title.lower(), j.job_url) for j in jobs}
        for hj in [*section_jobs, *html_jobs]:
            key = (hj.title.lower(), hj.job_url)
            if key in seen_keys or (hj.title.lower() in seen_titles and (hj.job_url == career_url or hj.url_shared)):
                continue
            jobs.append(hj)
            seen_keys.add(key)
            seen_titles.add(hj.title.lower())
            if hj.source == "career_page_html":
                self.last_discovery["by_method"]["html"] += 1

        # A link carried by several different titles (one apply form, the listing page itself)
        # cannot identify a vacancy.
        titles_by_url: Dict[str, set] = {}
        for job in jobs:
            titles_by_url.setdefault(job.job_url or "", set()).add(job.title.casefold())
        for job in jobs:
            if not job.job_url or job.job_url == career_url or len(titles_by_url[job.job_url or ""]) > 1:
                job.url_shared = True
        discovery = self.last_discovery
        discovery["discovered"] = list(dict.fromkeys(discovery["discovered"] + [job.title for job in jobs]))
        discovery["pending"] = list(scan.pending)
        discovery["tabs"] = list(scan.tabs)
        discovery["counts"] = dict(scan.counts)
        discovery["rejected"] += scan.rejected
        # A stale or invalid record of a vacancy that the page does list is not a rejected vacancy.
        current = {title.casefold() for title in discovery["discovered"]}
        discovery["rejected"] = [item for item in discovery["rejected"]
                                 if item["stage"] != "validation" or item["title"].casefold() not in current]

        logger.info(f"Extracted {len(jobs)} relevant jobs from {career_url} "
                    f"({len(discovery['discovered'])} vacancies discovered)")
        return jobs

    def _reject(self, title: str, stage: str, reason: str):
        rejected = self.last_discovery.setdefault("rejected", [])
        if len(rejected) < 80:
            rejected.append({"title": title[:80], "stage": stage, "reason": reason})

    def _section_jobs(self, scan: DomScan, career_url: str, company_id: int, job_matcher: JobMatcher) -> List[Job]:
        """Vacancies read from the complete DOM. Non-matching ones are counted, not silently dropped."""
        jobs: List[Job] = []
        for section in scan.sections:
            self.last_discovery["discovered"].append(section.title)
            self.last_discovery["by_method"]["hidden_dom" if section.hidden else "dom"] += 1
            score = job_matcher.calculate_relevance(title=section.title, description=section.description)
            if not job_matcher.is_relevant(score):
                self._reject(section.title, "profession",
                             f"relevance {score} is below the threshold for '{_profession(job_matcher)}'")
                continue
            job = Job(company_id=company_id, title=section.title, job_url=section.job_url or career_url,
                      location=section.location, employment_type=section.employment_type,
                      department=section.department, experience=section.experience,
                      description=section.description or None, requirements=section.requirements or None,
                      salary=section.salary, source="career_page_dom", relevance_score=score)
            job.url_shared = not section.job_url
            job.evidence = {key: value for key, value in {
                "method": f"page DOM ({section.container}{', hidden' if section.hidden else ''})",
                "title": section.title, "section": section.section_id, "tab": section.tab,
                "experience": section.experience, "location": section.location, "salary": section.salary,
                "employment_type": section.employment_type, "openings": section.openings,
                "application_url": section.apply_url}.items() if value}
            jobs.append(job)
        return jobs

    def _extract_jsonld_jobs(
        self,
        soup: BeautifulSoup,
        career_url: str,
        company_id: int,
        job_matcher: JobMatcher
    ) -> List[Job]:
        """Extracts jobs structured with Schema.org JobPosting."""
        jobs: List[Job] = []
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                raw = script.string or script.get_text() or ""
                if not raw.strip():
                    continue
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            for item in _jsonld_items(data):
                try:
                    types = item.get("@type")
                    types = types if isinstance(types, list) else [types]
                    if "JobPosting" not in types:
                        continue
                    title = sanitize_text(item.get("title") or item.get("name") or "")
                    if not title:
                        continue
                    expired = _expired(item.get("validThrough"))
                    if expired:
                        # Stale markup left on the page is not a published vacancy.
                        self._reject(title, "validation", f"structured data expired on {expired}")
                        continue
                    self.last_discovery.setdefault("discovered", []).append(title)
                    self.last_discovery.setdefault("by_method", {}).setdefault("structured", 0)
                    self.last_discovery["by_method"]["structured"] += 1
                    desc = sanitize_text(BeautifulSoup(item.get("description") or "", "html.parser").get_text(" "))
                    loc = _jsonld_location(item.get("jobLocation"))
                    emp_type = item.get("employmentType")
                    if isinstance(emp_type, list):
                        emp_type = ", ".join(str(value) for value in emp_type)
                    job_url = clean_url(item.get("url")) or career_url
                    score = job_matcher.calculate_relevance(title=title, description=desc)
                    if not job_matcher.is_relevant(score):
                        self._reject(title, "profession",
                                     f"relevance {score} is below the threshold for '{_profession(job_matcher)}'")
                        continue
                    salary_text, salary_min, currency = _jsonld_salary(item.get("baseSalary"))
                    experience = item.get("experienceRequirements")
                    if isinstance(experience, dict):
                        months = experience.get("monthsOfExperience")
                        experience = f"{float(months) / 12:g} years" if months not in (None, "") else experience.get("description")
                    identifier = item.get("identifier")
                    if isinstance(identifier, dict):
                        identifier = identifier.get("value")
                    remote = str(item.get("jobLocationType", "")).upper() == "TELECOMMUTE"
                    job = Job(
                        company_id=company_id,
                        title=title,
                        job_url=job_url,
                        location=loc or None,
                        employment_type=str(emp_type) if emp_type else None,
                        description=desc[:1500] if desc else None,
                        experience=sanitize_text(str(experience))[:120] if experience else None,
                        salary=salary_text,
                        posted_date=str(item.get("datePosted"))[:25] if item.get("datePosted") else None,
                        work_mode="Remote" if remote else None,
                        source="json_ld_schema",
                        relevance_score=score
                    )
                    job.salary_min = salary_min
                    job.salary_currency = currency
                    job.application_deadline = str(item.get("validThrough"))[:25] if item.get("validThrough") else None
                    job.external_job_id = str(identifier)[:60] if identifier else None
                    job.url_shared = job_url == career_url
                    job.evidence = {"method": "schema.org JobPosting", "title": title}
                    jobs.append(job)
                except Exception as exc:
                    logger.debug(f"Skipping malformed JobPosting on {career_url}: {exc}")
        return jobs

    def _extract_html_job_cards(
        self,
        soup: BeautifulSoup,
        career_url: str,
        company_id: int,
        job_matcher: JobMatcher
    ) -> List[Job]:
        """Extracts job openings from generic HTML tags, lists, cards, and tables."""
        jobs: List[Job] = []

        # Candidate containers with job-like classes or attributes
        candidates = soup.find_all(
            ["div", "li", "tr", "article", "section"],
            class_=re.compile(r"job|career|position|vacancy|opening|role|listing", re.I)
        )

        for el in candidates:
            # Look for header or link inside candidate
            title_tag = el.find(["h2", "h3", "h4", "h5", "a", "strong"])
            if not title_tag:
                continue

            title = sanitize_text(title_of(title_tag) or title_tag.get_text())
            if not title or len(title) < 3 or len(title) > 80 or not plausible_title(title):
                continue   # section labels ("Requirements", "Apply"), headlines and e-mail links are not jobs

            # Must contain at least some common role word or match target profession
            score = job_matcher.calculate_relevance(title=title)
            if not job_matcher.is_relevant(score):
                continue

            # Find job link
            link_tag = el.find("a", href=True) if el.name != "a" else el
            job_url = career_url
            if link_tag and link_tag.get("href") and not link_tag["href"].startswith(("#", "mailto:", "tel:", "javascript:")) \
                    and "email-protection" not in link_tag["href"]:
                abs_job_url = make_absolute_url(career_url, link_tag["href"])
                if abs_job_url:
                    job_url = abs_job_url

            # Extract snippet / location if present
            el_text = sanitize_text(el.get_text())
            location = None
            work_mode = None
            if "remote" in el_text.lower():
                work_mode = "Remote"
            elif "hybrid" in el_text.lower():
                work_mode = "Hybrid"
            elif "on-site" in el_text.lower() or "onsite" in el_text.lower():
                work_mode = "On-site"

            job = Job(
                company_id=company_id,
                title=title,
                job_url=job_url,
                location=location,
                work_mode=work_mode,
                description=el_text[:500] if len(el_text) > len(title) else None,
                source="career_page_html",
                relevance_score=score
            )
            job.evidence = {"method": "html job card", "title": title}
            jobs.append(job)

        return jobs

    def assess_completeness(self, html: Optional[str], jobs: List[Job], page_url: str = "",
                            discovered: Optional[int] = None, scan: Optional[DomScan] = None) -> Dict[str, Any]:
        """Decide whether traditional extraction plausibly captured every listing.

        One job is never treated as proof of completeness: pagination, load-more
        controls, search forms, external ATS links, visible counts larger than
        the extracted total and listing-only results all mark it incomplete.
        """
        reasons: List[str] = []
        visible_count = None
        if not html:
            return {"complete": False, "reasons": ["no page content"], "visible_count": None}
        soup = BeautifulSoup(html, "html.parser")
        controls = " | ".join(" ".join((el.get_text(" ", strip=True), el.get("aria-label", ""),
                                        el.get("placeholder", ""), el.get("value", "")))
                              for el in soup.select("a, button, input, [role='button']")[:400])
        if re.search(r"(?:^|\|)\s*(?:next|next page|›|»)\s*(?:\||$)|aria-label=.?next|\bpage\s+2\b", controls, re.I) or \
                soup.select("a[rel=next], [aria-label*='next' i], .pagination, nav[aria-label*='pagination' i]"):
            reasons.append("pagination")
        if re.search(r"load\s+more|show\s+more|view\s+more|see\s+more\s+jobs", controls, re.I):
            reasons.append("load more control")
        if re.search(r"search\s+(?:jobs|positions|roles|openings)|find\s+jobs|keyword|job\s+title", controls, re.I):
            reasons.append("search interface")
        if re.search(r"view\s+all\s+(?:jobs|openings|positions)|see\s+all\s+(?:jobs|openings)|all\s+open\s+positions",
                     controls, re.I):
            reasons.append("additional listing link")
        from scrapers.ats_feeds import detect_platform
        platform, _token = detect_platform(page_url, html)
        if platform != "custom" and platform not in (detect_platform(page_url)[0],):
            reasons.append(f"external {platform} portal")
        text = soup.get_text(" ", strip=True)[:6000]
        counts = [int(match.group(1)) for match in re.finditer(
            r"(\d{1,5})\s+(?:open\s+)?(?:jobs|positions|openings|vacancies|roles|results)\b", text, re.I)]
        found = max(len(jobs), int(discovered or 0))
        per_vacancy = bool(scan is not None and any(section.openings for section in scan.sections))
        if counts and not per_vacancy:   # "2 Vacancies" on each card is a head-count, not a listing total
            visible_count = max(counts)
            if visible_count > found:
                reasons.append(f"page lists {visible_count} openings, extracted {found}")
        if jobs and all(not (job.description and len(job.description) > 200) for job in jobs):
            reasons.append("listing-only details")
        if scan is not None and scan.pending:
            # Relevant tabs / expandable sections whose content only exists after interaction.
            reasons.append(f"{len(scan.pending)} unexplored interactive section(s)")
        hiring = bool(re.search(r"we(?:'|’)?re\s+hiring|we\s+are\s+hiring|current\s+openings?|open\s+positions?|"
                                r"job\s+openings?|join\s+our\s+team|vacanc(?:y|ies)", text, re.I))
        no_openings = bool(NO_OPENINGS.search(text))
        if not found and hiring and not no_openings:   # "no current openings" is a statement, not an indicator
            reasons.append("vacancy indicators without extracted jobs")
        return {"complete": bool(found) and not any(reason != "listing-only details" for reason in reasons),
                "reasons": reasons, "visible_count": visible_count, "discovered": found,
                "hiring_indicators": hiring, "no_openings_stated": no_openings and not found}


def _profession(job_matcher) -> str:
    return getattr(job_matcher, "custom_profession", None) or getattr(job_matcher, "profession", "") or "search"


def _expired(valid_through) -> Optional[str]:
    """ISO date of an already-passed ``validThrough``; None when absent, unparseable or still valid."""
    try:
        day = date.fromisoformat(str(valid_through)[:10])
    except (TypeError, ValueError):
        return None
    return day.isoformat() if day < date.today() else None


def _jsonld_items(data):
    """Yield every object in a JSON-LD document, including @graph and nested lists."""
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(reversed(item))
        elif isinstance(item, dict):
            yield item
            if isinstance(item.get("@graph"), list):
                stack.extend(reversed(item["@graph"]))


def _jsonld_location(raw_loc) -> str:
    places = raw_loc if isinstance(raw_loc, list) else [raw_loc]
    names = []
    for place in places:
        if isinstance(place, str):
            names.append(sanitize_text(place))
            continue
        if not isinstance(place, dict):
            continue
        addr = place.get("address", place)
        if isinstance(addr, dict):
            parts = [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")]
            parts = [p.get("name") if isinstance(p, dict) else p for p in parts]
            names.append(", ".join(str(p).strip() for p in parts if p and not str(p).startswith("{")))
        elif addr:
            names.append(str(addr).strip())
    return "; ".join(name for name in names if name)[:160]


def _jsonld_salary(base_salary):
    """Return (display text, minimum, currency) from schema.org MonetaryAmount."""
    if not isinstance(base_salary, dict):
        return None, None, None
    currency = base_salary.get("currency")
    value = base_salary.get("value")
    unit = None
    low = high = None
    if isinstance(value, dict):
        unit = value.get("unitText")
        low = value.get("minValue", value.get("value"))
        high = value.get("maxValue")
    elif value is not None:
        low = value
    try:
        low = float(low) if low is not None else None
        high = float(high) if high is not None else None
    except (TypeError, ValueError):
        return None, None, currency
    if low is None:
        return None, None, currency
    period = {"MONTH": "per month", "YEAR": "per annum", "HOUR": "per hour", "WEEK": "per week"}.get(
        str(unit or "").upper(), "")
    text = f"{currency or ''} {low:g}" + (f" - {high:g}" if high else "") + (f" {period}" if period else "")
    return text.strip(), low, currency
