"""
Workflow manager coordinating end-to-end multi-source search, deduplication, enrichment, and resume flows.
Executes sources in strict priority: Career Portals -> Indeed -> Unstop -> LinkedIn -> Glassdoor.
"""

import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Callable
from database.models import SearchSession, Company, Job, NormalizedJob
from database.repositories import CompaniesRepository, SearchesRepository, JobsRepository, ContactsRepository
from core.search_manager import SearchManager
from core.enrichment_manager import EnrichmentManager
from core.deduplication_service import DeduplicationService
from core.job_matcher import JobMatcher
from browser.browser_manager import BrowserManager
from scrapers.adapters import IndeedAdapter, UnstopAdapter, LinkedInAdapter, GlassdoorAdapter
from config.settings import settings
from utils.logger import get_logger

logger = get_logger("workflow_manager")


class WorkflowManager:
    """Controls overarching search, multi-source aggregation, and deduplication life cycles."""

    def __init__(
        self,
        browser_manager: Optional[BrowserManager] = None,
        companies_repo: Optional[CompaniesRepository] = None,
        searches_repo: Optional[SearchesRepository] = None,
        jobs_repo: Optional[JobsRepository] = None,
        contacts_repo: Optional[ContactsRepository] = None
    ):
        self.browser_manager = browser_manager or BrowserManager()
        self.companies_repo = companies_repo or CompaniesRepository()
        # All repositories share the companies database so injected repositories
        # never split writes between two SQLite files.
        db = self.companies_repo.db
        self.searches_repo = searches_repo or SearchesRepository(db)
        self.jobs_repo = jobs_repo or JobsRepository(db)
        self.contacts_repo = contacts_repo or ContactsRepository(db)
        self._worker_browsers: List[BrowserManager] = []
        self._browsers_lock = threading.Lock()
        self.last_search_stats: Dict[str, Any] = {}

        self.search_manager = SearchManager(
            searches_repo=self.searches_repo,
            companies_repo=self.companies_repo,
            browser_manager=self.browser_manager
        )
        self.enrichment_manager = EnrichmentManager(
            companies_repo=self.companies_repo,
            jobs_repo=self.jobs_repo,
            contacts_repo=self.contacts_repo,
            browser_manager=self.browser_manager
        )
        self.dedup_service = DeduplicationService(
            companies_repo=self.companies_repo,
            jobs_repo=self.jobs_repo
        )

        # Multi-source secondary adapters
        self.indeed_adapter = IndeedAdapter()
        self.unstop_adapter = UnstopAdapter()
        self.linkedin_adapter = LinkedInAdapter()
        self.glassdoor_adapter = GlassdoorAdapter()

    def run_full_workflow(
        self,
        session: SearchSession,
        on_company_found: Optional[Callable[[Company], None]] = None,
        on_progress_update: Optional[Callable[[int, int, str], None]] = None,
        on_enrichment_step: Optional[Callable[[Company, str, str], None]] = None,
        on_company_enriched: Optional[Callable[[Company], None]] = None,
        is_stopped: Optional[Callable[[], bool]] = None
    ) -> List[Company]:
        """
        Executes priority search across:
        1. Company Discovery + Career Portals
        2. Indeed
        3. Unstop
        4. LinkedIn
        5. Glassdoor
        Followed by multi-signal deduplication, relevance scoring, and database sync.
        """
        loc_str = f"{session.city}, {session.state}, {session.country}".strip(", ")
        logger.info(f"Starting Multi-Source workflow for {loc_str} (Profession: {session.profession})")

        job_matcher = JobMatcher(
            profession=session.profession,
            custom_profession=session.custom_profession,
            threshold=settings.get_config().relevance_threshold
        )

        # =========================================================================
        # Source 1: Company Discovery & Direct Career Portals (Primary Priority)
        # =========================================================================
        if on_progress_update:
            on_progress_update(1, 5, "Searching Source 1/5: Company Career Portals...")

        companies = self.search_manager.execute_search(
            session=session,
            progress_callback=lambda current, total, name: on_progress_update(1, 5, f"[Career Portals] Found: {name}") if on_progress_update else None,
            is_stopped=is_stopped
        )

        for comp in companies:
            if on_company_found:
                on_company_found(comp)

        if session.enrich_enabled and not (is_stopped and is_stopped()):
            self.enrich_companies(companies, session, job_matcher, on_progress_update,
                                  on_enrichment_step, on_company_enriched, is_stopped)

        if is_stopped and is_stopped():
            logger.info("Workflow stopped after Career Portals phase.")
            return self.companies_repo.get_companies(search_id=session.id)

        # HTTP adapters own their clients. Fetch concurrently, but ingest in source
        # priority order on this worker thread so SQLite writes remain serialized.
        sources = [
            ("Indeed", self.indeed_adapter),
            ("Unstop", self.unstop_adapter),
            ("LinkedIn", self.linkedin_adapter),
            ("Glassdoor", self.glassdoor_adapter),
        ]
        profession = session.profession if session.profession != "Other" else (session.custom_profession or "")
        concurrency = max(1, min(4, settings.get_config().max_concurrent_workers))
        if not (is_stopped and is_stopped()):
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [pool.submit(adapter.search_jobs, profession=profession,
                                       location=session.city or loc_str,
                                       limit=max(10, session.result_limit)) for _, adapter in sources]
                for index, ((name, _), future) in enumerate(zip(sources, futures), start=2):
                    if is_stopped and is_stopped():
                        for pending in futures:
                            pending.cancel()
                        break
                    if on_progress_update:
                        on_progress_update(index, 5, f"Processing Source {index}/5: {name}...")
                    try:
                        found = future.result()
                        self._ingest_multi_source_jobs(found, session.id, job_matcher,
                                                       on_company_found, on_company_enriched)
                    except Exception as exc:
                        logger.warning("%s aggregation error: %s", name, exc)

        if on_progress_update:
            on_progress_update(5, 5, "Multi-Source aggregation and deduplication complete.")

        final_companies = self.companies_repo.get_companies(search_id=session.id)
        logger.info(f"Multi-Source workflow finished. Total companies in session: {len(final_companies)}")
        return final_companies

    def _search_context(self, session: SearchSession):
        """One intent and one shared AI budget per workflow (not per company)."""
        from core.ai.llm_runtime import InMemoryAIBudget, StructuredInvoker
        from core.ai.portal_memory import PortalMemory, SearchAIBudget
        cfg = settings.get_config()
        if session.id:
            budget = SearchAIBudget(self.companies_repo.db, session.id, cfg.ai_search_token_budget,
                                    cfg.ai_search_call_budget, cfg.ai_search_max_seconds)
        else:
            budget = InMemoryAIBudget(cfg.ai_search_token_budget, cfg.ai_search_call_budget,
                                      cfg.ai_search_max_seconds)
        intent = getattr(session, "intent", None)
        query = getattr(session, "natural_query", None)
        if intent is None and query:
            from core.ai.career_agent import configured_model
            from core.ai.search_intent import parse_search_intent
            model = configured_model() if getattr(session, "search_mode", "smart") != "fast" else None
            invoker = StructuredInvoker(model, memory=PortalMemory(self.companies_repo.db), budget=budget) if model else None
            intent = parse_search_intent(query, invoker)
        return intent, budget

    def close_worker_browsers(self):
        """Close browsers owned by parallel company workers (safe from any thread)."""
        with self._browsers_lock:
            browsers, self._worker_browsers = list(self._worker_browsers), []
        for browser in browsers:
            try:
                browser.close()
            except Exception as exc:
                logger.debug("Worker browser close failed: %s", exc)

    def enrich_companies(
        self,
        companies: List[Company],
        session: SearchSession,
        job_matcher: JobMatcher,
        on_progress_update: Optional[Callable[[int, int, str], None]] = None,
        on_enrichment_step: Optional[Callable[[Company, str, str], None]] = None,
        on_company_enriched: Optional[Callable[[Company], None]] = None,
        is_stopped: Optional[Callable[[], bool]] = None,
    ) -> List[Company]:
        """Enrich companies sequentially or with bounded, browser-isolated concurrency."""
        stopped = is_stopped or (lambda: False)
        cfg = settings.get_config()
        started = time.monotonic()
        intent, budget = self._search_context(session)
        mode = getattr(session, "search_mode", None) or cfg.search_mode
        workers = max(1, min(int(getattr(cfg, "max_concurrent_company_searches", 1) or 1), 8, len(companies) or 1))
        total = len(companies)
        reports: List[Dict[str, Any]] = []
        enriched: List[Company] = []
        kwargs = dict(enrich_career_portals=getattr(session, "enrich_career_portals", True),
                      enrich_linkedin_website=getattr(session, "enrich_linkedin_website", True),
                      search_mode=mode, intent=intent, budget=budget)
        if workers == 1:
            for idx, comp in enumerate(companies, start=1):
                if stopped():
                    break
                if on_progress_update:
                    on_progress_update(1, 5, f"Enriching Portal ({idx}/{total}): {comp.name}")
                result = self.enrichment_manager.enrich_company(
                    company=comp, job_matcher=job_matcher, step_callback=on_enrichment_step,
                    is_stopped=is_stopped, **kwargs)
                reports.append(dict(self.enrichment_manager.last_report))
                enriched.append(result)
                if on_company_enriched:
                    on_company_enriched(result)
        else:
            local = threading.local()
            callback_lock = threading.Lock()

            def step(company, name, details):
                if on_enrichment_step:
                    with callback_lock:
                        on_enrichment_step(company, name, details)

            def manager() -> EnrichmentManager:
                if not hasattr(local, "manager"):
                    browser = BrowserManager(headless=getattr(self.browser_manager, "headless", None))
                    with self._browsers_lock:
                        self._worker_browsers.append(browser)
                    local.manager = EnrichmentManager(companies_repo=self.companies_repo, jobs_repo=self.jobs_repo,
                                                      contacts_repo=self.contacts_repo, browser_manager=browser)
                return local.manager

            def task(comp: Company):
                if stopped():
                    return comp, None
                worker = manager()
                result = worker.enrich_company(company=comp, job_matcher=job_matcher, step_callback=step,
                                               is_stopped=is_stopped, **kwargs)
                return result, dict(worker.last_report)

            try:
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="company-search") as pool:
                    futures = [pool.submit(task, comp) for comp in companies]
                    for done, future in enumerate(as_completed(futures), start=1):
                        try:
                            result, report = future.result()
                        except Exception as exc:
                            logger.warning("Company enrichment worker failed: %s", exc)
                            continue
                        if report is not None:
                            reports.append(report)
                            enriched.append(result)
                            if on_company_enriched:
                                on_company_enriched(result)
                        if on_progress_update:
                            on_progress_update(1, 5, f"Enriched {done}/{total} companies ({workers} parallel)")
                        if stopped():
                            for pending in futures:
                                pending.cancel()
            finally:
                self.close_worker_browsers()
        self.last_search_stats = self._summarize(reports, budget, started, workers, session)
        if on_progress_update and reports:
            stats = self.last_search_stats
            on_progress_update(1, 5, (
                f"Career search: {stats['companies_searched']} companies, {stats['career_portals_discovered']} portals, "
                f"{stats['pages_visited']} pages, {stats['relevant_jobs']} relevant jobs, "
                f"{stats['duplicates_removed']} duplicates removed, {stats['ai_calls']} AI calls, "
                f"{stats['tokens']} tokens, {stats['cache_hits']} cache hits, {stats['duration_seconds']}s"
                + (f", {stats['jobs_discovered']} vacancies discovered" if stats['jobs_discovered'] else "")
                + (f", {stats['no_matching_jobs']} portal(s) with no matching vacancy" if stats['no_matching_jobs'] else "")
                + (f", {stats['partial_results']} partial" if stats['partial_results'] else "")
                + (f", {stats['failed_portals']} failed" if stats['failed_portals'] else "")))
        return enriched

    def _summarize(self, reports, budget, started, workers, session) -> Dict[str, Any]:
        outcomes = Counter(report.get("outcome") or "UNKNOWN" for report in reports)
        failed = sum(outcomes[name] for name in ("EXTRACTION_FAILED", "PORTAL_UNSUPPORTED", "ACCESS_RESTRICTED",
                                                 "AUTHENTICATION_REQUIRED", "HUMAN_INTERVENTION_REQUIRED"))
        stats = {
            "companies_searched": len(reports),
            "career_portals_discovered": sum(1 for report in reports if report.get("portal_found")),
            "pages_visited": sum(int(report.get("pages_visited", 0) or 0) for report in reports),
            "jobs_discovered": sum(int(report.get("jobs_discovered", 0) or 0) for report in reports),
            "relevant_jobs": sum(int(report.get("relevant_jobs", 0) or 0) for report in reports),
            "duplicates_removed": sum(int(report.get("duplicates_removed", 0) or 0) for report in reports),
            "filtered_out": sum(int(report.get("filtered_out", 0) or 0) for report in reports),
            "company_ai_calls": sum(int(report.get("ai_calls", 0) or 0) for report in reports),
            "company_tokens": sum(int(report.get("tokens", 0) or 0) for report in reports),
            "cache_hits": sum(int(report.get("cache_hits", 0) or 0) for report in reports),
            "failed_portals": failed,
            "partial_results": outcomes.get("PARTIAL_SUCCESS", 0),
            "outcomes": dict(outcomes),
            "parallel_workers": workers,
            "duration_seconds": round(time.monotonic() - started, 2),
            "search_ai_budget": budget.usage() if budget is not None else None,
        }
        # Retrieval diagnostics: which levels ran, what they cost, and why vacancies were rejected.
        levels, rejections = Counter(), Counter()
        for report in reports:
            diag = report.get("diagnostics") or {}
            levels.update(dict.fromkeys(diag.get("retrieval_levels", []), 1))
            rejections.update({stage: int(count or 0) for stage, count in (diag.get("rejections") or {}).items()})
        stats.update({
            "no_matching_jobs": outcomes.get("NO_MATCHING_JOBS", 0),
            "portals_not_found": outcomes.get("PORTAL_NOT_FOUND", 0),
            "retrieval_levels": dict(levels),
            "rejections": dict(rejections),
            **{name: sum(int((report.get("diagnostics") or {}).get(name, 0) or 0) for report in reports)
               for name in ("http_requests", "pages_crawled", "tabs_activated", "accordions_expanded",
                            "browser_actions", "browser_action_failures")},
        })
        # The shared budget sees every provider call (intent parsing, query expansion,
        # navigation, retries, fallbacks); per-company figures cover navigation only.
        usage = stats["search_ai_budget"] or {}
        stats["ai_calls"] = max(stats["company_ai_calls"], int(usage.get("calls", 0) or 0))
        stats["tokens"] = max(stats["company_tokens"],
                              int(usage.get("actual_tokens", 0) or 0) + int(usage.get("reserved_tokens", 0) or 0))
        stats["provider_reported_tokens"] = max(0, int(usage.get("actual_tokens", 0) or 0)
                                                - int(usage.get("estimated_tokens", 0) or 0))
        try:
            from core.ai.portal_memory import PortalMemory
            PortalMemory(self.companies_repo.db).save_search_stats(
                session.id if session.id else f"adhoc-{int(time.time())}", stats)
        except Exception as exc:
            logger.debug("Search statistics not persisted: %s", exc)
        return stats

    def _ingest_multi_source_jobs(
        self,
        jobs: List[NormalizedJob],
        search_id: Optional[int],
        job_matcher: JobMatcher,
        on_company_found: Optional[Callable[[Company], None]] = None,
        on_company_enriched: Optional[Callable[[Company], None]] = None
    ):
        """Passes external normalized jobs through DeduplicationService and calculates relevance."""
        for norm_job in jobs:
            try:
                job, is_new_job = self.dedup_service.process_normalized_job(norm_job, search_id=search_id)
                # Compute relevance score
                score = job_matcher.score_job(job.title, job.description, job.requirements)
                if score > job.relevance_score:
                    job.relevance_score = score
                    self.jobs_repo.upsert(job)

                comp = self.companies_repo.get_by_id(job.company_id)
                if comp:
                    # Auto-enrich LinkedIn companies: extract website, phone, and scrape emails
                    if not comp.website_url and norm_job.source == "linkedin":
                        try:
                            from scrapers.linkedin_company_enricher import linkedin_enricher
                            from database.models import Contact
                            raw = norm_job.raw_data or {}
                            li_url = raw.get("company_linkedin_url")
                            res = linkedin_enricher.full_enrichment_flow(
                                company_name=comp.name,
                                company_linkedin_url=li_url,
                                location=norm_job.location
                            )
                            if res.get("website"):
                                comp.website_url = res["website"]
                                comp.website = res["website"]
                            if res.get("phone"):
                                comp.phone = res["phone"]
                            if res.get("industry") and not comp.category:
                                comp.category = res["industry"]
                            self.companies_repo.upsert(comp)

                            # Save any scraped emails
                            for em_item in res.get("emails", []):
                                self.contacts_repo.upsert(Contact(
                                    company_id=comp.id,
                                    email=em_item["email"],
                                    email_type=em_item.get("type", "General"),
                                    source_url=em_item.get("source")
                                ))
                        except Exception as enrich_err:
                            logger.debug(f"LinkedIn auto-enrichment error for {comp.name}: {enrich_err}")

                    if on_company_found:
                        on_company_found(comp)
                    if on_company_enriched:
                        on_company_enriched(comp)
            except Exception as e:
                logger.debug(f"Error ingesting job '{norm_job.job_title}' from {norm_job.source}: {e}")

    def resume_enrichment(
        self,
        profession: str,
        custom_profession: Optional[str] = None,
        search_id: Optional[int] = None,
        on_progress_update: Optional[Callable[[int, int, str], None]] = None,
        on_enrichment_step: Optional[Callable[[Company, str, str], None]] = None,
        on_company_enriched: Optional[Callable[[Company], None]] = None,
        is_stopped: Optional[Callable[[], bool]] = None
    ) -> List[Company]:
        """Resumes enrichment for companies in PENDING / STOPPED / FAILED state."""
        pending_companies = self.companies_repo.get_pending_enrichment_companies(search_id=search_id)
        if not pending_companies:
            logger.info("No pending companies to enrich.")
            return []

        logger.info(f"Resuming enrichment for {len(pending_companies)} pending companies...")
        job_matcher = JobMatcher(
            profession=profession,
            custom_profession=custom_profession,
            threshold=settings.get_config().relevance_threshold
        )

        total = len(pending_companies)
        resumed_list = []

        for idx, comp in enumerate(pending_companies, start=1):
            if is_stopped and is_stopped():
                logger.info(f"Resume workflow stopped at company #{idx} ({comp.name})")
                comp.enrichment_status = "STOPPED"
                self.companies_repo.upsert(comp)
                if on_company_enriched:
                    on_company_enriched(comp)
                break

            if on_progress_update:
                on_progress_update(idx, total, f"Enriching: {comp.name}")

            enriched = self.enrichment_manager.enrich_company(
                company=comp,
                job_matcher=job_matcher,
                step_callback=on_enrichment_step,
                is_stopped=is_stopped
            )
            resumed_list.append(enriched)

            if on_company_enriched:
                on_company_enriched(enriched)

        return resumed_list

    def run_linkedin_enrichment(
        self,
        session: SearchSession,
        on_company_found: Optional[Callable[[Company], None]] = None,
        on_progress_update: Optional[Callable[[int, int, str], None]] = None,
        on_enrichment_step: Optional[Callable[[Company, str, str], None]] = None,
        on_company_enriched: Optional[Callable[[Company], None]] = None,
        is_stopped: Optional[Callable[[], bool]] = None
    ) -> List[Company]:
        """
        Executes live browser-driven LinkedIn Job hunting and sequential per-company enrichment:
        1. Opens LinkedIn Jobs search with exact role & location filters.
        2. Captures exactly up to session.result_limit matching jobs.
        3. Sequentially enriches company LinkedIn page -> website -> emails -> career portal.
        """
        from scrapers.linkedin_jobs_hunter import LinkedInJobsHunter
        hunter = LinkedInJobsHunter(
            browser_manager=self.browser_manager,
            companies_repo=self.companies_repo,
            jobs_repo=self.jobs_repo
        )
        return hunter.hunt_and_enrich(
            session=session,
            on_company_found=on_company_found,
            on_progress_update=on_progress_update,
            on_enrichment_step=on_enrichment_step,
            on_company_enriched=on_company_enriched,
            is_stopped=is_stopped
        )

    def run_unstop_enrichment(
        self,
        session: SearchSession,
        on_company_found: Optional[Callable[[Company], None]] = None,
        on_progress_update: Optional[Callable[[int, int, str], None]] = None,
        on_enrichment_step: Optional[Callable[[Company, str, str], None]] = None,
        on_company_enriched: Optional[Callable[[Company], None]] = None,
        is_stopped: Optional[Callable[[], bool]] = None
    ) -> List[Company]:
        """Queries Unstop for internships, hiring challenges, and tech opportunities."""
        loc_str = f"{session.city}, {session.state}, {session.country}".strip(", ")
        target_prof = session.profession if session.profession != "Other" else (session.custom_profession or "Software")
        job_matcher = JobMatcher(profession=target_prof, threshold=settings.get_config().relevance_threshold)

        if on_progress_update:
            on_progress_update(1, 2, f"Querying Unstop Opportunities for '{target_prof}' in {session.city or loc_str}...")

        try:
            unstop_jobs = self.unstop_adapter.search_jobs(
                profession=target_prof,
                location=session.city or loc_str,
                limit=max(5, session.result_limit)
            )
            if on_progress_update:
                on_progress_update(2, 2, f"Ingesting {len(unstop_jobs)} opportunities from Unstop...")
            self._ingest_multi_source_jobs(unstop_jobs, session.id, job_matcher, on_company_found, on_company_enriched)
        except Exception as e:
            logger.warning(f"Unstop enrichment error: {e}")

        return self.companies_repo.get_companies(search_id=session.id)

    def run_linkedin_unstop_enrichment(
        self,
        session: SearchSession,
        on_company_found: Optional[Callable[[Company], None]] = None,
        on_progress_update: Optional[Callable[[int, int, str], None]] = None,
        on_enrichment_step: Optional[Callable[[Company, str, str], None]] = None,
        on_company_enriched: Optional[Callable[[Company], None]] = None,
        is_stopped: Optional[Callable[[], bool]] = None
    ) -> List[Company]:
        """
        Runs live browser-driven LinkedIn Job search & sequential enrichment:
        Directly opens LinkedIn in Chrome, searches for the exact job role & location,
        and enriches each captured company step-by-step.
        """
        return self.run_linkedin_enrichment(
            session=session,
            on_company_found=on_company_found,
            on_progress_update=on_progress_update,
            on_enrichment_step=on_enrichment_step,
            on_company_enriched=on_company_enriched,
            is_stopped=is_stopped
        )


