"""Multi-level retrieval engine: the cheapest reliable strategy first, escalation only when needed.

    Level 1  navigation memory        (verified portal URL / learned path from SQLite)
    Level 2  official ATS feed        (Greenhouse, Lever, Ashby, SmartRecruiters)
    Level 3  raw HTML over HTTP       (pooled client, no browser)
    Level 4  complete DOM parsing     (JSON-LD, hidden tabs, accordions, cards, tables)
    Level 5  bounded link crawl       (career-related same-site pages only)
    Level 6  web-search fallback      (existing DuckDuckGo/Google lookup inside portal discovery)
    Level 7  browser rendering        (JavaScript-rendered pages)
    Level 8  autonomous browser agent (LangGraph CareerAgent: tabs, accordions, forms, pagination)

Companies always come from the caller (Google Maps discovery or another source
adapter); this engine never discovers companies. It reuses CareersScraper, the
ATS adapters, PortalMemory and (through ``browser_stage``) the CareerAgent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from config.settings import settings
from core.retrieval.http_fetcher import HttpFetcher
from core.retrieval.link_crawler import crawl
from database.models import Job, merge_job
from utils.logger import get_logger
from utils.url_utils import extract_domain

logger = get_logger("retrieval_engine")

CRAWL_SCALE = {"fast": (1, 4), "smart": (2, 10), "deep": (3, 20)}   # (depth, pages) caps per mode


def new_diagnostics() -> Dict[str, Any]:
    return {"career_page_detected": False, "retrieval_levels": [], "http_requests": 0, "pages_crawled": 0,
            "interactive": {"tabs": 0, "accordions": 0, "modals": 0}, "relevant_tabs": [], "tabs_activated": 0,
            "accordions_expanded": 0, "browser_actions": 0, "browser_action_failures": 0, "ai_decisions": 0,
            "structured_count": 0, "dom_count": 0, "hidden_dom_count": 0, "html_count": 0, "feed_count": 0,
            "ai_count": 0, "total_discovered": 0, "discovered_titles": [], "unexplored_sections": 0,
            "rejections": {}, "rejected": [], "duplicates": 0, "saved": 0, "displayed": 0,
            "outcome": None, "stop_reason": "", "explanation": ""}


@dataclass
class RetrievalResult:
    jobs: List[Job] = field(default_factory=list)
    outcome: Optional[str] = None
    complete: bool = False
    career_url: Optional[str] = None
    career_source: Optional[str] = None
    cached_url: Optional[str] = None
    platform: str = "custom"
    job_matcher: Any = None
    assessment: Dict[str, Any] = field(default_factory=dict)
    diagnostics: Dict[str, Any] = field(default_factory=new_diagnostics)


class IntelligentWebRetrievalEngine:
    def __init__(self, careers_scraper, fetcher: Optional[HttpFetcher] = None):
        self.scraper = careers_scraper
        self.fetcher = fetcher or HttpFetcher()

    # ------------------------------------------------------------------ helpers
    def _absorb(self, diag: Dict[str, Any]):
        """Fold the scraper's last page into the per-company diagnostics."""
        found = self.scraper.last_discovery or {}
        for title in found.get("discovered", []):
            if title.casefold() not in {item.casefold() for item in diag["discovered_titles"]}:
                diag["discovered_titles"].append(title)
        known = {(item["title"].casefold(), item["stage"]) for item in diag["rejected"]}
        for item in found.get("rejected", []):
            if (item["title"].casefold(), item["stage"]) not in known and len(diag["rejected"]) < 80:
                diag["rejected"].append(item)
        methods = found.get("by_method", {})
        diag["structured_count"] += methods.get("structured", 0)
        diag["dom_count"] += methods.get("dom", 0)
        diag["hidden_dom_count"] += methods.get("hidden_dom", 0)
        diag["html_count"] += methods.get("html", 0)
        for key, value in (found.get("counts") or {}).items():
            diag["interactive"][key] = max(diag["interactive"].get(key, 0), int(value or 0))
        for tab in found.get("tabs", []):
            if tab.get("relevant") and tab["label"] not in diag["relevant_tabs"]:
                diag["relevant_tabs"].append(tab["label"])
        diag["unexplored_sections"] = len(found.get("pending", []))
        diag["total_discovered"] = len(diag["discovered_titles"])

    @staticmethod
    def _merge(jobs: Dict[str, Job], extra: List[Job]):
        for job in extra:
            merge_job(jobs, job)

    def _feed(self, platform, token, company, job_matcher, result, emit, report):
        from scrapers.ats_feeds import fetch_feed_jobs
        emit(f"Reading official {platform.title()} job feed ({token})...")
        feed_jobs = fetch_feed_jobs(platform, token, company.id)
        if feed_jobs:
            # A non-empty official board is authoritative; filter by relevance here.
            relevant = []
            for job in feed_jobs:
                score = job_matcher.calculate_relevance(title=job.title, description=job.description or "")
                if job_matcher.is_relevant(score):
                    job.relevance_score = score
                    relevant.append(job)
                elif len(result.diagnostics["rejected"]) < 80:
                    result.diagnostics["rejected"].append(
                        {"title": job.title[:80], "stage": "profession", "reason": f"relevance {score} below threshold"})
            result.diagnostics["feed_count"] = len(feed_jobs)
            result.diagnostics["discovered_titles"] += [job.title for job in feed_jobs][:60]
            result.diagnostics["total_discovered"] = max(len(feed_jobs), len(result.diagnostics["discovered_titles"]))
            result.diagnostics["retrieval_levels"].append("ats_feed")
            report["portal_found"] = True
            report["extraction_strategy"] = f"{platform}_api"
            report["feed_total"] = len(feed_jobs)
            emit(f"{platform.title()} feed: {len(feed_jobs)} postings, {len(relevant)} relevant")
            return relevant, True
        if feed_jobs == []:
            # Some APIs return an empty list for unknown boards: never conclude "no vacancies" from that.
            emit(f"{platform.title()} feed returned no postings; verifying with the career page")
        return [], False

    # ------------------------------------------------------------------ entry point
    def discover_jobs(self, company, job_matcher, search_intent=None, search_budget=None,
                      cancellation_token: Optional[Callable[[], bool]] = None, *, mode: str = "smart",
                      memory=None, homepage_html: str = "", emit: Optional[Callable[[str], None]] = None,
                      browser_stage: Optional[Callable] = None, report: Optional[Dict[str, Any]] = None
                      ) -> RetrievalResult:
        from scrapers.ats_feeds import FEED_PLATFORMS, detect_platform

        stopped = cancellation_token or (lambda: False)
        emit = emit or (lambda _message: None)
        report = report if report is not None else {}
        cfg = settings.get_config()
        result = RetrievalResult()
        diag = result.diagnostics
        requests_before = self.fetcher.requests

        # ---- Level 1: navigation memory, else portal discovery (homepage link, common paths, web search)
        emit("Discovering company career portal...")
        result.cached_url = memory.get(company.company_key) if memory is not None else None
        if result.cached_url:
            career_url, career_source = result.cached_url, "portal_memory"
            diag["retrieval_levels"].append("navigation_memory")
        else:
            career_url, career_source = self.scraper.discover_career_url(
                base_url=company.website_url, company_name=company.name, homepage_html=homepage_html)
            if career_source in ("duckduckgo_search", "google_search"):
                diag["retrieval_levels"].append("web_search")
        result.career_url, result.career_source = career_url, career_source
        diag["career_page_detected"] = bool(career_url)
        platform, token = detect_platform(career_url, None)
        if platform == "custom" and homepage_html:
            platform, token = detect_platform(company.website_url, homepage_html)
        if mode != "fast":
            from core.ai.search_intent import CompositeMatcher, expand_queries
            base_profession = job_matcher.custom_profession or job_matcher.profession
            variants = expand_queries(base_profession, limit=max(0, int(cfg.ai_max_query_variants)))
            if variants:
                job_matcher = CompositeMatcher(job_matcher, variants)
                report["relevance_variants"] = variants
        result.job_matcher = job_matcher

        jobs: Dict[str, Job] = {}
        complete = False
        html = None
        assessment: Dict[str, Any] = {}

        # ---- Level 2: official structured feed
        if platform in FEED_PLATFORMS and token and not stopped():
            feed_jobs, complete = self._feed(platform, token, company, job_matcher, result, emit, report)
            self._merge(jobs, feed_jobs)

        # ---- Levels 3-4 (and 7 when HTTP cannot see the content): fetch, parse the complete DOM
        if not complete and career_url and not stopped():
            emit(f"Found Career Portal: {career_url} ({career_source})")
            emit("Extracting active job postings and calculating relevance scores...")
            page = self.fetcher.fetch(career_url, stopped)
            extracted: List[Job] = []
            if page.ok:
                diag["retrieval_levels"] += ["http_html", "dom"]
                html = page.html
                extracted = self.scraper.extract_jobs(career_url=career_url, company_id=company.id,
                                                      job_matcher=job_matcher, html_content=html)
                self._absorb(diag)
                if platform == "custom":
                    platform, token = detect_platform(career_url, html)
                    if platform in FEED_PLATFORMS and token and not stopped():
                        feed_jobs, complete = self._feed(platform, token, company, job_matcher, result, emit, report)
                        self._merge(jobs, feed_jobs)
            if not complete and (not page.ok or not diag["discovered_titles"]) and not stopped():
                # Raw HTML unavailable or empty of vacancies: let the browser render it (or the
                # scraper's own fetch when no browser is attached).
                if getattr(self.scraper, "browser_manager", None) is not None:
                    diag["retrieval_levels"].append("browser_render")
                extracted = self.scraper.extract_jobs(career_url=career_url, company_id=company.id,
                                                      job_matcher=job_matcher)
                html = self.scraper.last_html
                self._absorb(diag)
            self._merge(jobs, extracted)
            if not complete:
                assessment = self.scraper.assess_completeness(
                    html, extracted, career_url, discovered=diag["total_discovered"], scan=self.scraper.last_scan)
                complete = assessment["complete"]
                if not complete and (extracted or diag["total_discovered"]):
                    emit("Extraction incomplete (" + ", ".join(assessment["reasons"][:3]) + ")")
        elif not career_url:
            emit("Direct career page not identified; checking site navigation")
        report["traditional_assessment"] = assessment
        # An explicit "no current openings" statement with nothing else to explore is source
        # evidence: stop here instead of spending crawl or AI budget.
        stated_empty = bool(assessment.get("no_openings_stated")) and not assessment.get("reasons") \
            and not jobs and not diag["total_discovered"]

        # ---- Level 5: bounded crawl of career-related pages
        if not complete and not stopped() and getattr(cfg, "crawl_enabled", True) and not stated_empty:
            depth_cap, page_cap = CRAWL_SCALE.get(mode, CRAWL_SCALE["smart"])
            starts = [(url, body) for url, body in ((career_url, html), (company.website_url, homepage_html))
                      if url and body]
            if starts:
                crawled = crawl(self.fetcher, starts, max_depth=min(depth_cap, int(getattr(cfg, "crawl_max_depth", 3))),
                                max_pages=min(page_cap, int(getattr(cfg, "crawl_max_pages", 20))), cancelled=stopped)
                diag["pages_crawled"] = crawled.fetched
                if crawled.fetched:
                    diag["retrieval_levels"].append("link_crawl")
                best = 0
                base_empty = not diag["total_discovered"]   # crawl may only settle completeness for an empty base page
                for url, body in crawled.pages:
                    if stopped():
                        break
                    before = len(diag["discovered_titles"])
                    extracted = self.scraper.extract_jobs(career_url=url, company_id=company.id,
                                                          job_matcher=job_matcher, html_content=body)
                    self._absorb(diag)
                    self._merge(jobs, extracted)
                    gained = len(diag["discovered_titles"]) - before
                    if gained > best and base_empty:
                        best = gained
                        page_assessment = self.scraper.assess_completeness(
                            body, extracted, url, discovered=gained, scan=self.scraper.last_scan)
                        complete = page_assessment["complete"]
                        assessment = page_assessment
                        if not career_url:
                            result.career_url, result.career_source = url, "link_crawl"
                            career_url = url
                            diag["career_page_detected"] = True
                    if not jobs and url != career_url and \
                            detect_platform(url, body)[0] in FEED_PLATFORMS and platform == "custom":
                        platform, token = detect_platform(url, body)
                for portal in crawled.external_portals:
                    if platform == "custom":
                        platform, token = detect_platform(portal)
                        if platform in FEED_PLATFORMS and token and not stopped():
                            feed_jobs, fed = self._feed(platform, token, company, job_matcher, result, emit, report)
                            self._merge(jobs, feed_jobs)
                            complete = complete or fed
                if crawled.fetched:
                    emit(f"Crawled {crawled.fetched} career-related page(s): "
                         f"{diag['total_discovered']} vacancies discovered so far")
        result.platform = platform
        report["platform"] = platform
        diag["http_requests"] = self.fetcher.requests - requests_before

        # ---- Levels 7-8: browser rendering and the autonomous agent (never in fast mode)
        outcome = "SUCCESS" if complete and jobs else ("NO_VACANCIES" if stated_empty else None)
        if not complete and not stated_empty and mode != "fast" and not stopped() and browser_stage is not None:
            diag["retrieval_levels"].append("browser_agent")
            ai_jobs, outcome = browser_stage(result.career_url, platform, job_matcher)
            before = len(jobs)
            self._merge(jobs, ai_jobs)
            diag["ai_count"] = len(jobs) - before
        elif not complete and mode == "fast":
            # Zero parsed jobs is not evidence of zero vacancies unless the page says so.
            stated = assessment.get("no_openings_stated")
            outcome = "PARTIAL_SUCCESS" if jobs else ("NO_VACANCIES" if stated else "EXTRACTION_FAILED")
        if outcome is None:
            if jobs:
                outcome = "SUCCESS"
            elif complete:
                outcome = "NO_MATCHING_JOBS" if diag["total_discovered"] else "NO_VACANCIES"
            else:
                outcome = "EXTRACTION_FAILED"
        if stopped():
            outcome = "CANCELLED"
        result.jobs = list(jobs.values())
        result.outcome, result.complete, result.assessment = outcome, complete, assessment
        if not result.career_url and not jobs and not diag["stop_reason"]:
            diag["stop_reason"] = "career portal not found"
        logger.info("Retrieval for %s: levels=%s discovered=%d relevant=%d outcome=%s",
                    company.name, diag["retrieval_levels"], diag["total_discovered"], len(jobs), outcome)
        return result

    def close(self):
        self.fetcher.close()


def domain_of(url: Optional[str]) -> str:
    return extract_domain(url or "") or ""
